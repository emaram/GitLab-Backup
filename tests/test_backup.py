"""Run with: uv run python -m unittest discover tests

Uses the real python-gitlab client against a small local server that fails on demand."""
import base64
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import Counter
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import gitlab

sys.path.insert(0, str(Path(__file__).parent.parent))
import backup  # noqa: E402

HTML = "<!DOCTYPE html>\n<html><title>500 Error - GitLab</title></html>"


class Server(HTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.fail = {}         # path -> (status, how many times)
        self.hits = Counter()
        self.project = {"id": 1, "path_with_namespace": "g/p", "archived": False}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0].removeprefix("/api/v4")
        self.server.hits[path] += 1
        status, times = self.server.fail.get(path, (200, 0))
        if self.server.hits[path] <= times:
            body, ctype = HTML if status >= 500 else json.dumps({"message": "403 Forbidden"}), "text/html"
            if status < 500:
                ctype = "application/json"
        else:
            status, ctype = 200, "application/json"
            body = json.dumps(self.server.project if path == "/projects/1" else [])
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body.encode())


class BackupProject(unittest.TestCase):
    def setUp(self):
        self.srv = Server()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for target in ("gitlab.utils.time.sleep", "backup.time.sleep"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def run_backup(self, clone_ok=True):
        gl = gitlab.Gitlab(self.url, private_token="x", retry_transient_errors=True)
        cfg = {"dry_run": False, "token": "x", "url": self.url, "pipeline_limit": 100}
        stub = mock.Mock(id=1, path_with_namespace="g/p")
        with mock.patch("backup._git_mirror_clone_once", return_value=clone_ok) as self.clone:
            return backup.backup_project(gl, stub, cfg, self.dir)

    def test_brief_server_errors_are_retried(self):
        self.srv.fail = {"/projects/1": (502, 2), "/projects/1/merge_requests": (500, 3)}
        r = self.run_backup()
        self.assertEqual((r["status"], r["errors"]), ("ok", []))
        self.assertEqual(self.srv.hits["/projects/1/merge_requests"], 4)

    def test_lasting_server_error_is_partial_with_a_short_message(self):
        self.srv.fail = {"/projects/1/issues": (502, 999)}
        r = self.run_backup()
        self.assertEqual(r["status"], "partial")
        self.assertEqual(r["errors"], ["_tmp_issues.json: 502: GitLab server error page"])

    def test_refused_variables_on_an_archived_project_are_only_listed(self):
        self.srv.fail = {"/projects/1/variables": (403, 999)}
        self.srv.project["archived"] = True
        r = self.run_backup()
        self.assertEqual((r["status"], r["errors"], len(r["skipped"])), ("ok", [], 1))

    def test_refused_variables_on_an_active_project_are_an_error(self):
        self.srv.fail = {"/projects/1/variables": (403, 999)}
        r = self.run_backup()
        self.assertEqual((r["status"], r["skipped"]), ("partial", []))

    def test_failed_clone_is_retried_then_reported(self):
        r = self.run_backup(clone_ok=False)
        self.assertEqual(self.clone.call_count, backup.GIT_ATTEMPTS)
        self.assertEqual((r["status"], r["errors"]), ("partial", ["git clone/fetch failed"]))


class GitAuth(unittest.TestCase):
    """Real git against a local server that asks for a login, as GitLab does."""

    TOKEN = "not-a-real-token"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        src = self.dir / "www" / "p.git"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q", str(self.dir / "w")], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=self.dir / "w", check=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(self.dir / "w"), str(src)], check=True)
        subprocess.run(["git", "update-server-info"], cwd=src, check=True)
        want = "Basic " + base64.b64encode(f"oauth2:{self.TOKEN}".encode()).decode()

        class Files(SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("Authorization") != want:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="x"')
                    self.end_headers()
                    return
                super().do_GET()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(Files, directory=str(self.dir / "www")))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_port}"

    def clone(self, token):
        dest = self.dir / "mirror.git"
        with mock.patch("backup.time.sleep"):
            return backup.git_mirror_clone(f"{self.url}/p.git", dest, False, backup.git_auth_env(self.url, token)), dest

    def test_clone_signs_in_without_saving_the_token(self):
        ok, dest = self.clone(self.TOKEN)
        self.assertTrue(ok)
        encoded = base64.b64encode(f"oauth2:{self.TOKEN}".encode())
        for f in dest.rglob("*"):
            if f.is_file():
                data = f.read_bytes()
                self.assertNotIn(self.TOKEN.encode(), data, f)
                self.assertNotIn(encoded, data, f)

    def test_wrong_token_fails_without_asking_for_a_password(self):
        self.assertFalse(self.clone("wrong")[0])


if __name__ == "__main__":
    unittest.main()
