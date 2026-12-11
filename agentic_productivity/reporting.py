from __future__ import annotations

import base64
import getpass
import json
import os
import secrets
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .database import Database
from .local_timezone import local_timezone


QUICKCHART_URL = "https://quickchart.io/chart"
KEYCHAIN_SERVICE = "com.corral.agentic-productivity.discord-webhook"
DEFAULT_REPORT_DAYS = 90
CHART_WIDTH = 1620  # 3:2, the shape of Discord's image tile
CHART_HEIGHT = 1080
BACKGROUND = "#1A1A19"
INK = "#FFFFFF"
MUTED = "#C3C2B7"
CLOUD_COLOR = "#22B581"
LOCAL_COLOR = "#3987E5"
# QuickChart runs these as JavaScript; render_chart unquotes them.
PERCENT_LABEL = "function(v){return v==null?'':Math.round(v)+'%'}"
PERCENT_TICK = "function(v){return v+'%'}"
MORE_CLOUD = "function(){return 'More Cloud'}"
MORE_LOCAL = "function(){return 'More Local'}"
# Each stretch of the line is Cloud green above the 50% mark and Local blue below it.
SPLIT_LINE = "function(c){return (c.p0.parsed.y+c.p1.parsed.y)/2>=50?'%s':'%s'}" % (CLOUD_COLOR, LOCAL_COLOR)
JAVASCRIPT = (PERCENT_LABEL, PERCENT_TICK, MORE_CLOUD, MORE_LOCAL, SPLIT_LINE)
MOCK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@dataclass(frozen=True)
class Chart:
    filename: str
    config: dict[str, Any]


@dataclass(frozen=True)
class Report:
    day: date
    content: str
    charts: tuple[Chart, ...]
    totals: dict[str, int]


LOCAL_REPORT_FILES = ("summary.md", "charts.json")


def local_report_directory(state_dir: Path, report_day: date) -> Path:
    return state_dir / "reports" / report_day.isoformat()


def local_report_exists(state_dir: Path, report_day: date) -> bool:
    directory = local_report_directory(state_dir, report_day)
    return (
        directory.is_dir()
        and not directory.is_symlink()
        and all((directory / name).is_file() for name in LOCAL_REPORT_FILES)
    )


def _private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"local report path is not a private directory: {path}")
    path.chmod(0o700)


def _atomic_private_text(path: Path, content: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}."
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        temporary.unlink(missing_ok=True)


def save_local_report(report: Report, state_dir: Path) -> dict[str, Any]:
    reports_dir = state_dir / "reports"
    report_dir = local_report_directory(state_dir, report.day)
    for directory in (state_dir, reports_dir, report_dir):
        _private_directory(directory)

    chart_data = {
        "report_day": report.day.isoformat(),
        "totals": report.totals,
        "charts": [
            {"name": Path(chart.filename).stem, "config": chart.config}
            for chart in report.charts
        ],
    }
    _atomic_private_text(report_dir / "summary.md", report.content + "\n")
    _atomic_private_text(
        report_dir / "charts.json",
        json.dumps(chart_data, indent=2, sort_keys=True) + "\n",
    )
    return {
        "directory": str(report_dir),
        "files": list(LOCAL_REPORT_FILES),
    }


def _date_spine(start: date, end: date) -> list[date]:
    return [date.fromordinal(value) for value in range(start.toordinal(), end.toordinal() + 1)]


def _cloud_share(counts: list[tuple[int, int] | None]) -> float | None:
    """Cloud share of the pooled (local, cloud) message counts; unmeasured days are None and skipped."""
    local = sum(item[0] for item in counts if item)
    cloud = sum(item[1] for item in counts if item)
    return round(100 * cloud / (local + cloud), 2) if local + cloud else None


def _placement_config(
    spine: list[date], counts: list[tuple[int, int] | None], shown_days: int
) -> dict[str, Any]:
    """Cloud share of human messages as one smooth line against the 50% mark.

    One point per day, each pooling the 7 days that end on it, so a quiet day cannot swing it. Only days with a
    full pool behind them are drawn: the last `shown_days` in whole weeks, or one point for a shorter report."""
    span = min(7, len(spine))
    weeks = max(1, min(shown_days, len(spine)) // 7)
    first = max(span - 1, len(spine) - weeks * span)
    days = spine[first:]
    cloud = [_cloud_share(counts[index - span + 1:index + 1]) for index in range(first, len(spine))]
    count, last = len(cloud), len(cloud) - 1
    measured = [index for index, value in enumerate(cloud) if value is not None]

    period = "last week" if span == 7 else "yesterday" if span == 1 else f"in the last {span} days"
    title = "Your messages: Local vs Cloud"
    if cloud[-1] is not None:
        title = f"{round(cloud[-1])}% of your messages went to Cloud {period}"
    shown = f"{count // 7} weeks" if count % 7 == 0 else f"{count} days"
    window = f"7-day average · last {shown}" if count > 1 else f"last {span} days" if span > 1 else "last day"
    step = max(1, round(count / 6))
    labels = [day.strftime("%b %-d") if (last - index) % step == 0 else "" for index, day in enumerate(days)]

    # Value labels: the first measured day (small, up and to the right) and the latest day (big, to the right).
    start = measured[0] if measured and measured[0] != last else None
    marked = [index in (start, last) and cloud[index] is not None for index in range(count)]
    line = {
        "label": "Cloud", "data": cloud, "borderColor": CLOUD_COLOR, "segment": {"borderColor": SPLIT_LINE},
        "borderWidth": 8, "spanGaps": False,
        "cubicInterpolationMode": "monotone", "order": 1,
        "fill": {"target": {"value": 50}, "above": "rgba(34,181,129,0.24)", "below": "rgba(57,135,229,0.24)"},
        "pointRadius": [12 if index == last else 9 if shown else 0 for index, shown in enumerate(marked)],
        "pointBackgroundColor": [INK if index == last else LOCAL_COLOR if (cloud[index] or 0) < 50 else CLOUD_COLOR
                                 for index in range(count)],
        "pointBorderColor": BACKGROUND, "pointBorderWidth": 6,
        "datalabels": {
            "display": marked, "color": INK, "formatter": PERCENT_LABEL, "anchor": "center", "clip": False,
            "align": ["right" if index == last else -45 for index in range(count)],
            "offset": [26 if index == last else 16 for index in range(count)],
            "font": [{"size": 50, "weight": "bold"} if index == last else {"size": 34, "weight": "bold"}
                     for index in range(count)],
        },
    }
    halfway = {
        "label": "50%", "data": [50] * count, "borderColor": "rgba(255,255,255,0.5)", "borderWidth": 2.5,
        "borderDash": [11, 11], "pointRadius": 0, "fill": False, "order": 2, "datalabels": {"display": False},
    }
    datasets = [line, halfway]
    if count >= 14 and measured:
        # Each side's name sits in the corner the line stays furthest from.
        edge = max(2, count // 4)
        left = [value for value in cloud[:edge] if value is not None] or [50]
        right = [value for value in cloud[-edge:] if value is not None] or [50]

        def corner(name: str, at_left: bool, height: int, color: str) -> dict[str, Any]:
            return {
                "label": name, "data": [height if index == (0 if at_left else last) else None for index in range(count)],
                "showLine": False, "pointRadius": 0, "fill": False, "order": 0,
                "datalabels": {"display": True, "formatter": MORE_CLOUD if height > 50 else MORE_LOCAL, "color": color,
                               "align": "right" if at_left else "left", "anchor": "center", "offset": 22,
                               "font": {"size": 33, "weight": "bold"}, "clip": False},
            }

        datasets += [corner("More Cloud", max(left) <= max(right), 94, "#4FD3A4"),
                     corner("More Local", min(left) > min(right), 6, "#6AA9F5")]

    return {
        "type": "line",
        "data": {"labels": labels, "datasets": datasets},
        "options": {
            "responsive": True, "maintainAspectRatio": False, "animation": False,
            "layout": {"padding": {"left": 64, "right": 190, "top": 44, "bottom": 40}},
            "plugins": {
                "legend": {"display": False},
                "datalabels": {"display": False},
                "title": {"display": True, "text": title, "align": "start", "color": INK,
                          "font": {"size": max(46, min(78, 2650 // len(title))), "weight": "bold"},
                          "padding": {"top": 10, "bottom": 8}},
                "subtitle": {"display": True, "text": f"Cloud share of your messages · {window}", "align": "start",
                             "color": MUTED, "font": {"size": 35}, "padding": {"bottom": 44}},
            },
            "scales": {
                "x": {"ticks": {"color": MUTED, "font": {"size": 30}, "maxRotation": 0, "autoSkip": False,
                                "padding": 14},
                      "grid": {"display": False}, "border": {"display": True, "color": "rgba(255,255,255,0.22)"}},
                "y": {"min": 0, "max": 100,
                      "ticks": {"color": MUTED, "font": {"size": 30}, "stepSize": 25, "padding": 18,
                                "callback": PERCENT_TICK},
                      "grid": {"color": "rgba(255,255,255,0.07)", "lineWidth": 1.5}, "border": {"display": False}},
            },
        },
    }


def build_report(
    database: Database, report_day: date, days: int = DEFAULT_REPORT_DAYS
) -> Report:
    start = report_day - timedelta(days=days - 1)
    spine = _date_spine(start, report_day)
    # Commits, sessions and prompts are no longer charted; yesterday's totals stay in the local summary.
    totals = {"commits": 0, "sessions": 0, "prompts": 0}
    for row in database.series(report_day, report_day):
        if row["metric"] in ("sessions", "prompts") or (row["metric"], row["harness"]) == ("commits", "git"):
            totals[row["metric"]] += int(row["count"])
    content = (
        f"**Agentic productivity — {report_day.isoformat()}**\n"
        f"Commits: **{totals['commits']}** · Sessions: **{totals['sessions']}** · "
        f"Prompts: **{totals['prompts']}**"
    )
    combined = database.combined_reporting_start()
    if combined is not None and start < combined:
        prior = date.fromordinal(combined.toordinal() - 1)
        content += f"\nHistory through {prior.isoformat()} is Mac-only."
    notes: list[str] = []
    for row in database.machine_coverage_rows(report_day, report_day):
        status = str(row["status"])
        if status in {"full", "absent"}:
            continue
        label = "unsupported" if status == "unavailable" else status
        machine = str(row["machine"])
        harness = str(row["harness"])
        notes.append(f"{machine} {harness} {label}")
    if combined is not None and report_day >= combined:
        cloud_rows = [
            row
            for row in database.machine_coverage_rows(report_day, report_day)
            if row["machine"] == "cloud" and row["harness"] not in {"Git", "cloud collector"}
        ]
        if not cloud_rows:
            notes.append("cloud missing")
        else:
            day_end = datetime.combine(report_day + timedelta(days=1), time.min, local_timezone())
            if any(datetime.fromisoformat(row["collected_at"]) < day_end for row in cloud_rows):
                notes.insert(0, "cloud incomplete")
            last_seen = next(
                (
                    row["last_seen_at"]
                    for row in database.machines()
                    if row["machine"] == "cloud"
                ),
                None,
            )
            if last_seen:
                seen = datetime.fromisoformat(str(last_seen))
                if seen.date() < report_day:
                    notes.append("cloud stale")
    if notes:
        content += "\nCoverage: " + "; ".join(notes[:8]) + "."
    placement = {row["day"]: row for row in database.user_message_series(start, report_day)}
    counts: list[tuple[int, int] | None] = []
    for day in spine:
        row = placement.get(day.isoformat(), {})
        local, cloud = row.get("local_count") or 0, row.get("cloud_count") or 0
        counts.append((local, cloud) if row.get("available") and local + cloud else None)
    measured_days = sum(item is not None for item in counts)
    placement_days = min(days, 14 if measured_days <= 14 else 30 if measured_days <= 30 else 90)
    chart = Chart("local-vs-cloud.png", _placement_config(spine, counts, placement_days))
    day_cloud = _cloud_share(counts[-1:])
    last = placement.get(report_day.isoformat(), {})
    if day_cloud is not None:
        content += (f"\nYour messages: Local **{last['local_count']}** ({100 - day_cloud:.1f}%) · "
                    f"Cloud **{last['cloud_count']}** ({day_cloud:.1f}%).")
    else:
        content += "\nYour messages: **no measured percentage** for this day."
    if last.get("unknown_count"):
        content += f"\nUnknown message location: {last['unknown_count']} messages, excluded from percentages."
    content += "\nHuman messages only, from BB + Cloudroom; automated messages and retries excluded."
    return Report(report_day, content, (chart,), totals)


def render_chart(chart: Chart, *, timeout: int = 20) -> bytes:
    config = json.dumps(chart.config, separators=(",", ":"))
    for function in JAVASCRIPT:
        config = config.replace(json.dumps(function), function)
    body = json.dumps(
        {
            "version": "4",
            "width": CHART_WIDTH,
            "height": CHART_HEIGHT,
            "devicePixelRatio": 1,
            "backgroundColor": BACKGROUND,
            "format": "png",
            "chart": config,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    request = urllib.request.Request(
        QUICKCHART_URL,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Corral/agentic-productivity"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            image = response.read()
            if response.status != 200 or not image.startswith(b"\x89PNG"):
                raise RuntimeError("chart service returned an invalid image")
            return image
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"chart service returned HTTP {error.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("chart service is unreachable") from None


def _multipart(files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = "corral-" + secrets.token_hex(16)
    payload = {
        "allowed_mentions": {"parse": []},
        "attachments": [
            {"id": index, "filename": filename}
            for index, (filename, _) in enumerate(files)
        ],
    }
    parts: list[bytes] = []

    def add(value: bytes) -> None:
        parts.append(b"--" + boundary.encode("ascii") + b"\r\n" + value + b"\r\n")

    add(
        b'Content-Disposition: form-data; name="payload_json"\r\n'
        b"Content-Type: application/json\r\n\r\n"
        + json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    for index, (filename, image) in enumerate(files):
        add(
            f'Content-Disposition: form-data; name="files[{index}]"; filename="{filename}"\r\n'.encode(
                "utf-8"
            )
            + b"Content-Type: image/png\r\n\r\n"
            + image
        )
    parts.append(b"--" + boundary.encode("ascii") + b"--\r\n")
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post_discord(webhook: str, report: Report, images: list[bytes], *, timeout: int = 20) -> None:
    files = [(chart.filename, image) for chart, image in zip(report.charts, images, strict=True)]
    # Summaries stay local; Discord is images-only (ADR 0009).
    body, content_type = _multipart(files)
    request = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": content_type, "User-Agent": "Corral/agentic-productivity"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status not in {200, 204}:
                raise RuntimeError(f"Discord returned HTTP {response.status}")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Discord returned HTTP {error.code}") from None
    except urllib.error.URLError:
        raise RuntimeError("Discord is unreachable") from None


def mock_delivery(report: Report) -> dict[str, Any]:
    images = [MOCK_PNG for _ in report.charts]
    body, content_type = _multipart(
        [(chart.filename, image) for chart, image in zip(report.charts, images, strict=True)],
    )
    if not content_type.startswith("multipart/form-data; boundary="):
        raise RuntimeError("mock multipart content type is invalid")
    for chart in report.charts:
        if chart.filename.encode("utf-8") not in body:
            raise RuntimeError(f"mock attachment missing: {chart.filename}")
    return {
        "delivered": True,
        "network": False,
        "attachments": [chart.filename for chart in report.charts],
        "bytes": len(body),
        "totals": report.totals,
    }


def validate_webhook(value: str) -> str:
    webhook = value.strip()
    allowed = (
        "https://discord.com/api/webhooks/",
        "https://discordapp.com/api/webhooks/",
        "https://canary.discord.com/api/webhooks/",
    )
    if not webhook.startswith(allowed) or len(webhook) < 60:
        raise ValueError("expected a Discord webhook URL")
    return webhook


def store_webhook(webhook: str) -> None:
    value = validate_webhook(webhook)
    completed = subprocess.run(
        [
            "/usr/bin/security",
            "add-generic-password",
            "-U",
            "-a",
            getpass.getuser(),
            "-s",
            KEYCHAIN_SERVICE,
            "-w",
            value,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=10,
    )
    if completed.returncode != 0:
        raise RuntimeError("could not store the webhook in macOS Keychain")


def load_webhook(*, timeout: int = 10) -> str | None:
    security = Path("/usr/bin/security")
    if not security.exists():
        return None
    completed = subprocess.run(
        [
            str(security),
            "find-generic-password",
            "-w",
            "-a",
            getpass.getuser(),
            "-s",
            KEYCHAIN_SERVICE,
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=timeout,
    )
    if completed.returncode != 0:
        return None
    try:
        return validate_webhook(completed.stdout)
    except ValueError:
        return None
