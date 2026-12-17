from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path

from .util import repository_slug, utc_now


class GitError(RuntimeError):
    pass


def _git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check and result.returncode != 0:
        raise GitError(result.stderr.strip() or " ".join(args))
    return result


def git_repository(path: str) -> str:
    result = _git(path, "rev-parse", "--show-toplevel")
    return str(Path(result.stdout.strip()).resolve())


MERGE_RE = re.compile(r"^Merge pull request #(\d+) from (\S+)(?:\s|$)")


def _pr_merges(repo: str) -> dict[int, dict]:
    result = _git(repo, "log", "--first-parent", "--merges", "--format=%H%x09%cI%x09%s")
    found = {}
    for line in result.stdout.splitlines():
        if not line:
            continue
        sha, when, subject = line.split("\t", 2)
        match = MERGE_RE.match(subject)
        if not match:
            continue
        number = int(match.group(1))
        ref = match.group(2)
        branch = ref.split("/", 1)[1] if "/" in ref else ref
        found[number] = {"merge_sha": sha, "merged_at": when, "branch": branch}
    return found


def _github_pull_requests(repo: str) -> dict[int, dict]:
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--limit",
                "500",
                "--json",
                "number,title,mergedAt,headRefName,url,body,mergeCommit",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return {}
    found = {}
    for row in rows:
        number = row.get("number")
        if not isinstance(number, int):
            continue
        merge = row.get("mergeCommit") or {}
        found[number] = {
            "title": row.get("title") or "",
            "merged_at": row.get("mergedAt") or "",
            "branch": row.get("headRefName") or "",
            "url": row.get("url") or "",
            "body": (row.get("body") or "")[:2000],
            "merge_sha": merge.get("oid") if isinstance(merge, dict) else None,
        }
    return found


def _commit_details(repo: str, sha: str) -> tuple[str, str, int, int, list[tuple[str, int, int]]]:
    header = _git(repo, "show", "-s", "--format=%aI%x00%s", sha, check=False)
    if header.returncode != 0:
        return "", "", 0, 0, []
    authored_at, subject = (header.stdout.rstrip("\n").split("\x00", 1) + [""])[:2]
    result = _git(repo, "show", "--numstat", "--format=", sha, check=False)
    files = []
    additions = deletions = 0
    for line in result.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_text, deleted_text, path = parts
        try:
            added, deleted = int(added_text), int(deleted_text)
        except ValueError:
            # Binary files are shown as '-' and count as zero lines.
            added, deleted = 0, 0
        additions += added
        deletions += deleted
        files.append((path, added, deleted))
    return authored_at, subject, additions, deletions, files


def module_for_path(path: str) -> str:
    """Derive a stable, readable module name from a repository-relative path."""
    parts = Path(path).parts
    if not parts:
        return "unmapped"
    if parts[0] in {"crates", "packages", "apps", "plugins"} and len(parts) > 1:
        return f"{parts[0][:-1]}:{parts[1]}"
    if len(parts) == 1:
        return "root"
    return parts[0]


def _sync_commits(connection, repo: str, work_item_id: str, commit_shas: list[str]) -> int:
    written = 0
    for sha in dict.fromkeys(commit_shas):
        authored_at, subject, additions, deletions, files = _commit_details(repo, sha)
        connection.execute(
            """
            INSERT INTO git_commit (repo, sha, work_item_id, authored_at, subject, additions, deletions)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo, sha) DO UPDATE SET
                work_item_id=excluded.work_item_id, authored_at=excluded.authored_at,
                subject=excluded.subject, additions=excluded.additions, deletions=excluded.deletions
            """,
            (repo, sha, work_item_id, authored_at, subject, additions, deletions),
        )
        connection.execute("DELETE FROM commit_file WHERE repo=? AND sha=?", (repo, sha))
        for path, added, deleted in files:
            connection.execute(
                "INSERT OR REPLACE INTO commit_file (repo, sha, path, additions, deletions, module) VALUES (?,?,?,?,?,?)",
                (repo, sha, path, added, deleted, module_for_path(path)),
            )
        written += 1
    return written


def sync_work_items(connection, repo: str, *, use_github: bool = True) -> dict:
    """Create one work item per merged pull request and record its commits."""
    repo = git_repository(repo)
    merges = _pr_merges(repo)
    github = _github_pull_requests(repo) if use_github else {}
    created = 0
    for number, merge in merges.items():
        extra = github.get(number, {})
        work_item_id = f"{repository_slug(repo)}#{number}"
        title = extra.get("title") or f"PR #{number}"
        merged_at = extra.get("merged_at") or merge.get("merged_at") or ""
        branch = extra.get("branch") or merge.get("branch") or ""
        merge_sha = extra.get("merge_sha") or merge.get("merge_sha") or ""
        description = extra.get("body") or ""
        source_url = extra.get("url") or ""
        now = utc_now()
        connection.execute(
            """
            INSERT INTO work_item
                (id, repo, title, description, source_url, kind, branch, merged_at, merge_commit, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pr', ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                repo=excluded.repo, title=excluded.title, description=excluded.description,
                source_url=excluded.source_url, branch=excluded.branch, merged_at=excluded.merged_at,
                merge_commit=excluded.merge_commit, updated_at=excluded.updated_at
            """,
            (
                work_item_id,
                repo,
                title,
                description,
                source_url,
                branch,
                merged_at,
                merge_sha,
                now,
                now,
            ),
        )
        created += 1

        commit_shas: list[str] = []
        if merge_sha:
            parents = _git(repo, "rev-list", "--parents", "-n", "1", merge_sha, check=False)
            if parents.returncode == 0 and parents.stdout.strip():
                parent_count = len(parents.stdout.strip().split()) - 1
                if parent_count >= 2:
                    log = _git(
                        repo, "rev-list", "--reverse", f"{merge_sha}^1..{merge_sha}^2", check=False
                    )
                    commit_shas = [line for line in log.stdout.splitlines() if line]
        if not commit_shas and extra.get("commits"):
            commit_shas = list(extra["commits"])
        if commit_shas:
            _sync_commits(connection, repo, work_item_id, commit_shas)
    connection.commit()
    return {"repo": repo, "work_items": created, "merges": len(merges), "github": bool(github)}


def create_work_item(
    connection, repo: str, title: str, *, branch: str | None = None, source_url: str | None = None
) -> dict:
    """Create a work item for work that has no merged PR yet."""
    repo = git_repository(repo)
    title = title.strip()
    if not title:
        raise ValueError("a work item needs a title")
    existing = connection.execute(
        "SELECT * FROM work_item WHERE repo=? AND title=? AND kind='task'", (repo, title)
    ).fetchone()
    if existing:
        return dict(existing)
    digest = hashlib.sha1(f"{repo}\0{title}".encode()).hexdigest()[:8]
    work_item_id = f"{repository_slug(repo)}#task-{digest}"
    now = utc_now()
    connection.execute(
        "INSERT INTO work_item (id, repo, title, source_url, kind, branch, created_at, updated_at) "
        "VALUES (?,?,?,?, 'task', ?, ?, ?)",
        (work_item_id, repo, title, source_url, branch, now, now),
    )
    connection.commit()
    return dict(connection.execute("SELECT * FROM work_item WHERE id=?", (work_item_id,)).fetchone())


def list_work_items(connection, repo: str | None = None) -> list[dict]:
    if repo:
        rows = connection.execute(
            "SELECT * FROM work_item WHERE repo=? ORDER BY merged_at, id", (repo,)
        ).fetchall()
    else:
        rows = connection.execute("SELECT * FROM work_item ORDER BY repo, merged_at, id").fetchall()
    return [dict(row) for row in rows]


def resolve_work_item(connection, needle: str, repo: str | None = None) -> dict:
    needle = str(needle).strip()
    rows = list_work_items(connection, repo)
    exact = [row for row in rows if row["id"] == needle]
    if len(exact) == 1:
        return exact[0]
    if needle.lstrip("#").isdigit():
        number = int(needle.lstrip("#"))
        matches = [row for row in rows if row["id"].rsplit("#", 1)[-1] == str(number)]
    else:
        lowered = needle.lower()
        matches = [
            row
            for row in rows
            if lowered in row["id"].lower() or lowered in row["title"].lower()
        ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"no work item matches {needle!r}; run work-items sync first")
    raise ValueError(
        "several work items match: " + ", ".join(f"{row['id']} ({row['title']})" for row in matches[:8])
    )


def auto_assign_by_branch(connection, repo: str | None = None) -> int:
    """Assign usage that happened on a PR branch before that PR merged."""
    if repo:
        items = connection.execute(
            "SELECT id, repo, branch, merged_at FROM work_item WHERE repo=? AND branch IS NOT NULL AND merged_at IS NOT NULL",
            (repo,),
        ).fetchall()
        events = connection.execute(
            "SELECT id, repo, branch, occurred_at FROM usage_event WHERE repo=? AND branch IS NOT NULL AND NOT EXISTS (SELECT 1 FROM attribution a WHERE a.event_id = usage_event.id)",
            (repo,),
        ).fetchall()
    else:
        items = connection.execute(
            "SELECT id, repo, branch, merged_at FROM work_item WHERE branch IS NOT NULL AND merged_at IS NOT NULL"
        ).fetchall()
        events = connection.execute(
            "SELECT id, repo, branch, occurred_at FROM usage_event WHERE branch IS NOT NULL AND NOT EXISTS (SELECT 1 FROM attribution a WHERE a.event_id = usage_event.id)"
        ).fetchall()
    by_branch: dict[tuple[str, str], list] = defaultdict(list)
    for item in items:
        by_branch[(item["repo"], item["branch"])].append(item)
    for bucket in by_branch.values():
        bucket.sort(key=lambda item: item["merged_at"])
    assigned = 0
    for event in events:
        candidates = by_branch.get((event["repo"], event["branch"]))
        if not candidates:
            continue
        target = next((item for item in candidates if item["merged_at"] >= event["occurred_at"]), None)
        if target is None:
            continue
        connection.execute(
            "INSERT OR IGNORE INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                event["id"],
                target["id"],
                1.0,
                "branch",
                "linked",
                f"branch {event['branch']} before merge at {target['merged_at']}",
                utc_now(),
            ),
        )
        assigned += 1
    connection.commit()
    return assigned



def infer_by_merge_window(connection, repo: str | None = None, *, max_hours: float = 72.0) -> int:
    """Attach unattributed events to the next merged PR, marked as an inference.

    This is deliberately separate from the branch-based auto attribution.  It is
    a low-confidence fallback: a merge time can associate usage with the wrong
    work item, so the report keeps it in the inferred confidence tier.
    """
    if max_hours <= 0:
        raise ValueError("max_hours must be greater than 0")
    where = " AND repo=?" if repo else ""
    args = (repo,) if repo else ()
    items = connection.execute(
        "SELECT id, merged_at FROM work_item WHERE merged_at IS NOT NULL" + where + " ORDER BY merged_at",
        args,
    ).fetchall()
    events = connection.execute(
        "SELECT id, occurred_at FROM usage_event WHERE NOT EXISTS "
        "(SELECT 1 FROM attribution a WHERE a.event_id = usage_event.id)" + where,
        args,
    ).fetchall()
    merge_times = [dt.datetime.fromisoformat(item["merged_at"].replace("Z", "+00:00")) for item in items]
    assigned = 0
    now = utc_now()
    for event in events:
        occurred = dt.datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        index = 0
        for index, merged in enumerate(merge_times):
            if merged >= occurred:
                break
        else:
            continue
        gap_hours = (merge_times[index] - occurred).total_seconds() / 3600
        if gap_hours > max_hours:
            continue
        target = items[index]
        connection.execute(
            "INSERT OR IGNORE INTO attribution "
            "(event_id, work_item_id, weight, method, confidence, evidence, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                event["id"],
                target["id"],
                1.0,
                "next-merge-window",
                "inferred",
                f"next PR merge after event, {gap_hours:.1f}h gap (window {max_hours:g}h)",
                now,
            ),
        )
        assigned += 1
    connection.commit()
    return assigned

def add_attribution(
    connection,
    work_item_id: str,
    *,
    repo: str | None = None,
    session_prefix: str | None = None,
    branch: str | None = None,
    source: str | None = None,
    since: str | None = None,
    until: str | None = None,
    weight: float = 1.0,
) -> dict:
    if weight <= 0 or weight > 1:
        raise ValueError("weight must be greater than 0 and at most 1")
    clauses = []
    parameters: list = []
    if repo:
        clauses.append("repo = ?")
        parameters.append(repo)
    if session_prefix:
        clauses.append("session_id LIKE ?")
        parameters.append(session_prefix + "%")
    if branch:
        clauses.append("branch = ?")
        parameters.append(branch)
    if source:
        clauses.append("source = ?")
        parameters.append(source)
    if since:
        clauses.append("occurred_at >= ?")
        parameters.append(since)
    if until:
        clauses.append("occurred_at < ?")
        parameters.append(until)
    if not clauses:
        raise ValueError("give at least one selector: --session, --branch, --source with a date range")
    sql = "SELECT id FROM usage_event WHERE " + " AND ".join(clauses)
    event_ids = [row["id"] for row in connection.execute(sql, parameters).fetchall()]
    inserted = skipped = 0
    now = utc_now()
    for event_id in event_ids:
        current = connection.execute(
            "SELECT COALESCE(SUM(weight), 0) AS total FROM attribution WHERE event_id=? AND work_item_id<>?",
            (event_id, work_item_id),
        ).fetchone()["total"]
        if float(current) + weight > 1.000001:
            skipped += 1
            continue
        connection.execute(
            """
            INSERT INTO attribution (event_id, work_item_id, weight, method, confidence, evidence, created_at)
            VALUES (?, ?, ?, 'manual', 'explicit', ?, ?)
            ON CONFLICT(event_id, work_item_id) DO UPDATE SET
                weight=excluded.weight, method=excluded.method,
                confidence=excluded.confidence, evidence=excluded.evidence, created_at=excluded.created_at
            """,
            (event_id, work_item_id, weight, "manual attribution by selector", now),
        )
        inserted += 1
    connection.commit()
    return {"matched": len(event_ids), "assigned": inserted, "skipped": skipped}


def clear_attribution(
    connection,
    *,
    work_item_id: str | None = None,
    session_prefix: str | None = None,
    branch: str | None = None,
) -> int:
    if not work_item_id and not session_prefix and not branch:
        raise ValueError("give a work item, session prefix, or branch to clear")
    conditions = []
    parameters = []
    if work_item_id:
        conditions.append("work_item_id = ?")
        parameters.append(work_item_id)
    if session_prefix:
        conditions.append(
            "event_id IN (SELECT id FROM usage_event WHERE session_id LIKE ?)"
        )
        parameters.append(session_prefix + "%")
    if branch:
        conditions.append("event_id IN (SELECT id FROM usage_event WHERE branch = ?)")
        parameters.append(branch)
    where = " AND ".join(conditions)
    before = connection.total_changes
    connection.execute(f"DELETE FROM attribution WHERE {where}", parameters)
    connection.commit()
    return connection.total_changes - before


def session_summary(connection, repo: str | None = None, *, unassigned_only: bool = False) -> list[dict]:
    """Summarise usage by session for attribution work and drill-down."""
    where = []
    arguments = []
    if repo:
        where.append("e.repo = ?")
        arguments.append(repo)
    if unassigned_only:
        where.append(
            "NOT EXISTS (SELECT 1 FROM attribution a WHERE a.event_id=e.id)"
        )
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    rows = connection.execute(
        f"""
        SELECT e.source, e.session_id, e.repo,
               GROUP_CONCAT(DISTINCT e.branch) AS branches,
               MIN(e.occurred_at) AS first_at, MAX(e.occurred_at) AS last_at,
               COUNT(*) AS events,
               SUM(e.input_tokens + e.output_tokens + e.cache_read_tokens + e.cache_write_tokens) AS tokens,
               SUM(CASE WHEN EXISTS (SELECT 1 FROM attribution a WHERE a.event_id=e.id) THEN 0 ELSE 1 END) AS unassigned
        FROM usage_event e
        {where_sql}
        GROUP BY e.source, e.session_id, e.repo
        ORDER BY last_at DESC
        """,
        arguments,
    ).fetchall()
    return [dict(row) for row in rows]
