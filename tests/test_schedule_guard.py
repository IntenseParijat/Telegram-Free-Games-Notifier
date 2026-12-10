from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from schedule_guard import (
    DEFAULT_INTERVAL_HOURS,
    load_last_successful_scan,
    parse_utc_timestamp,
    record_successful_scan,
    scan_is_due,
)


class ScheduleGuardTests(unittest.TestCase):
    def test_default_interval_comes_from_project_configuration(self):
        self.assertEqual(DEFAULT_INTERVAL_HOURS, 6)

    def setUp(self):
        self.now = datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)

    def test_missing_state_allows_first_scan(self):
        self.assertTrue(scan_is_due(None, now=self.now))

    def test_scan_is_not_due_before_six_hours(self):
        last = self.now - timedelta(hours=5, minutes=59, seconds=59)
        self.assertFalse(scan_is_due(last, now=self.now))

    def test_scan_is_due_at_six_hour_boundary(self):
        last = self.now - timedelta(hours=6)
        self.assertTrue(scan_is_due(last, now=self.now))

    def test_scan_remains_due_after_a_missed_hourly_heartbeat(self):
        last = self.now - timedelta(hours=7, minutes=10)
        self.assertTrue(scan_is_due(last, now=self.now))

    def test_future_timestamp_beyond_clock_tolerance_fails_open(self):
        last = self.now + timedelta(minutes=6)
        self.assertTrue(scan_is_due(last, now=self.now))

    def test_naive_timestamp_is_rejected(self):
        self.assertIsNone(parse_utc_timestamp("2026-12-11T03:00:00"))

    def test_timestamp_with_offset_is_normalized_to_utc(self):
        parsed = parse_utc_timestamp("2026-12-11T08:30:00+05:30")
        self.assertEqual(parsed, datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc))

    def test_record_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "scheduler_state.json"
            recorded = record_successful_scan(path, now=self.now)
            loaded = load_last_successful_scan(path)
            self.assertEqual(loaded, recorded)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["last_successful_scan_at"], "2026-12-11T03:00:00Z")

    def test_corrupt_state_fails_open(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "scheduler_state.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertIsNone(load_last_successful_scan(path))
            self.assertTrue(scan_is_due(load_last_successful_scan(path), now=self.now))


