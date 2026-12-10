"""Six-hour scan cadence guard for the hourly GitHub Actions heartbeat."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config


DEFAULT_STATE = Path("data/scheduler_state.json")
DEFAULT_INTERVAL_HOURS = config.RUN_INTERVAL_HOURS
FUTURE_CLOCK_TOLERANCE = timedelta(minutes=5)


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp and normalize it to UTC; reject naive values."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def load_last_successful_scan(path: Path = DEFAULT_STATE) -> datetime | None:
    """Return the last successful scan time; malformed/missing state fails open."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Warning:Could not read scan timer state ({exc}); allowing a scan.", file=sys.stderr)
        return None

    if not isinstance(payload, dict) or payload.get("version") != 1:
        print("Warning:Scan timer state has an unknown format; allowing a scan.", file=sys.stderr)
        return None
    timestamp = parse_utc_timestamp(payload.get("last_successful_scan_at"))
    if timestamp is None:
        print("Warning:Scan timer timestamp is invalid; allowing a scan.", file=sys.stderr)
    return timestamp


def scan_is_due(
    last_successful_scan_at: datetime | None,
    *,
    now: datetime,
    interval_hours: float = DEFAULT_INTERVAL_HOURS,
) -> bool:
    """Return True when the minimum interval elapsed; tolerate missing/future state."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if interval_hours <= 0:
        raise ValueError("interval_hours must be positive")
    if last_successful_scan_at is None:
        return True

    now_utc = now.astimezone(timezone.utc)
    last_utc = last_successful_scan_at.astimezone(timezone.utc)
    if last_utc > now_utc + FUTURE_CLOCK_TOLERANCE:
        # A clock jump or damaged state must not suppress scans for hours.
        return True
    return now_utc - last_utc >= timedelta(hours=interval_hours)


def record_successful_scan(path: Path = DEFAULT_STATE, *, now: datetime | None = None) -> datetime:
    """Atomically persist the completion time after a successful notifier run."""
    recorded_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = {
        "version": 1,
        "last_successful_scan_at": recorded_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(path)
    return recorded_at


def command_check(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    last = load_last_successful_scan(args.state)
    due = scan_is_due(last, now=now, interval_hours=args.interval_hours)

    if last is None:
        reason = "no previous successful scan is recorded"
    else:
        elapsed = now - last
        reason = f"last successful scan was {elapsed.total_seconds() / 3600:.2f} hours ago"

    if due:
        print(f"Scan is due: {reason}.")
    else:
        remaining = timedelta(hours=args.interval_hours) - (now - last)
        print(f"Scan is not due: {reason}; retry in about {max(remaining.total_seconds(), 0) / 60:.0f} minutes.")

    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"should_run={'true' if due else 'false'}\n")
    return 0


def command_record(args: argparse.Namespace) -> int:
    recorded_at = record_successful_scan(args.state)
    print(f"Recorded successful scan completion at {recorded_at.isoformat()}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="check whether the six-hour interval has elapsed")
    check.add_argument("--state", type=Path, default=DEFAULT_STATE)
    check.add_argument("--interval-hours", type=float, default=DEFAULT_INTERVAL_HOURS)
    check.add_argument("--github-output", type=Path)
    check.set_defaults(func=command_check)

    record = commands.add_parser("record", help="record a successful notifier completion")
    record.add_argument("--state", type=Path, default=DEFAULT_STATE)
    record.set_defaults(func=command_record)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
