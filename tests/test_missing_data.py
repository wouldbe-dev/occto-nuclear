"""欠測まわりの回帰テスト。実行: python -m unittest discover tests"""

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import fetch_occto
from build_site import build_data_payload
from migrate_sqlite_to_csv import migrate
from occto_core import (
    find_incomplete_days,
    format_slot_dt,
    make_output_safe,
    read_year_csv,
    upsert_records_by_business_year,
    year_csv_path,
)

make_output_safe()

FULL = 440000.0  # 高浜（定格 826〜870MW）のほぼ定格出力 (kWh/30分)


def day_rows(day, plant, unit, values):
    if not isinstance(values, list):
        values = [values] * 48
    return [
        (format_slot_dt(day, h, m), plant, unit, v)
        for (h, m), v in zip(fetch_occto.VALID_SLOTS, values)
    ]


class MissingDataTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name)

    def save(self, *row_lists):
        upsert_records_by_business_year([r for rows in row_lists for r in rows], self.raw)

    def test_one_unit_missing_is_incomplete(self):
        self.save(
            *[day_rows(f"2026-12-{d}", "高浜", "１号機", FULL) for d in (17, 18, 19)],
            *[day_rows(f"2026-12-{d}", "女川", "2号機", FULL) for d in (17, 19)],
        )
        self.assertEqual(find_incomplete_days(self.raw), (date(2026, 12, 19), [date(2026, 12, 18)]))

    def test_latest_day_missing_for_one_unit(self):
        self.save(
            *[day_rows(f"2026-12-{d}", "高浜", "１号機", FULL) for d in (17, 18)],
            day_rows("2026-12-17", "女川", "2号機", FULL),
        )
        self.assertEqual(find_incomplete_days(self.raw)[1], [date(2026, 12, 18)])

    def test_update_range_covers_recent_days_and_old_gap(self):
        days = [date(2026, 11, 1) + timedelta(days=i) for i in range(50)]
        self.save(*[day_rows(d.isoformat(), "高浜", "１号機", FULL) for d in days if d != date(2026, 11, 10)])
        ranges = fetch_occto.compute_fetch_ranges(self.raw, "update", True, None, date(2026, 12, 21))
        self.assertEqual(ranges, [(date(2026, 11, 10),) * 2, (date(2026, 12, 8), date(2026, 12, 21))])

    def test_blank_round_trip_and_no_overwrite(self):
        self.save(day_rows("2026-12-17", "高浜", "１号機", [None] + [FULL] * 47))
        self.save(day_rows("2026-12-17", "高浜", "１号機", [0.0] + [None] * 47))
        got = read_year_csv(year_csv_path(2026, self.raw))
        self.assertEqual([got[k] for k in sorted(got)], [0.0] + [FULL] * 47)

    def test_blank_between_high_output_is_missing(self):
        self.save(day_rows("2026-12-17", "高浜", "１号機", [FULL] * 20 + [None] * 10 + [FULL] * 18))
        p = build_data_payload(self.raw)
        self.assertEqual(p["missingRuns"], [[0, "2026-12-17 10:30", "2026-12-17 15:00"]])
        self.assertEqual(p["daily"]["partialHours"], {"0|0": 19.0})
        self.assertEqual(p["recent30m"]["mwh"][0].count(None), 10)

    def test_blank_after_shutdown_is_stopped(self):
        self.save(
            day_rows("2026-12-17", "高浜", "１号機", [FULL] * 10 + [200000.0, 30000.0] + [None] * 36),
            day_rows("2026-12-18", "高浜", "１号機", [None] * 48),
            day_rows("2026-12-19", "高浜", "１号機", [None] * 10 + [20000.0] + [FULL] * 37),
        )
        p = build_data_payload(self.raw)
        self.assertEqual((p["missingRuns"], p["daily"]["partialHours"]), ([], {}))
        self.assertEqual(p["daily"]["mwh"][0][1], 0)

    def test_known_outage_inside_blank_run_is_stopped(self):
        days = [date(2025, 3, 1) + timedelta(days=i) for i in range(86)]  # 〜 2025-05-25
        self.save(
            day_rows("2025-02-28", "美浜", "３号機", 410000.0),
            *[day_rows(d.isoformat(), "美浜", "３号機", None) for d in days],
            day_rows("2025-05-26", "美浜", "３号機", 410000.0),
        )
        p = build_data_payload(self.raw)
        self.assertEqual(p["missingRuns"], [
            [0, "2025-03-01 00:30", "2025-03-02 11:00"],
            [0, "2025-05-23 18:30", "2025-05-26 00:00"],
        ])
        mwh = dict(zip(p["daily"]["dates"], p["daily"]["mwh"][0]))
        self.assertEqual((mwh["2025-03-01"], mwh["2025-04-01"], mwh["2025-05-24"]), (None, 0, None))

    def test_unregistered_unit_is_warned(self):
        self.save(day_rows("2026-12-17", "新設", "1号機", FULL))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            build_data_payload(self.raw)
        self.assertIn("::warning::定格出力が未登録の号機があります: 新設 1号機", out.getvalue())

    def test_blank_across_year_files(self):
        self.save(
            day_rows("2025-12-31", "高浜", "１号機", [FULL] * 40 + [None] * 8),
            day_rows("2026-01-01", "高浜", "１号機", [None] * 4 + [FULL] * 44),
        )
        self.assertEqual(
            build_data_payload(self.raw)["missingRuns"], [[0, "2025-12-31 20:30", "2026-01-01 02:00"]]
        )


class SafetyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name)
        upsert_records_by_business_year(day_rows("2026-12-20", "高浜", "１号機", FULL), self.raw)

    def test_check_fresh(self):
        fetch_occto.check_fresh(self.raw, date(2026, 12, 23))
        with self.assertRaises(RuntimeError):
            fetch_occto.check_fresh(self.raw, date(2026, 12, 24))

    def test_empty_response_is_error(self):
        with (
            mock.patch.dict(sys.modules, {"requests": mock.MagicMock()}),
            mock.patch.object(fetch_occto, "acquire_occto_cookie", return_value=""),
            mock.patch.object(fetch_occto, "fetch_chunk", return_value=[]),
            mock.patch.object(fetch_occto.time, "sleep"),
            self.assertRaises(RuntimeError),
        ):
            fetch_occto.run_fetch(self.raw, "update", True, None, date(2026, 12, 21), False)

    def test_migrate_refuses_to_overwrite(self):
        with self.assertRaises(SystemExit):
            migrate(self.raw / "none.db", self.raw)


if __name__ == "__main__":
    unittest.main()
