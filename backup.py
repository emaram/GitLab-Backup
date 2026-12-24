#!/usr/bin/env python3
"""
GitLab Group Backup Tool
Backs up groups, subgroups, projects (repos + metadata) from a GitLab SaaS instance.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import gitlab
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeElapsedColumn
from rich.table import Table

load_dotenv()
console = Console()

# ─── Configuration ────────────────────────────────────────────────────────────

def load_config(args):
    cfg = {
        "url":              os.getenv("GITLAB_URL", "https://gitlab.com"),
        "token":            os.getenv("GITLAB_TOKEN", ""),
        "group":            args.group or os.getenv("GITLAB_GROUP", ""),
        "backup_dir":       Path(args.output_dir or os.getenv("BACKUP_DIR", "./backups")),
        "workers":          int(os.getenv("BACKUP_WORKERS", "4")),
        "pipeline_limit":   int(os.getenv("BACKUP_PIPELINE_LIMIT", "100")),
        "dry_run":          args.dry_run,
    }
    if not cfg["token"]:
        console.print("[bold red]ERROR:[/] GITLAB_TOKEN is not set.")
        sys.exit(1)
    if not cfg["group"]:
        console.print("[bold red]ERROR:[/] GITLAB_GROUP is not set.")
        sys.exit(1)
    return cfg


# ─── Helpers ──────────────────────────────────────────────────────────────────

def paginated_list(gl_object_list):
    """Retrieve all pages from a python-gitlab list manager."""
    return gl_object_list.list(all=True)


def safe_json_dump(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)


def obj_to_dict(obj):
    """Convert a python-gitlab object to a plain dict."""
    try:
        return obj.asdict()
    except Exception:
        return dict(obj.attributes)


def short_error(e) -> str:
    """One-line error. GitLab's 5xx responses are whole HTML pages, so keep only the code."""
    code = getattr(e, "response_code", None)
    text = " ".join(str(e).split())
    if "<html" in text.lower() or "<!doctype" in text.lower():
        text = f"{code}: GitLab server error page" if code else "server error page"
    return text[:300]


GIT_ATTEMPTS = 3
GIT_RETRY_WAIT = 15  # seconds, doubled after each failed attempt


def git_auth_env(base_url: str, token: str) -> dict:
    """Environment that signs git in to base_url for one command.

    A token in the clone URL, or set with `git clone -c`, is saved in the mirror's config file and
    shows in the process list. Settings passed through GIT_CONFIG_* are neither (git 2.31+)."""
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",  # fail on a bad token instead of asking for a password
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{base_url.rstrip('/')}/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


def git_mirror_clone(clone_url: str, dest: Path, dry_run: bool, env: dict) -> bool:
    """Clone or update a bare mirror of a repository, retrying a few times."""
    for attempt in range(1, GIT_ATTEMPTS + 1):
        if _git_mirror_clone_once(clone_url, dest, dry_run, env):
            return True
        if attempt < GIT_ATTEMPTS:
            time.sleep(GIT_RETRY_WAIT * 2 ** (attempt - 1))
    return False


def _git_mirror_clone_once(clone_url: str, dest: Path, dry_run: bool, env: dict) -> bool:
    if dry_run:
        console.print(f"  [dim][dry-run] Would clone {dest}[/]")
        return True
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (dest / "HEAD").exists():
        # Already cloned — fetch updates
        result = subprocess.run(
            ["git", "remote", "update", "--prune"],
            cwd=dest, capture_output=True, text=True, env=env
        )
    else:
        result = subprocess.run(
            ["git", "clone", "--mirror", clone_url, str(dest)],
            capture_output=True, text=True, env=env
        )
    if result.returncode != 0:
        console.print(f"  [red]git error:[/] {result.stderr.strip()}")
        return False
    return True


# ─── Discovery ────────────────────────────────────────────────────────────────

def discover_groups(gl, root_group_path: str) -> list:
    """BFS traversal to collect the root group and all descendant subgroups."""
    try:
        root = gl.groups.get(root_group_path)
    except gitlab.exceptions.GitlabGetError as e:
        console.print(f"[bold red]Cannot access group '{root_group_path}':[/] {e}")
        sys.exit(1)

    all_groups = [root]
    queue = [root]
    while queue:
        current = queue.pop(0)
        subgroups = paginated_list(current.subgroups)
        for sg in subgroups:
            full_sg = gl.groups.get(sg.id)
            all_groups.append(full_sg)
            queue.append(full_sg)
    return all_groups


def discover_projects(groups: list) -> list:
    """Collect all projects from every group."""
    all_projects = []
    for group in groups:
        projects = paginated_list(group.projects)
        all_projects.extend(projects)
    return all_projects


# ─── Per-Project Backup ───────────────────────────────────────────────────────

def fetch_with_retry(fn, retries=5, backoff=10):
    """Call fn(), retrying on rate-limit (429) errors."""
    for attempt in range(retries):
        try:
            return fn()
        except gitlab.exceptions.GitlabHttpError as e:
            if e.response_code == 429 and attempt < retries - 1:
                wait = backoff * (2 ** attempt)
                time.sleep(wait)
            else:
                raise
    return []


def backup_project(gl, project_stub, cfg: dict, snapshot_dir: Path) -> dict:
    """Backup a single project. Returns a result dict."""
    start = time.time()
    result = {"path": project_stub.path_with_namespace, "status": "ok", "errors": [], "skipped": []}

    try:
        project = gl.projects.get(project_stub.id)
    except Exception as e:
        result["status"] = "error"
        result["errors"].append(f"Could not fetch project: {short_error(e)}")
        return result

    # Determine local directory path mirroring the namespace
    rel_path = project.path_with_namespace.replace("/", os.sep)
    proj_dir = snapshot_dir / "groups" / rel_path
    proj_dir.mkdir(parents=True, exist_ok=True)

    # 1. Project metadata
    meta = obj_to_dict(project)
    if not cfg["dry_run"]:
        safe_json_dump(proj_dir / "project_meta.json", meta)

    # 2. Git repository (mirror clone)
    parsed_url = cfg["url"].rstrip("/")
    clone_url = f"{parsed_url}/{project.path_with_namespace}.git"
    repo_dir = proj_dir / "repo.git"
    ok = git_mirror_clone(clone_url, repo_dir, cfg["dry_run"], git_auth_env(cfg["url"], cfg["token"]))
    if not ok:
        result["errors"].append("git clone/fetch failed")

    # Helper: fetch paginated list with retry, serialise to JSON
    def dump(manager, filename, transform=None):
        try:
            items = fetch_with_retry(lambda: paginated_list(manager))
            data = [obj_to_dict(i) for i in items]
            if transform:
                data = transform(data)
            if not cfg["dry_run"]:
                safe_json_dump(proj_dir / filename, data)
            return data
        except Exception as e:
            result["errors"].append(f"{filename}: {short_error(e)}")
            return []

    # 3. Merge requests + notes
    mrs = dump(project.mergerequests, "_tmp_mrs.json")
    if not cfg["dry_run"] and mrs:
        full_mrs = []
        for mr_data in mrs:
            try:
                mr_obj = project.mergerequests.get(mr_data["iid"])
                notes = [obj_to_dict(n) for n in paginated_list(mr_obj.notes)]
                mr_dict = obj_to_dict(mr_obj)
                mr_dict["_notes"] = notes
                full_mrs.append(mr_dict)
            except Exception as e:
                result["errors"].append(f"MR {mr_data.get('iid')}: {short_error(e)}")
                full_mrs.append(mr_data)
        safe_json_dump(proj_dir / "merge_requests.json", full_mrs)

    # 4. Issues + notes
    issues = dump(project.issues, "_tmp_issues.json")
    if not cfg["dry_run"] and issues:
        full_issues = []
        for issue_data in issues:
            try:
                issue_obj = project.issues.get(issue_data["iid"])
                notes = [obj_to_dict(n) for n in paginated_list(issue_obj.notes)]
                issue_dict = obj_to_dict(issue_obj)
                issue_dict["_notes"] = notes
                full_issues.append(issue_dict)
            except Exception as e:
                result["errors"].append(f"Issue {issue_data.get('iid')}: {short_error(e)}")
                full_issues.append(issue_data)
        safe_json_dump(proj_dir / "issues.json", full_issues)

    # 5. Labels
    dump(project.labels, "labels.json")

    # 6. Milestones
    dump(project.milestones, "milestones.json")

    # 7. Releases
    dump(project.releases, "releases.json")

    # 8. Members
    dump(project.members, "members.json")

    # 9. Protected branches
    dump(project.protectedbranches, "protected_branches.json")

    # 10. Protected tags
    dump(project.protectedtags, "protected_tags.json")

    # 11. Environments
    dump(project.environments, "environments.json")

    # 12. Deployments
    dump(project.deployments, "deployments.json")

    # 13. Pipelines (limited)
    pipeline_limit = cfg["pipeline_limit"]
    try:
        if pipeline_limit == 0:
            pipelines = paginated_list(project.pipelines)
        else:
            pipelines = project.pipelines.list(per_page=min(pipeline_limit, 100), all=(pipeline_limit == 0))
            if pipeline_limit > 100:
                pipelines = project.pipelines.list(all=True)[:pipeline_limit]
        if not cfg["dry_run"]:
            safe_json_dump(proj_dir / "pipelines.json", [obj_to_dict(p) for p in pipelines])
    except Exception as e:
        result["errors"].append(f"pipelines.json: {short_error(e)}")

    # 14. CI/CD Variables (names only; masked values are unreadable via API)
    try:
        variables = paginated_list(project.variables)
        var_data = []
        for v in variables:
            d = obj_to_dict(v)
            if d.get("masked"):
                d["value"] = "*** MASKED — re-enter manually ***"
            var_data.append(d)
        if not cfg["dry_run"]:
            safe_json_dump(proj_dir / "variables.json", var_data)
    except Exception as e:
        # GitLab refuses variables for archived projects and ones being deleted, even to an
        # Owner. Nothing here can fix that, so list it without failing the run.
        inactive = getattr(project, "archived", False) or getattr(project, "marked_for_deletion_on", None)
        if getattr(e, "response_code", None) == 403 and inactive:
            result["skipped"].append("variables.json: not available for archived projects or ones being deleted")
        else:
            result["errors"].append(f"variables.json: {short_error(e)}")

    # 15. Webhooks (secrets redacted)
    try:
        hooks = paginated_list(project.hooks)
        hook_data = []
        for h in hooks:
            d = obj_to_dict(h)
            if "token" in d:
                d["token"] = "*** REDACTED ***"
            hook_data.append(d)
        if not cfg["dry_run"]:
            safe_json_dump(proj_dir / "webhooks.json", hook_data)
    except Exception as e:
        result["errors"].append(f"webhooks.json: {short_error(e)}")

    # Clean up temp files
    for tmp in proj_dir.glob("_tmp_*.json"):
        tmp.unlink(missing_ok=True)

    if result["errors"]:
        result["status"] = "partial"
    result["duration_seconds"] = round(time.time() - start, 1)
    return result


# ─── Group Metadata Backup ────────────────────────────────────────────────────

def backup_group_meta(group, snapshot_dir: Path, dry_run: bool):
    rel_path = group.full_path.replace("/", os.sep)
    group_dir = snapshot_dir / "groups" / rel_path
    group_dir.mkdir(parents=True, exist_ok=True)

    if dry_run:
        return

    meta = obj_to_dict(group)
    safe_json_dump(group_dir / "group_meta.json", meta)

    try:
        members = [obj_to_dict(m) for m in paginated_list(group.members)]
        safe_json_dump(group_dir / "members.json", members)
    except Exception as e:
        console.print(f"  [yellow]Warning:[/] members for {group.full_path}: {e}")


# ─── Summary & Logging ────────────────────────────────────────────────────────

def write_logs(snapshot_dir: Path, log: dict):
    safe_json_dump(snapshot_dir / "backup_log.json", log)

    summary_lines = [
        "GitLab Backup Summary",
        "=" * 60,
        f"Started:   {log['started_at']}",
        f"Finished:  {log['finished_at']}",
        f"Duration:  {log['duration_seconds']}s ({log['duration_seconds'] / 60:.1f} min)",
        "",
        f"Groups backed up:   {log['totals']['groups']}",
        f"Projects backed up: {log['totals']['projects']}",
        f"Merge requests:     {log['totals']['merge_requests']}",
        f"Issues:             {log['totals']['issues']}",
        f"Errors:             {log['totals']['errors']}",
        f"Partial:            {log['totals']['partial']}",
        f"Without variables:  {log['totals']['skipped']} (archived or being deleted)",
        "",
        "─" * 60,
        "Groups:",
    ]
    for g in log["groups"]:
        summary_lines.append(f"  {g}")

    summary_lines += ["", "─" * 60, "Projects:"]
    for p in log["projects"]:
        status_icon = "OK" if p["status"] == "ok" else ("PARTIAL" if p["status"] == "partial" else "ERROR")
        summary_lines.append(f"  [{status_icon:7s}] {p['path']} ({p.get('duration_seconds', 0)}s)")
        for err in p.get("errors", []):
            summary_lines.append(f"           ! {err}")
        for note in p.get("skipped", []):
            summary_lines.append(f"           - {note}")

    summary_text = "\n".join(summary_lines)
    (snapshot_dir / "backup_summary.txt").write_text(summary_text, encoding="utf-8")
    return summary_text


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="GitLab Group Backup Tool")
    parser.add_argument("--group", help="Override GITLAB_GROUP from .env")
    parser.add_argument("--output-dir", help="Override BACKUP_DIR from .env")
    parser.add_argument("--dry-run", action="store_true", help="Discover and log without writing files")
    args = parser.parse_args()

    cfg = load_config(args)

    console.print(Panel.fit(
        f"[bold cyan]GitLab Backup[/]\n"
        f"Instance : {cfg['url']}\n"
        f"Group    : {cfg['group']}\n"
        f"Workers  : {cfg['workers']}\n"
        f"Dry-run  : {cfg['dry_run']}",
        title="Configuration"
    ))

    # Create snapshot directory with timestamp
    started_at = datetime.now(timezone.utc)
    ts = started_at.strftime("%Y-%m-%dT%H-%M-%S")
    snapshot_dir = cfg["backup_dir"] / ts
    if not cfg["dry_run"]:
        snapshot_dir.mkdir(parents=True, exist_ok=True)
    console.print(f"Snapshot dir: [green]{snapshot_dir}[/]\n")

    gl = gitlab.Gitlab(cfg["url"], private_token=cfg["token"],
                       retry_transient_errors=True)  # 5xx and dropped connections, with backoff
    gl.auth()

    # Discovery
    console.print("[bold]Discovering groups...[/]")
    groups = discover_groups(gl, cfg["group"])
    console.print(f"  Found [cyan]{len(groups)}[/] groups/subgroups")

    console.print("[bold]Discovering projects...[/]")
    project_stubs = discover_projects(groups)
    # Deduplicate (a project can appear in multiple group listings)
    seen_ids = set()
    unique_projects = []
    for p in project_stubs:
        if p.id not in seen_ids:
            seen_ids.add(p.id)
            unique_projects.append(p)
    console.print(f"  Found [cyan]{len(unique_projects)}[/] projects\n")

    # Backup group metadata
    console.print("[bold]Backing up group metadata...[/]")
    for group in groups:
        backup_group_meta(group, snapshot_dir, cfg["dry_run"])
    console.print(f"  Done ({len(groups)} groups)\n")

    # Backup projects in parallel
    project_results = []
    total_mrs = 0
    total_issues = 0

    console.print(f"[bold]Backing up {len(unique_projects)} projects (workers={cfg['workers']})...[/]")

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("Projects", total=len(unique_projects))

        with ThreadPoolExecutor(max_workers=cfg["workers"]) as executor:
            futures = {
                executor.submit(backup_project, gl, p, cfg, snapshot_dir): p
                for p in unique_projects
            }
            for future in as_completed(futures):
                result = future.result()
                project_results.append(result)
                status_color = "green" if result["status"] == "ok" else ("yellow" if result["status"] == "partial" else "red")
                progress.console.print(
                    f"  [{status_color}]{result['status'].upper():7s}[/]  "
                    f"{result['path']}  "
                    f"({result.get('duration_seconds', 0)}s)"
                )
                if result.get("errors"):
                    for err in result["errors"]:
                        progress.console.print(f"           [dim]! {err}[/]")
                progress.advance(task)

    # Tally MR/issue counts from saved files
    for p in unique_projects:
        rel_path = p.path_with_namespace.replace("/", os.sep)
        proj_dir = snapshot_dir / "groups" / rel_path
        for fname, counter_name in [("merge_requests.json", "mrs"), ("issues.json", "issues")]:
            fpath = proj_dir / fname
            if fpath.exists():
                try:
                    data = json.loads(fpath.read_text())
                    if counter_name == "mrs":
                        total_mrs += len(data)
                    else:
                        total_issues += len(data)
                except Exception:
                    pass

    finished_at = datetime.now(timezone.utc)
    duration = round((finished_at - started_at).total_seconds(), 1)

    log = {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_seconds": duration,
        "groups": [g.full_path for g in groups],
        "projects": project_results,
        "totals": {
            "groups": len(groups),
            "projects": len(unique_projects),
            "merge_requests": total_mrs,
            "issues": total_issues,
            "errors": sum(1 for r in project_results if r["status"] == "error"),
            "partial": sum(1 for r in project_results if r["status"] == "partial"),
            "skipped": sum(1 for r in project_results if r.get("skipped")),
        },
    }

    if not cfg["dry_run"]:
        summary = write_logs(snapshot_dir, log)
    else:
        summary = write_logs(Path("/dev/null").parent, log)  # just build string

    # Print rich summary table
    console.print()
    table = Table(title="Backup Summary", show_header=True, header_style="bold cyan")
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Duration", f"{duration}s ({duration / 60:.1f} min)")
    table.add_row("Groups", str(log["totals"]["groups"]))
    table.add_row("Projects", str(log["totals"]["projects"]))
    table.add_row("Merge Requests", str(total_mrs))
    table.add_row("Issues", str(total_issues))
    table.add_row("Errors", str(log["totals"]["errors"]))
    table.add_row("Partial", str(log["totals"]["partial"]))
    table.add_row("Without variables", str(log["totals"]["skipped"]))
    console.print(table)

    if not cfg["dry_run"]:
        console.print(f"\nLogs saved to [green]{snapshot_dir}[/]")

    # Last, so a log tail in an alert shows what is missing.
    incomplete = [r for r in project_results if r["status"] != "ok"]
    for r in incomplete:
        console.print(f"INCOMPLETE {r['path']}: {'; '.join(r['errors'][:2])}", soft_wrap=True, markup=False)

    sys.exit(1 if incomplete else 0)


if __name__ == "__main__":
    main()
