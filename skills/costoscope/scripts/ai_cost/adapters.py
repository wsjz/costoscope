from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
from pathlib import Path

from .util import iso_from_milliseconds, path_is_inside, repository_root, utc_now

USAGE_COLUMNS = [
    "id",
    "source",
    "source_file",
    "source_line",
    "occurred_at",
    "session_id",
    "parent_session_id",
    "request_id",
    "provider",
    "model",
    "speed",
    "repo",
    "branch",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "extra_json",
]

DEFAULT_ROOTS = {
    "claude": Path.home() / ".claude" / "projects",
    "kimi": Path.home() / ".kimi-code" / "sessions",
    "dsh": Path.home() / ".dsh" / "sessions",
    "codex": Path.home() / ".codex" / "sessions",
}


def _normalise_repos(repos):
    if not repos:
        return None
    return tuple(str(Path(repo).expanduser().resolve()) for repo in repos)


def _repo_for(cwd, repos):
    if not cwd:
        return None if repos else None
    if repos:
        for repo in repos:
            if path_is_inside(str(cwd), [repo]):
                return repo
        return None
    return repository_root(str(cwd))


def _event(
    *,
    event_id,
    source,
    source_file,
    source_line,
    occurred_at,
    session_id,
    parent_session_id=None,
    request_id=None,
    provider=None,
    model,
    speed=None,
    repo=None,
    branch=None,
    input_tokens=0,
    output_tokens=0,
    cache_read_tokens=0,
    cache_write_tokens=0,
    cache_write_5m_tokens=0,
    cache_write_1h_tokens=0,
    extra=None,
    timestamp_milliseconds=None,
):
    if timestamp_milliseconds is not None:
        occurred_at = iso_from_milliseconds(timestamp_milliseconds)
    return {
        "id": event_id,
        "source": source,
        "source_file": str(source_file),
        "source_line": int(source_line),
        "occurred_at": occurred_at,
        "session_id": str(session_id or ""),
        "parent_session_id": str(parent_session_id) if parent_session_id else None,
        "request_id": str(request_id) if request_id else None,
        "provider": provider,
        "model": str(model or ""),
        "speed": speed,
        "repo": repo,
        "branch": branch,
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cache_read_tokens": int(cache_read_tokens or 0),
        "cache_write_tokens": int(cache_write_tokens or 0),
        "cache_write_5m_tokens": int(cache_write_5m_tokens or 0),
        "cache_write_1h_tokens": int(cache_write_1h_tokens or 0),
        "extra_json": json.dumps(extra or {}, ensure_ascii=False, separators=(",", ":")),
    }


def _insert_events(connection: sqlite3.Connection, events: list[dict]) -> int:
    if not events:
        return 0
    before = connection.total_changes
    columns = ",".join(USAGE_COLUMNS)
    placeholders = ",".join("?" for _ in USAGE_COLUMNS)
    connection.executemany(
        f"INSERT OR IGNORE INTO usage_event ({columns}) VALUES ({placeholders})",
        [tuple(event.get(column) for column in USAGE_COLUMNS) for event in events],
    )
    return connection.total_changes - before


def _scan_state(connection: sqlite3.Connection, source: str, path: Path):
    return connection.execute(
        "SELECT offset, line_no, size, mtime_ns FROM scan_state WHERE source=? AND source_file=?",
        (source, str(path)),
    ).fetchone()


def _write_scan_state(
    connection: sqlite3.Connection,
    source: str,
    path: Path,
    *,
    offset: int,
    line_no: int,
    size: int,
    mtime_ns: int,
) -> None:
    connection.execute(
        """
        INSERT INTO scan_state (source, source_file, offset, line_no, size, mtime_ns, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, source_file) DO UPDATE SET
            offset=excluded.offset, line_no=excluded.line_no,
            size=excluded.size, mtime_ns=excluded.mtime_ns, updated_at=excluded.updated_at
        """,
        (source, str(path), offset, line_no, size, mtime_ns, utc_now()),
    )


def _new_jsonl_lines(connection, source: str, path: Path, *, rescan: bool = False):
    """Yield new, complete lines of an append-only JSONL file.

    The byte offset is advanced after the consumer has processed the whole
    iterator. An incomplete final line is left for the next scan.
    """
    stat = path.stat()
    state = _scan_state(connection, source, path)
    if not rescan and state and state["size"] == stat.st_size and state["mtime_ns"] == stat.st_mtime_ns:
        return
    if rescan or state is None or state["offset"] > stat.st_size:
        offset, line_no = 0, 0
    else:
        offset, line_no = int(state["offset"]), int(state["line_no"])
    with open(path, "rb") as handle:
        handle.seek(offset)
        for raw in handle:
            if not raw.endswith(b"\n"):
                break
            offset += len(raw)
            line_no += 1
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            yield line_no, parsed
    _write_scan_state(
        connection,
        source,
        path,
        offset=offset,
        line_no=line_no,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
    )


def _file_is_unchanged(connection, source: str, path: Path) -> bool:
    state = _scan_state(connection, source, path)
    stat = path.stat()
    return bool(state and state["size"] == stat.st_size and state["mtime_ns"] == stat.st_mtime_ns)


def _mark_file_scanned(connection, source: str, path: Path, lines: int) -> None:
    stat = path.stat()
    _write_scan_state(
        connection,
        source,
        path,
        offset=stat.st_size,
        line_no=lines,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
    )


def _provider_for_model(model: str | None) -> str | None:
    lowered = (model or "").lower()
    if lowered.startswith("claude"):
        return "anthropic"
    if lowered.startswith("kimi") or lowered.startswith("k3."):
        return "kimi"
    return None


def _claude_files(root: Path, repos) -> list[Path]:
    if repos:
        files: list[Path] = []
        for repo in repos:
            encoded = re.sub(r"[^A-Za-z0-9]", "-", repo)
            candidate = root / encoded
            if candidate.exists():
                files.extend(candidate.rglob("*.jsonl"))
        return sorted(set(files))
    return sorted(root.rglob("*.jsonl"))


def scan_claude(connection, root: Path, repos, *, rescan: bool = False) -> int:
    inserted = 0
    for path in _claude_files(root, repos):
        batch = []
        for line_no, document in _new_jsonl_lines(connection, "claude", path, rescan=rescan):
            if document.get("type") != "assistant":
                continue
            message = document.get("message") or {}
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            model = message.get("model") or document.get("requestedModel") or ""
            if not model or model == "<synthetic>":
                continue
            message_id = message.get("id") or document.get("requestId") or document.get("uuid")
            if not message_id:
                continue
            repo = _repo_for(document.get("cwd"), repos)
            if repos and repo is None:
                continue
            cache_creation = usage.get("cache_creation") or {}
            write_5m = int(cache_creation.get("ephemeral_5m_input_tokens") or 0)
            write_1h = int(cache_creation.get("ephemeral_1h_input_tokens") or 0)
            cache_write = int(usage.get("cache_creation_input_tokens") or 0)
            if write_5m + write_1h == 0 and cache_write:
                write_5m = cache_write
            batch.append(
                _event(
                    event_id=f"claude:{message_id}",
                    source="claude",
                    source_file=path,
                    source_line=line_no,
                    occurred_at=document.get("timestamp", ""),
                    session_id=document.get("sessionId") or "",
                    parent_session_id=document.get("sessionId") if document.get("isSidechain") else None,
                    request_id=message_id,
                    provider=_provider_for_model(model),
                    model=model,
                    speed=usage.get("speed") if isinstance(usage.get("speed"), str) else None,
                    repo=repo,
                    branch=document.get("gitBranch"),
                    input_tokens=usage.get("input_tokens"),
                    output_tokens=usage.get("output_tokens"),
                    cache_read_tokens=usage.get("cache_read_input_tokens"),
                    cache_write_tokens=cache_write,
                    cache_write_5m_tokens=write_5m,
                    cache_write_1h_tokens=write_1h,
                    extra={
                        "is_subagent": bool(document.get("isSidechain")),
                        "agent_id": document.get("agentId"),
                        "service_tier": usage.get("service_tier"),
                        "inference_geo": usage.get("inference_geo"),
                    },
                )
            )
        inserted += _insert_events(connection, batch)
        connection.commit()
    return inserted


def scan_kimi(connection, root: Path, repos, *, rescan: bool = False) -> int:
    inserted = 0
    for state_path in sorted(root.glob("*/session_*/state.json")):
        try:
            with open(state_path, encoding="utf-8") as handle:
                state = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        cwd = state.get("cwd")
        repo = _repo_for(cwd, repos)
        if repos and repo is None:
            continue
        session_id = state.get("id") or state_path.parent.name
        agent_dir_root = state_path.parent / "agents"
        if not agent_dir_root.is_dir():
            continue
        for wire in sorted(agent_dir_root.glob("*/wire.jsonl")):
            agent = wire.parent.name
            batch = []
            for line_no, document in _new_jsonl_lines(connection, "kimi", wire, rescan=rescan):
                if document.get("type") != "usage.record":
                    continue
                usage = document.get("usage") or {}
                time_ms = document.get("time")
                if not time_ms:
                    continue
                model = document.get("model") or ""
                digest = hashlib.sha1(
                    f"{wire}:{line_no}:{time_ms}:{agent}:{document.get('usageScope')}:{model}".encode()
                ).hexdigest()[:24]
                cache_write = int(usage.get("inputCacheCreation") or 0)
                batch.append(
                    _event(
                        event_id=f"kimi:{digest}",
                        source="kimi",
                        source_file=wire,
                        source_line=line_no,
                        occurred_at="",
                        timestamp_milliseconds=time_ms,
                        session_id=session_id,
                        parent_session_id=session_id if agent != "main" else None,
                        provider="kimi",
                        model=model,
                        repo=repo,
                        input_tokens=usage.get("inputOther"),
                        output_tokens=usage.get("output"),
                        cache_read_tokens=usage.get("inputCacheRead"),
                        cache_write_tokens=cache_write,
                        cache_write_5m_tokens=cache_write,
                        extra={
                            "agent_id": document.get("agentId"),
                            "usage_scope": document.get("usageScope"),
                            "cwd": cwd,
                        },
                    )
                )
            inserted += _insert_events(connection, batch)
            connection.commit()
    return inserted


def _iter_zstd_lines(path: Path):
    try:
        from compression import zstd  # Python 3.14+

        with zstd.open(path, "rt") as handle:
            for line in handle:
                yield line
        return
    except ImportError:
        pass
    result = subprocess.run(["zstd", "-dc", str(path)], capture_output=True, text=True, check=True)
    for line in result.stdout.splitlines(keepends=True):
        yield line


def scan_dsh(connection, root: Path, repos, *, rescan: bool = False) -> int:
    inserted = 0
    for path in sorted(root.rglob("session.v4.jsonl.zstd")):
        if not rescan and _file_is_unchanged(connection, "dsh", path):
            continue
        try:
            lines = _iter_zstd_lines(path)
            first_line = next(lines)
            session_header = json.loads(first_line)
        except (OSError, StopIteration, json.JSONDecodeError, subprocess.CalledProcessError):
            continue
        cwd = session_header.get("cwd")
        repo = _repo_for(cwd, repos)
        if repos and repo is None:
            continue
        session_id = session_header.get("id") or path.parent.name
        parent_session_id = session_header.get("parentSession")
        current_model = None
        current_provider = None
        batch = []
        line_count = 1
        for raw in lines:
            line_count += 1
            try:
                document = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if document.get("type") == "request/header":
                header = (document.get("data") or {}).get("header") or {}
                config = header.get("config") or {}
                current_model = config.get("model") or current_model
                current_provider = config.get("provider") or current_provider
                continue
            if document.get("type") != "assistant/message":
                continue
            data = document.get("data") or {}
            usage = data.get("usage")
            if not isinstance(usage, dict):
                continue
            source = (data.get("message") or {}).get("source") or {}
            model = source.get("model") or current_model or ""
            provider = source.get("provider") or current_provider
            if not model:
                continue
            seq = document.get("seq")
            batch.append(
                _event(
                    event_id=f"dsh:{session_id}:{seq}",
                    source="dsh",
                    source_file=path,
                    source_line=line_count,
                    occurred_at="",
                    timestamp_milliseconds=document.get("time"),
                    session_id=session_id,
                    parent_session_id=parent_session_id,
                    request_id=str(seq),
                    provider=provider,
                    model=model,
                    repo=repo,
                    input_tokens=usage.get("inputTokens"),
                    output_tokens=usage.get("outputTokens"),
                    cache_read_tokens=usage.get("cacheReadTokens"),
                    cache_write_tokens=usage.get("cacheWriteTokens"),
                    extra={"turn": data.get("turn"), "step": data.get("step"), "cwd": cwd},
                )
            )
        inserted += _insert_events(connection, batch)
        _mark_file_scanned(connection, "dsh", path, line_count)
        connection.commit()
    return inserted


def scan_codex(connection, root: Path, repos, *, rescan: bool = False) -> int:
    inserted = 0
    for path in sorted(root.rglob("*.jsonl")):
        try:
            with open(path, "rb") as handle:
                first_raw = handle.readline()
            first = json.loads(first_raw)
        except (OSError, json.JSONDecodeError):
            continue
        if first.get("type") != "session_meta":
            continue
        metadata = first.get("payload") or {}
        cwd = metadata.get("cwd")
        repo = _repo_for(cwd, repos)
        if repos and repo is None:
            continue
        if not rescan and _file_is_unchanged(connection, "codex", path):
            continue
        session_id = metadata.get("session_id") or metadata.get("id") or path.stem
        provider = metadata.get("model_provider")
        provenance = ((metadata.get("base_instructions") or {}).get("provenance") or {})
        current_model = provenance.get("model") or ""
        batch = []
        line_count = 1
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line_count += 1
                try:
                    document = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if document.get("type") == "turn_context":
                    payload = document.get("payload") or {}
                    current_model = payload.get("model") or current_model
                    cwd = payload.get("cwd") or cwd
                    provider = payload.get("model_provider") or provider
                    repo = _repo_for(cwd, repos) if repos else repository_root(str(cwd or ""))
                    continue
                if document.get("type") != "token_usage_record":
                    continue
                payload = document.get("payload") or {}
                usage = payload.get("usage") or {}
                response_id = payload.get("response_id") or ""
                total_input = int(usage.get("input_tokens") or 0)
                cached_input = int(usage.get("cached_input_tokens") or 0)
                input_tokens = max(total_input - cached_input, 0)
                batch.append(
                    _event(
                        event_id=f"codex:{response_id or session_id + ':' + str(line_count)}",
                        source="codex",
                        source_file=path,
                        source_line=line_count,
                        occurred_at=document.get("timestamp", ""),
                        session_id=payload.get("session_id") or session_id,
                        request_id=response_id,
                        provider=provider,
                        model=current_model,
                        repo=repo,
                        input_tokens=input_tokens,
                        output_tokens=usage.get("output_tokens"),
                        cache_read_tokens=cached_input,
                        cache_write_tokens=usage.get("cache_write_input_tokens"),
                        extra={
                            "reasoning_output_tokens": usage.get("reasoning_output_tokens"),
                            "total_tokens": usage.get("total_tokens"),
                            "cwd": cwd,
                        },
                    )
                )
        inserted += _insert_events(connection, batch)
        _mark_file_scanned(connection, "codex", path, line_count)
        connection.commit()
    return inserted


def scan_roots(
    connection,
    roots: dict[str, Path] | None = None,
    *,
    repos: list[str] | None = None,
    sources: list[str] | None = None,
    rescan: bool = False,
) -> dict[str, int]:
    roots = roots or DEFAULT_ROOTS
    repos = _normalise_repos(repos)
    selected = sources or [name for name in ("claude", "kimi", "dsh", "codex") if roots.get(name)]
    result = {}
    handlers = {"claude": scan_claude, "kimi": scan_kimi, "dsh": scan_dsh, "codex": scan_codex}
    for name in selected:
        if name not in handlers or not roots.get(name):
            continue
        root = Path(roots[name])
        if not root.exists():
            continue
        result[name] = handlers[name](connection, root, repos, rescan=rescan)
    return result


def ingest_jsonl(connection: sqlite3.Connection, path: Path, *, source: str = "generic", repo: str | None = None) -> int:
    """Ingest already-normalised usage records from a JSONL file.

    This is the generic entry point for an OpenTelemetry collector or another
    tool: one usage event per line using the ledger's canonical field names.
    """
    inserted = 0
    batch = []
    with open(path, encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            document = json.loads(raw)
            occurred_at = document.get("occurred_at") or document.get("timestamp")
            if not occurred_at:
                continue
            event_id = document.get("id") or (
                f"{source}:" + hashlib.sha1(f"{path}:{line_no}:{raw}".encode()).hexdigest()[:24]
            )
            extra = document.get("extra") if isinstance(document.get("extra"), dict) else {}
            batch.append(
                _event(
                    event_id=event_id,
                    source=source,
                    source_file=path,
                    source_line=line_no,
                    occurred_at=occurred_at,
                    session_id=document.get("session_id") or "",
                    parent_session_id=document.get("parent_session_id"),
                    request_id=document.get("request_id"),
                    provider=document.get("provider"),
                    model=document.get("model") or "",
                    speed=document.get("speed"),
                    repo=str(Path(repo).resolve()) if repo else document.get("repo"),
                    branch=document.get("branch"),
                    input_tokens=document.get("input_tokens"),
                    output_tokens=document.get("output_tokens"),
                    cache_read_tokens=document.get("cache_read_tokens"),
                    cache_write_tokens=document.get("cache_write_tokens"),
                    cache_write_5m_tokens=document.get("cache_write_5m_tokens"),
                    cache_write_1h_tokens=document.get("cache_write_1h_tokens"),
                    extra=extra,
                )
            )
    inserted += _insert_events(connection, batch)
    connection.commit()
    return inserted
