#!/usr/bin/env python3
"""
GitLab Group Restore Tool
Restores groups, subgroups, projects (repos + metadata) from a local backup snapshot.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import gitlab
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

load_dotenv()
console = Console()

# ─── Configuration ────────────────────────────────────────────────────────────

def load_config(args):
    cfg = {
        "url":          os.getenv("RESTORE_GITLAB_URL", os.getenv("GITLAB_URL", "https://gitlab.com")),
        "token":        os.getenv("RESTORE_GITLAB_TOKEN", os.getenv("GITLAB_TOKEN", "")),
        "target_group": args.target_group or os.getenv("RESTORE_TARGET_GROUP", ""),
        "backup_dir":   Path(args.backup_dir),
        "force":        args.force,
        "dry_run":      args.dry_run,
    }
    if not cfg["token"]:
        console.print("[bold red]ERROR:[/] RESTORE_GITLAB_TOKEN (or GITLAB_TOKEN) is not set.")
        sys.exit(1)
    if not cfg["target_group"]:
        console.print("[bold red]ERROR:[/] RESTORE_TARGET_GROUP is not set.")
        sys.exit(1)
    if not cfg["backup_dir"].exists():
        console.print(f"[bold red]ERROR:[/] Backup directory does not exist: {cfg['backup_dir']}")
        sys.exit(1)
    return cfg


# ─── Helpers ──────────────────────────────────────────────────────────────────

def read_json(path: Path):
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def with_retry(fn, retries=5, backoff=10):
    for attempt in range(retries):
        try:
            return fn()
        except gitlab.exceptions.GitlabHttpError as e:
            if e.response_code == 429 and attempt < retries - 1:
                time.sleep(backoff * (2 ** attempt))
            else:
                raise


def remap_path(original_path: str, original_root: str, target_root: str) -> str:
    """Replace the original root prefix with the target root in a full namespace path."""
    if original_path.startswith(original_root + "/"):
        return target_root + original_path[len(original_root):]
    if original_path == original_root:
        return target_root
    return target_root + "/" + original_path


# ─── Group Restore ────────────────────────────────────────────────────────────

def restore_group_tree(gl, backup_dir: Path, target_root: str, dry_run: bool) -> dict:
    """
    Walk backup_dir/groups/, recreate the group/subgroup hierarchy under target_root.
    Returns a mapping: original_full_path -> restored gitlab group object.
    """
    groups_root = backup_dir / "groups"
    if not groups_root.exists():
        console.print("[red]No 'groups' directory found in backup.[/]")
        sys.exit(1)

    # Collect all group_meta.json files sorted by depth (shallow first)
    meta_files = sorted(groups_root.rglob("group_meta.json"), key=lambda p: len(p.parts))
    restored_groups = {}  # original_full_path -> gl group object

    console.print(f"[bold]Restoring group tree ({len(meta_files)} groups)...[/]")

    for meta_file in meta_files:
        meta = read_json(meta_file)
        if meta is None:
            continue

        original_path = meta.get("full_path", "")
        original_root = meta_files[0].parent.parent.name  # root group name in backup

        # Determine restored full path and parent
        new_path = remap_path(original_path, original_root, target_root)
        parts = new_path.split("/")
        new_name = meta.get("name", parts[-1])
        new_slug = parts[-1]
        parent_path = "/".join(parts[:-1]) if len(parts) > 1 else None

        if dry_run:
            console.print(f"  [dim][dry-run] Would create group: {new_path}[/]")
            restored_groups[original_path] = None
            continue

        # Find or create parent
        parent_id = None
        if parent_path:
            try:
                parent_group = gl.groups.get(parent_path)
                parent_id = parent_group.id
            except gitlab.exceptions.GitlabGetError:
                console.print(f"  [red]Parent group not found: {parent_path}[/]")
                continue

        # Check if group already exists
        try:
            existing = gl.groups.get(new_path)
            console.print(f"  [yellow]EXISTS[/]   {new_path}")
            restored_groups[original_path] = existing
            continue
        except gitlab.exceptions.GitlabGetError:
            pass

        # Create the group
        try:
            create_params = {
                "name": new_name,
                "path": new_slug,
                "description": meta.get("description") or "",
                "visibility": meta.get("visibility", "private"),
            }
            if parent_id:
                create_params["parent_id"] = parent_id

            group = with_retry(lambda: gl.groups.create(create_params))
            console.print(f"  [green]CREATED[/]  {new_path}")
            restored_groups[original_path] = group
        except Exception as e:
            console.print(f"  [red]FAILED[/]   {new_path}: {e}")

    return restored_groups


# ─── Project Restore ──────────────────────────────────────────────────────────

def push_mirror(repo_git_dir: Path, remote_url_with_token: str, dry_run: bool) -> bool:
    if dry_run:
        console.print(f"    [dim][dry-run] Would push mirror from {repo_git_dir}[/]")
        return True
    result = subprocess.run(
        ["git", "push", "--mirror", remote_url_with_token],
        cwd=repo_git_dir, capture_output=True, text=True
    )
    if result.returncode != 0:
        console.print(f"    [red]git push error:[/] {result.stderr.strip()}")
        return False
    return True


def restore_labels(project, labels: list, dry_run: bool):
    if not labels:
        return
    existing = {l.name for l in project.labels.list(all=True)}
    for lbl in labels:
        if lbl.get("name") in existing:
            continue
        try:
            if not dry_run:
                project.labels.create({
                    "name": lbl["name"],
                    "color": lbl.get("color", "#cccccc"),
                    "description": lbl.get("description") or "",
                })
        except Exception as e:
            console.print(f"    [yellow]label '{lbl.get('name')}': {e}[/]")


def restore_milestones(project, milestones: list, dry_run: bool) -> dict:
    """Returns mapping: original milestone id -> new milestone id."""
    mapping = {}
    if not milestones:
        return mapping
    existing = {m.title: m.id for m in project.milestones.list(all=True)}
    for ms in milestones:
        title = ms.get("title", "")
        if title in existing:
            mapping[ms["id"]] = existing[title]
            continue
        try:
            if not dry_run:
                params = {"title": title, "description": ms.get("description") or ""}
                if ms.get("due_date"):
                    params["due_date"] = ms["due_date"]
                new_ms = project.milestones.create(params)
                mapping[ms["id"]] = new_ms.id
        except Exception as e:
            console.print(f"    [yellow]milestone '{title}': {e}[/]")
    return mapping


def restore_issues(project, issues: list, milestone_map: dict, dry_run: bool):
    if not issues:
        return
    existing_titles = {i.title for i in project.issues.list(all=True)}
    for issue in issues:
        title = issue.get("title", "")
        if title in existing_titles:
            continue
        try:
            params = {
                "title": title,
                "description": issue.get("description") or "",
                "state": issue.get("state", "opened"),
            }
            if issue.get("labels"):
                params["labels"] = ",".join(issue["labels"])
            if issue.get("milestone") and issue["milestone"].get("id") in milestone_map:
                params["milestone_id"] = milestone_map[issue["milestone"]["id"]]
            if not dry_run:
                new_issue = project.issues.create(params)
                # Restore notes/comments
                for note in issue.get("_notes", []):
                    body = note.get("body", "")
                    if body and not note.get("system", False):
                        try:
                            new_issue.notes.create({"body": f"*[Restored from backup — original author: {note.get('author', {}).get('username', 'unknown')}]*\n\n{body}"})
                        except Exception:
                            pass
                if issue.get("state") == "closed":
                    new_issue.state_event = "close"
                    new_issue.save()
        except Exception as e:
            console.print(f"    [yellow]issue '{title}': {e}[/]")


def restore_merge_requests(project, mrs: list, milestone_map: dict, dry_run: bool):
    if not mrs:
        return
    # Get available branches
    try:
        branches = {b.name for b in project.branches.list(all=True)}
    except Exception:
        branches = set()

    existing_titles = {mr.title for mr in project.mergerequests.list(all=True)}
    for mr in mrs:
        title = mr.get("title", "")
        if title in existing_titles:
            continue
        source = mr.get("source_branch", "")
        target = mr.get("target_branch", "main")
        if source not in branches or target not in branches or source == target:
            # Cannot recreate MR without both branches; store as an issue instead
            try:
                if not dry_run:
                    body = (
                        f"**[Restored MR #{mr.get('iid')} — branches unavailable]**\n\n"
                        f"**Source:** `{source}`  **Target:** `{target}`\n\n"
                        f"{mr.get('description') or ''}"
                    )
                    project.issues.create({"title": f"[MR] {title}", "description": body})
            except Exception:
                pass
            continue
        try:
            params = {
                "title": title,
                "source_branch": source,
                "target_branch": target,
                "description": mr.get("description") or "",
            }
            if mr.get("milestone") and mr["milestone"].get("id") in milestone_map:
                params["milestone_id"] = milestone_map[mr["milestone"]["id"]]
            if not dry_run:
                new_mr = project.mergerequests.create(params)
                for note in mr.get("_notes", []):
                    body = note.get("body", "")
                    if body and not note.get("system", False):
                        try:
                            new_mr.notes.create({"body": f"*[Original author: {note.get('author', {}).get('username', 'unknown')}]*\n\n{body}"})
                        except Exception:
                            pass
                if mr.get("state") == "closed":
                    new_mr.state_event = "close"
                    new_mr.save()
                elif mr.get("state") == "merged":
                    # Cannot force-merge; close it and note it was merged
                    new_mr.notes.create({"body": "_[Restored: this MR was merged in the original instance]_"})
                    new_mr.state_event = "close"
                    new_mr.save()
        except Exception as e:
            console.print(f"    [yellow]MR '{title}': {e}[/]")


def restore_members(project_or_group, members: list, dry_run: bool):
    if not members:
        return
    for member in members:
        username = member.get("username", "")
        access = member.get("access_level", 30)
        if not username:
            continue
        try:
            if not dry_run:
                users = project_or_group.members.list(query=username)
                if users:
                    continue  # already a member
                # Look up user by username
                found = project_or_group.manager.gitlab.users.list(username=username)
                if not found:
                    console.print(f"    [yellow]User '{username}' not found on target instance[/]")
                    continue
                project_or_group.members.create({"user_id": found[0].id, "access_level": access})
        except Exception as e:
            console.print(f"    [yellow]member '{username}': {e}[/]")


def restore_project(gl, proj_dir: Path, group_obj, cfg: dict, original_root: str) -> dict:
    start = time.time()
    result = {"path": str(proj_dir.relative_to(cfg["backup_dir"] / "groups")), "status": "ok", "errors": []}

    meta = read_json(proj_dir / "project_meta.json")
    if meta is None:
        result["status"] = "error"
        result["errors"].append("project_meta.json missing")
        return result

    project_name = meta.get("name", proj_dir.name)
    project_path = meta.get("path", proj_dir.name)
    namespace_id = group_obj.id if group_obj else None

    # Check if project already exists
    target_full_path = f"{group_obj.full_path}/{project_path}" if group_obj else project_path
    existing_project = None
    try:
        existing_project = gl.projects.get(target_full_path)
        if not cfg["force"]:
            console.print(f"  [yellow]EXISTS[/]   {target_full_path} (use --force to overwrite metadata)")
            result["status"] = "skipped"
            result["duration_seconds"] = round(time.time() - start, 1)
            return result
    except gitlab.exceptions.GitlabGetError:
        pass

    # Create project if it doesn't exist
    project = existing_project
    if project is None:
        try:
            create_params = {
                "name": project_name,
                "path": project_path,
                "description": meta.get("description") or "",
                "visibility": meta.get("visibility", "private"),
                "initialize_with_readme": False,
            }
            if namespace_id:
                create_params["namespace_id"] = namespace_id
            if not cfg["dry_run"]:
                project = with_retry(lambda: gl.projects.create(create_params))
                console.print(f"  [green]CREATED[/]  {target_full_path}")
            else:
                console.print(f"  [dim][dry-run] Would create project: {target_full_path}[/]")
        except Exception as e:
            result["status"] = "error"
            result["errors"].append(f"create project: {e}")
            return result

    if cfg["dry_run"]:
        result["duration_seconds"] = round(time.time() - start, 1)
        return result

    # Push git mirror
    repo_git = proj_dir / "repo.git"
    if repo_git.exists():
        token = cfg["token"]
        remote_url = project.http_url_to_repo.replace("https://", f"https://oauth2:{token}@")
        ok = push_mirror(repo_git, remote_url, cfg["dry_run"])
        if not ok:
            result["errors"].append("git push --mirror failed")

    # Restore metadata
    labels = read_json(proj_dir / "labels.json") or []
    restore_labels(project, labels, cfg["dry_run"])

    milestones = read_json(proj_dir / "milestones.json") or []
    milestone_map = restore_milestones(project, milestones, cfg["dry_run"])

    issues = read_json(proj_dir / "issues.json") or []
    restore_issues(project, issues, milestone_map, cfg["dry_run"])

    mrs = read_json(proj_dir / "merge_requests.json") or []
    restore_merge_requests(project, mrs, milestone_map, cfg["dry_run"])

    members = read_json(proj_dir / "members.json") or []
    restore_members(project, members, cfg["dry_run"])

    if result["errors"]:
        result["status"] = "partial"
    result["duration_seconds"] = round(time.time() - start, 1)
    return result


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="GitLab Group Restore Tool")
    parser.add_argument("--backup-dir", required=True, help="Path to a snapshot directory (e.g. backups/2026-03-10T14-32-00)")
    parser.add_argument("--target-group", help="Override RESTORE_TARGET_GROUP from .env")
    parser.add_argument("--force", action="store_true", help="Re-apply metadata even if project/group already exists")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be done without making changes")
    args = parser.parse_args()

    cfg = load_config(args)

    console.print(Panel.fit(
        f"[bold cyan]GitLab Restore[/]\n"
        f"Instance     : {cfg['url']}\n"
        f"Target group : {cfg['target_group']}\n"
        f"Backup dir   : {cfg['backup_dir']}\n"
        f"Force        : {cfg['force']}\n"
        f"Dry-run      : {cfg['dry_run']}",
        title="Configuration"
    ))

    started_at = datetime.now(timezone.utc)

    gl = gitlab.Gitlab(cfg["url"], private_token=cfg["token"])
    gl.auth()

    # Load the original backup log to determine root group name
    backup_log = read_json(cfg["backup_dir"] / "backup_log.json")
    if backup_log and backup_log.get("groups"):
        original_root = backup_log["groups"][0]  # first entry is root group
    else:
        # Infer from directory structure
        groups_dir = cfg["backup_dir"] / "groups"
        children = [d for d in groups_dir.iterdir() if d.is_dir()] if groups_dir.exists() else []
        original_root = children[0].name if children else ""

    console.print(f"Original root group: [cyan]{original_root}[/]")
    console.print(f"Restore target root: [cyan]{cfg['target_group']}[/]\n")

    # Step 1: Restore group tree
    restored_groups = restore_group_tree(gl, cfg["backup_dir"], cfg["target_group"], cfg["dry_run"])
    console.print(f"  Groups processed: {len(restored_groups)}\n")

    # Step 2: Restore projects
    groups_root = cfg["backup_dir"] / "groups"
    project_dirs = [
        p.parent for p in groups_root.rglob("project_meta.json")
    ]
    console.print(f"[bold]Restoring {len(project_dirs)} projects...[/]")

    project_results = []
    for proj_dir in project_dirs:
        # Determine which restored group this project belongs to
        # The project's group is its parent directory relative to groups_root
        rel = proj_dir.relative_to(groups_root)
        group_rel_parts = rel.parts[:-1]  # all but the project directory itself

        if group_rel_parts:
            original_group_path = "/".join(group_rel_parts)
            group_obj = restored_groups.get(original_group_path)
            if group_obj is None and not cfg["dry_run"]:
                # Try to fetch from GitLab directly
                new_group_path = remap_path(original_group_path, original_root, cfg["target_group"])
                try:
                    group_obj = gl.groups.get(new_group_path)
                except Exception:
                    console.print(f"  [red]Cannot find target group for {proj_dir.name}, skipping[/]")
                    continue
        else:
            group_obj = None

        result = restore_project(gl, proj_dir, group_obj, cfg, original_root)
        project_results.append(result)
        if result["status"] not in ("skipped",):
            for err in result.get("errors", []):
                console.print(f"    [dim]! {err}[/]")

    # Summary
    finished_at = datetime.now(timezone.utc)
    duration = round((finished_at - started_at).total_seconds(), 1)

    ok_count = sum(1 for r in project_results if r["status"] == "ok")
    skipped_count = sum(1 for r in project_results if r["status"] == "skipped")
    error_count = sum(1 for r in project_results if r["status"] == "error")
    partial_count = sum(1 for r in project_results if r["status"] == "partial")

    console.print()
    table = Table(title="Restore Summary", show_header=True, header_style="bold cyan")
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Duration", f"{duration}s ({duration / 60:.1f} min)")
    table.add_row("Groups restored", str(len(restored_groups)))
    table.add_row("Projects OK", str(ok_count))
    table.add_row("Projects partial", str(partial_count))
    table.add_row("Projects skipped", str(skipped_count))
    table.add_row("Projects errored", str(error_count))
    console.print(table)

    sys.exit(0 if error_count == 0 else 1)


if __name__ == "__main__":
    main()
