# GitLab Group Backup & Restore

Back up an entire GitLab group — subgroups, projects, repositories, merge requests, issues, and comments — to a local snapshot, then restore it to the same or a different GitLab instance.

---

## Overview

```
GitLab (source)                   Local snapshot                  GitLab (target)
───────────────                   ──────────────                  ───────────────
Group              ──backup.py──► groups/                ──restore.py──► Group
  Subgroup                          my-group/                            └─ Subgroup
    Project                           subgroup-a/                              └─ Project
      Merge Requests                    project-x/                                  Merge Requests
      Issues                              repo.git        (git push --mirror)        Issues
      Comments                            merge_requests.json                        Comments → Notes
                                          issues.json
                                          labels.json  …
```

Both source and target can be the same GitLab instance (different group paths), or entirely separate instances.

---

## Prerequisites

- **Python 3.10+**
- **Git** (CLI, must be on `PATH`)
- **GitLab personal access token** with scopes: `api`, `read_repository`
  - Create at: GitLab → Preferences → Access tokens

---

## Setup

```bash
# 1. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure credentials
cp .env.example .env             # then edit .env with your values
```

> **Security:** `.env` is listed in `.gitignore` and will never be committed. Do not remove it from `.gitignore`.

---

## Configuration

All settings live in `.env`. CLI flags (where available) override `.env` values.

Copy `.env.example` to `.env` and fill in the values:

| Variable | Required | Description |
|---|---|---|
| `GITLAB_URL` | No | GitLab instance URL (default: `https://gitlab.com`) |
| `GITLAB_TOKEN` | Yes | Personal access token with `api` scope |
| `GITLAB_GROUP` | Yes | Top-level group path to back up (e.g. `my-org` or `my-org/subgroup`) |
| `BACKUP_DIR` | No | Local directory for snapshots (default: `./backups`) |
| `BACKUP_WORKERS` | No | Parallel project workers (default: `4`) |
| `BACKUP_PIPELINE_LIMIT` | No | Max pipeline runs to fetch per project; `0` = all (default: `100`) |
| `RESTORE_GITLAB_URL` | No | Target GitLab instance URL (falls back to `GITLAB_URL`) |
| `RESTORE_GITLAB_TOKEN` | Yes | Token for the restore target instance |
| `RESTORE_TARGET_GROUP` | Yes | GitLab group path where data will be restored |

`.env.example`:

```dotenv
# ─── GitLab Source Instance ───────────────────────────────────────────────────
GITLAB_URL=https://gitlab.com
GITLAB_TOKEN=glpat-xxxxxxxxxxxxxxxxxxxx

# Top-level group path to back up (e.g. my-org or my-org/my-subgroup)
GITLAB_GROUP=my-org/my-group

# ─── Backup Settings ──────────────────────────────────────────────────────────
BACKUP_DIR=./backups
BACKUP_WORKERS=4
BACKUP_PIPELINE_LIMIT=100

# ─── GitLab Restore Target (may be the same as source) ────────────────────────
RESTORE_GITLAB_URL=https://gitlab.com
RESTORE_GITLAB_TOKEN=glpat-xxxxxxxxxxxxxxxxxxxx
RESTORE_TARGET_GROUP=my-restored-group
```

---

## Backup

### What gets backed up

| Data | Method |
|---|---|
| Git repository (all branches, tags, full history) | `git clone --mirror` |
| Project metadata (description, visibility, settings) | REST API → `project_meta.json` |
| Merge requests (open + closed) with inline comments | REST API → `merge_requests.json` |
| Issues (open + closed) with comments | REST API → `issues.json` |
| Labels | REST API → `labels.json` |
| Milestones | REST API → `milestones.json` |
| Releases | REST API → `releases.json` |
| Project members | REST API → `members.json` |
| Protected branches | REST API → `protected_branches.json` |
| Protected tags | REST API → `protected_tags.json` |
| Environments | REST API → `environments.json` |
| Deployments | REST API → `deployments.json` |
| Pipeline history (last N runs, configurable) | REST API → `pipelines.json` |
| CI/CD variables (masked values redacted) | REST API → `variables.json` |
| Webhooks (secrets redacted) | REST API → `webhooks.json` |
| Group metadata and members | REST API → `group_meta.json`, `members.json` |

> Subsequent runs on the same `BACKUP_DIR` are **incremental**: existing bare clones are updated with `git remote update --prune` instead of re-cloned from scratch.

### Running the backup

```bash
python backup.py [OPTIONS]

Options:
  --group GROUP       Override GITLAB_GROUP from .env
  --output-dir DIR    Override BACKUP_DIR from .env
  --dry-run           Discover and log without writing any files
```

Examples:

```bash
# Full backup using .env settings
python backup.py

# Test run — see what would be backed up without touching the filesystem
python backup.py --dry-run

# Back up a specific subgroup to a custom directory
python backup.py --group my-org/team-a --output-dir /mnt/backup/gitlab
```

### How it works internally

1. **Authentication** — Verifies the token with one API call.
2. **Group discovery** — BFS traversal of the group hierarchy; collects the root group and all descendant subgroups.
3. **Project discovery** — Lists all projects in every group; deduplicates by ID.
4. **Group metadata** — Saves `group_meta.json` and `members.json` for each group (sequential, fast).
5. **Project backup** — Runs in parallel using a thread pool (`BACKUP_WORKERS` threads). For each project:
   - Fetches full project object
   - Mirror-clones the git repository
   - Two-pass fetch for MRs and issues: list → individual fetch → embed notes/comments
   - Single-call fetch for all other data types
6. **Logging** — Writes `backup_log.json` and `backup_summary.txt`.

Rate-limit errors (HTTP 429) are handled automatically with exponential back-off (10 s → 20 s → 40 s → 80 s, max 5 attempts).

### Output directory layout

Each run creates a timestamped snapshot directory:

```
backups/
└── 2026-03-10T14-32-00/
    ├── backup_log.json           ← machine-readable log
    ├── backup_summary.txt        ← human-readable report
    └── groups/
        └── my-group/
            ├── group_meta.json
            ├── members.json
            └── subgroup-a/
                ├── group_meta.json
                ├── members.json
                └── project-x/
                    ├── project_meta.json
                    ├── repo.git/              ← bare mirror clone
                    ├── merge_requests.json    ← MRs with embedded comments
                    ├── issues.json            ← issues with embedded comments
                    ├── labels.json
                    ├── milestones.json
                    ├── releases.json
                    ├── members.json
                    ├── protected_branches.json
                    ├── protected_tags.json
                    ├── environments.json
                    ├── deployments.json
                    ├── pipelines.json
                    ├── variables.json         ← masked values redacted
                    └── webhooks.json          ← secrets redacted
```

### Log files

**`backup_log.json`** — machine-readable:

```json
{
  "started_at": "2026-03-10T14:32:00+00:00",
  "finished_at": "2026-03-10T15:01:45+00:00",
  "duration_seconds": 1785,
  "groups": ["my-group", "my-group/subgroup-a"],
  "projects": [
    { "path": "my-group/subgroup-a/project-x", "status": "ok", "duration_seconds": 42, "errors": [] }
  ],
  "totals": { "groups": 2, "projects": 47, "merge_requests": 834, "issues": 1201, "errors": 0 }
}
```

**`backup_summary.txt`** — human-readable:

```
GitLab Backup Summary
============================================================
Started:   2026-03-10T14:32:00+00:00
Finished:  2026-03-10T15:01:45+00:00
Duration:  1785s (29.8 min)

Groups backed up:   2
Projects backed up: 47
Merge requests:     834
Issues:             1201
Errors:             0

────────────────────────────────────────────────────────────
Projects:
  [OK     ] my-group/subgroup-a/project-x (42s)
  [PARTIAL ] my-group/subgroup-a/other-project (18s)
             ! pipelines.json: 403 Forbidden
```

Project statuses:
- `OK` — all data backed up successfully
- `PARTIAL` — some data failed (e.g. a single API call returned 403); rest of the project was still backed up
- `ERROR` — project could not be backed up at all

Exit codes: `0` = all projects OK or partial, `1` = one or more projects had `status: error`.

---

## Restore

Restores a local snapshot to a GitLab instance, recreating the full group hierarchy, git repositories, and all metadata.

### What gets restored

| Snapshot data | GitLab result |
|---|---|
| Group directories | Groups and subgroups (hierarchy preserved) |
| `group_meta.json` | Group name, description, visibility |
| `repo.git/` | `git push --mirror` to the new GitLab project |
| `labels.json` | Project labels |
| `milestones.json` | Milestones (with ID remapping for issues/MRs) |
| `issues.json` | Issues with comments |
| `merge_requests.json` | Merge requests with comments |
| `members.json` | Project and group members (by username lookup) |

### Running the restore

```bash
python restore.py --backup-dir PATH [OPTIONS]

Required:
  --backup-dir PATH     Path to a snapshot directory (e.g. backups/2026-03-10T14-32-00)

Options:
  --target-group GROUP  Override RESTORE_TARGET_GROUP from .env
  --force               Re-apply metadata even if the group/project already exists
  --dry-run             Show what would be done without making any changes
```

Examples:

```bash
# Restore a specific snapshot
python restore.py --backup-dir backups/2026-03-10T14-32-00

# Dry run to preview what would be created on GitLab
python restore.py --backup-dir backups/2026-03-10T14-32-00 --dry-run

# Restore to a different group than configured in .env
python restore.py --backup-dir backups/2026-03-10T14-32-00 --target-group my-other-group

# Re-run after a partial failure or to refresh metadata
python restore.py --backup-dir backups/2026-03-10T14-32-00 --force
```

Restore is **idempotent**: groups and projects that already exist on the target instance are skipped unless `--force` is passed.

### Merge request behaviour

- If both source and target branches exist on the restored repository, a proper GitLab MR is created.
- If either branch is missing (deleted after merge), the MR is created as a GitLab **Issue** titled `[MR] <original title>` so the content is not lost.
- Merged MRs are restored as closed with a note: *"this MR was merged in the original instance"*.

### Author attribution

GitLab does not allow impersonating users via API. All restored issue and MR comments are prefixed with:
> *[Restored from backup — original author: username]*

### Member restore

Members are looked up by username on the target instance. If a user does not exist there, a warning is printed and the member is skipped.

---

## Known Limitations

| Limitation | Behaviour |
|---|---|
| CI/CD masked variable values | Cannot be read via API; key name is saved, value replaced with `*** MASKED — re-enter manually ***` |
| Webhook secrets | URL and event triggers saved; secret replaced with `*** REDACTED ***` |
| User accounts | Cannot be created via API on SaaS; membership restore requires user to already exist on the target |
| Author impersonation | Not possible via API; all restored comments are prefixed with original author info |
| GitLab SaaS API rate limit (600 req/min on Premium) | Handled with automatic exponential back-off; reduce `BACKUP_WORKERS` if hitting limits |
| Git LFS objects | Included in `git clone --mirror` when accessible with the token |
| MRs whose branches were deleted | Created as GitLab Issues with `[MR]` prefix so content is preserved |

---

## Security

- **`.env` is listed in `.gitignore`** and will not be committed. Keep it that way.
- CI/CD masked variable values and webhook secrets are redacted in the backup JSON before saving to disk.
- The GitLab token is embedded in git clone URLs temporarily in memory but is never written to disk in plaintext.
