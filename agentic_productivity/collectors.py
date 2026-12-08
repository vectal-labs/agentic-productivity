from __future__ import annotations

import base64
import json
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import quote
from .cloudroom import cloudroom_db_path, sqlite_file_signature
from .database import Database
from .fingerprints import FingerprintSigner
from .model import Collection, CommitResult, Coverage, HarnessResult


INSTRUCTION_ROLES = {"user", "system", "developer"}
MAINTENANCE_MARKER = "provider-maintenance-workspace"
CLOUDROOM_PROVIDER_HARNESS = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "acp-antigravity": "Antigravity",
    "acp-cursor": "Cursor CLI",
    "pi": "Pi Agent",
    "acp-droid": "Factory Droid",
    "acp-opencode": "OpenCode",
    "acp-hermes-agent": "Hermes",
    "acp-kimi": "Kimi Code",
    "acp-fx": "FX",
    "acp-devin": "Devin",
    "acp-openclaw": "OpenClaw",
    "cloudroom-agent": "Cloudroom Agent",
}
# Evaluate content presence inside SQLite; never load prompt text or attachments.
_CLOUDROOM_INSTRUCTION_INPUT = """(
    (json_extract(p.value, '$.type') = 'text'
     AND length(trim(json_extract(p.value, '$.text'))) > 0)
    OR json_extract(p.value, '$.type') IN ('image', 'localImage', 'localFile')
)"""


@dataclass(frozen=True)
class CollectorContext:
    home: Path
    code_roots: tuple[Path, ...]
    start: date
    end: date
    database: Database
    now: datetime
    timezone: tzinfo
    signer: FingerprintSigner | None = None
    machine: str = "mac"
    skip_commits: bool = False
    incremental: bool = False
    pending_states: list[tuple[str, int, int, int, int, str, str, str, str]] = field(
        default_factory=list, compare=False
    )

    @property
    def start_timestamp(self) -> float:
        return datetime.combine(self.start, time.min, self.timezone).timestamp()

    def includes(self, day: date | None) -> bool:
        return day is not None and self.start <= day <= self.end


def _file_signature(path: Path, *, sqlite_wal: bool = False) -> tuple[int, int, int]:
    if sqlite_wal:
        return sqlite_file_signature(path)
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns


def _changed_files(
    context: CollectorContext,
    prefix: str,
    paths: list[Path],
    *,
    sqlite_wal: bool = False,
) -> list[tuple[Path, tuple[str, int, int, int, str] | None]]:
    if not context.incremental or context.signer is None or not paths:
        return [(path, None) for path in paths]
    start_iso = context.start.isoformat()
    resolved = [(path, f"file:{prefix}:{path.resolve()}") for path in paths]
    states = context.database.get_scan_states([key for _, key in resolved])
    changed: list[tuple[Path, tuple[str, int, int, int, str] | None]] = []
    for path, key in resolved:
        try:
            inode, size, mtime_ns = _file_signature(path, sqlite_wal=sqlite_wal)
        except OSError:
            changed.append((path, None))
            continue
        prev = states.get(key)
        if (
            prev is not None
            and (int(prev["inode"]), int(prev["size"]), int(prev["mtime_ns"])) == (inode, size, mtime_ns)
            and prev["covered_start"]
            and start_iso >= str(prev["covered_start"])
        ):
            continue
        covered = (
            min(start_iso, str(prev["covered_start"]))
            if (prev is not None and prev["covered_start"] and int(prev["inode"]) == inode)
            else start_iso
        )
        changed.append((path, (key, inode, size, mtime_ns, covered)))
    return changed


def _queue_file_state(
    context: CollectorContext,
    meta: tuple[str, int, int, int, str] | None,
) -> None:
    if meta is None:
        return
    key, inode, size, mtime_ns, covered = meta
    context.pending_states.append(
        (key, inode, size, mtime_ns, 0, covered, "full", "", context.end.isoformat())
    )


def _instant(value: Any, zone: tzinfo) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    parsed: datetime
    try:
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 10_000_000_000:
                number /= 1000
            parsed = datetime.fromtimestamp(number, timezone.utc)
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if re.fullmatch(r"\d+(?:\.\d+)?", text):
                return _instant(float(text), zone)
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            return None
    except (OverflowError, OSError, ValueError):
        return None
    return parsed.astimezone(zone)


def _day(value: Any, zone: tzinfo) -> date | None:
    parsed = _instant(value, zone)
    return parsed.date() if parsed is not None else None


def _command_installed(name: str) -> bool:
    return shutil.which(name) is not None


def _is_maintenance_path(path: Path) -> bool:
    return any(MAINTENANCE_MARKER in part for part in path.parts)


def _recent_files(roots: Iterable[Path], pattern: str, start_timestamp: float) -> list[Path]:
    paths: dict[str, Path] = {}
    threshold = start_timestamp - 2 * 86400
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob(pattern):
            if _is_maintenance_path(path):
                continue
            try:
                if path.is_file() and path.stat().st_mtime >= threshold:
                    paths[str(path.resolve())] = path
            except OSError:
                continue
    return sorted(paths.values())


def _json_lines(
    path: Path, *, on_error: Callable[[], None] | None = None
) -> Iterable[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="strict" if on_error else "replace") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    if on_error:
                        on_error()
                    continue
                if isinstance(value, dict):
                    yield value
                elif on_error:
                    on_error()
    except (OSError, UnicodeError):
        if on_error:
            on_error()


def _content_has_instruction(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    for item in content:
        if isinstance(item, str) and item.strip():
            return True
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "tool_result":
            continue
        if item_type in {"text", "input_text"}:
            if str(item.get("text", "")).strip():
                return True
        elif item_type is not None:
            return True
    return False


class _PromptCopies:
    """Drop reprinted prompts. Same native id and timestamp counts once."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()
        self.last_id = ""
        self.last_stamp = ""

    def take(self, entry_id: Any, timestamp: Any, fallback: Any = None) -> bool:
        ident = "" if entry_id is None else str(entry_id).strip()
        stamp = "" if timestamp is None else str(timestamp)
        if not ident and fallback is not None:
            ident = hashlib.sha256(
                json.dumps(
                    fallback, sort_keys=True, separators=(",", ":"), default=str
                ).encode()
            ).hexdigest()
        self.last_id = ident
        self.last_stamp = stamp
        if not ident and not stamp:
            return True
        key = (ident, stamp)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


def _result(harness: str, context: CollectorContext) -> HarnessResult:
    return HarnessResult(harness, signer=context.signer)


def _record_prompt(
    result: HarnessResult,
    copies: _PromptCopies,
    day: date,
    entry_id: Any,
    timestamp: Any,
    fallback: Any = None,
    *,
    session_id: str = "",
    role: str = "",
    content: Any = None,
) -> None:
    # Signed results deduplicate their canonical fingerprints. A hash of a raw
    # record is not a native message ID: formatting and copies can change it.
    if result.signer is None and not copies.take(entry_id, timestamp, fallback):
        return
    result.add_prompt(
        day,
        entry_id=entry_id,
        timestamp=timestamp,
        session_id=session_id,
        role=role,
        content=content,
    )


def _support_paths(home: Path, app: str, *parts: str) -> list[Path]:
    return [
        home.joinpath("Library/Application Support", app, *parts),
        home.joinpath(".config", app, *parts),
    ]


def collect_codex(context: CollectorContext) -> HarnessResult:
    harness = "Codex"
    roots = [context.home / ".codex/sessions", context.home / ".codex/archived_sessions"]
    installed = _command_installed("codex") or any(root.exists() for root in roots)
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    files = _recent_files(roots, "*.jsonl", context.start_timestamp)
    copies = _PromptCopies()
    for path, state_meta in _changed_files(context, "codex", files):
        session_id = path.stem
        activity: set[date] = set()
        real_turn = False
        for row in _json_lines(path):
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            if row.get("type") == "session_meta":
                session_id = str(payload.get("id") or payload.get("session_id") or session_id)
                continue
            day = _day(row.get("timestamp") or payload.get("timestamp"), context.timezone)
            is_instruction = (
                row.get("type") == "response_item"
                and payload.get("type") == "message"
                and payload.get("role") in INSTRUCTION_ROLES
            )
            if is_instruction:
                real_turn = True
            if context.includes(day):
                activity.add(day)
                if is_instruction:
                    stamp = row.get("timestamp") or payload.get("timestamp")
                    _record_prompt(
                        result,
                        copies,
                        day,
                        payload.get("id"),
                        stamp,
                        row,
                        session_id=session_id,
                        role=str(payload.get("role") or ""),
                        content=payload.get("content"),
                    )
        _queue_file_state(context, state_meta)
        if not real_turn:
            continue
        for day in activity:
            result.add_session(day, session_id)
    result.coverage = Coverage(harness, True, "full", f"{len(files)} recent session files")
    return result


def collect_claude(context: CollectorContext) -> HarnessResult:
    harness = "Claude Code"
    root = context.home / ".claude/projects"
    installed = _command_installed("claude") or root.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    files = _recent_files([root], "*.jsonl", context.start_timestamp)
    copies = _PromptCopies()
    for path, state_meta in _changed_files(context, "claude", files):
        session_id = path.stem
        agent_id = ""
        activity: set[date] = set()
        real_turn = False
        for row in _json_lines(path):
            session_id = str(row.get("sessionId") or session_id)
            agent_id = str(row.get("agentId") or agent_id)
            day = _day(row.get("timestamp"), context.timezone)
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            is_instruction = (
                row.get("type") == "user"
                and message.get("role") == "user"
                and _content_has_instruction(message.get("content"))
            )
            if is_instruction:
                real_turn = True
            if context.includes(day):
                activity.add(day)
                if is_instruction:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        row.get("uuid") or row.get("id"),
                        row.get("timestamp"),
                        row,
                        session_id=session_id,
                        role="user",
                        content=message.get("content"),
                    )
        _queue_file_state(context, state_meta)
        if not real_turn:
            continue
        identity = f"{session_id}:{agent_id}" if "/subagents/" in str(path) else session_id
        for day in activity:
            result.add_session(day, identity)
    result.coverage = Coverage(harness, True, "full", f"{len(files)} recent session files")
    return result


def _collect_pi_family(
    context: CollectorContext, *, harness: str, roots: tuple[Path, ...], command: str
) -> HarnessResult:
    result = _result(harness, context)
    issues = 0

    def unreadable(_error: OSError | None = None) -> None:
        nonlocal issues
        issues += 1

    # rglob suppresses directory access errors. Keep these visible in coverage.
    files: dict[Path, Path] = {}
    available_roots = 0
    threshold = context.start_timestamp - 2 * 86400
    for root in roots:
        try:
            root.stat()
        except FileNotFoundError:
            continue
        except OSError:
            unreadable()
            continue
        available_roots += 1
        for directory, _, names in os.walk(root, onerror=unreadable):
            for name in names:
                if not name.endswith(".jsonl"):
                    continue
                path = Path(directory) / name
                if _is_maintenance_path(path):
                    continue
                try:
                    info = path.stat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime >= threshold:
                        files[path.resolve()] = path
                except OSError:
                    unreadable()
    installed = bool(available_roots or issues) or _command_installed(command)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    copies = _PromptCopies()
    for path, state_meta in _changed_files(context, f"pi:{harness}", sorted(files.values())):
        session_id = path.stem
        activity: set[date] = set()
        real_turn = False
        before_issues = issues
        for row in _json_lines(path, on_error=unreadable):
            row_type = row.get("type")
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            if not isinstance(row_type, str) or (
                row_type == "message" and not isinstance(message.get("role"), str)
            ):
                unreadable()
                continue
            if row_type == "session":
                session_id = str(row.get("id") or session_id)
                continue
            if row_type == "title":
                continue
            day = _day(row.get("timestamp"), context.timezone)
            is_init = row_type == "session_init" and _content_has_instruction(
                row.get("task")
            )
            is_instruction = (
                row_type == "message"
                and message.get("role") in INSTRUCTION_ROLES
                and _content_has_instruction(message.get("content"))
            )
            if is_init or is_instruction:
                real_turn = True
                if day is None:
                    unreadable()
            if context.includes(day):
                activity.add(day)
                if is_init or is_instruction:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        row.get("id"),
                        row.get("timestamp"),
                        row,
                        session_id=session_id,
                        role=str(message.get("role") or ("system" if is_init else "")),
                        content=row.get("task") if is_init else message.get("content"),
                    )
        if issues == before_issues:
            _queue_file_state(context, state_meta)
        if not real_turn:
            continue
        for day in activity:
            result.add_session(day, session_id)
    detail = f"{len(files)} recent session files across {available_roots} session roots"
    if issues:
        detail += f"; {issues} unreadable sources or malformed records"
    result.coverage = Coverage(harness, True, "partial" if issues else "full", detail)
    return result


def collect_droid(context: CollectorContext) -> HarnessResult:
    harness = "Factory Droid"
    root = context.home / ".factory/sessions"
    installed = _command_installed("droid") or root.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    files = _recent_files([root], "*.jsonl", context.start_timestamp)
    copies = _PromptCopies()
    for path in files:
        session_id = path.stem
        activity: set[date] = set()
        real_turn = False
        for row in _json_lines(path):
            if row.get("type") == "session_start":
                session_id = str(row.get("id") or session_id)
                continue
            day = _day(row.get("timestamp"), context.timezone)
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            is_instruction = (
                row.get("type") == "message"
                and message.get("role") in INSTRUCTION_ROLES
                and not str(row.get("id", "")).startswith("context-")
                and _content_has_instruction(message.get("content"))
            )
            if is_instruction:
                real_turn = True
            if context.includes(day):
                activity.add(day)
                if is_instruction:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        row.get("id"),
                        row.get("timestamp"),
                        row,
                        session_id=session_id,
                        role=str(message.get("role") or ""),
                        content=message.get("content"),
                    )
        if not real_turn:
            continue
        for day in activity:
            result.add_session(day, session_id)
    result.coverage = Coverage(harness, True, "full", f"{len(files)} recent session files")
    return result


def _collect_gemini_family(
    context: CollectorContext, *, harness: str, root: Path, command: str
) -> HarnessResult:
    installed = _command_installed(command) or root.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    files = _recent_files([root], "session-*.json", context.start_timestamp)
    copies = _PromptCopies()
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        session_id = str(data.get("sessionId") or path.stem)
        activity: set[date] = set()
        real_turn = False
        for message in data.get("messages", []):
            if not isinstance(message, dict):
                continue
            day = _day(message.get("timestamp"), context.timezone)
            is_instruction = message.get("type") in INSTRUCTION_ROLES and _content_has_instruction(
                message.get("content")
            )
            if is_instruction:
                real_turn = True
            if context.includes(day):
                activity.add(day)
                if is_instruction:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        message.get("id"),
                        message.get("timestamp"),
                        message,
                        session_id=session_id,
                        role=str(message.get("type") or ""),
                        content=message.get("content"),
                    )
        if not real_turn:
            continue
        for day in activity:
            result.add_session(day, session_id)
    result.coverage = Coverage(harness, True, "full", f"{len(files)} recent session files")
    return result


def collect_gemini(context: CollectorContext) -> HarnessResult:
    return _collect_gemini_family(
        context,
        harness="Gemini CLI",
        root=context.home / ".gemini/tmp",
        command="gemini",
    )


def collect_qwen(context: CollectorContext) -> HarnessResult:
    return _collect_gemini_family(
        context,
        harness="Qwen Code",
        root=context.home / ".qwen/tmp",
        command="qwen",
    )


def _sqlite_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _collect_opencode_legacy_json(
    context: CollectorContext, result: HarnessResult, root: Path
) -> HarnessResult:
    files = _recent_files([root], "*.json", context.start_timestamp)
    copies = _PromptCopies()
    for path in files:
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(message, dict):
            continue
        timing = message.get("time") if isinstance(message.get("time"), dict) else {}
        stamp = timing.get("created") or timing.get("completed")
        day = _day(stamp, context.timezone)
        if not context.includes(day):
            continue
        session_id = str(message.get("sessionID") or path.parent.name)
        result.add_session(day, session_id)
        if message.get("role") in INSTRUCTION_ROLES:
            _record_prompt(
                result,
                copies,
                day,
                message.get("id") or path.stem,
                stamp,
                message,
                session_id=session_id,
                role=str(message.get("role") or ""),
                content=message.get("content"),
            )
    result.coverage = Coverage(result.harness, True, "full", f"{len(files)} recent message records")
    return result


def _collect_opencode_sqlite(
    context: CollectorContext, result: HarnessResult, path: Path
) -> HarnessResult:
    try:
        with _readonly_sqlite(path) as connection:
            session_cols = _sqlite_columns(connection, "session")
            message_cols = _sqlite_columns(connection, "message")
            if not {"id", "time_created", "time_updated"} <= session_cols:
                result.coverage = Coverage(
                    result.harness, True, "error", "native session schema is unsupported"
                )
                return result
            if not {"session_id", "time_created", "data"} <= message_cols:
                result.coverage = Coverage(
                    result.harness, True, "error", "native message schema is unsupported"
                )
                return result
            copies = _PromptCopies()
            message_has_id = "id" in message_cols
            query = (
                "SELECT id, session_id, time_created, json_extract(data, '$.role') FROM message"
                if message_has_id
                else "SELECT NULL, session_id, time_created, json_extract(data, '$.role') FROM message"
            )
            count = 0
            live_sessions: set[str] = set()
            for message_id, session_id, created_at, role in connection.execute(query):
                day = _day(created_at, context.timezone)
                if not context.includes(day):
                    continue
                count += 1
                identity = str(session_id)
                if role in INSTRUCTION_ROLES:
                    live_sessions.add(identity)
                    result.add_session(day, identity)
                    _record_prompt(
                        result,
                        copies,
                        day,
                        message_id,
                        created_at,
                        (identity, created_at, role),
                        session_id=identity,
                        role=str(role or ""),
                    )
                elif identity in live_sessions:
                    result.add_session(day, identity)
            for session_id, created_at, updated_at in connection.execute(
                "SELECT id, time_created, time_updated FROM session"
            ):
                identity = str(session_id)
                if identity not in live_sessions:
                    continue
                for value in (created_at, updated_at):
                    day = _day(value, context.timezone)
                    if context.includes(day):
                        result.add_session(day, identity)
    except sqlite3.Error:
        result.coverage = Coverage(
            result.harness, True, "error", "native session database is unreadable"
        )
        return result
    result.coverage = Coverage(
        result.harness, True, "full", f"{count} recent message records"
    )
    return result


def collect_opencode(context: CollectorContext) -> HarnessResult:
    harness = "OpenCode"
    data_root = context.home / ".local/share/opencode"
    database = data_root / "opencode.db"
    legacy_root = data_root / "storage/message"
    installed = (
        _command_installed("opencode") or database.exists() or legacy_root.exists()
    )
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if database.exists():
        return _collect_opencode_sqlite(context, result, database)
    return _collect_opencode_legacy_json(context, result, legacy_root)


@contextmanager
def _readonly_sqlite(path: Path) -> Iterator[sqlite3.Connection]:
    # sqlite3's own context manager never closes the connection. The leaked
    # handles hit launchd's 256 open-file limit and stopped the report twice.
    uri = f"file:{quote(str(path))}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        yield connection
    finally:
        connection.close()


def collect_hermes(context: CollectorContext) -> HarnessResult:
    harness = "Hermes"
    path = context.home / ".hermes/state.db"
    installed = _command_installed("hermes") or path.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if not path.exists():
        result.coverage = Coverage(harness, True, "unavailable", "native state database missing")
        return result
    try:
        with _readonly_sqlite(path) as connection:
            # Hermes cron jobs are scheduled scripts, not agent work. A stale
            # 10-minute job once added ~120 fake sessions a day to the chart.
            rows = connection.execute(
                """
                SELECT m.session_id, m.role, m.timestamp
                FROM messages AS m LEFT JOIN sessions AS s ON s.id = m.session_id
                WHERE m.timestamp >= ? AND COALESCE(s.source, '') <> 'cron'
                """,
                (context.start_timestamp,),
            )
            copies = _PromptCopies()
            count = 0
            for session_id, role, timestamp in rows:
                day = _day(timestamp, context.timezone)
                if not context.includes(day):
                    continue
                count += 1
                result.add_session(day, str(session_id))
                if role in INSTRUCTION_ROLES:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        f"{session_id}:{role}",
                        timestamp,
                        session_id=str(session_id),
                        role=str(role or ""),
                    )
            for session_id, started_at in connection.execute(
                """
                SELECT id, started_at FROM sessions
                WHERE system_prompt IS NOT NULL AND length(system_prompt) > 0
                  AND started_at >= ? AND source <> 'cron'
                """,
                (context.start_timestamp,),
            ):
                day = _day(started_at, context.timezone)
                if context.includes(day) and copies.take(
                    f"{session_id}:system_prompt", started_at
                ):
                    result.add_session(day, str(session_id))
                    result.add_prompt(
                        day,
                        entry_id=copies.last_id,
                        timestamp=started_at,
                        session_id=str(session_id),
                        role="system",
                    )
    except sqlite3.Error:
        result.coverage = Coverage(harness, True, "error", "native state database unreadable")
        return result
    result.coverage = Coverage(harness, True, "full", f"{count} recent message records")
    return result


def collect_cursor_gui(context: CollectorContext) -> HarnessResult:
    harness = "Cursor GUI"
    candidates = _support_paths(
        context.home, "Cursor", "User/globalStorage/state.vscdb"
    )
    path = next((item for item in candidates if item.exists()), candidates[0])
    installed = Path("/Applications/Cursor.app").exists() or any(
        item.exists() for item in candidates
    )
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if not path.exists():
        result.coverage = Coverage(harness, True, "unavailable", "native global database missing")
        return result
    query = """
        SELECT substr(k.key, 14) AS composer_id,
               json_extract(h.value, '$.type') AS message_type,
               json_extract(h.value, '$.createdAt') AS created_at
        FROM cursorDiskKV AS k, json_each(k.value, '$.fullConversationHeadersOnly') AS h
        WHERE k.key LIKE 'composerData:%'
          AND json_extract(h.value, '$.createdAt') IS NOT NULL
    """
    try:
        with _readonly_sqlite(path) as connection:
            copies = _PromptCopies()
            count = 0
            for composer_id, message_type, created_at in connection.execute(query):
                day = _day(created_at, context.timezone)
                if not context.includes(day):
                    continue
                count += 1
                result.add_session(day, str(composer_id))
                if message_type == 1:
                    _record_prompt(
                        result,
                        copies,
                        day,
                        f"{composer_id}:{created_at}",
                        created_at,
                        session_id=str(composer_id),
                        role="user",
                    )
    except sqlite3.Error:
        result.coverage = Coverage(harness, True, "error", "native global database unreadable")
        return result
    result.coverage = Coverage(harness, True, "full", f"{count} recent message headers")
    return result


def _editor_extension_installed(home: Path, prefix: str) -> bool:
    roots = [home / ".cursor/extensions", home / ".vscode/extensions"]
    return any(root.exists() and any(root.glob(f"{prefix}-*")) for root in roots)


def _roo_initial_task(content: Any) -> bool:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    else:
        return False
    return text.lstrip().startswith("<task>")


def _collect_roo_family(
    context: CollectorContext,
    *,
    harness: str,
    extension_id: str,
) -> HarnessResult:
    storages = [
        *_support_paths(context.home, "Cursor", "User/globalStorage", extension_id),
        *_support_paths(context.home, "Code", "User/globalStorage", extension_id),
    ]
    task_roots = [storage / "tasks" for storage in storages if (storage / "tasks").exists()]
    installed = any(storage.exists() for storage in storages) or _editor_extension_installed(
        context.home, extension_id
    )
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if not task_roots:
        result.coverage = Coverage(harness, True, "full", "0 native task histories")
        return result

    recent = _recent_files(
        task_roots, "api_conversation_history.json", context.start_timestamp
    ) + _recent_files(task_roots, "ui_messages.json", context.start_timestamp)
    task_directories = {path.parent for path in recent}
    unreadable = 0
    copies = _PromptCopies()
    for task in sorted(task_directories):
        host = "Cursor" if "Cursor/User" in str(task) else "VS Code"
        identity = f"{host}:{task.name}"
        api_path = task / "api_conversation_history.json"
        ui_path = task / "ui_messages.json"
        try:
            api_messages = json.loads(api_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            api_messages = []
            unreadable += 1
        if not isinstance(api_messages, list):
            api_messages = []
            unreadable += 1
        for message in api_messages:
            if not isinstance(message, dict):
                continue
            day = _day(message.get("ts"), context.timezone)
            if not context.includes(day):
                continue
            result.add_session(day, identity)
            role = message.get("role")
            content = message.get("content")
            if (
                (
                    role in {"system", "developer"}
                    and _content_has_instruction(content)
                )
                or (role == "user" and _roo_initial_task(content))
            ):
                _record_prompt(
                    result,
                    copies,
                    day,
                    message.get("ts"),
                    message.get("ts"),
                    (identity, role, day),
                    session_id=identity,
                    role=str(role or ""),
                    content=content,
                )
        try:
            ui_messages = json.loads(ui_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ui_messages = []
            unreadable += 1
        if not isinstance(ui_messages, list):
            ui_messages = []
            unreadable += 1
        for message in ui_messages:
            if not isinstance(message, dict):
                continue
            day = _day(message.get("ts"), context.timezone)
            if not context.includes(day):
                continue
            result.add_session(day, identity)
            if (
                message.get("type") == "say"
                and message.get("say") == "user_feedback"
                and str(message.get("text", "")).strip()
            ):
                _record_prompt(
                    result,
                    copies,
                    day,
                    message.get("ts"),
                    message.get("ts"),
                    (identity, "feedback", day),
                    session_id=identity,
                    role="user",
                    content=message.get("text"),
                )
    detail = f"{len(task_directories)} recent native task histories"
    if unreadable:
        detail += f"; {unreadable} message files unreadable"
    result.coverage = Coverage(
        harness,
        True,
        "partial" if unreadable else "full",
        detail,
    )
    return result


def collect_kilo(context: CollectorContext) -> HarnessResult:
    return _collect_roo_family(
        context,
        harness="Kilo Code",
        extension_id="kilocode.kilo-code",
    )


def collect_roo(context: CollectorContext) -> HarnessResult:
    return _collect_roo_family(
        context,
        harness="Roo Code",
        extension_id="rooveterinaryinc.roo-cline",
    )


def collect_cline(context: CollectorContext) -> HarnessResult:
    return _collect_roo_family(
        context,
        harness="Cline",
        extension_id="saoudrizwan.claude-dev",
    )


def _nested_protobuf_timestamps(data: bytes, depth: int = 0) -> list[datetime]:
    if depth > 5:
        return []
    try:
        fields = list(_protobuf_fields(data))
    except _CursorStoreError:
        return []
    scalars = {
        number: value
        for number, wire_type, value in fields
        if wire_type == 0 and isinstance(value, int)
    }
    timestamps: list[datetime] = []
    seconds = scalars.get(1)
    nanos = scalars.get(2, 0)
    if (
        isinstance(seconds, int)
        and 1_500_000_000 <= seconds <= 2_500_000_000
        and isinstance(nanos, int)
        and 0 <= nanos < 1_000_000_000
    ):
        timestamps.append(datetime.fromtimestamp(seconds + nanos / 1_000_000_000, timezone.utc))
    for _, wire_type, value in fields:
        if wire_type != 2 or not isinstance(value, bytes) or not value:
            continue
        timestamps.extend(_nested_protobuf_timestamps(value, depth + 1))
        try:
            decoded = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            continue
        if decoded:
            timestamps.extend(_nested_protobuf_timestamps(decoded, depth + 1))
    return timestamps


def _antigravity_cli_has_instruction(row: dict[str, Any]) -> bool:
    if row.get("type") != "USER_INPUT":
        return False
    if _content_has_instruction(row.get("content")):
        return True
    media = row.get("media")
    return isinstance(media, list) and bool(media)


def collect_antigravity(context: CollectorContext) -> HarnessResult:
    harness = "Antigravity"
    application = Path("/Applications/Antigravity.app")
    candidates = _support_paths(
        context.home, "Antigravity", "User/globalStorage/state.vscdb"
    )
    database = next((item for item in candidates if item.exists()), candidates[0])
    ide_present = application.exists() or any(item.exists() for item in candidates)

    cli_home = context.home / ".gemini/antigravity-cli"
    cli_root = cli_home / "brain"
    cli_present = cli_home.exists() or _command_installed("agy")

    result = _result(harness, context)
    if not ide_present and not cli_present:
        result.coverage = Coverage(harness, False, "absent")
        return result

    details: list[str] = []
    status = "full"

    if cli_present:
        cli_issues = 0

        def cli_error() -> None:
            nonlocal cli_issues
            cli_issues += 1

        cli_files: list[Path] = []
        if cli_root.is_dir():
            threshold = context.start_timestamp - 2 * 86400
            try:
                with os.scandir(cli_root) as it:
                    for entry in it:
                        candidate = Path(entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
                        if _is_maintenance_path(candidate):
                            continue
                        try:
                            if candidate.is_file() and candidate.stat().st_mtime >= threshold:
                                cli_files.append(candidate)
                        except OSError:
                            continue
            except OSError:
                cli_error()
            cli_files.sort()
        copies = _PromptCopies()
        for path, state_meta in _changed_files(context, "antigravity", cli_files):
            session_id = path.parent.parent.parent.name
            activity: set[date] = set()
            real_turn = False
            before_issues = cli_issues
            for row in _json_lines(path, on_error=cli_error):
                day = _day(row.get("created_at"), context.timezone)
                is_instruction = _antigravity_cli_has_instruction(row)
                if is_instruction:
                    real_turn = True
                if context.includes(day):
                    activity.add(day)
                    if is_instruction:
                        step = row.get("step_index")
                        entry_id = f"{session_id}:{step}" if step is not None else None
                        _record_prompt(
                            result,
                            copies,
                            day,
                            entry_id,
                            row.get("created_at"),
                            row,
                            session_id=session_id,
                            role="user",
                            content=row.get("content") or row.get("media"),
                        )
            if cli_issues == before_issues:
                _queue_file_state(context, state_meta)
            if not real_turn:
                continue
            for day in activity:
                result.add_session(day, session_id)
        cli_detail = f"{len(cli_files)} recent CLI transcripts"
        if cli_issues:
            cli_detail += f"; {cli_issues} malformed records"
            status = "partial"
        details.append(cli_detail)

    if ide_present:
        if not database.exists():
            if not cli_present:
                result.coverage = Coverage(
                    harness, True, "unavailable", "native global database is missing"
                )
                return result
            details.append("IDE global database is missing")
            status = "partial"
        else:
            try:
                with _readonly_sqlite(database) as connection:
                    row = connection.execute(
                        "SELECT value FROM ItemTable WHERE key=?",
                        ("antigravityUnifiedStateSync.trajectorySummaries",),
                    ).fetchone()
            except sqlite3.Error:
                if not cli_present:
                    result.coverage = Coverage(
                        harness, True, "error", "native global database is unreadable"
                    )
                    return result
                details.append("IDE global database is unreadable")
                status = "partial"
            else:
                if row is None:
                    details.append("native store exposes no trajectory summaries")
                    status = "partial"
                else:
                    try:
                        encoded = (
                            row[0].decode("ascii")
                            if isinstance(row[0], bytes)
                            else str(row[0])
                        )
                        payload = base64.b64decode(encoded, validate=True)
                        entries = [
                            value
                            for number, wire_type, value in _protobuf_fields(payload)
                            if number == 1 and wire_type == 2 and isinstance(value, bytes)
                        ]
                        for index, entry in enumerate(entries):
                            fields = list(_protobuf_fields(entry))
                            identity_bytes = next(
                                (
                                    value
                                    for number, wire_type, value in fields
                                    if number == 1
                                    and wire_type == 2
                                    and isinstance(value, bytes)
                                ),
                                b"",
                            )
                            identity = (
                                identity_bytes.decode("utf-8", errors="replace")
                                or str(index)
                            )
                            for timestamp in _nested_protobuf_timestamps(entry):
                                day = timestamp.astimezone(context.timezone).date()
                                if context.includes(day):
                                    result.add_session(day, identity)
                    except (ValueError, _CursorStoreError):
                        if not cli_present:
                            result.coverage = Coverage(
                                harness,
                                True,
                                "error",
                                "trajectory summaries are unreadable",
                            )
                            return result
                        details.append("IDE trajectory summaries are unreadable")
                        status = "partial"
                    else:
                        details.append(
                            f"{len(entries)} trajectory summaries; native store omits prompt history"
                        )
                        status = "partial"

    result.coverage = Coverage(harness, True, status, "; ".join(details))
    return result


def _vscode_request_has_instruction(request: dict[str, Any]) -> bool:
    message = request.get("message")
    if isinstance(message, str):
        return bool(message.strip())
    if not isinstance(message, dict):
        return False
    if str(message.get("text", "")).strip():
        return True
    parts = message.get("parts")
    return isinstance(parts, list) and bool(parts)


def collect_github_copilot(context: CollectorContext) -> HarnessResult:
    harness = "GitHub Copilot"
    extension = _editor_extension_installed(context.home, "github.copilot-chat")
    user_candidates = [
        context.home / "Library/Application Support/Code/User",
        context.home / ".config/Code/User",
    ]
    user_root = next((item for item in user_candidates if item.exists()), user_candidates[0])
    native_storage = user_root / "globalStorage/github.copilot-chat"
    result = _result(harness, context)
    if not extension and not any(
        (item / "globalStorage/github.copilot-chat").exists() for item in user_candidates
    ):
        result.coverage = Coverage(harness, False, "absent")
        return result
    roots = list((user_root / "workspaceStorage").glob("*/chatSessions"))
    roots.extend(
        [
            user_root / "globalStorage/emptyWindowChatSessions",
            user_root / "globalStorage/transferredChatSessions",
        ]
    )
    files = _recent_files(roots, "*.json", context.start_timestamp) + _recent_files(
        roots, "*.jsonl", context.start_timestamp
    )
    copies = _PromptCopies()
    unsupported_events = 0
    unreadable = 0

    def consume(session: dict[str, Any], path: Path) -> None:
        identity = str(session.get("sessionId") or path.stem)
        for value in (session.get("creationDate"), session.get("lastMessageDate")):
            day = _day(value, context.timezone)
            if context.includes(day):
                result.add_session(day, identity)
        requests = session.get("requests")
        if not isinstance(requests, list):
            return
        for index, request in enumerate(requests):
            if not isinstance(request, dict):
                continue
            day = _day(request.get("timestamp"), context.timezone)
            if not context.includes(day):
                continue
            result.add_session(day, identity)
            request_id = request.get("requestId") or request.get("id") or index
            if _vscode_request_has_instruction(request):
                _record_prompt(
                    result,
                    copies,
                    day,
                    request_id,
                    request.get("timestamp"),
                    session_id=identity,
                    role="user",
                    content=(request.get("message") or ""),
                )

    for path in files:
        if path.suffix == ".json":
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                unreadable += 1
                continue
            if isinstance(value, dict):
                consume(value, path)
            else:
                unreadable += 1
            continue
        for event in _json_lines(path):
            value = event.get("v")
            if event.get("kind") == 0 and isinstance(value, dict):
                consume(value, path)
            else:
                unsupported_events += 1
    detail = f"{len(files)} recent native chat session files"
    if unsupported_events:
        detail += f"; {unsupported_events} incremental events unsupported"
    if unreadable:
        detail += f"; {unreadable} files unreadable"
    result.coverage = Coverage(
        harness,
        True,
        "partial" if unsupported_events or unreadable else "full",
        detail,
    )
    return result


class _CursorStoreError(Exception):
    pass


def _read_varint(data: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while index < len(data) and shift < 70:
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, index
        shift += 7
    raise _CursorStoreError("malformed protobuf varint")


def _protobuf_fields(data: bytes) -> Iterable[tuple[int, int, int | bytes]]:
    index = 0
    while index < len(data):
        key, index = _read_varint(data, index)
        field_number = key >> 3
        wire_type = key & 7
        if field_number == 0:
            raise _CursorStoreError("invalid protobuf field")
        if wire_type == 0:
            value, index = _read_varint(data, index)
        elif wire_type == 1:
            end = index + 8
            if end > len(data):
                raise _CursorStoreError("truncated protobuf field")
            value = data[index:end]
            index = end
        elif wire_type == 2:
            length, index = _read_varint(data, index)
            end = index + length
            if end > len(data):
                raise _CursorStoreError("truncated protobuf field")
            value = data[index:end]
            index = end
        elif wire_type == 5:
            end = index + 4
            if end > len(data):
                raise _CursorStoreError("truncated protobuf field")
            value = data[index:end]
            index = end
        else:
            raise _CursorStoreError("unsupported protobuf wire type")
        yield field_number, wire_type, value


def _cursor_blob(connection: sqlite3.Connection, blob_id: bytes | str) -> bytes:
    key = blob_id.hex() if isinstance(blob_id, bytes) else blob_id
    row = connection.execute("SELECT data FROM blobs WHERE id=?", (key,)).fetchone()
    if row is None:
        raise _CursorStoreError("referenced blob is missing")
    value = row[0]
    return bytes(value) if not isinstance(value, str) else value.encode("utf-8")


def _cursor_user_message_has_instruction(data: bytes) -> bool:
    instruction_fields = {1, 3, 8, 11, 14, 16, 18, 19, 21, 22}
    return any(
        field_number in instruction_fields
        and wire_type == 2
        and isinstance(value, bytes)
        and bool(value)
        for field_number, wire_type, value in _protobuf_fields(data)
    )


def _cursor_cli_prompt_total(path: Path) -> int:
    try:
        with _readonly_sqlite(path) as connection:
            row = connection.execute("SELECT value FROM meta WHERE key='0'").fetchone()
            if row is None:
                count = connection.execute("SELECT COUNT(*) FROM blobs").fetchone()
                if count is not None and int(count[0]) == 0:
                    return 0
                raise _CursorStoreError("root metadata is missing")
            raw_meta = row[0]
            if isinstance(raw_meta, bytes):
                raw_meta = raw_meta.decode("ascii")
            try:
                metadata = json.loads(bytes.fromhex(str(raw_meta)).decode("utf-8"))
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
                raise _CursorStoreError("root metadata is unreadable") from error
            root_id = metadata.get("latestRootBlobId")
            if not root_id:
                return 0
            root = _cursor_blob(connection, str(root_id))
            prompts = 0
            for field_number, wire_type, value in _protobuf_fields(root):
                if wire_type != 2 or not isinstance(value, bytes):
                    continue
                if field_number == 1:
                    try:
                        message = json.loads(_cursor_blob(connection, value).decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as error:
                        raise _CursorStoreError("root message is unreadable") from error
                    if (
                        isinstance(message, dict)
                        and message.get("role") in {"system", "developer"}
                        and _content_has_instruction(message.get("content"))
                    ):
                        prompts += 1
                elif field_number == 8:
                    turn = _cursor_blob(connection, value)
                    agent_turn = next(
                        (
                            nested
                            for number, nested_wire, nested in _protobuf_fields(turn)
                            if number == 1
                            and nested_wire == 2
                            and isinstance(nested, bytes)
                        ),
                        None,
                    )
                    if agent_turn is None:
                        continue
                    user_message_id = next(
                        (
                            nested
                            for number, nested_wire, nested in _protobuf_fields(agent_turn)
                            if number == 1
                            and nested_wire == 2
                            and isinstance(nested, bytes)
                        ),
                        None,
                    )
                    if user_message_id is None:
                        raise _CursorStoreError("user message reference is missing")
                    if _cursor_user_message_has_instruction(
                        _cursor_blob(connection, user_message_id)
                    ):
                        prompts += 1
            return prompts
    except sqlite3.Error as error:
        raise _CursorStoreError("native state database is unreadable") from error


def collect_cursor_cli(context: CollectorContext) -> HarnessResult:
    harness = "Cursor CLI"
    roots = [
        context.home / ".cursor/chats",
        context.home / ".cursor/acp-sessions",
    ]
    installed = _command_installed("cursor-agent") or any(root.exists() for root in roots)
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    baseline = context.database.ensure_collector_baseline(harness, context.now)
    stores = _recent_files(roots, "store.db", context.start_timestamp)
    historical_gaps = 0
    unreadable = 0
    acp_sessions = sum(1 for store in stores if store.parent.parent.name == "acp-sessions")
    for store, state_meta in _changed_files(context, "cursor_cli", stores, sqlite_wal=True):
        meta_path = store.parent / "meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
        session_id = store.parent.name
        is_acp = store.parent.parent.name == "acp-sessions"
        try:
            fallback = store.stat().st_mtime
        except OSError:
            unreadable += 1
            continue
        created_at = _instant(meta.get("createdAtMs"), context.timezone)
        updated_at = _instant(meta.get("updatedAtMs") or fallback, context.timezone)
        created = created_at.date() if created_at is not None else None
        updated = updated_at.date() if updated_at is not None else None
        if created is None:
            created = updated
        try:
            total = _cursor_cli_prompt_total(store)
        except _CursorStoreError:
            unreadable += 1
            continue
        _queue_file_state(context, state_meta)
        if total == 0:
            continue
        for day in {created, updated}:
            if context.includes(day):
                result.add_session(day, session_id)
        observed = updated_at or datetime.fromtimestamp(fallback, context.timezone)
        attribute_first = (
            created is not None
            and created == updated
            and context.includes(updated)
        )
        source_prefix = "native-v2:acp" if is_acp else "native-v2"
        delta, first = context.database.observe_source_total(
            harness,
            f"{source_prefix}:{session_id}",
            total,
            observed,
            attribute_first=attribute_first,
        )
        if context.signer is not None and delta:
            start_ordinal = total - delta + 1
            for ordinal in range(start_ordinal, total + 1):
                result.add_prompt(
                    observed.date(),
                    session_id=session_id,
                    ordinal=ordinal,
                )
        if first and total and not attribute_first:
            historical_gaps += 1
    if context.signer is None:
        for day, count in context.database.observed_prompt_counts(
            harness, context.start, context.end
        ).items():
            result.add_prompt(day, count)
    readable = len(stores) - unreadable
    detail = f"{readable} recent sessions; exact daily counts after local baseline"
    if acp_sessions:
        detail += f"; {acp_sessions} ACP sessions"
    baseline_day = baseline.astimezone(context.timezone).date()
    range_predates_baseline = context.start <= baseline_day
    if range_predates_baseline:
        detail += f"; day attribution through {baseline_day.isoformat()} incomplete"
        if historical_gaps:
            detail += f" ({historical_gaps} multi-day sessions)"
    if unreadable:
        detail += f"; {unreadable} native stores unreadable"
    if unreadable and unreadable == len(stores):
        status = "error"
    elif unreadable or range_predates_baseline:
        status = "partial"
    else:
        status = "full"
    result.coverage = Coverage(harness, True, status, detail)
    return result


def _amp_is_logged_in(home: Path) -> bool:
    root = home / ".local/share/amp"
    return (root / "session.json").is_file() or (root / "secrets.json").is_file()


def _amp_env() -> dict[str, str]:
    env = os.environ.copy()
    env["BROWSER"] = "/usr/bin/true"
    return env


def collect_amp(context: CollectorContext) -> HarnessResult:
    harness = "Amp"
    candidates = [context.home / ".amp/bin/amp"]
    discovered = shutil.which("amp")
    if discovered:
        candidates.append(Path(discovered))
    binary = next((path for path in candidates if path.is_file()), None)
    native_root = context.home / ".local/share/amp"
    installed = binary is not None or native_root.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if binary is None:
        result.coverage = Coverage(harness, True, "unavailable", "Amp CLI is unavailable")
        return result
    if not _amp_is_logged_in(context.home):
        result.coverage = Coverage(
            harness, True, "unavailable", "Amp login is missing; CLI was not started"
        )
        return result

    amp_sig = _dir_signature(native_root)
    amp_state_key = f"amp:{native_root.resolve()}"
    amp_start_iso = context.start.isoformat()
    if context.incremental and context.signer is not None and amp_sig is not None:
        prev_amp = context.database.get_scan_state(amp_state_key)
        if (
            prev_amp is not None
            and (int(prev_amp["inode"]), int(prev_amp["size"]), int(prev_amp["mtime_ns"])) == amp_sig
            and prev_amp["status"] == "full"
            and prev_amp["covered_start"]
            and amp_start_iso >= str(prev_amp["covered_start"])
        ):
            result.coverage = Coverage(harness, True, "full", str(prev_amp["detail"]))
            return result

    thread_ids: list[str] = []
    page_size = 100
    capped = False
    amp_env = _amp_env()
    for offset in range(0, 5000, page_size):
        try:
            completed = subprocess.run(
                [
                    str(binary),
                    "--no-color",
                    "threads",
                    "list",
                    "--include-archived",
                    "--limit",
                    str(page_size),
                    "--offset",
                    str(offset),
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=30,
                env=amp_env,
            )
        except (OSError, subprocess.TimeoutExpired):
            result.coverage = Coverage(harness, True, "error", "thread listing failed")
            return result
        if completed.returncode != 0:
            result.coverage = Coverage(harness, True, "error", "thread listing failed")
            return result
        page = []
        for line in completed.stdout.splitlines():
            matched = re.search(r"(?:^|\s)(T-[A-Za-z0-9_-]+)\s*$", line)
            if matched:
                page.append(matched.group(1))
        thread_ids.extend(page)
        if len(page) < page_size:
            break
    else:
        capped = True

    failed = 0
    copies = _PromptCopies()
    for thread_id in dict.fromkeys(thread_ids):
        try:
            completed = subprocess.run(
                [str(binary), "--no-color", "threads", "export", thread_id],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=60,
                env=amp_env,
            )
        except (OSError, subprocess.TimeoutExpired):
            failed += 1
            continue
        if completed.returncode != 0:
            failed += 1
            continue
        try:
            thread = json.loads(completed.stdout)
        except json.JSONDecodeError:
            failed += 1
            continue
        if not isinstance(thread, dict):
            failed += 1
            continue
        identity = str(thread.get("id") or thread_id)
        messages = thread.get("messages")
        if not isinstance(messages, list):
            failed += 1
            continue
        real_turn = False
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            metadata = message.get("meta") if isinstance(message.get("meta"), dict) else {}
            day = _day(metadata.get("sentAt"), context.timezone)
            is_instruction = message.get("role") in INSTRUCTION_ROLES and _content_has_instruction(
                message.get("content")
            )
            if is_instruction:
                real_turn = True
            if not context.includes(day):
                continue
            result.add_session(day, identity)
            message_id = message.get("messageId") or message.get("protocolMessageID") or index
            if is_instruction:
                _record_prompt(
                    result,
                    copies,
                    day,
                    message_id,
                    metadata.get("sentAt"),
                    session_id=identity,
                    role=str(message.get("role") or ""),
                    content=message.get("content"),
                )
        if real_turn:
            for value in (thread.get("created"), thread.get("updatedAt")):
                day = _day(value, context.timezone)
                if context.includes(day):
                    result.add_session(day, identity)

    if failed or capped:
        detail = f"{len(thread_ids) - failed} threads exported"
        if failed:
            detail += f"; {failed} exports failed"
        if capped:
            detail += "; 5000-thread safety cap reached"
        result.coverage = Coverage(harness, True, "partial", detail)
        return result
    detail = f"{len(thread_ids)} threads exported through the native CLI"
    if context.incremental and context.signer is not None and amp_sig is not None:
        prev_amp = context.database.get_scan_state(amp_state_key)
        covered = (
            min(amp_start_iso, str(prev_amp["covered_start"]))
            if (prev_amp is not None and prev_amp["covered_start"] and int(prev_amp["inode"]) == amp_sig[0])
            else amp_start_iso
        )
        context.pending_states.append(
            (amp_state_key, amp_sig[0], amp_sig[1], amp_sig[2], 0, covered, "full", detail, context.end.isoformat())
        )
    result.coverage = Coverage(
        harness,
        True,
        "full",
        detail,
    )
    return result


def _dir_signature(root: Path) -> tuple[int, int, int] | None:
    try:
        st = root.stat()
    except OSError:
        return None
    total_size = 0
    latest_mtime = st.st_mtime_ns
    try:
        for entry in root.iterdir():
            try:
                est = entry.stat()
            except OSError:
                continue
            total_size += est.st_size
            if est.st_mtime_ns > latest_mtime:
                latest_mtime = est.st_mtime_ns
    except OSError:
        return None
    return st.st_ino, total_size, latest_mtime


def collect_pi(context: CollectorContext) -> HarnessResult:
    bb_home = Path(os.environ.get("BB_DATA_DIR") or context.home / ".bb").expanduser()
    return _collect_pi_family(
        context,
        harness="Pi Agent",
        roots=(
            context.home / ".pi/agent/sessions",
            bb_home / "pi-bridge-sessions",
        ),
        command="pi",
    )


def collect_prime(context: CollectorContext) -> HarnessResult:
    return _collect_pi_family(
        context,
        harness="Prime Agent",
        roots=(context.home / ".prime/agent/sessions",),
        command="prime-agent",
    )


KIMI_INJECTION_ORIGINS = {
    "injection",
    "system_trigger",
    "background_task",
    "skill_activation",
}


def _kimi_role_and_origin(row: dict[str, Any]) -> tuple[Any, Any]:
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    role = row.get("role") or message.get("role")
    origin = row.get("origin") if isinstance(row.get("origin"), dict) else {}
    return role, origin.get("kind")


def collect_kimi(context: CollectorContext) -> HarnessResult:
    harness = "Kimi Code"
    data_home = os.environ.get("KIMI_CODE_HOME")
    roots = [Path(data_home).expanduser()] if data_home else []
    roots += [context.home / ".kimi-code", context.home / ".kimi"]
    installed = _command_installed("kimi") or any(root.exists() for root in roots)
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    files = _recent_files(roots, "wire.jsonl", context.start_timestamp)
    for path in files:
        under_agents = path.parent.parent.name == "agents"
        if under_agents:
            session_id = path.parent.parent.parent.name
            identity = f"{session_id}:{path.parent.name}"
        else:
            session_id = path.parent.name
            identity = session_id
        activity: set[date] = set()
        prompts: list[tuple[date, str]] = []
        for row in _json_lines(path):
            day = _day(row.get("timestamp"), context.timezone)
            if context.includes(day):
                activity.add(day)
            event_type = row.get("type")
            role, origin_kind = _kimi_role_and_origin(row)
            is_user_turn = (
                event_type == "turn.prompt" and origin_kind == "user"
            ) or (
                event_type == "context.append_message"
                and role == "user"
                and (origin_kind is None or origin_kind == "user")
            )
            if not is_user_turn:
                continue
            payload = row.get("prompt")
            if payload is None:
                payload = row.get("text")
            if payload is None:
                payload = row.get("content")
            if not _content_has_instruction(payload):
                continue
            digest = hashlib.sha256(
                json.dumps(
                    {
                        "t": str(row.get("timestamp")),
                        "p": json.dumps(payload, sort_keys=True, default=str),
                    },
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()
            prompts.append((day, digest))
        for day in activity:
            result.add_session(day, identity)
        seen: set[str] = set()
        for day, digest in prompts:
            key = f"{identity}:{digest}"
            if key in seen:
                continue
            seen.add(key)
            if context.includes(day):
                result.add_prompt(
                    day,
                    entry_id=digest,
                    timestamp=None,
                    session_id=identity,
                )
    detail = f"{len(files)} recent wire logs"
    if not files and any(root.exists() for root in roots):
        detail = "native sessions directory exists but no wire logs are recent"
        result.coverage = Coverage(harness, True, "partial", detail)
        return result
    result.coverage = Coverage(harness, True, "full", detail)
    return result


def _grok_root(context: CollectorContext) -> Path:
    override = os.environ.get("GROK_HOME")
    if override:
        return Path(override).expanduser()
    return context.home / ".grok"


def _grok_user_message(row: dict[str, Any]) -> bool:
    event_type = str(row.get("type") or row.get("updateType") or "")
    if "usage" in event_type or "completed" in event_type:
        return False
    message = row.get("message") if isinstance(row.get("message"), dict) else {}
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    role = row.get("role") or message.get("role") or payload.get("role")
    content = row.get("content") or message.get("content") or payload.get("content")
    if isinstance(content, dict):
        content = content.get("text")
    return role == "user" and _content_has_instruction(content)


def collect_grok(context: CollectorContext) -> HarnessResult:
    harness = "Grok Build"
    root = _grok_root(context)
    sessions_root = root / "sessions"
    community_database = root / "grok.db"
    installed = _command_installed("grok") or root.exists()
    result = _result(harness, context)
    if not installed:
        result.coverage = Coverage(harness, False, "absent")
        return result
    if not sessions_root.exists():
        if community_database.exists():
            result.coverage = Coverage(
                harness,
                True,
                "unavailable",
                "community grok-cli database detected; official CLI stores no sessions here",
            )
        else:
            result.coverage = Coverage(
                harness, True, "unavailable", "native sessions directory is missing"
            )
        return result
    files = _recent_files([sessions_root], "updates.jsonl", context.start_timestamp) + _recent_files(
        [sessions_root], "chat_history.jsonl", context.start_timestamp
    )
    for path in files:
        session_id = path.parent.name
        activity: set[date] = set()
        prompts: list[tuple[date, str]] = []
        for row in _json_lines(path):
            day = _day(row.get("timestamp") or row.get("ts"), context.timezone)
            if context.includes(day):
                activity.add(day)
            if not _grok_user_message(row):
                continue
            digest = hashlib.sha256(
                json.dumps(row, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            prompts.append((day, digest))
        for day in activity:
            result.add_session(day, session_id)
        seen: set[str] = set()
        for day, digest in prompts:
            key = f"{session_id}:{digest}"
            if key in seen:
                continue
            seen.add(key)
            if context.includes(day):
                result.add_prompt(
                    day,
                    entry_id=digest,
                    timestamp=None,
                    session_id=session_id,
                )
    detail = f"{len(files)} recent native session logs"
    if not files:
        detail = "sessions directory exists but no recent native session logs"
        result.coverage = Coverage(harness, True, "partial", detail)
        return result
    result.coverage = Coverage(harness, True, "full", detail)
    return result


def collect_omp(context: CollectorContext) -> HarnessResult:
    return _collect_pi_family(
        context,
        harness="Oh My Pi",
        roots=(context.home / ".omp/agent/sessions",),
        command="omp",
    )


GIT_SCAN_IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        "node_modules",
        "vendor",
        ".venv",
        "venv",
        "dist",
        "build",
        ".next",
        ".cache",
        "target",
        "__pycache__",
        "Pods",
        "DerivedData",
        ".turbo",
    }
)


@dataclass(frozen=True)
class CodeRootDetection:
    roots: tuple[Path, ...]
    repository_count: int


def _pruned_git_directories(
    directories: list[str], *, home_scan: bool
) -> list[str]:
    ignored = GIT_SCAN_IGNORED_DIRECTORIES
    if home_scan:
        ignored = ignored | {"Library", ".Trash"}
    return [
        name
        for name in directories
        if not name.startswith(".") and name not in ignored
    ]


def detect_code_roots(home: Path) -> CodeRootDetection:
    home = home.expanduser().resolve()
    if not home.is_dir():
        return CodeRootDetection((), 0)

    repositories: set[Path] = set()
    for current, directories, files in os.walk(home, topdown=True, followlinks=False):
        if ".git" in directories or ".git" in files:
            repositories.add(Path(current))
        directories[:] = _pruned_git_directories(directories, home_scan=True)

    roots: set[Path] = set()
    for repository in repositories:
        relative = repository.relative_to(home)
        roots.add(home / relative.parts[0] if relative.parts else home)
    return CodeRootDetection(
        tuple(sorted(roots, key=lambda path: str(path).casefold())),
        len(repositories),
    )


def _discover_git_roots(code_root: Path) -> list[Path]:
    if not code_root.exists():
        return []
    roots: list[Path] = []
    root_str = str(code_root)
    for current, directories, files in os.walk(
        code_root, topdown=True, followlinks=False
    ):
        if ".git" in files or ".git" in directories:
            roots.append(Path(current))
            if current != root_str:
                directories[:] = []
                continue
        directories[:] = _pruned_git_directories(directories, home_scan=False)
    return roots


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        # A slow repository counts as unreadable instead of crashing the whole run.
        return subprocess.CompletedProcess(args, 1, "", "")


def _resolve_git_dirs(root: Path) -> tuple[Path, Path] | None:
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git.resolve()
            if (git_dir / "HEAD").is_file():
                common = git_dir
                commondir_file = git_dir / "commondir"
                if commondir_file.is_file():
                    raw = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw:
                        common = (git_dir / raw).resolve()
                return git_dir, common
        elif dot_git.is_file():
            first_line = dot_git.read_text(encoding="utf-8", errors="ignore").splitlines()
            if first_line and first_line[0].startswith("gitdir:"):
                raw = first_line[0][7:].strip()
                git_dir = (root / raw).resolve()
                if not git_dir.is_dir() or not (git_dir / "HEAD").is_file():
                    return None
                common = git_dir
                commondir_file = git_dir / "commondir"
                if commondir_file.is_file():
                    craw = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if craw:
                        common = (git_dir / craw).resolve()
                return git_dir, common
    except OSError:
        pass
    resolved = _git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", cwd=root)
    lines = resolved.stdout.splitlines()
    if resolved.returncode != 0 or len(lines) < 2:
        return None
    return Path(lines[0].strip()), Path(lines[1].strip())


def _reflogs_modified_since(common_dir: Path, git_dirs: set[Path], threshold: float) -> bool:
    log_roots: set[Path] = {common_dir / "logs", *(gd / "logs" for gd in git_dirs)}
    worktrees_dir = common_dir / "worktrees"
    try:
        if worktrees_dir.is_dir():
            for entry in worktrees_dir.iterdir():
                log_roots.add(entry / "logs")
    except OSError:
        return True
    for log_root in log_roots:
        try:
            if not log_root.is_dir():
                continue
        except OSError:
            return True
        stack = [log_root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.stat(follow_symlinks=False).st_mtime >= threshold:
                                return True
                        except OSError:
                            return True
            except OSError:
                return True
    return False


def collect_commits(context: CollectorContext) -> CommitResult:
    harness = "Git"
    if not _command_installed("git"):
        return CommitResult({}, Coverage(harness, False, "unavailable", "git is not installed"))
    if not context.code_roots:
        return CommitResult({}, Coverage(harness, True, "error", "no Git roots detected"))
    roots: dict[str, Path] = {}
    missing_roots = 0
    for code_root in context.code_roots:
        if not code_root.is_dir():
            missing_roots += 1
            continue
        for root in _discover_git_roots(code_root):
            roots[str(root.resolve())] = root
    if missing_roots == len(context.code_roots):
        return CommitResult({}, Coverage(harness, True, "error", "Git roots are missing"))

    errors = missing_roots
    common_roots: dict[Path, Path] = {}
    git_dirs_by_common: dict[Path, set[Path]] = {}
    for root in roots.values():
        resolved = _resolve_git_dirs(root)
        if resolved is None:
            errors += 1
            continue
        git_dir, common_dir = resolved
        common_roots[common_dir] = root
        git_dirs_by_common.setdefault(common_dir, set()).add(git_dir)

    # A commit counts when a local reflog records its creation (commit, merge,
    # cherry-pick, or rebase). Reflogs only record actions performed on this
    # machine, so identity matching is unnecessary and pulled commits never
    # appear. See docs/metrics.md.
    unique: dict[str, date] = {}
    # A fast-forward merge subject ("merge x: Fast-forward") moves a ref onto a
    # commit made elsewhere; only "Merge made by" subjects create a commit here.
    creation = re.compile(
        r"^(commit(?: \([^)]*\))?:|merge .+: Merge made by |cherry-pick:|rebase \((?:pick|reword|edit|squash|fixup|finish)\):)"
    )
    start_dt = datetime.combine(context.start, time.min, context.timezone).isoformat()
    end_dt = datetime.combine(
        context.end + timedelta(days=1), time.min, context.timezone
    ).isoformat()
    reflog_threshold = context.start_timestamp - 86400
    for common_dir, root in common_roots.items():
        if not _reflogs_modified_since(common_dir, git_dirs_by_common[common_dir], reflog_threshold):
            continue
        reflog = _git(
            "reflog",
            "--all",
            f"--since={start_dt}",
            f"--until={end_dt}",
            "--format=%H%x00%gs",
            cwd=root,
        )
        if reflog.returncode != 0:
            errors += 1
            continue
        candidates = {
            line.split("\x00", 1)[0]
            for line in reflog.stdout.splitlines()
            if "\x00" in line and creation.match(line.split("\x00", 1)[1])
        }
        if not candidates:
            continue
        shown = _git(
            "show",
            "-s",
            "--format=%H%x00%cI",
            *sorted(candidates),
            cwd=root,
        )
        if shown.returncode != 0:
            errors += 1
            continue
        for line in shown.stdout.splitlines():
            fields = line.split("\x00")
            if len(fields) != 2:
                continue
            sha, committed_at = fields
            day = _day(committed_at, context.timezone)
            if context.includes(day):
                unique[sha] = day
    counts: dict[date, int] = {}
    for day in unique.values():
        counts[day] = counts.get(day, 0) + 1
    status = "partial" if errors else "full"
    detail = (
        f"{len(common_roots)} unique Git repositories across "
        f"{len(context.code_roots)} roots"
    )
    if errors:
        detail += f"; {errors} repositories unreadable"
    return CommitResult(counts, Coverage(harness, True, status, detail))


COLLECTORS: tuple[Callable[[CollectorContext], HarnessResult], ...] = (
    collect_codex,
    collect_claude,
    collect_cursor_gui,
    collect_cursor_cli,
    collect_kilo,
    collect_roo,
    collect_cline,
    collect_github_copilot,
    collect_antigravity,
    collect_hermes,
    collect_pi,
    collect_omp,
    collect_prime,
    collect_opencode,
    collect_droid,
    collect_gemini,
    collect_qwen,
    collect_amp,
    collect_kimi,
    collect_grok,
)


def _cloudroom_harness_name(provider_id: Any) -> str | None:
    if not isinstance(provider_id, str):
        return None
    key = provider_id.strip()
    if not key:
        return None
    mapped = CLOUDROOM_PROVIDER_HARNESS.get(key)
    if mapped is not None:
        return mapped
    return key.removeprefix("acp-").replace("-", " ").title()


def collect_cloudroom_cloud(
    context: CollectorContext,
) -> tuple[dict[str, HarnessResult], Coverage]:
    """Read Cloudroom cloud-thread sessions and prompts without loading prompt text."""
    harness_name = "Cloudroom cloud"
    root = context.home / ".gui-cloudroom"
    try:
        root.stat()
    except FileNotFoundError:
        return {}, Coverage(harness_name, False, "absent", "Cloudroom profile is absent")
    except OSError:
        return {}, Coverage(harness_name, True, "unavailable", "Cloudroom profile is unreadable")

    try:
        local_host = (root / "host-id").read_text(encoding="utf-8").strip()
        if not local_host:
            return {}, Coverage(harness_name, True, "unavailable", "Cloudroom local machine identity is missing")
        db_path = cloudroom_db_path(root)
        if not db_path.is_file():
            return {}, Coverage(harness_name, True, "unavailable", "Cloudroom registry is missing")

        inode, size, mtime_ns = sqlite_file_signature(db_path)
        start_iso = context.start.isoformat()
        state_key = f"cloudroom_cloud:{db_path.resolve()}"
        prev = (
            context.database.get_scan_state(state_key)
            if (context.incremental and context.signer is not None)
            else None
        )
        if (
            prev is not None
            and (int(prev["inode"]), int(prev["size"]), int(prev["mtime_ns"])) == (inode, size, mtime_ns)
            and prev["status"] == "full"
            and prev["covered_start"]
            and start_iso >= str(prev["covered_start"])
        ):
            return {}, Coverage(harness_name, True, "full", str(prev["detail"]))

        first = int(datetime.combine(context.start, time.min, context.timezone).timestamp() * 1000)
        last = int(
            datetime.combine(context.end + timedelta(days=1), time.min, context.timezone).timestamp()
            * 1000
        )
        results: dict[str, HarnessResult] = {}
        copies_by_harness: dict[str, _PromptCopies] = {}
        seen_requests: set[str] = set()
        total_sessions = 0
        total_prompts = 0

        # Do not use immutable=1: the GUI can be writing to the WAL while we scan.
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            connection.row_factory = sqlite3.Row
            tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if not {"events", "threads"} <= tables:
                return {}, Coverage(harness_name, True, "error", "Cloudroom registry schema is incomplete")
            max_rowid = int(connection.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0])
            incremental = bool(
                prev is not None
                and int(prev["inode"]) == inode
                and int(prev["cursor_rowid"]) > 0
                and max_rowid > int(prev["cursor_rowid"])
                and prev["status"] == "full"
                and prev["covered_start"]
                and start_iso >= str(prev["covered_start"])
            )
            has_cloudroom_threads = "cloudroom_threads" in tables
            has_envs = "environments" in tables
            has_hosts = "hosts" in tables
            thread_cols = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(threads)")
            }
            event_cols = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(events)")
            }
            target_expr = "t.execution_target" if "execution_target" in thread_cols else "NULL"
            forked_expr = "t.source_thread_id IS NOT NULL" if "source_thread_id" in thread_cols else "0"
            provider_expr = "t.provider_id" if "provider_id" in thread_cols else "NULL"
            native_expr = "ct.native_id" if has_cloudroom_threads else "NULL"
            provider_thread_expr = "e.provider_thread_id" if "provider_thread_id" in event_cols else "NULL"
            host_expr = "env.host_id" if has_envs else "NULL"
            registered_expr = "h.id" if (has_envs and has_hosts) else "NULL"
            ct_join = "LEFT JOIN cloudroom_threads ct ON ct.thread_id = t.id" if has_cloudroom_threads else ""
            env_join = (
                "LEFT JOIN environments env ON env.id = COALESCE(e.environment_id, t.environment_id)"
                if has_envs
                else ""
            )
            host_join = "LEFT JOIN hosts h ON h.id = env.host_id" if (has_envs and has_hosts) else ""
            rowid_filter = "e.rowid > ? AND " if incremental else ""
            params: tuple[int, ...] = (
                (int(prev["cursor_rowid"]), first, last) if incremental and prev is not None else (first, last)
            )

            rows = connection.execute(
                f"""
                SELECT e.id AS event_id, e.created_at, t.created_at AS thread_created_at,
                    {forked_expr} AS forked,
                    {target_expr} AS target,
                    {host_expr} AS host_id,
                    {registered_expr} AS registered_host,
                    t.id AS thread_id,
                    {provider_expr} AS provider_id,
                    {native_expr} AS native_id,
                    {provider_thread_expr} AS provider_thread_id,
                    json_extract(e.data, '$.requestId') AS request_id,
                    json_extract(e.data, '$.initiator') AS initiator,
                    json_extract(e.data, '$.direction') AS direction,
                    (json_extract(e.data, '$.retryOfRequestId') IS NOT NULL
                     OR json_extract(e.data, '$.retryAttempt') IS NOT NULL
                     OR json_extract(e.data, '$.continuationOfRequestId') IS NOT NULL) AS retry,
                    CASE WHEN json_type(e.data, '$.inputGroups') = 'array' THEN
                        (SELECT count(*) FROM json_each(e.data, '$.inputGroups') g
                         WHERE EXISTS (SELECT 1 FROM json_each(g.value) p WHERE {_CLOUDROOM_INSTRUCTION_INPUT}))
                    ELSE EXISTS (SELECT 1 FROM json_each(e.data, '$.input') p WHERE {_CLOUDROOM_INSTRUCTION_INPUT})
                    END AS message_count
                FROM events e
                LEFT JOIN threads t ON t.id = e.thread_id
                {ct_join}
                {env_join}
                {host_join}
                WHERE {rowid_filter}e.type = 'client/turn/requested'
                    AND e.created_at >= ? AND e.created_at < ?
                ORDER BY e.created_at, t.created_at
                """,
                params,
            )
            for row in rows:
                if row["initiator"] not in {"user", "agent", "system"} or row["direction"] != "outbound":
                    continue
                if row["retry"]:
                    continue
                thread_created = row["thread_created_at"]
                inherited = bool(
                    row["forked"]
                    and thread_created is not None
                    and thread_created > row["created_at"]
                )
                if inherited:
                    continue
                is_cloud = row["target"] == "cloud" or (
                    row["host_id"] is not None
                    and row["host_id"] != local_host
                    and row["registered_host"] is not None
                )
                if not is_cloud:
                    continue
                message_count = int(row["message_count"] or 0)
                if message_count <= 0:
                    continue
                harness = _cloudroom_harness_name(row["provider_id"])
                if harness is None:
                    continue
                day = _day(row["created_at"], context.timezone)
                if not context.includes(day):
                    continue
                request_id = str(row["request_id"] or "").strip() or f"event-{row['event_id']}"
                if request_id in seen_requests:
                    continue
                seen_requests.add(request_id)
                session_id = (
                    str(row["native_id"] or "").strip()
                    or str(row["provider_thread_id"] or "").strip()
                    or str(row["thread_id"] or "").strip()
                )
                if not session_id:
                    continue
                target_result = results.get(harness)
                if target_result is None:
                    target_result = _result(harness, context)
                    results[harness] = target_result
                    copies_by_harness[harness] = _PromptCopies()
                target_result.add_session(day, session_id)
                copies = copies_by_harness[harness]
                for index in range(message_count):
                    _record_prompt(
                        target_result,
                        copies,
                        day,
                        f"cloudroom:{request_id}:{index}",
                        row["created_at"],
                        session_id=session_id,
                        role=str(row["initiator"]),
                    )
                total_prompts += message_count
        total_sessions = sum(len(ids) for item in results.values() for ids in item.session_ids.values())
        detail = (
            f"{total_sessions} new cloud session-days; {total_prompts} prompts (incremental)"
            if incremental
            else f"{total_sessions} cloud session-days; {total_prompts} prompts"
        )
        if context.incremental and context.signer is not None:
            covered = (
                str(prev["covered_start"])
                if incremental and prev is not None
                else (
                    min(start_iso, str(prev["covered_start"]))
                    if (prev is not None and prev["covered_start"] and int(prev["inode"]) == inode and max_rowid >= int(prev["cursor_rowid"]))
                    else start_iso
                )
            )
            context.pending_states.append(
                (state_key, inode, size, mtime_ns, max_rowid, covered, "full", detail, context.end.isoformat())
            )
        return results, Coverage(
            harness_name,
            True,
            "full",
            detail,
        )
    except (OSError, UnicodeError):
        return {}, Coverage(harness_name, True, "unavailable", "Cloudroom profile or host identity is unreadable")
    except (sqlite3.DatabaseError, ValueError, OverflowError, TypeError):
        return {}, Coverage(harness_name, True, "error", "Cloudroom cloud registry could not be read")


def _merge_harness_result(target: HarnessResult, source: HarnessResult) -> None:
    for day, session_ids in source.session_ids.items():
        target.session_ids[day].update(session_ids)
    if target.signer is None:
        for day, count in source.prompts.items():
            target.prompts[day] += count
    else:
        for day, fingerprints in source.prompt_fingerprints.items():
            existing = target.prompt_fingerprints[day]
            before = len(existing)
            existing.update(fingerprints)
            target.prompts[day] += len(existing) - before
    target.ambiguous_prompts += source.ambiguous_prompts


def collect_all(context: CollectorContext) -> Collection:
    if context.skip_commits:
        commits = CommitResult(
            {},
            Coverage("Git", False, "absent", "commit collection is Mac-only"),
        )
    else:
        commits = collect_commits(context)
    results: list[HarnessResult] = []
    by_harness: dict[str, HarnessResult] = {}
    for collector in COLLECTORS:
        try:
            result = collector(context)
        except Exception:
            name = getattr(collector, "__name__", "unknown").removeprefix("collect_")
            result = _result(name, context)
            result.coverage = Coverage(name, True, "error", "collector failed")
        if (
            result.ambiguous_prompts
            and result.coverage is not None
            and result.coverage.status == "full"
        ):
            extra = "ambiguous prompts excluded"
            detail = (
                f"{result.coverage.detail}; {extra}"
                if result.coverage.detail
                else extra
            )
            result.coverage = Coverage(
                result.coverage.harness,
                result.coverage.installed,
                "partial",
                detail,
            )
        results.append(result)
        by_harness[result.harness] = result

    if context.machine == "mac":
        cloud_results, cloud_coverage = collect_cloudroom_cloud(context)
        for harness, cloud_result in cloud_results.items():
            cloud_sessions = sum(len(ids) for ids in cloud_result.session_ids.values())
            existing = by_harness.get(harness)
            if existing is None:
                cloud_result.coverage = Coverage(
                    harness, True, "full", f"{cloud_sessions} Cloudroom cloud session-days"
                )
                results.append(cloud_result)
                by_harness[harness] = cloud_result
            else:
                _merge_harness_result(existing, cloud_result)
                if cloud_sessions and existing.coverage is not None:
                    if existing.coverage.status == "absent":
                        existing.coverage = Coverage(
                            harness,
                            True,
                            "full",
                            f"{cloud_sessions} Cloudroom cloud session-days",
                        )
                    else:
                        extra = f"{cloud_sessions} Cloudroom cloud session-days"
                        detail = (
                            f"{existing.coverage.detail}; {extra}"
                            if existing.coverage.detail
                            else extra
                        )
                        existing.coverage = Coverage(
                            existing.coverage.harness,
                            True,
                            existing.coverage.status,
                            detail,
                        )
        if cloud_coverage.status in {"unavailable", "error"}:
            error_result = _result(cloud_coverage.harness, context)
            error_result.coverage = cloud_coverage
            results.append(error_result)

    return Collection(context.start, context.end, commits, tuple(results))
