from __future__ import annotations

import argparse
import json
import os
import re
import resource
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .bb import BbPlacement, combine_placement, scan_bb
from .cloudroom import cloudroom_db_path, scan_cloudroom
from .collectors import (
    CollectorContext,
    collect_all,
    collect_cursor_cli,
    detect_code_roots,
)
from .database import Database
from .fingerprints import FingerprintSigner, load_fingerprint_key
from .local_timezone import local_timezone, local_timezone_name
from .model import Coverage
from .messages import MESSAGE_SOURCES, MessageScan, scan_messages
from .remote import (
    collection_slot,
    export_snapshot,
    load_snapshot,
    pull_snapshots,
    snapshot_directory,
    write_snapshot,
)
from .reporting import (
    DEFAULT_REPORT_DAYS,
    build_report,
    local_report_exists,
    load_webhook,
    mock_delivery,
    post_discord,
    render_chart,
    save_local_report,
    store_webhook,
)


INSTALL_PREFLIGHT_REQUEST = ".install-preflight-request.json"
INSTALL_PREFLIGHT_RESULT = ".install-preflight-result.json"
REPORT_TIME = (8, 10)


def _home() -> Path:
    return Path(os.environ.get("CORRAL_PRODUCTIVITY_HOME", Path.home())).expanduser()


def _state_dir(home: Path) -> Path:
    override = os.environ.get("CORRAL_PRODUCTIVITY_STATE_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return home / "Library/Application Support/Corral/Agentic Productivity"
    return home / ".local/share/corral/agentic-productivity"


def _report_zone(default):
    """The send time follows this zone; days stay on the local calendar (ADR 0003)."""
    name = os.environ.get("CORRAL_PRODUCTIVITY_REPORT_TIMEZONE")
    try:
        return ZoneInfo(name) if name else default
    except (ZoneInfoNotFoundError, ValueError):
        return default


def _raise_open_file_limit() -> None:
    # launchd starts jobs with a 256 open-file soft limit; a leak there stopped reports twice.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 10240 if hard == resource.RLIM_INFINITY else min(10240, hard)
    if soft != resource.RLIM_INFINITY and soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError):
            pass


def _machine() -> str:
    return os.environ.get("CORRAL_PRODUCTIVITY_MACHINE") or (
        "mac" if sys.platform == "darwin" else "cloud"
    )


def _signer(state_dir: Path) -> FingerprintSigner:
    return FingerprintSigner(load_fingerprint_key(state_dir, create=True))


def _database(home: Path) -> Database:
    return Database(_state_dir(home) / "metrics.sqlite3")


def install_preflight_paths(state_dir: Path) -> tuple[Path, Path]:
    return (
        state_dir / INSTALL_PREFLIGHT_REQUEST,
        state_dir / INSTALL_PREFLIGHT_RESULT,
    )


def _write_private_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}."
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def _code_root_override() -> Path | None:
    value = os.environ.get("CORRAL_PRODUCTIVITY_CODE_ROOT")
    return Path(value).expanduser().resolve() if value else None


def _should_refresh_code_roots(database: Database, now: datetime) -> bool:
    if _code_root_override() is not None:
        return False
    if not database.code_roots():
        return True
    last = database.code_roots_last_detected()
    return last is None or (now - last) >= timedelta(days=7)


def _code_roots(
    database: Database,
    home: Path,
    now: datetime,
    *,
    refresh: bool,
) -> tuple[Path, ...]:
    override = _code_root_override()
    if override is not None:
        return (override,)
    if refresh:
        detection = detect_code_roots(home)
        database.replace_code_roots(detection.roots, now)
        return detection.roots
    return database.code_roots()


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from error


def _emit(value: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True))
        return
    for key, item in value.items():
        if isinstance(item, (dict, list)):
            print(f"{key}: {json.dumps(item, sort_keys=True)}")
        else:
            print(f"{key}: {item}")


def _collect(
    database: Database,
    home: Path,
    *,
    end: date,
    days: int,
    now: datetime,
    refresh_code_roots: bool = True,
    snapshot: bool = False,
    incremental: bool = True,
) -> dict[str, Any]:
    start = end - timedelta(days=days - 1)
    zone = now.tzinfo or local_timezone()
    machine = _machine()
    message_observation = (_observe_messages(database, home, start, end, now)
                           if machine == "mac" else None)
    signer = _signer(database.path.parent)
    database.mark_machine(machine, now)
    context = CollectorContext(
        home=home,
        code_roots=_code_roots(
            database, home, now, refresh=refresh_code_roots and machine != "cloud"
        ),
        start=start,
        end=end,
        database=database,
        now=now,
        timezone=zone,
        signer=signer,
        machine=machine,
        skip_commits=machine != "mac",
        incremental=incremental,
    )
    collection = collect_all(context)
    database.store_collection(collection, now)
    if incremental and context.pending_states:
        database.set_scan_states(context.pending_states)
    coverage_items = [collection.commits.coverage]
    coverage_items.extend(
        result.coverage for result in collection.harnesses if result.coverage is not None
    )
    database.store_machine_coverage(machine, end, coverage_items, now)
    coverage = {
        collection.commits.coverage.harness: collection.commits.coverage.status,
        **{
            result.harness: result.coverage.status if result.coverage else "error"
            for result in collection.harnesses
        },
    }
    payload = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "coverage": coverage,
        "machine": machine,
    }
    if message_observation is not None:
        payload["user_messages"] = message_observation
    if snapshot:
        snapshot_payload = export_snapshot(
            database,
            machine=machine,
            slot=collection_slot(now),
            now=now,
            start=start,
            end=end,
            timezone_name=local_timezone_name(),
            coverage=coverage_items,
        )
        payload["snapshot"] = str(write_snapshot(database.path.parent, snapshot_payload))
    return payload


def _observe_cursor_cli(database: Database, home: Path, now: datetime) -> dict[str, Any]:
    zone = now.tzinfo or local_timezone()
    context = CollectorContext(
        home=home,
        code_roots=_code_roots(database, home, now, refresh=False),
        start=now.date(),
        end=now.date(),
        database=database,
        now=now,
        timezone=zone,
        signer=_signer(database.path.parent),
        machine=_machine(),
        incremental=True,
    )
    result = collect_cursor_cli(context)
    database.store_harness_result(result, now.date(), now.date(), now)
    if context.pending_states:
        database.set_scan_states(context.pending_states)
    return {
        "coverage": result.coverage.status if result.coverage else "error",
        "sessions": result.session_counts().get(now.date(), 0),
        "prompts": result.prompts.get(now.date(), 0),
    }


def _import_cloud(database: Database, now: datetime) -> dict[str, Any]:
    if _machine() != "mac":
        return {"status": "skipped", "imported": 0}
    pull = pull_snapshots(database.path.parent)
    incoming = snapshot_directory(database.path.parent) / "incoming"
    imported = 0
    replayed = 0
    invalid = 0
    if incoming.is_dir():
        imported_slots = database.imported_slots("cloud")
        for path in sorted(incoming.glob("*.json")):
            match = re.fullmatch(r"cloud-(\d+)\.json", path.name)
            if match and int(match.group(1)) in imported_slots:
                replayed += 1
                continue
            try:
                payload = load_snapshot(path)
                if payload["machine"] != "cloud" or path.name != f"cloud-{payload['slot']}.json":
                    raise ValueError("snapshot identity mismatch")
            except (OSError, ValueError):
                invalid += 1
                continue
            result = database.import_snapshot(payload, now)
            imported_slots.add(int(payload["slot"]))
            if result["status"] == "imported":
                imported += 1
            else:
                replayed += 1
    if invalid:
        pull = {"status": "error", "detail": f"{invalid} invalid cloud snapshots; will retry"}
    if pull.get("status") != "ok":
        status = "unavailable" if pull.get("status") == "missing" else "error"
        database.store_machine_coverage(
            "cloud",
            now.date(),
            [
                Coverage(
                    "cloud collector",
                    True,
                    status,
                    str(pull.get("detail") or "cloud snapshots unavailable"),
                )
            ],
            now,
        )
    else:
        database.store_machine_coverage(
            "cloud",
            now.date(),
            [
                Coverage(
                    "cloud collector",
                    True,
                    "full",
                    str(pull.get("detail") or "copied snapshots"),
                )
            ],
            now,
        )
    return {"status": pull.get("status"), "imported": imported, "replayed": replayed, "detail": pull.get("detail")}


def _profiles_overlap(bb_root: Path, cloudroom_root: Path) -> bool:
    bb_db = bb_root / "bb.db"
    cloudroom_db = cloudroom_db_path(cloudroom_root)
    if bb_root.resolve() == cloudroom_root.resolve() or (
        bb_root.is_dir() and cloudroom_root.is_dir() and bb_root.samefile(cloudroom_root)
    ):
        return True
    return bb_db.resolve() == cloudroom_db.resolve() or (
        bb_db.is_file() and cloudroom_db.is_file() and bb_db.samefile(cloudroom_db)
    )


def _observe_messages(
    database: Database, home: Path, start: date, end: date, now: datetime,
) -> dict[str, Any]:
    seen = database.user_message_sources_seen()
    signer = _signer(database.path.parent)
    pending_states: list[tuple[str, int, int, int, int, str, str, str, str]] = []
    sources = {
        source: scan_messages(
            home, source, start, end, now.tzinfo or local_timezone(), signer,
            database=database, pending_states=pending_states,
        )
        for source in MESSAGE_SOURCES
    }
    for source, scan in sources.items():
        if scan.coverage.status == "absent" and source in seen:
            sources[source] = MessageScan((), Coverage(
                scan.coverage.harness, True, "unavailable", "Previously measured profile is missing",
            ))
    bb_root = Path(os.environ.get("BB_DATA_DIR", home / ".bb")).expanduser()
    overlapped = _profiles_overlap(bb_root, home / ".gui-cloudroom")
    if overlapped:
        sources = {source: MessageScan((), Coverage(
            harness, True, "error", "BB and Cloudroom profiles overlap; restore separate sources",
        )) for source, harness in MESSAGE_SOURCES.items()}
    database.store_user_messages(sources, start, end, now)
    if not overlapped and pending_states:
        database.set_scan_states(pending_states)
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "sources": {source: {"coverage": scan.coverage.status, "detail": scan.coverage.detail}
                    for source, scan in sources.items()},
    }


def _observe_bb(database: Database, home: Path, now: datetime) -> dict[str, Any]:
    seen = database.placement_sources_seen()
    sources = {"bb": scan_bb(home), "cloudroom": scan_cloudroom(home)}
    for name, sample in sources.items():
        if sample.coverage.status == "absent" and name in seen:
            sources[name] = BbPlacement(None, None, None, Coverage(
                sample.coverage.harness, True, "unavailable", "Previously measured profile is missing",
            ))
    bb_root = Path(os.environ.get("BB_DATA_DIR", home / ".bb")).expanduser()
    if _profiles_overlap(bb_root, home / ".gui-cloudroom"):
        sources["cloudroom"] = BbPlacement(None, None, None, Coverage(
            "Cloudroom placement", True, "error", "BB and Cloudroom profiles overlap; restore separate sources",
        ))
    database.store_bb_placement(sources["bb"], now, cloudroom=sources["cloudroom"])
    sample = combine_placement(*sources.values())
    known = (sample.local or 0) + (sample.cloud or 0)
    return {
        "coverage": sample.coverage.status,
        "detail": sample.coverage.detail,
        "sources": {name: {"coverage": item.coverage.status, "detail": item.coverage.detail}
                    for name, item in sources.items()},
        "local": sample.local,
        "cloud": sample.cloud,
        "unknown": sample.unknown,
        "local_percent": round(100 * sample.local / known, 2) if known else None,
        "cloud_percent": round(100 * sample.cloud / known, 2) if known else None,
    }


def _run_install_preflight(
    database: Database,
    home: Path,
    now: datetime,
    days: int,
) -> dict[str, Any] | None:
    request_path, result_path = install_preflight_paths(database.path.parent)
    if not request_path.is_file():
        return None
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        request = {}
    request_path.unlink(missing_ok=True)
    token = str(request.get("token") or "")
    webhook_expected = request.get("webhook_configured") is True
    try:
        report_day = now.date() - timedelta(days=1)
        collection = _collect(
            database,
            home,
            end=report_day,
            days=days,
            now=now,
        )
        collection["coverage"]["Thread placement"] = _observe_bb(database, home, now)["coverage"]
        webhook_accessible = (
            not webhook_expected or load_webhook(timeout=60) is not None
        )
        result: dict[str, Any] = {
            "token": token,
            "status": "ready" if webhook_accessible else "failed",
            "coverage": collection["coverage"],
            "webhook_accessible": webhook_accessible,
        }
        if not webhook_accessible:
            result["error"] = "webhook-unavailable"
    except Exception as error:
        result = {
            "token": token,
            "status": "failed",
            "error": type(error).__name__,
        }
    _write_private_json(result_path, result)
    return result


def _execute_report(
    database: Database,
    home: Path,
    *,
    report_day: date,
    now: datetime,
    days: int,
    force: bool,
    dry_run: bool,
    mock: bool,
    skip_cloud_import: bool = False,
) -> tuple[int, dict[str, Any]]:
    if database.is_sent(report_day) and not force and not mock and not dry_run:
        return 0, {"status": "already-sent", "report_day": report_day.isoformat()}

    state_dir = database.path.parent
    webhook = None if dry_run or mock else load_webhook()
    if (
        webhook is None
        and not force
        and not dry_run
        and not mock
        and local_report_exists(state_dir, report_day)
    ):
        return 0, {
            "status": "already-saved-local",
            "report_day": report_day.isoformat(),
        }

    collect_days = days
    if not force and not mock and days > 3:
        last_day = database.last_collected_day()
        if last_day is not None and last_day >= report_day - timedelta(days=days - 1):
            gap_days = max(3, (report_day - last_day).days + 2)
            collect_days = min(days, gap_days)
    collection = _collect(
        database,
        home,
        end=report_day,
        days=collect_days,
        now=now,
        refresh_code_roots=force or mock or _should_refresh_code_roots(database, now),
        incremental=not force and not mock,
    )
    if not mock and not skip_cloud_import:
        cloud_import = _import_cloud(database, now)
    else:
        cloud_import = None
    report = build_report(database, report_day, days)
    base = {
        "report_day": report_day.isoformat(),
        "totals": report.totals,
        "collection": collection,
    }
    if cloud_import is not None:
        base["cloud_import"] = cloud_import
    if dry_run:
        return 0, {"status": "dry-run", **base}
    if mock:
        return 0, {"status": "mock-delivered", **base, **mock_delivery(report)}

    if webhook is None:
        try:
            local_report = save_local_report(report, state_dir)
        except OSError as error:
            return 1, {
                "status": "local-save-failed",
                "error": str(error)[:300] or "local report save failed",
                **base,
            }
        return 0, {"status": "saved-local", "local_report": local_report, **base}
    if not database.begin_delivery(report_day, now, force=force):
        return 0, {"status": "already-sending-or-sent", **base}
    try:
        images = [render_chart(chart) for chart in report.charts]
        post_discord(webhook, report, images)
    except Exception as error:
        message = str(error)[:300] or "delivery failed"
        database.finish_delivery(
            report_day, datetime.now(now.tzinfo), sent=False, error=message
        )
        try:
            local_report = save_local_report(report, state_dir)
        except OSError as local_error:
            return 1, {
                "status": "delivery-and-local-save-failed",
                "error": message,
                "local_error": str(local_error)[:300] or "local report save failed",
                **base,
            }
        return 1, {
            "status": "delivery-failed-local-saved",
            "error": message,
            "local_report": local_report,
            **base,
        }
    database.finish_delivery(report_day, datetime.now(now.tzinfo), sent=True)
    return 0, {"status": "sent", **base}


def _doctor(home: Path, database: Database, zone) -> dict[str, Any]:
    commands = (
        "codex",
        "claude",
        "agy",
        "cursor-agent",
        "hermes",
        "pi",
        "omp",
        "prime-agent",
        "opencode",
        "droid",
        "gemini",
        "qwen",
        "amp",
        "kimi",
        "grok",
    )
    state = _state_dir(home)
    override = _code_root_override()
    code_roots = (override,) if override is not None else database.code_roots()
    state.mkdir(parents=True, exist_ok=True)
    probe = state / ".write-probe"
    writable = False
    try:
        probe.touch(exist_ok=True)
        probe.unlink(missing_ok=True)
        writable = True
    except OSError:
        pass
    return {
        "ok": writable and bool(code_roots) and all(root.is_dir() for root in code_roots),
        "version": __version__,
        "timezone": getattr(zone, "key", None) or str(zone),
        "code_roots": [str(root) for root in code_roots],
        "code_roots_source": "override" if override is not None else "detected",
        "state_dir": str(state),
        "state_writable": writable,
        "webhook_configured": load_webhook() is not None,
        "fingerprint_key": (state / "fingerprint.key").is_file(),
        "cloud_remote": (state / "remote.json").is_file(),
        "installed_harnesses": [name for name in commands if shutil.which(name)],
        "database": database.status(),
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Agentic productivity reporter")
    root.add_argument("--version", action="version", version=__version__)
    sub = root.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="collect and store aggregate metrics")
    collect.add_argument("--end", type=_parse_day)
    collect.add_argument("--days", type=int, default=DEFAULT_REPORT_DAYS)
    collect.add_argument("--json", action="store_true")
    collect.add_argument("--quiet", action="store_true")
    collect.add_argument("--snapshot", action="store_true")

    scan = sub.add_parser("scan-placement", aliases=["scan-bb"], help="store one BB + Cloudroom local/remote placement snapshot")
    scan.add_argument("--json", action="store_true")

    messages = sub.add_parser("scan-messages", help="collect daily human messages in BB and Cloudroom")
    messages.add_argument("--date", type=_parse_day)
    messages.add_argument("--days", type=int, default=DEFAULT_REPORT_DAYS)
    messages.add_argument("--json", action="store_true")

    for name, help_text in (
        ("run", "run the scheduled report"),
        ("mock", "run end-to-end without network or delivery state"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--date", type=_parse_day)
        command.add_argument("--days", type=int, default=DEFAULT_REPORT_DAYS)
        command.add_argument("--force", action="store_true")
        command.add_argument("--dry-run", action="store_true")
        command.add_argument("--json", action="store_true")
        if name == "run":
            command.add_argument("--quiet", action="store_true")

    status = sub.add_parser("status", help="show collection and delivery status")
    status.add_argument("--json", action="store_true")

    doctor = sub.add_parser("doctor", help="check local prerequisites and coverage")
    doctor.add_argument("--json", action="store_true")

    configure = sub.add_parser(
        "configure-webhook", help="read a Discord webhook from stdin and store it in Keychain"
    )
    configure.add_argument("--json", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    _raise_open_file_limit()
    arguments = parser().parse_args(argv)
    home = _home()
    database = _database(home)
    zone = local_timezone()
    now = datetime.now(zone)
    as_json = bool(getattr(arguments, "json", False))

    if arguments.command == "configure-webhook":
        webhook = sys.stdin.readline()
        if not webhook.strip():
            print("configure-webhook: pass the URL on stdin", file=sys.stderr)
            return 2
        try:
            store_webhook(webhook)
        except (ValueError, RuntimeError) as error:
            print(f"configure-webhook: {error}", file=sys.stderr)
            return 1
        _emit({"configured": True, "storage": "macOS Keychain"}, as_json)
        return 0

    if arguments.command == "status":
        _emit(database.status(), as_json)
        return 0
    if arguments.command == "doctor":
        result = _doctor(home, database, zone)
        _emit(result, as_json)
        return 0 if result["ok"] else 1
    if arguments.command == "scan-messages":
        if not 1 <= arguments.days <= 366:
            print("scan-messages: --days must be between 1 and 366", file=sys.stderr)
            return 2
        end = arguments.date or now.date()
        result = _observe_messages(database, home, end - timedelta(days=arguments.days - 1), end, now)
        _emit(result, as_json)
        return 0 if all(item["coverage"] in {"full", "partial", "absent"}
                        for item in result["sources"].values()) else 1
    if arguments.command in {"scan-placement", "scan-bb"}:
        result = _observe_bb(database, home, now)
        _emit(result, as_json)
        return 0 if result["coverage"] in {"full", "partial", "absent"} else 1
    if arguments.command == "collect":
        if arguments.days < 1 or arguments.days > 366:
            print("collect: --days must be between 1 and 366", file=sys.stderr)
            return 2
        end = arguments.end or (
            now.date() if arguments.snapshot else now.date() - timedelta(days=1)
        )
        result = _collect(
            database,
            home,
            end=end,
            days=arguments.days,
            now=now,
            snapshot=arguments.snapshot,
        )
        if _machine() == "mac":
            result["bb_observation"] = _observe_bb(database, home, now)
        if not arguments.quiet:
            _emit(result, as_json)
        return 0

    report_day = arguments.date or (now.date() - timedelta(days=1))
    if arguments.days < 1 or arguments.days > 366:
        print(f"{arguments.command}: --days must be between 1 and 366", file=sys.stderr)
        return 2
    is_mock = arguments.command == "mock"
    quiet = bool(getattr(arguments, "quiet", False))
    if arguments.command == "run":
        preflight = _run_install_preflight(database, home, now, arguments.days)
        if preflight is not None:
            if not quiet:
                _emit(preflight, as_json)
            return 0 if preflight.get("status") == "ready" else 1
    observation = None
    bb_observation = None
    cloud_import = None
    if arguments.command == "run":
        bb_observation = _observe_bb(database, home, now)
        observation = _observe_cursor_cli(database, home, now)
        cloud_import = _import_cloud(database, now)
        if _machine() == "mac":
            _observe_messages(
                database,
                home,
                now.date() - timedelta(days=2),
                now.date(),
                now,
            )
    if arguments.command == "run" and not arguments.force and not arguments.dry_run:
        report_zone = _report_zone(zone)
        report_clock = now.astimezone(report_zone)
        if (report_clock.hour, report_clock.minute) < REPORT_TIME:
            if not quiet:
                _emit(
                    {
                        "status": "waiting-for-08:10",
                        "timezone": getattr(report_zone, "key", None) or str(report_zone),
                        "cursor_observation": observation,
                        "bb_observation": bb_observation,
                        "cloud_import": cloud_import,
                    },
                    as_json,
                )
            return 0
    code, result = _execute_report(
        database,
        home,
        report_day=report_day,
        now=now,
        days=arguments.days,
        force=arguments.force or is_mock,
        dry_run=arguments.dry_run,
        mock=is_mock,
        skip_cloud_import=arguments.command == "run",
    )
    if observation is not None:
        result["cursor_observation"] = observation
    if bb_observation is not None:
        result["bb_observation"] = bb_observation
    if cloud_import is not None:
        result["cloud_import"] = cloud_import
    quiet_statuses = {
        "already-saved-local",
        "already-sending-or-sent",
        "already-sent",
    }
    if not quiet or result.get("status") not in quiet_statuses:
        _emit(result, as_json)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
