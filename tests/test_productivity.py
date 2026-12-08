from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import date, datetime
from email import message_from_bytes
import unittest
from unittest import mock
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parents[1]
PRODUCTIVITY_ROOT = REPO_ROOT
sys.path.insert(0, str(PRODUCTIVITY_ROOT))

from agentic_productivity import cli  # noqa: E402
from agentic_productivity.collectors import (  # noqa: E402
    CollectorContext,
    _collect_pi_family,
    _readonly_sqlite,
    collect_all,
    collect_amp,
    collect_antigravity,
    collect_claude,
    collect_codex,
    collect_commits,
    collect_cursor_cli,
    collect_cursor_gui,
    collect_cline,
    collect_droid,
    collect_gemini,
    collect_github_copilot,
    collect_grok,
    collect_hermes,
    collect_kilo,
    collect_kimi,
    collect_omp,
    collect_opencode,
    collect_pi,
    collect_qwen,
    detect_code_roots,
)
from agentic_productivity.database import Database  # noqa: E402
from agentic_productivity.fingerprints import FingerprintSigner  # noqa: E402
from agentic_productivity.model import (  # noqa: E402
    Collection,
    CommitResult,
    Coverage,
    HarnessResult,
)
from agentic_productivity.reporting import (  # noqa: E402
    CHART_HEIGHT,
    CHART_WIDTH,
    DEFAULT_REPORT_DAYS,
    MOCK_PNG,
    HARNESS_COLORS,
    TREND_COLOR,
    _harness_config,
    _linear_trend,
    build_report,
    mock_delivery,
    post_discord,
    render_chart,
)


DAY = date(2026, 8, 7)
STAMP = "2026-08-07T12:00:00Z"
TEST_ZONE = ZoneInfo("Europe/Warsaw")


def protobuf_varint(value: int) -> bytes:
    output = bytearray()
    while value >= 0x80:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)
    return bytes(output)


def protobuf_bytes(field_number: int, value: bytes) -> bytes:
    return protobuf_varint((field_number << 3) | 2) + protobuf_varint(len(value)) + value


def protobuf_uint(field_number: int, value: int) -> bytes:
    return protobuf_varint(field_number << 3) + protobuf_varint(value)


class ProductivityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "home"
        self.code = self.home / "code"
        self.code.mkdir(parents=True)
        self.database = Database(self.root / "state/metrics.sqlite3")
        self.context = CollectorContext(
            home=self.home,
            code_roots=(self.code,),
            start=DAY,
            end=DAY,
            database=self.database,
            now=datetime(2026, 8, 8, 8, 0, tzinfo=TEST_ZONE),
            timezone=TEST_ZONE,
        )

    def write_jsonl(self, path: Path, rows: list[dict[str, object]]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        timestamp = datetime(2026, 8, 8, 0, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(path, (timestamp, timestamp))

    def create_git_commit(
        self,
        repo: Path,
        filename: str,
        *,
        email: str | None = "local@example.test",
        author_email: str | None = None,
    ) -> None:
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        if email is not None:
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Local"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "config", "user.email", email],
                check=True,
            )
        (repo / filename).write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", filename], check=True)
        environment = self.git_date_environment()
        if author_email is not None:
            environment["GIT_AUTHOR_NAME"] = "Local"
            environment["GIT_COMMITTER_NAME"] = "Local"
            environment["GIT_AUTHOR_EMAIL"] = author_email
            environment["GIT_COMMITTER_EMAIL"] = author_email
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", "local"],
            check=True,
            env=environment,
        )

    def git_date_environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment["GIT_AUTHOR_DATE"] = "2026-08-07T12:00:00+02:00"
        environment["GIT_COMMITTER_DATE"] = "2026-08-07T12:00:00+02:00"
        return environment

    def commit_in_repo(self, repo: Path, filename: str) -> None:
        (repo / filename).write_text("more\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", filename], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "-m", filename],
            check=True,
            env=self.git_date_environment(),
        )

    def current_branch(self, repo: Path) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()

    def test_collector_uses_the_selected_local_calendar_day(self) -> None:
        path = self.home / ".codex/sessions/2026/08/07/session.jsonl"
        self.write_jsonl(
            path,
            [
                {
                    "type": "response_item",
                    "timestamp": "2026-08-07T12:30:00Z",
                    "payload": {"type": "message", "role": "user", "content": []},
                }
            ],
        )
        los_angeles = replace(
            self.context,
            start=date(2026, 8, 7),
            end=date(2026, 8, 7),
            timezone=ZoneInfo("America/Los_Angeles"),
        )
        auckland = replace(
            self.context,
            start=date(2026, 8, 8),
            end=date(2026, 8, 8),
            timezone=ZoneInfo("Pacific/Auckland"),
        )

        self.assertEqual(collect_codex(los_angeles).session_counts()[date(2026, 8, 7)], 1)
        self.assertEqual(collect_codex(auckland).session_counts()[date(2026, 8, 8)], 1)

    def test_codex_counts_instruction_roles_once_and_excludes_duplicate_event(self) -> None:
        path = self.home / ".codex/sessions/2026/08/07/session.jsonl"
        self.write_jsonl(
            path,
            [
                {"type": "session_meta", "timestamp": STAMP, "payload": {"id": "s1"}},
                {
                    "type": "response_item",
                    "timestamp": STAMP,
                    "payload": {"type": "message", "role": "developer", "content": []},
                },
                {
                    "type": "response_item",
                    "timestamp": STAMP,
                    "payload": {"type": "message", "role": "user", "content": []},
                },
                {"type": "event_msg", "timestamp": STAMP, "payload": {"type": "user_message"}},
                {
                    "type": "response_item",
                    "timestamp": STAMP,
                    "payload": {"type": "message", "role": "assistant", "content": []},
                },
            ],
        )
        archived = self.home / ".codex/archived_sessions/session.jsonl"
        archived.parent.mkdir(parents=True)
        archived.write_bytes(path.read_bytes())
        timestamp = datetime(2026, 8, 8, 0, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(archived, (timestamp, timestamp))

        result = collect_codex(self.context)

        self.assertEqual(result.session_counts()[DAY], 1)
        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")

    def test_claude_counts_parent_and_subagent_and_excludes_tool_results(self) -> None:
        main = self.home / ".claude/projects/project/parent.jsonl"
        subagent = self.home / ".claude/projects/project/parent/subagents/agent-child.jsonl"
        user = {
            "type": "user",
            "sessionId": "parent",
            "timestamp": STAMP,
            "message": {"role": "user", "content": "instruction"},
        }
        self.write_jsonl(main, [user])
        self.write_jsonl(
            subagent,
            [
                {**user, "agentId": "child", "message": {"role": "user", "content": "delegated"}},
                {
                    "type": "user",
                    "sessionId": "parent",
                    "agentId": "child",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": [{"type": "tool_result"}]},
                },
            ],
        )

        result = collect_claude(self.context)

        self.assertEqual(result.session_counts()[DAY], 2)
        self.assertEqual(result.prompts[DAY], 2)

    def test_pi_family_and_droid_filter_non_instruction_messages(self) -> None:
        pi = self.home / ".pi/agent/sessions/project/session.jsonl"
        self.write_jsonl(
            pi,
            [
                {"type": "session", "id": "pi-1", "timestamp": STAMP},
                {
                    "type": "message",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
                },
                {
                    "type": "message",
                    "timestamp": STAMP,
                    "message": {"role": "toolResult", "content": [{"type": "text", "text": "done"}]},
                },
            ],
        )
        droid = self.home / ".factory/sessions/project/droid.jsonl"
        self.write_jsonl(
            droid,
            [
                {"type": "session_start", "id": "d1"},
                {
                    "type": "message",
                    "id": "context-u1",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": [{"type": "text", "text": "duplicate"}]},
                },
                {
                    "type": "message",
                    "id": "u1",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": [{"type": "text", "text": "prompt"}]},
                },
                {
                    "type": "message",
                    "id": "tool",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": [{"type": "tool_result"}]},
                },
            ],
        )

        pi_result = _collect_pi_family(
            self.context,
            harness="Pi Agent",
            roots=(self.home / ".pi/agent/sessions",),
            command="definitely-not-installed",
        )
        droid_result = collect_droid(self.context)

        self.assertEqual(pi_result.prompts[DAY], 1)
        self.assertEqual(droid_result.prompts[DAY], 1)
        self.assertEqual(droid_result.session_counts()[DAY], 1)

    def test_bb_pi_prompts_reach_cli_report_once_under_pi_not_codex(self) -> None:
        parent = {"type": "session", "id": "private-parent", "timestamp": STAMP}
        prompt = {
            "type": "message", "id": "private-prompt", "timestamp": STAMP,
            "message": {"role": "user", "content": "private instruction"},
        }
        self.write_jsonl(self.home / ".pi/agent/sessions/project/parent.jsonl", [parent, prompt])
        self.write_jsonl(self.home / ".codex/sessions/real-codex.jsonl", [
            {"type": "session_meta", "payload": {"id": "real-codex"}},
            {"type": "response_item", "timestamp": "2026-08-07T22:30:00Z",
             "payload": {"type": "message", "role": "user", "content": "codex instruction"}},
        ])
        for custom in (False, True):
            with self.subTest(custom_bb_directory=custom):
                bb = self.home / ("custom-bb" if custom else ".bb")
                if custom:
                    # The cloud can have BB sessions without native Pi session files.
                    (self.home / ".pi/agent/sessions/project/parent.jsonl").unlink()
                    for path in (self.home / ".bb/pi-bridge-sessions").rglob("*.jsonl"):
                        path.unlink()
                self.write_jsonl(bb / "pi-bridge-sessions/thread/parent.jsonl", [parent, prompt])
                self.write_jsonl(bb / "pi-bridge-sessions/thread/fork.jsonl", [
                    {**parent, "id": "private-fork", "parentSession": "private-parent"},
                    {"type": "model_change", "provider": "openai-codex", "timestamp": STAMP},
                    {**prompt, "timestamp": "2026-08-07T12:00:00+00:00"},
                    {**prompt, "id": "private-followup", "timestamp": "2026-08-07T13:00:00Z"},
                    {**prompt, "id": "private-next-day", "timestamp": "2026-08-07T22:30:00Z"},
                    {"type": "message", "timestamp": STAMP,
                     "message": {"role": "assistant", "content": "not an instruction"}},
                    {"type": "message", "timestamp": STAMP,
                     "message": {"role": "toolResult", "content": "not an instruction"}},
                ])
                state = self.root / f"cli-state-{custom}"
                environment = os.environ.copy()
                environment.pop("BB_DATA_DIR", None)
                environment.update({
                    "CORRAL_PRODUCTIVITY_HOME": str(self.home),
                    "CORRAL_PRODUCTIVITY_STATE_DIR": str(state),
                    "CORRAL_PRODUCTIVITY_CODE_ROOT": str(self.code),
                    "CORRAL_PRODUCTIVITY_MACHINE": "mac",
                    "TZ": "Europe/Warsaw",
                })
                if custom:
                    environment["BB_DATA_DIR"] = str(bb)
                for _ in range(2):
                    run = subprocess.run(
                        [str(PRODUCTIVITY_ROOT / "bin/agentic-productivity"),
                         "mock", "--date", "2026-08-08", "--days", "2", "--json"],
                        env=environment, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                    body = json.loads(run.stdout)
                    self.assertEqual(body["status"], "mock-delivered")
                    self.assertFalse(body["network"])
                    self.assertEqual(body["totals"]["prompts"], 2)
                    self.assertEqual(body["totals"]["sessions"], 2)
                database = Database(state / "metrics.sqlite3")
                rows = {(r["day"], r["metric"], r["harness"]): r["count"]
                        for r in database.series(DAY, date(2026, 8, 8))}
                self.assertEqual(rows[("2026-08-07", "prompts", "Pi Agent")], 2)
                self.assertEqual(rows[("2026-08-07", "sessions", "Pi Agent")], 2)
                self.assertEqual(rows[("2026-08-08", "prompts", "Pi Agent")], 1)
                self.assertEqual(rows[("2026-08-08", "prompts", "Codex")], 1)
                report = build_report(database, date(2026, 8, 8), days=2)
                series = {d["label"].split("  ")[0]: d["data"] for d in report.charts[2].config["data"]["datasets"]}
                self.assertEqual(series["Pi Agent"], [2, 1])
                with database.connect() as connection:
                    dumped = "\n".join(connection.iterdump())
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)
                self.assertNotIn("private-", dumped)
                self.assertNotIn("private instruction", dumped)
                self.assertNotIn(str(bb), dumped)

    def test_pi_coverage_preserves_good_prompts_when_sources_are_unreadable(self) -> None:
        good = self.home / ".pi/agent/sessions/good.jsonl"
        bridge = self.home / ".bb/pi-bridge-sessions"
        broken = bridge / "broken.jsonl"
        rows = [
            {"type": "session", "id": "good", "timestamp": STAMP},
            {"type": "message", "id": "prompt", "timestamp": STAMP,
             "message": {"role": "user", "content": "instruction"}},
        ]
        self.write_jsonl(good, rows)
        self.write_jsonl(broken, rows)
        real_scandir, real_open = os.scandir, Path.open

        def denied_scan(path):
            if Path(path) == bridge:
                raise PermissionError("private path must not enter coverage")
            return real_scandir(path)

        def denied_open(path, *args, **kwargs):
            if path == broken:
                raise PermissionError("private path must not enter coverage")
            return real_open(path, *args, **kwargs)

        for failure in ("directory", "file", "json", "shape", "role", "timestamp", "encoding"):
            with self.subTest(failure=failure):
                self.write_jsonl(broken, rows)
                if failure == "json":
                    broken.write_text('{"unfinished":')
                elif failure == "shape":
                    broken.write_text('["not a session entry"]\n')
                elif failure == "role":
                    self.write_jsonl(broken, [{**rows[1], "message": {"role": []}}])
                elif failure == "timestamp":
                    self.write_jsonl(broken, [{**rows[1], "timestamp": "invalid"}])
                elif failure == "encoding":
                    broken.write_bytes(b'\xff\n')
                with (
                    mock.patch.dict(os.environ, {"BB_DATA_DIR": str(self.home / ".bb")}),
                    mock.patch("os.scandir", side_effect=denied_scan if failure == "directory" else real_scandir),
                    mock.patch.object(Path, "open", denied_open if failure == "file" else real_open),
                ):
                    result = collect_pi(self.context)
                self.assertEqual(result.prompts[DAY], 1)
                self.assertEqual(result.coverage.status, "partial")
                self.assertNotIn("private path", result.coverage.detail)
                self.assertNotIn(str(self.home), result.coverage.detail)
        broken.unlink()
        with mock.patch.dict(os.environ, {"BB_DATA_DIR": str(self.home / ".bb")}):
            self.assertEqual(collect_pi(self.context).coverage.status, "full")

    def _omp_title_slot(self, title: str = "draft") -> str:
        slot = {
            "type": "title",
            "v": 1,
            "title": title,
            "updatedAt": STAMP,
            "pad": "",
        }
        def encoded(pad: str) -> bytes:
            slot["pad"] = pad
            return (json.dumps(slot, separators=(",", ":")) + "\n").encode()

        pad = " " * (256 - len(encoded("")))
        line = encoded(pad).decode()
        self.assertEqual(len(line.encode()), 256)
        return line

    def test_omp_counts_children_and_skips_empty_drafts(self) -> None:
        root = self.home / ".omp/agent/sessions/project"
        parent = root / "2026-08-07_parent.jsonl"
        child = root / "2026-08-07_parent" / "task1.jsonl"
        draft = root / "2026-08-07_draft.jsonl"
        user = {
            "type": "message",
            "id": "user01ab",
            "timestamp": STAMP,
            "message": {"role": "user", "content": [{"type": "text", "text": "go"}]},
        }
        parent.parent.mkdir(parents=True)
        parent.write_text(
            self._omp_title_slot("parent")
            + json.dumps({"type": "session", "id": "parent-1", "timestamp": STAMP})
            + "\n"
            + json.dumps(user)
            + "\n",
            encoding="utf-8",
        )
        child.parent.mkdir(parents=True)
        child.write_text(
            json.dumps({"type": "session", "id": "child-1", "timestamp": STAMP})
            + "\n"
            + json.dumps(
                {
                    "type": "session_init",
                    "id": "init01ab",
                    "timestamp": STAMP,
                    "task": "review the importer",
                    "systemPrompt": "you are a reviewer",
                    "tools": ["read"],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        draft.write_text(
            self._omp_title_slot()
            + json.dumps({"type": "session", "id": "draft-1", "timestamp": STAMP})
            + "\n",
            encoding="utf-8",
        )
        stamp = datetime(2026, 8, 8, 0, 0, tzinfo=TEST_ZONE).timestamp()
        for path in (parent, child, draft):
            os.utime(path, (stamp, stamp))

        result = collect_omp(self.context)

        self.assertEqual(result.session_counts()[DAY], 2)
        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")

    def test_copied_prompts_count_once_across_files(self) -> None:
        copied = {
            "type": "message",
            "id": "user01ab",
            "timestamp": STAMP,
            "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        }
        follow = {
            "type": "message",
            "id": "user02cd",
            "timestamp": "2026-08-07T13:00:00Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "again"}]},
        }
        parent = self.home / ".pi/agent/sessions/project/01_parent.jsonl"
        forked = self.home / ".pi/agent/sessions/project/02_fork.jsonl"
        self.write_jsonl(
            parent,
            [
                {"type": "session", "id": "parent00", "timestamp": STAMP},
                copied,
            ],
        )
        self.write_jsonl(
            forked,
            [
                {
                    "type": "session",
                    "id": "fork0000",
                    "timestamp": STAMP,
                    "parentSession": "parent00",
                },
                copied,
                follow,
            ],
        )

        result = collect_pi(self.context)

        self.assertEqual(result.session_counts()[DAY], 2)
        self.assertEqual(result.prompts[DAY], 2)

    def test_kimi_counts_user_turns_dedupes_and_excludes_injections(self) -> None:
        main = (
            self.home
            / ".kimi-code/sessions/wd_project_ab12/session-uuid-1/agents/main/wire.jsonl"
        )
        subagent = (
            self.home
            / ".kimi-code/sessions/wd_project_ab12/session-uuid-1/agents/agent-0/wire.jsonl"
        )
        self.write_jsonl(
            main,
            [
                {"type": "metadata", "protocol_version": 1, "timestamp": STAMP},
                {
                    "type": "turn.prompt",
                    "timestamp": STAMP,
                    "origin": {"kind": "user"},
                    "prompt": "hello world",
                },
                {
                    "type": "context.append_message",
                    "timestamp": STAMP,
                    "role": "user",
                    "origin": {"kind": "user"},
                    "content": "hello world",
                },
                {
                    "type": "context.append_message",
                    "timestamp": STAMP,
                    "role": "user",
                    "origin": {"kind": "injection"},
                    "content": "permission reminder",
                },
                {
                    "type": "context.append_loop_event",
                    "timestamp": STAMP,
                    "event": {"type": "content.part", "part": {"type": "text"}},
                },
                {"type": "usage.record", "timestamp": STAMP, "usage": {"tokens": 5}},
            ],
        )
        self.write_jsonl(
            subagent,
            [
                {
                    "type": "turn.prompt",
                    "timestamp": STAMP,
                    "origin": {"kind": "user"},
                    "prompt": "delegated instruction",
                },
            ],
        )

        result = collect_kimi(self.context)

        self.assertEqual(result.session_counts()[DAY], 2)
        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")

    def test_grok_reads_native_logs_and_never_reads_community_database(self) -> None:
        database = self.home / ".grok/grok.db"
        database.parent.mkdir(parents=True)
        database.write_bytes(b"SQLite format 3\x00")
        community = collect_grok(self.context)
        self.assertEqual(community.coverage.status, "unavailable")

        session = self.home / ".grok/sessions/workdir/session-one"
        session.mkdir(parents=True)
        (session / "updates.jsonl").write_text(
            "".join(
                json.dumps(row) + "\n"
                for row in [
                    {"type": "session_metadata", "timestamp": STAMP},
                    {"role": "user", "content": "fix the bug", "timestamp": STAMP},
                    {
                        "type": "turn_completed",
                        "usage": {"tokens": 10},
                        "timestamp": STAMP,
                    },
                ]
            ),
            encoding="utf-8",
        )
        fallback = self.home / ".grok/sessions/workdir/session-two/chat_history.jsonl"
        fallback.parent.mkdir(parents=True)
        fallback.write_text(
            json.dumps(
                {
                    "role": "user",
                    "message": {"role": "user", "content": "second"},
                    "ts": STAMP,
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
        stamp = datetime(2026, 8, 7, 12, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(session / "updates.jsonl", (stamp, stamp))
        os.utime(fallback, (stamp, stamp))

        result = collect_grok(self.context)

        self.assertEqual(result.session_counts()[DAY], 2)
        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")

    def test_cursor_gui_uses_header_timestamps_without_reading_message_text(self) -> None:
        path = self.home / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
            connection.execute(
                "INSERT INTO cursorDiskKV VALUES(?, ?)",
                (
                    "composerData:composer-1",
                    json.dumps(
                        {
                            "fullConversationHeadersOnly": [
                                {"bubbleId": "u1", "type": 1, "createdAt": STAMP},
                                {"bubbleId": "a1", "type": 2, "createdAt": STAMP},
                            ]
                        }
                    ),
                ),
            )

        result = collect_cursor_gui(self.context)

        self.assertEqual(result.session_counts()[DAY], 1)
        self.assertEqual(result.prompts[DAY], 1)
        self.assertEqual(result.coverage.status, "full")

    def test_cursor_extension_harnesses_count_tasks_and_feedback(self) -> None:
        task = (
            self.home
            / "Library/Application Support/Cursor/User/globalStorage"
            / "kilocode.kilo-code/tasks/task-one"
        )
        task.mkdir(parents=True)
        (task / "api_conversation_history.json").write_text(
            json.dumps(
                [
                    {
                        "role": "user",
                        "ts": 1786104000000,
                        "content": [{"type": "text", "text": "<task>private</task>"}],
                    },
                    {
                        "role": "assistant",
                        "ts": 1786104060000,
                        "content": [{"type": "text", "text": "private response"}],
                    },
                    {
                        "role": "user",
                        "ts": 1786104120000,
                        "content": [{"type": "text", "text": "tool output only"}],
                    },
                ]
            ),
            encoding="utf-8",
        )
        (task / "ui_messages.json").write_text(
            json.dumps(
                [
                    {
                        "type": "say",
                        "say": "user_feedback",
                        "text": "private follow-up",
                        "ts": 1786104180000,
                    }
                ]
            ),
            encoding="utf-8",
        )
        for path in task.iterdir():
            timestamp = datetime(2026, 8, 7, 14, 0, tzinfo=TEST_ZONE).timestamp()
            os.utime(path, (timestamp, timestamp))
        extension = self.home / ".cursor/extensions/saoudrizwan.claude-dev-4.1.4"
        extension.mkdir(parents=True)

        kilo = collect_kilo(self.context)
        cline = collect_cline(self.context)

        self.assertEqual(kilo.session_counts()[DAY], 1)
        self.assertEqual(kilo.prompts[DAY], 2)
        self.assertEqual(kilo.coverage.status, "full")
        self.assertTrue(cline.coverage.installed)
        self.assertEqual(cline.coverage.status, "full")
        self.assertEqual(cline.session_counts(), {})

    def test_copilot_and_antigravity_native_registries(self) -> None:
        copilot_extension = self.home / ".vscode/extensions/github.copilot-chat-1.0.0"
        copilot_extension.mkdir(parents=True)
        chat = (
            self.home
            / "Library/Application Support/Code/User/workspaceStorage/work/chatSessions/chat.json"
        )
        chat.parent.mkdir(parents=True)
        chat.write_text(
            json.dumps(
                {
                    "sessionId": "copilot-one",
                    "creationDate": 1786104000000,
                    "lastMessageDate": 1786104060000,
                    "requests": [
                        {
                            "requestId": "request-one",
                            "timestamp": 1786104000000,
                            "message": {"text": "private instruction"},
                            "isSystemInitiated": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        timestamp = datetime(2026, 8, 7, 14, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(chat, (timestamp, timestamp))

        antigravity = (
            self.home
            / "Library/Application Support/Antigravity/User/globalStorage/state.vscdb"
        )
        antigravity.parent.mkdir(parents=True)
        instant = protobuf_uint(1, 1786104000) + protobuf_uint(2, 0)
        summary = protobuf_bytes(3, instant)
        entry = protobuf_bytes(1, b"trajectory-one") + protobuf_bytes(
            2, base64.b64encode(summary)
        )
        payload = protobuf_bytes(1, entry)
        with sqlite3.connect(antigravity) as connection:
            connection.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
            connection.execute(
                "INSERT INTO ItemTable VALUES(?, ?)",
                (
                    "antigravityUnifiedStateSync.trajectorySummaries",
                    base64.b64encode(payload).decode(),
                ),
            )

        copilot = collect_github_copilot(self.context)
        gravity = collect_antigravity(self.context)

        self.assertEqual(copilot.session_counts()[DAY], 1)
        self.assertEqual(copilot.prompts[DAY], 1)
        self.assertEqual(copilot.coverage.status, "full")
        self.assertEqual(gravity.session_counts()[DAY], 1)
        self.assertEqual(gravity.prompts, {})
        self.assertEqual(gravity.coverage.status, "partial")

    def test_cursor_cli_decodes_native_store_without_storing_text(self) -> None:
        directory = self.home / ".cursor/chats/workspace/session-1"
        directory.mkdir(parents=True)
        store = directory / "store.db"
        user_id = bytes.fromhex("11" * 32)
        turn_id = bytes.fromhex("22" * 32)
        system_id = bytes.fromhex("33" * 32)
        root_id = "44" * 32
        user_message = protobuf_bytes(1, b"private user instruction")
        agent_turn = protobuf_bytes(1, user_id)
        turn = protobuf_bytes(1, agent_turn)
        root = protobuf_bytes(1, system_id) + protobuf_bytes(8, turn_id)
        with sqlite3.connect(store) as connection:
            connection.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            connection.executemany(
                "INSERT INTO blobs VALUES(?, ?)",
                [
                    (user_id.hex(), user_message),
                    (turn_id.hex(), turn),
                    (
                        system_id.hex(),
                        json.dumps(
                            {"role": "system", "content": "private system instruction"}
                        ).encode(),
                    ),
                    (root_id, root),
                ],
            )
            connection.execute(
                "INSERT INTO meta VALUES('0', ?)",
                (json.dumps({"latestRootBlobId": root_id}).encode().hex(),),
            )
        (directory / "meta.json").write_text(
            json.dumps(
                {
                    "createdAtMs": 1786096800000,
                    "updatedAtMs": 1786096800000,
                    "title": "private",
                }
            ),
            encoding="utf-8",
        )
        timestamp = datetime(2026, 8, 7, 12, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(store, (timestamp, timestamp))

        result = collect_cursor_cli(self.context)

        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "partial")
        with self.database.connect() as connection:
            snapshot = connection.execute(
                "SELECT total, source_key FROM source_snapshots WHERE harness='Cursor CLI'"
            ).fetchone()
            daily = connection.execute(
                "SELECT count, source_key FROM source_daily_counts WHERE harness='Cursor CLI'"
            ).fetchone()
        self.assertEqual(snapshot["total"], 2)
        self.assertEqual(daily["count"], 2)
        self.assertNotIn("session-1", snapshot["source_key"])
        self.assertNotIn("private", str(snapshot) + str(daily))

    def test_cursor_cli_accumulates_post_baseline_prompt_deltas(self) -> None:
        directory = self.home / ".cursor/chats/workspace/session-old"
        directory.mkdir(parents=True)
        store = directory / "store.db"
        user_ids = [bytes.fromhex(value * 32) for value in ("11", "22", "33")]
        turn_ids = [bytes.fromhex(value * 32) for value in ("44", "55", "66")]
        root_id = "77" * 32
        with sqlite3.connect(store) as connection:
            connection.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            for user_id, turn_id in zip(user_ids, turn_ids, strict=True):
                connection.execute(
                    "INSERT INTO blobs VALUES(?, ?)",
                    (user_id.hex(), protobuf_bytes(1, b"private")),
                )
                connection.execute(
                    "INSERT INTO blobs VALUES(?, ?)",
                    (turn_id.hex(), protobuf_bytes(1, protobuf_bytes(1, user_id))),
                )
            connection.execute(
                "INSERT INTO blobs VALUES(?, ?)",
                (root_id, protobuf_bytes(8, turn_ids[0])),
            )
            connection.execute(
                "INSERT INTO meta VALUES('0', ?)",
                (json.dumps({"latestRootBlobId": root_id}).encode().hex(),),
            )
        (directory / "meta.json").write_text(
            json.dumps(
                {
                    "createdAtMs": 1783425600000,
                    "updatedAtMs": 1786104000000,
                }
            ),
            encoding="utf-8",
        )
        timestamp = datetime(2026, 8, 7, 14, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(store, (timestamp, timestamp))

        baseline = collect_cursor_cli(self.context)
        with sqlite3.connect(store) as connection:
            connection.execute(
                "UPDATE blobs SET data=? WHERE id=?",
                (protobuf_bytes(8, turn_ids[0]) + protobuf_bytes(8, turn_ids[1]), root_id),
            )
        second = collect_cursor_cli(self.context)
        with sqlite3.connect(store) as connection:
            connection.execute(
                "UPDATE blobs SET data=? WHERE id=?",
                (
                    protobuf_bytes(8, turn_ids[0])
                    + protobuf_bytes(8, turn_ids[1])
                    + protobuf_bytes(8, turn_ids[2]),
                    root_id,
                ),
            )
        third = collect_cursor_cli(self.context)

        self.assertEqual(baseline.prompts.get(DAY, 0), 0)
        self.assertEqual(second.prompts[DAY], 1)
        self.assertEqual(third.prompts[DAY], 2)

    def test_cursor_cli_counts_acp_sessions_from_separate_store(self) -> None:
        directory = self.home / ".cursor/acp-sessions/acp-session-1"
        directory.mkdir(parents=True)
        store = directory / "store.db"
        user_id = bytes.fromhex("aa" * 32)
        turn_id = bytes.fromhex("bb" * 32)
        root_id = "cc" * 32
        with sqlite3.connect(store) as connection:
            connection.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
            connection.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            connection.executemany(
                "INSERT INTO blobs VALUES(?, ?)",
                [
                    (user_id.hex(), protobuf_bytes(1, b"private acp instruction")),
                    (turn_id.hex(), protobuf_bytes(1, protobuf_bytes(1, user_id))),
                    (root_id, protobuf_bytes(8, turn_id)),
                ],
            )
            connection.execute(
                "INSERT INTO meta VALUES('0', ?)",
                (json.dumps({"latestRootBlobId": root_id}).encode().hex(),),
            )
        (directory / "meta.json").write_text(
            json.dumps({"schemaVersion": 1, "title": "private"}),
            encoding="utf-8",
        )
        timestamp = datetime(2026, 8, 7, 12, 0, tzinfo=TEST_ZONE).timestamp()
        os.utime(store, (timestamp, timestamp))

        result = collect_cursor_cli(self.context)

        self.assertEqual(result.session_counts()[DAY], 1)
        self.assertEqual(result.prompts[DAY], 1)
        self.assertIn("ACP", result.coverage.detail)
        with self.database.connect() as connection:
            snapshot = connection.execute(
                "SELECT total, source_key FROM source_snapshots WHERE harness='Cursor CLI'"
            ).fetchone()
        self.assertEqual(snapshot["total"], 1)
        self.assertNotIn("acp-session-1", snapshot["source_key"])
        self.assertNotIn("private", str(snapshot))

    def test_opencode_reads_sqlite_roles_without_storing_text(self) -> None:
        path = self.home / ".local/share/opencode/opencode.db"
        path.parent.mkdir(parents=True)
        with sqlite3.connect(path) as connection:
            connection.execute(
                """
                CREATE TABLE session (
                    id TEXT PRIMARY KEY,
                    time_created INTEGER,
                    time_updated INTEGER,
                    title TEXT,
                    directory TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE message (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    time_created INTEGER,
                    time_updated INTEGER,
                    data TEXT
                )
                """
            )
            connection.execute(
                "INSERT INTO session VALUES(?, ?, ?, ?, ?)",
                ("ses_test1", 1786104000000, 1786104060000, "private title", "/secret/path"),
            )
            connection.executemany(
                "INSERT INTO message VALUES(?, ?, ?, ?, ?)",
                [
                    (
                        "msg-user",
                        "ses_test1",
                        1786104000000,
                        1786104000000,
                        json.dumps({"role": "user", "time": {"created": 1786104000000}}),
                    ),
                    (
                        "msg-assistant",
                        "ses_test1",
                        1786104060000,
                        1786104060000,
                        json.dumps({"role": "assistant", "time": {"created": 1786104060000}}),
                    ),
                    (
                        "msg-system",
                        "ses_test1",
                        1786104120000,
                        1786104120000,
                        json.dumps({"role": "system", "time": {"created": 1786104120000}}),
                    ),
                ],
            )

        result = collect_opencode(self.context)

        self.assertEqual(result.session_counts()[DAY], 1)
        self.assertEqual(result.prompts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")
        self.assertNotIn("private", result.coverage.detail)
        self.assertNotIn("ses_test1", result.coverage.detail)

    def test_hermes_opencode_gemini_and_amp_native_stores(self) -> None:
        hermes = self.home / ".hermes/state.db"
        hermes.parent.mkdir(parents=True)
        with sqlite3.connect(hermes) as connection:
            hermes_time = datetime.fromisoformat(STAMP.replace("Z", "+00:00")).timestamp()
            connection.execute(
                "CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL, system_prompt TEXT)"
            )
            connection.execute(
                "CREATE TABLE messages (session_id TEXT, role TEXT, timestamp REAL)"
            )
            # The cron session is a scheduled job, not agent work: it never counts.
            connection.executemany(
                "INSERT INTO sessions VALUES(?, ?, ?, ?)",
                [
                    ("h1", "cli", hermes_time, "private system instruction"),
                    ("h2", "cron", hermes_time, "private system instruction"),
                ],
            )
            connection.executemany(
                "INSERT INTO messages VALUES(?, ?, ?)",
                [
                    ("h1", "user", hermes_time),
                    ("h1", "assistant", hermes_time),
                    ("h2", "user", hermes_time),
                ],
            )
        open_message = self.home / ".local/share/opencode/storage/message/s1/m1.json"
        open_message.parent.mkdir(parents=True)
        open_message.write_text(
            json.dumps(
                {
                    "sessionID": "s1",
                    "role": "user",
                    "time": {"created": 1786104000000},
                }
            ),
            encoding="utf-8",
        )
        gemini = self.home / ".gemini/tmp/project/chats/session-one.json"
        gemini.parent.mkdir(parents=True)
        gemini.write_text(
            json.dumps(
                {
                    "sessionId": "g1",
                    "messages": [{"type": "user", "timestamp": STAMP, "content": "go"}],
                }
            ),
            encoding="utf-8",
        )
        qwen = self.home / ".qwen/tmp/project/chats/session-one.json"
        qwen.parent.mkdir(parents=True)
        qwen.write_text(
            json.dumps(
                {
                    "sessionId": "q1",
                    "messages": [{"type": "developer", "timestamp": STAMP, "content": "go"}],
                }
            ),
            encoding="utf-8",
        )
        for path in (open_message, gemini, qwen):
            timestamp = datetime(2026, 8, 7, 13, 0, tzinfo=TEST_ZONE).timestamp()
            os.utime(path, (timestamp, timestamp))
        amp = self.home / ".amp/bin/amp"
        amp.parent.mkdir(parents=True, exist_ok=True)
        amp.write_text(
            """#!/bin/sh
case "$*" in
  *"threads list"*)
    printf '%s\\n' 'Title  Last Updated  Visibility  Messages  Thread ID'
    printf '%s\\n' 'Private  now  private  2  T-test'
    ;;
  *"threads export T-test"*)
    printf '%s\\n' '{"id":"T-test","created":1786104000000,"updatedAt":"2026-08-07T14:00:00Z","messages":[{"messageId":"one","role":"user","content":[{"type":"text","text":"private"}],"meta":{"sentAt":1786104000000}},{"messageId":"two","role":"developer","content":"private","meta":{"sentAt":1786107600000}}]}'
    ;;
  *) exit 2 ;;
esac
""",
            encoding="utf-8",
        )
        amp.chmod(0o700)
        login = self.home / ".local/share/amp/session.json"
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_text("{}\n", encoding="utf-8")
        amp_result = collect_amp(self.context)

        hermes_result = collect_hermes(self.context)
        self.assertEqual(hermes_result.session_counts()[DAY], 1)
        self.assertEqual(hermes_result.prompts[DAY], 2)
        self.assertEqual(collect_opencode(self.context).prompts[DAY], 1)
        self.assertEqual(collect_gemini(self.context).prompts[DAY], 1)
        self.assertEqual(collect_qwen(self.context).prompts[DAY], 1)
        self.assertEqual(amp_result.session_counts()[DAY], 1)
        self.assertEqual(amp_result.prompts[DAY], 2)
        self.assertEqual(amp_result.coverage.status, "full")

    def test_amp_does_not_run_cli_without_local_login(self) -> None:
        marker = self.root / "amp-ran"
        amp = self.home / ".amp/bin/amp"
        amp.parent.mkdir(parents=True)
        amp.write_text(
            f"#!/bin/sh\nprintf ran > '{marker}'\nexit 0\n",
            encoding="utf-8",
        )
        amp.chmod(0o700)

        result = collect_amp(self.context)

        self.assertEqual(result.coverage.status, "unavailable")
        self.assertFalse(marker.exists())
        self.assertEqual(result.session_counts(), {})

    def test_git_roots_are_redetected_stored_and_counted_across_locations(self) -> None:
        projects = self.home / "Projects"
        development = self.home / "dev"
        self.create_git_commit(projects / "first", "first.txt")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CORRAL_PRODUCTIVITY_CODE_ROOT", None)
            first_roots = cli._code_roots(
                self.database, self.home, self.context.now, refresh=True
            )
            self.create_git_commit(development / "second", "second.txt")
            roots = cli._code_roots(
                self.database, self.home, self.context.now, refresh=True
            )

        self.assertEqual(first_roots, (projects.resolve(),))
        self.assertEqual(set(roots), {projects.resolve(), development.resolve()})
        self.assertEqual(
            set(self.database.code_roots()),
            {projects.resolve(), development.resolve()},
        )

        result = collect_commits(replace(self.context, code_roots=roots))
        with mock.patch.object(cli, "load_webhook", return_value=None):
            doctor = cli._doctor(self.home, self.database, TEST_ZONE)

        self.assertEqual(result.counts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")
        self.assertTrue(doctor["ok"])
        self.assertEqual(set(doctor["code_roots"]), {str(root) for root in roots})
        self.assertEqual(doctor["code_roots_source"], "detected")

    def test_locally_created_commits_count_regardless_of_identity(self) -> None:
        self.create_git_commit(self.code / "current", "current.txt")
        # This commit's email is configured nowhere on the machine — an old
        # identity the user abandoned. It was still created locally, so it counts.
        self.create_git_commit(
            self.code / "renamed",
            "renamed.txt",
            email="new@example.test",
            author_email="ghost@example.test",
        )

        result = collect_commits(self.context)

        self.assertEqual(result.counts[DAY], 2)
        self.assertEqual(result.coverage.status, "full")

    def test_cloned_commits_do_not_count(self) -> None:
        source = self.home / "outside-roots"
        self.create_git_commit(source, "upstream.txt")
        subprocess.run(
            ["git", "clone", "-q", str(source), str(self.code / "cloned")],
            check=True,
        )

        result = collect_commits(self.context)

        self.assertEqual(result.counts, {})
        self.assertEqual(result.coverage.status, "full")

    def test_fast_forwarded_remote_commits_do_not_count(self) -> None:
        source = self.home / "outside-roots"
        self.create_git_commit(source, "base.txt")
        local = self.code / "local"
        subprocess.run(["git", "clone", "-q", str(source), str(local)], check=True)
        # Upstream advances after the clone, as if on another machine.
        self.commit_in_repo(source, "advance.txt")
        branch = self.current_branch(source)
        subprocess.run(["git", "-C", str(local), "fetch", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(local), "merge", "-q", f"origin/{branch}"], check=True
        )

        result = collect_commits(self.context)

        self.assertEqual(result.counts, {})
        self.assertEqual(result.coverage.status, "full")

    def test_local_merge_commits_count(self) -> None:
        repo = self.code / "merging"
        self.create_git_commit(repo, "base.txt")
        branch = self.current_branch(repo)
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feature"], check=True)
        self.commit_in_repo(repo, "feature.txt")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", branch], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "merge", "-q", "--no-ff", "--no-edit", "feature"],
            check=True,
            env=self.git_date_environment(),
        )

        result = collect_commits(self.context)

        # Base commit, feature commit, and the locally created merge commit.
        self.assertEqual(result.counts[DAY], 3)
        self.assertEqual(result.coverage.status, "full")

    def test_git_root_override_skips_detection(self) -> None:
        override = self.home / "explicit"
        override.mkdir()
        with (
            mock.patch.dict(
                os.environ,
                {"CORRAL_PRODUCTIVITY_CODE_ROOT": str(override)},
                clear=False,
            ),
            mock.patch.object(cli, "detect_code_roots") as detect,
        ):
            roots = cli._code_roots(
                self.database, self.home, self.context.now, refresh=True
            )

        self.assertEqual(roots, (override.resolve(),))
        detect.assert_not_called()

    def test_git_root_detection_skips_hidden_and_pruned_directories(self) -> None:
        visible = self.home / "Projects/repo/.git"
        skipped = (
            self.home / ".hidden/repo/.git",
            self.home / "Library/repo/.git",
            self.home / "node_modules/repo/.git",
            self.home / ".Trash/repo/.git",
            self.home / "Projects/node_modules/repo/.git",
            self.home / "Projects/build/repo/.git",
        )
        visible.mkdir(parents=True)
        for path in skipped:
            path.mkdir(parents=True)

        detection = detect_code_roots(self.home)

        self.assertEqual(detection.repository_count, 1)
        self.assertEqual(detection.roots, ((self.home / "Projects").resolve(),))

    def test_database_is_monotonic_and_delivery_claim_is_idempotent(self) -> None:
        harness = HarnessResult("Codex")
        harness.add_session(DAY, "s1")
        harness.add_prompt(DAY, 2)
        harness.coverage = Coverage("Codex", True, "full")
        collection = Collection(
            DAY,
            DAY,
            CommitResult({DAY: 3}, Coverage("Git", True, "full")),
            (harness,),
        )
        now = datetime(2026, 8, 8, 8, 0, tzinfo=TEST_ZONE)
        self.database.store_collection(collection, now)
        empty = HarnessResult("Codex")
        empty.coverage = Coverage("Codex", True, "full")
        self.database.store_collection(
            Collection(DAY, DAY, CommitResult({}, Coverage("Git", True, "full")), (empty,)),
            now,
        )

        rows = self.database.series(DAY, DAY)
        counts = {(row["metric"], row["harness"]): row["count"] for row in rows}
        self.assertEqual(counts[("commits", "git")], 3)
        self.assertEqual(counts[("prompts", "Codex")], 2)
        self.assertTrue(self.database.begin_delivery(DAY, now))
        self.assertFalse(self.database.begin_delivery(DAY, now))
        self.database.finish_delivery(DAY, now, sent=True)
        self.assertTrue(self.database.is_sent(DAY))

    def test_linear_trend_is_a_straight_least_squares_line(self) -> None:
        self.assertEqual(_linear_trend([1, 3, 5]), [1.0, 3.0, 5.0])
        self.assertEqual(_linear_trend([4, 4, 4]), [4.0, 4.0, 4.0])
        self.assertEqual(_linear_trend([]), [])

    def test_harness_charts_keep_colors_fixed_and_leave_off_tiny_harnesses(self) -> None:
        config = _harness_config(
            title_noun="agent sessions", noun="sessions", days=2, labels=["a", "b"],
            series={"Codex": [100, 300], "Claude Code": [100, 100], "Hermes": [1, 0]},
        )
        bars = {item["label"].split("  ")[0]: item for item in config["data"]["datasets"] if item["type"] == "bar"}
        self.assertEqual(set(bars), {"Codex", "Claude Code"})  # Hermes is under 1%
        self.assertEqual(bars["Claude Code"]["backgroundColor"], HARNESS_COLORS["Claude Code"])
        self.assertIn("Antigravity", HARNESS_COLORS)
        self.assertEqual(config["options"]["scales"]["xTop"]["position"], "top")
        self.assertEqual(config["options"]["scales"]["y"]["grace"], "8%")
        self.assertEqual(config["options"]["plugins"]["title"]["text"], "400 agent sessions yesterday")
        self.assertIn("trend ↑ up", config["options"]["plugins"]["subtitle"]["text"])

    def test_report_contains_only_aggregates_and_mock_sends_four_files(self) -> None:
        sensitive = "never-send-this-prompt"
        harness = HarnessResult("Codex")
        harness.add_session(DAY, "private-session-id")
        harness.add_prompt(DAY, 4)
        harness.coverage = Coverage("Codex", True, "full")
        self.database.store_collection(
            Collection(
                DAY,
                DAY,
                CommitResult({DAY: 2}, Coverage("Git", True, "full")),
                (harness,),
            ),
            datetime(2026, 8, 8, 8, 0, tzinfo=TEST_ZONE),
        )

        report = build_report(self.database, DAY)
        serialized = json.dumps(
            {"content": report.content, "charts": [chart.config for chart in report.charts]}
        )
        delivered = mock_delivery(report)
        response = mock.MagicMock()
        response.__enter__.return_value.status = 204
        with mock.patch("agentic_productivity.reporting.urllib.request.urlopen", return_value=response) as urlopen:
            post_discord("https://discord.com/api/webhooks/test", report, [MOCK_PNG] * 4)
        request = urlopen.call_args.args[0]
        message = message_from_bytes(
            f"Content-Type: {request.get_header('Content-type')}\r\nMIME-Version: 1.0\r\n\r\n".encode()
            + request.data
        )
        parts = message.get_payload()
        payload = json.loads(parts[0].get_payload(decode=True))
        self.assertEqual(set(payload), {"allowed_mentions", "attachments"})
        self.assertNotIn(report.content.encode(), request.data)
        self.assertEqual([part.get_filename() for part in parts[1:]], delivered["attachments"])
        self.assertTrue(all(part.get_payload(decode=True) == MOCK_PNG for part in parts[1:]))

        self.assertNotIn(sensitive, serialized)
        self.assertNotIn("private-session-id", serialized)
        self.assertNotIn("Partial coverage", report.content)
        self.assertNotIn("All installed collectors", report.content)
        self.assertEqual(len(report.charts), 4)
        self.assertEqual(len(report.charts[0].config["data"]["labels"]), DEFAULT_REPORT_DAYS)
        self.assertIn("last 2 weeks", report.charts[3].config["options"]["plugins"]["subtitle"]["text"])
        self.assertIn("last 90 days", report.charts[0].config["options"]["plugins"]["title"]["text"])
        for chart in report.charts:
            self.assertTrue(chart.config["options"]["plugins"]["legend"]["display"])
            self.assertEqual(chart.config["options"]["plugins"]["legend"]["position"], "top")
        commit_trend = report.charts[0].config["data"]["datasets"][-1]
        self.assertEqual(commit_trend["label"], "Long-term trend")
        self.assertEqual(commit_trend["borderColor"], TREND_COLOR)
        for chart in report.charts[1:3]:
            self.assertEqual(chart.width, 1620)  # 3:2
            self.assertIn("last 90 days", chart.config["options"]["plugins"]["subtitle"]["text"])
            self.assertEqual(chart.config["type"], "bar")
            self.assertTrue(chart.config["options"]["scales"]["x"]["stacked"])
            self.assertTrue(chart.config["options"]["scales"]["y"]["stacked"])
            trend = next(item for item in chart.config["data"]["datasets"] if item["label"].startswith("Trend: "))
            self.assertEqual((trend["type"], trend["pointRadius"], trend["tension"]), ("line", 0, 0))
            self.assertEqual(len(trend["data"]), DEFAULT_REPORT_DAYS)
        self.assertEqual(delivered["attachments"], [
            "1-commits.png",
            "2-sessions.png",
            "3-prompts.png",
            "4-user-messages.png",
        ])

    def test_renderer_requests_the_90_day_full_hd_style(self) -> None:
        report = build_report(self.database, DAY)

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self) -> bytes:
                return MOCK_PNG

        with mock.patch(
            "agentic_productivity.reporting.urllib.request.urlopen",
            return_value=Response(),
        ) as urlopen:
            image = render_chart(report.charts[0])
            render_chart(report.charts[3])

        request = urlopen.call_args_list[0].args[0]
        payload = json.loads(request.data)
        weekly = json.loads(urlopen.call_args_list[1].args[0].data)
        self.assertEqual((weekly["width"], weekly["height"]), (1620, 1080))  # 3:2
        self.assertIn('"formatter":function(v)', weekly["chart"])  # sent as JavaScript, not a quoted string
        self.assertEqual(image, MOCK_PNG)
        self.assertEqual(payload["version"], "4")
        self.assertEqual(payload["width"], CHART_WIDTH)
        self.assertEqual(payload["height"], CHART_HEIGHT)
        self.assertEqual(payload["devicePixelRatio"], 1)
        self.assertEqual(payload["backgroundColor"], "#0F172A")

    def test_missing_webhook_saves_private_local_report_without_rendering(self) -> None:
        now = datetime(2026, 8, 8, 8, 0, tzinfo=TEST_ZONE)
        state = self.database.path.parent
        with (
            mock.patch.object(cli, "load_webhook", return_value=None),
            mock.patch.object(cli, "render_chart") as render_chart,
            mock.patch.object(
                cli,
                "_collect",
                return_value={"start": DAY.isoformat(), "end": DAY.isoformat()},
            ),
        ):
            code, result = cli._execute_report(
                self.database,
                self.home,
                report_day=DAY,
                now=now,
                days=1,
                force=True,
                dry_run=False,
                mock=False,
            )

        report_dir = state / "reports" / DAY.isoformat()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "saved-local")
        render_chart.assert_not_called()
        self.assertEqual(
            {path.name for path in report_dir.iterdir()},
            {"summary.md", "charts.json"},
        )
        chart_data = json.loads((report_dir / "charts.json").read_text(encoding="utf-8"))
        self.assertEqual(chart_data["report_day"], DAY.isoformat())
        self.assertEqual(len(chart_data["charts"]), 4)
        self.assertEqual(report_dir.stat().st_mode & 0o777, 0o700)
        for path in report_dir.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(any(report_dir.glob("*.png")))

        summary = report_dir / "summary.md"
        summary.write_text("stale\n", encoding="utf-8")
        with (
            mock.patch.object(cli, "load_webhook", return_value=None),
            mock.patch.object(
                cli,
                "_collect",
                return_value={"start": DAY.isoformat(), "end": DAY.isoformat()},
            ),
        ):
            code, result = cli._execute_report(
                self.database,
                self.home,
                report_day=DAY,
                now=now,
                days=1,
                force=True,
                dry_run=False,
                mock=False,
            )

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "saved-local")
        self.assertNotEqual(summary.read_text(encoding="utf-8"), "stale\n")

        with (
            mock.patch.object(cli, "load_webhook", return_value=None),
            mock.patch.object(cli, "_collect") as collect,
        ):
            code, result = cli._execute_report(
                self.database,
                self.home,
                report_day=DAY,
                now=now,
                days=1,
                force=False,
                dry_run=False,
                mock=False,
            )

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "already-saved-local")
        collect.assert_not_called()

    def test_delivery_failure_saves_local_report_and_remains_retryable(self) -> None:
        now = datetime(2026, 8, 8, 8, 0, tzinfo=TEST_ZONE)
        with (
            mock.patch.object(cli, "load_webhook", return_value="https://example.test"),
            mock.patch.object(
                cli,
                "_collect",
                return_value={"start": DAY.isoformat(), "end": DAY.isoformat()},
            ),
            mock.patch.object(cli, "render_chart", return_value=MOCK_PNG),
            mock.patch.object(
                cli, "post_discord", side_effect=RuntimeError("Discord is unreachable")
            ),
        ):
            code, result = cli._execute_report(
                self.database,
                self.home,
                report_day=DAY,
                now=now,
                days=1,
                force=False,
                dry_run=False,
                mock=False,
            )

        report_dir = self.database.path.parent / "reports" / DAY.isoformat()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "delivery-failed-local-saved")
        self.assertTrue((report_dir / "summary.md").is_file())
        self.assertTrue((report_dir / "charts.json").is_file())
        self.assertFalse(any(report_dir.glob("*.png")))
        with self.database.connect() as connection:
            delivery = connection.execute(
                "SELECT status FROM deliveries WHERE report_day=?",
                (DAY.isoformat(),),
            ).fetchone()
        self.assertEqual(delivery["status"], "failed")
        self.assertTrue(self.database.begin_delivery(DAY, now))

    def test_readonly_sqlite_closes_connections(self) -> None:
        # Leaked handles hit launchd's 256 open-file limit and stopped the daily report.
        path = self.root / "wal.db"
        writer = sqlite3.connect(path)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE t(x)")
        writer.commit()
        writer.close()
        before = len(os.listdir("/dev/fd"))
        for _ in range(50):
            with _readonly_sqlite(path) as connection:
                connection.execute("SELECT COUNT(*) FROM t").fetchone()
        self.assertLessEqual(len(os.listdir("/dev/fd")), before + 2)

    def test_installer_dry_run_and_mock_cli_need_no_secret_or_network(self) -> None:
        environment = os.environ.copy()
        environment["HOME"] = str(self.home)
        environment["CORRAL_PRODUCTIVITY_HOME"] = str(self.home)
        environment["CORRAL_PRODUCTIVITY_STATE_DIR"] = str(self.root / "runtime-state")
        environment["CORRAL_PRODUCTIVITY_CODE_ROOT"] = str(self.code)
        dry_run = subprocess.run(
            [str(PRODUCTIVITY_ROOT / "install.sh"), "--dry-run"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            check=False,
        )
        mocked = subprocess.run(
            [
                str(PRODUCTIVITY_ROOT / "bin/agentic-productivity"),
                "mock",
                "--date",
                DAY.isoformat(),
                "--days",
                "1",
                "--json",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            check=False,
            timeout=30,
        )

        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        self.assertNotIn("Schedule:", dry_run.stdout)
        self.assertEqual(mocked.returncode, 0, mocked.stderr)
        body = json.loads(mocked.stdout)
        self.assertEqual(body["status"], "mock-delivered")
        self.assertFalse(body["network"])
        self.assertEqual(len(body["attachments"]), 4)

    def test_installer_is_idempotent_and_plist_contains_no_secret(self) -> None:
        app = self.root / "installed/app"
        state = self.root / "installed/state"
        launch_agents = self.root / "installed/LaunchAgents"
        logs = self.root / "installed/logs"
        environment = os.environ.copy()
        environment.update(
            {
                "HOME": str(self.home),
                "CORRAL_PRODUCTIVITY_APP_DIR": str(app),
                "CORRAL_PRODUCTIVITY_STATE_DIR": str(state),
                "CORRAL_PRODUCTIVITY_LAUNCH_AGENTS_DIR": str(launch_agents),
                "CORRAL_PRODUCTIVITY_LOG_DIR": str(logs),
                "CORRAL_PRODUCTIVITY_REPORT_TIMEZONE": "Pacific/Auckland",
            }
        )

        def install(argument: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(PRODUCTIVITY_ROOT / "install.sh"), argument],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=environment,
                check=False,
            )

        self.assertEqual(install("--check").returncode, 0)  # nothing installed yet: never blocks a push
        for _ in range(2):
            completed = install("--no-load")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            # The second, plain reinstall must keep the pinned morning.
            environment.pop("CORRAL_PRODUCTIVITY_REPORT_TIMEZONE", None)
            environment["TZ"] = "UTC"
        self.assertEqual(install("--check").returncode, 0)
        # Code that changed in the repo but was never reinstalled is caught.
        (app / "agentic_productivity/cli.py").write_text("# an older release\n", encoding="utf-8")
        (app / "agentic_productivity/removed.py").write_text("", encoding="utf-8")
        stale = install("--check")
        self.assertEqual(stale.returncode, 1)
        self.assertIn("cli.py, removed.py", stale.stderr)
        self.assertEqual(install("--no-load").returncode, 0)
        self.assertEqual(install("--check").returncode, 0)

        plist_path = launch_agents / "com.corral.agentic-productivity.plist"
        with plist_path.open("rb") as handle:
            plist = plistlib.load(handle)
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 8, "Minute": 10})
        self.assertEqual(
            plist["EnvironmentVariables"]["CORRAL_PRODUCTIVITY_REPORT_TIMEZONE"], "Pacific/Auckland"
        )
        self.assertEqual(plist["StartInterval"], 3600)
        self.assertTrue(plist["RunAtLoad"])
        self.assertEqual(plist["Umask"], 63)
        self.assertIn("--days", plist["ProgramArguments"])
        days_index = plist["ProgramArguments"].index("--days")
        self.assertEqual(plist["ProgramArguments"][days_index + 1], "90")
        self.assertNotIn("webhook", plist_path.read_text(encoding="utf-8").lower())
        self.assertTrue((app / "agentic_productivity/cli.py").is_file())
        self.assertEqual(plist_path.stat().st_mode & 0o777, 0o600)


    def test_antigravity_cli_transcripts_and_maintenance_exclusion(self) -> None:
        conv_dir = (
            self.home
            / ".gemini/antigravity-cli/brain/11111111-2222-3333-4444-555555555555/.system_generated/logs"
        )
        self.write_jsonl(
            conv_dir / "transcript.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": STAMP, "content": "private task"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": STAMP, "thinking": "internal"},
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": STAMP, "content": "background done"},
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": STAMP, "content": "", "media": [{"path": "shot.png"}]},
            ],
        )
        # Chunk files and empty drafts must not count.
        self.write_jsonl(
            conv_dir / "chunks/transcript/00000000.jsonl",
            [{"step_index": 0, "type": "USER_INPUT", "created_at": STAMP, "content": "chunk copy"}],
        )
        empty_dir = self.home / ".gemini/antigravity-cli/brain/empty-draft/.system_generated/logs"
        self.write_jsonl(
            empty_dir / "transcript.jsonl",
            [{"step_index": 0, "type": "SYSTEM_MESSAGE", "created_at": STAMP, "content": "startup"}],
        )

        # Maintenance probe sessions in Factory Droid and Kimi Code must be ignored.
        self.write_jsonl(
            self.home / ".factory/sessions/-Users-david-.gui-cloudroom-provider-maintenance-workspace/probe.jsonl",
            [{"type": "message", "id": "p1", "timestamp": STAMP, "message": {"role": "user", "content": "ping"}}],
        )
        self.write_jsonl(
            self.home / ".factory/sessions/-Users-david-code-real-app/real.jsonl",
            [{"type": "message", "id": "r1", "timestamp": STAMP, "message": {"role": "user", "content": "build it"}}],
        )
        self.write_jsonl(
            self.home / ".kimi-code/sessions/wd_provider-maintenance-workspace_abc/s1/agents/main/wire.jsonl",
            [{"type": "TurnBegin", "timestamp": STAMP, "payload": {"user_input": "probe"}}],
        )

        gravity = collect_antigravity(self.context)
        droid = collect_droid(self.context)
        kimi = collect_kimi(self.context)

        self.assertEqual(gravity.session_counts()[DAY], 1)
        self.assertEqual(gravity.prompts[DAY], 2)
        self.assertEqual(gravity.coverage.status, "full")
        self.assertEqual(droid.session_counts()[DAY], 1)
        self.assertEqual(droid.prompts[DAY], 1)
        self.assertEqual(kimi.session_counts(), {})

    def test_cloudroom_cloud_collector_merges_and_deduplicates_with_local(self) -> None:
        signer = FingerprintSigner(b"0123456789abcdef0123456789abcdef")
        context = replace(self.context, signer=signer)
        # Local Claude Code session that shares a native UUID with a teleported cloud thread.
        self.write_jsonl(
            self.home / ".claude/projects/work/shared-native-id.jsonl",
            [
                {
                    "type": "user",
                    "uuid": "local-u1",
                    "sessionId": "shared-native-id",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": "local secret prompt"},
                }
            ],
        )
        cr_root = self.home / ".gui-cloudroom"
        cr_root.mkdir(parents=True)
        (cr_root / "host-id").write_text("host-mac\n", encoding="utf-8")
        ts_ms = int(datetime(2026, 8, 7, 14, 0, tzinfo=TEST_ZONE).timestamp() * 1000)
        with sqlite3.connect(cr_root / "cloudroom.db") as conn:
            conn.executescript(
                """
                CREATE TABLE hosts (id TEXT PRIMARY KEY);
                CREATE TABLE environments (id TEXT PRIMARY KEY, host_id TEXT);
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, environment_id TEXT, provider_id TEXT,
                    execution_target TEXT, source_thread_id TEXT, created_at INTEGER
                );
                CREATE TABLE cloudroom_threads (thread_id TEXT PRIMARY KEY, native_id TEXT);
                CREATE TABLE events (
                    id TEXT PRIMARY KEY, thread_id TEXT, environment_id TEXT,
                    provider_thread_id TEXT, type TEXT, data TEXT, created_at INTEGER
                );
                """
            )
            conn.execute("INSERT INTO hosts VALUES ('host-mac')")
            conn.execute("INSERT INTO environments VALUES ('env-local', 'host-mac')")
            conn.executemany(
                "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("thr-cloud-claude", None, "claude-code", "cloud", None, ts_ms),
                    ("thr-teleported", None, "claude-code", "cloud", None, ts_ms),
                    ("thr-cloud-agy", None, "acp-antigravity", "cloud", None, ts_ms),
                    ("thr-local-claude", "env-local", "claude-code", "local", None, ts_ms),
                    ("thr-fork", None, "claude-code", "cloud", "thr-cloud-claude", ts_ms + 60_000),
                ],
            )
            conn.executemany(
                "INSERT INTO cloudroom_threads VALUES (?, ?)",
                [
                    ("thr-cloud-claude", "native-cloud-1"),
                    ("thr-teleported", "shared-native-id"),
                    ("thr-cloud-agy", "native-agy-1"),
                ],
            )
            def req(rid: str, initiator: str = "user", **extra: object) -> str:
                payload = {
                    "requestId": rid,
                    "initiator": initiator,
                    "direction": "outbound",
                    "input": [{"type": "text", "text": "never-leak-this"}],
                    **extra,
                }
                return json.dumps(payload)

            conn.executemany(
                "INSERT INTO events VALUES (?, ?, ?, ?, 'client/turn/requested', ?, ?)",
                [
                    ("e1", "thr-cloud-claude", None, None, req("r1", "user"), ts_ms),
                    ("e2", "thr-cloud-claude", None, None, req("r2", "agent", senderThreadId="thr-parent"), ts_ms + 1000),
                    ("e3", "thr-cloud-claude", None, None, req("r3", "user", retryOfRequestId="r1"), ts_ms + 2000),
                    ("e4", "thr-teleported", None, None, req("r4", "user"), ts_ms + 3000),
                    ("e5", "thr-cloud-agy", None, None, req("r5", "user"), ts_ms + 4000),
                    ("e6", "thr-local-claude", "env-local", None, req("r6", "user"), ts_ms + 5000),
                    # Inherited fork event older than fork created_at must be skipped.
                    ("e7", "thr-fork", None, None, req("r1", "user"), ts_ms),
                ],
            )

        collection = collect_all(context)
        by_name = {item.harness: item for item in collection.harnesses}
        # Claude: 1 local + 1 pure cloud (teleported shares native_id -> deduplicated to 2 total sessions).
        # Prompts: 1 local + 2 cloud (r1, r2) + 1 teleported cloud (r4) = 4 (retry r3, local r6, fork r1 skipped).
        self.assertEqual(by_name["Claude Code"].session_counts()[DAY], 2)
        self.assertEqual(by_name["Claude Code"].prompts[DAY], 4)
        self.assertEqual(by_name["Antigravity"].session_counts()[DAY], 1)
        self.assertEqual(by_name["Antigravity"].prompts[DAY], 1)
        self.assertEqual(by_name["Antigravity"].coverage.status, "full")

        # Corrupt DB must surface an explicit error instead of a silent zero.
        (cr_root / "cloudroom.db").write_text("not sqlite", encoding="utf-8")
        corrupt = collect_all(context)
        corrupt_by_name = {item.harness: item for item in corrupt.harnesses}
        self.assertEqual(corrupt_by_name["Cloudroom cloud"].coverage.status, "error")

    def test_incremental_collect_skips_unchanged_files_and_untouched_git_repos(self) -> None:
        signer = FingerprintSigner(b"0123456789abcdef0123456789abcdef")
        session_path = self.home / ".claude/projects/work/private-session.jsonl"
        self.write_jsonl(
            session_path,
            [
                {
                    "type": "user",
                    "uuid": "u1",
                    "sessionId": "s1",
                    "timestamp": STAMP,
                    "message": {"role": "user", "content": "first"},
                }
            ],
        )
        repo = self.code / "idle-repo"
        self.create_git_commit(repo, "a.txt")
        old_ts = datetime(2026, 7, 1, 12, 0, tzinfo=TEST_ZONE).timestamp()
        for p in (repo / ".git/logs").rglob("*"):
            if p.is_file():
                os.utime(p, (old_ts, old_ts))

        ctx1 = replace(self.context, signer=signer, incremental=True)
        with mock.patch("agentic_productivity.collectors._git", side_effect=AssertionError("idle repo should skip git")) as _:
            commits = collect_commits(ctx1)
        self.assertEqual(commits.counts, {})
        self.assertEqual(commits.coverage.status, "full")

        first = collect_claude(ctx1)
        self.assertEqual(first.prompts[DAY], 1)
        self.database.set_scan_states(ctx1.pending_states)

        ctx2 = replace(self.context, signer=signer, incremental=True)
        with mock.patch("agentic_productivity.collectors._json_lines", side_effect=AssertionError("unchanged file should not be re-parsed")):
            second = collect_claude(ctx2)
        self.assertEqual(second.prompts, {})
        self.assertEqual(second.coverage.status, "full")

        # Appending to the file invalidates its stat signature and parses new prompts.
        with session_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "user",
                "uuid": "u2",
                "sessionId": "s1",
                "timestamp": STAMP,
                "message": {"role": "user", "content": "second"},
            }) + "\n")
        ctx3 = replace(self.context, signer=signer, incremental=True)
        third = collect_claude(ctx3)
        self.assertEqual(third.prompts[DAY], 2)

        with self.database.connect() as conn:
            dump = "\n".join(conn.iterdump())
        self.assertNotIn("private-session.jsonl", dump)

    def test_hourly_run_skips_heavy_collection_and_daily_run_uses_gap_window(self) -> None:
        from datetime import timedelta
        from io import StringIO

        yesterday = DAY - timedelta(days=1)
        self.database.replace_code_roots((self.code,), self.context.now)
        # Seed a prior daily git row for 2 days ago so the daily report only needs a 3-day window.
        with self.database.connect() as conn:
            conn.execute(
                "INSERT INTO daily_metrics(day, metric, harness, count, collected_at) VALUES (?, 'commits', 'git', 1, ?)",
                ((DAY - timedelta(days=2)).isoformat(), self.context.now.isoformat()),
            )
        self.database.begin_delivery(yesterday, self.context.now)
        self.database.finish_delivery(yesterday, self.context.now, sent=True)

        with (
            mock.patch.object(cli, "datetime") as clock,
            mock.patch.object(cli, "_observe_bb", return_value={}),
            mock.patch.object(cli, "_observe_cursor_cli", return_value={}),
            mock.patch.object(cli, "_import_cloud", return_value={"status": "missing", "imported": 0}),
            mock.patch.object(cli, "_observe_messages", return_value={}),
            mock.patch.object(cli, "collect_all", side_effect=AssertionError("hourly run must not run full collect_all")),
            mock.patch("sys.stdout", StringIO()),
        ):
            clock.now.return_value = self.context.now
            self.assertEqual(cli.main(["run", "--days", "90", "--json", "--quiet"]), 0)

        # Now run unsent daily 08:10 report: collects 3 days (not 90) and keeps weekly code_roots cache.
        self.database.finish_delivery(yesterday, self.context.now, sent=False)
        captured: dict[str, object] = {}

        def fake_collect(db, home, *, end, days, now, refresh_code_roots=True, snapshot=False, incremental=True):
            captured.update(end=end, days=days, refresh_code_roots=refresh_code_roots, incremental=incremental)
            return {"start": (end - timedelta(days=days - 1)).isoformat(), "end": end.isoformat(), "coverage": {}, "machine": "mac"}

        with (
            mock.patch.object(cli, "datetime") as clock,
            mock.patch.object(cli, "_observe_bb", return_value={}),
            mock.patch.object(cli, "_observe_cursor_cli", return_value={}),
            mock.patch.object(cli, "_import_cloud", return_value={"status": "missing", "imported": 0}),
            mock.patch.object(cli, "_observe_messages", return_value={}),
            mock.patch.object(cli, "_collect", side_effect=fake_collect),
            mock.patch.object(cli, "load_webhook", return_value=None),
            mock.patch("sys.stdout", StringIO()),
        ):
            clock.now.return_value = self.context.now
            self.assertEqual(cli.main(["run", "--days", "90", "--dry-run", "--json"]), 0)
        self.assertEqual(captured["days"], 3)
        self.assertFalse(captured["refresh_code_roots"])
        self.assertTrue(captured["incremental"])


if __name__ == "__main__":
    unittest.main()
