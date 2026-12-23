"""欧州版（ENTSO-E）の解析・保存・取得計画のテスト。通信はしない。"""

import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import build_europe as be
import europe_core as ec
import fetch_europe as fe
import import_europe_files as imp

DAY = date(2026, 12, 10)


def series(eic, points, resolution="PT60M", curve="A03", direction="in", end="2026-12-11T00:00Z"):
    pts = "".join(f"<Point><position>{p}</position><quantity>{q}</quantity></Point>" for p, q in points)
    return (
        f"<TimeSeries><mRID>1</mRID><{direction}BiddingZone_Domain.mRID>X</{direction}BiddingZone_Domain.mRID>"
        f"<curveType>{curve}</curveType><MktPSRType><psrType>B14</psrType><PowerSystemResources><mRID>{eic}</mRID>"
        f"<name>N{eic}</name></PowerSystemResources></MktPSRType><Period><timeInterval><start>2026-12-10T00:00Z</start>"
        f"<end>{end}</end></timeInterval><resolution>{resolution}</resolution>{pts}</Period></TimeSeries>"
    )


def doc(*items):
    return f'<GL_MarketDocument xmlns="urn:test">{"".join(items)}</GL_MarketDocument>'.encode()


def hourly(xml, eic="A"):
    return ec.to_hourly(ec.parse_generation(xml)[0][eic], DAY)


class ParseTest(unittest.TestCase):
    def test_omitted_points_repeat_previous_value(self):
        self.assertEqual(hourly(doc(series("A", [(1, 900), (3, 800)]))), [900.0, 900.0] + [800.0] * 22)

    def test_a01_curve_does_not_fill_gaps(self):
        self.assertEqual(hourly(doc(series("A", [(1, 900), (3, 800)], curve="A01")))[:4], [900.0, None, 800.0, None])

    def test_quarter_hours_are_averaged(self):
        self.assertEqual(hourly(doc(series("A", [(1, 100), (2, 200), (3, 300), (4, 400), (5, 40)], "PT15M")))[:2], [250.0, 40.0])

    def test_hours_after_period_end_stay_blank(self):
        h = hourly(doc(series("A", [(1, 900)], end="2026-12-10T02:00Z")))
        self.assertEqual(h[:3], [900.0, 900.0, None])

    def test_consumption_counts_as_zero_output(self):
        self.assertEqual(hourly(doc(series("A", [(1, 30)], direction="out"))), [0.0] * 24)

    def test_generation_wins_over_consumption(self):
        h = hourly(doc(series("A", [(1, 30)], direction="out"), series("A", [(1, 500)], end="2026-12-10T01:00Z")))
        self.assertEqual(h[:2], [500.0, 0.0])

    def test_no_data_reason(self):
        ack = b'<Acknowledgement_MarketDocument xmlns="u"><Reason><text>No matching data found</text></Reason></Acknowledgement_MarketDocument>'
        self.assertIn("No matching data", ec.no_data_reason(ack))
        self.assertIsNone(ec.no_data_reason(doc()))


class FalseZeroTest(unittest.TestCase):
    def test_zero_between_high_output_is_missing(self):
        self.assertEqual(ec.blank_false_zeros([1000, 0, 0, 990], 48), [1000, None, None, 990])

    def test_real_outages_are_kept(self):
        for vals in ([1000, 0, 0, 300, 900], [1000, 400, 0, 0], [0, 0, 1000], [1000, 0, 0, 0, 1000]):
            self.assertEqual(ec.blank_false_zeros(vals, 2), vals)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_blank_does_not_erase_and_months_are_split(self):
        k, k2 = ("2026-12-01", "FR", "A"), ("2026-11-30", "FR", "A")
        ec.upsert_units({k: [1.5] * 24, k2: [2.0] * 24}, self.base)
        self.assertEqual(ec.upsert_units({k: [None] * 23 + [7.0]}, self.base), 1)
        self.assertEqual([p.name for p in ec.list_unit_files(self.base)], ["units_2026-11.csv.gz", "units_2026-12.csv.gz"])
        self.assertEqual(ec.read_units(self.base / "units_2026-12.csv.gz")[k], [1.5] * 23 + [7.0])

    def test_same_content_gives_identical_file(self):
        rows = {("2026-12-01", "FR", "A"): [1.5] * 24}
        ec.upsert_units(rows, self.base)
        before = (self.base / "units_2026-12.csv.gz").read_bytes()
        self.assertEqual(ec.upsert_units(rows, self.base), 0)
        self.assertEqual((self.base / "units_2026-12.csv.gz").read_bytes(), before)

    def test_partial_national_day_does_not_replace_full_day(self):
        k = ("2026-12-01", "FR")
        ec.upsert_national({k: (1000.0, 24)}, self.base)
        ec.upsert_national({k: (300.0, 7)}, self.base)
        self.assertEqual(ec.read_national(self.base)[k], (1000.0, 24))

    def test_check_fresh(self):
        ec.upsert_national({("2026-12-20", c): (1.0, 24) for c in ec.COUNTRIES}, self.base)
        fe.check_fresh(self.base, date(2026, 12, 22))
        with self.assertRaises(RuntimeError):
            fe.check_fresh(self.base, date(2026, 12, 26))


class BuildTest(unittest.TestCase):
    def build(self, rows, days=3):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ec.upsert_national({((DAY + timedelta(days=i)).isoformat(), c): (2400.0, 24) for i in range(days) for c in ec.COUNTRIES}, base)
            ec.upsert_units(rows, base)
            return be.build_payload(base)

    def unit(self, payload, label):
        return next(u for u in payload["units"] if u["label"] == label)

    def test_two_turbines_are_added_and_one_missing_means_no_data(self):
        g11, g12 = "44W-T-YV-1000003", "44W-T-YV-1000011"
        p = self.build({
            ("2026-12-10", "FI", g11): [250.0] * 24, ("2026-12-10", "FI", g12): [240.0] * 20 + [None] * 4,
            ("2026-12-11", "FI", g11): [250.0] * 24,
        })
        u = self.unit(p, "Loviisa 1")
        self.assertEqual((u["mwh"], u["partial"]), ([490 * 20, None, None], {0: 20}))

    def test_false_zero_across_midnight_becomes_missing(self):
        e = "18WTRL1-12345-BC"
        p = self.build({
            ("2026-12-10", "ES", e): [1000.0] * 23 + [0.0], ("2026-12-11", "ES", e): [0.0] + [1000.0] * 23,
            ("2026-12-12", "ES", e): [0.0] * 24,
        })
        u = self.unit(p, "Trillo")
        self.assertEqual((u["mwh"], u["partial"]), ([23000, 23000, 0], {0: 23, 1: 23}))

    def test_trailing_zero_is_checked_against_national_total(self):
        e = "49W000000000055V"
        day2 = "2026-12-11"
        rows = {("2026-12-10", "NL", e): [480.0] * 24, (day2, "NL", e): [0.0] * 24}
        # 国別合計が 0 なら本当の停止、発電が続いていれば未公表とみなす
        for total, expected in ((0.0, 0.0), (11500.0, None)):
            by_eic = {e: {d: list(v) for (d, _, _), v in rows.items()}}
            be.drop_unconfirmed_zeros(by_eic, {(day2, "NL"): (total, 24)})
            self.assertEqual(by_eic[e][day2], [expected] * 24)

    def test_page_has_no_unfilled_placeholder(self):
        self.assertNotIn("@@", be.render_html())


class ImportTest(unittest.TestCase):
    HEADER = "\t".join(["DateTime(UTC)", "ResolutionCode", "AreaCode", "AreaDisplayName", "AreaTypeCode", "AreaMapCode",
        "GenerationUnitCode", "GenerationUnitName", "GenerationUnitType", "ActualGenerationOutput[MW]", "ActualConsumption[MW]", "UpdateTime(UTC)"])

    def row(self, time, area="FR", eic="A", kind="Nuclear", gen="", use="", res="PT60M"):
        return "\t".join([f"2026-12-10 {time}:00", res, "X", "X", "CTA", area, eic, "N", kind, gen, use, "t"])

    def parse(self, *rows):
        import io
        return imp.parse_file(io.BytesIO(("\ufeff" + "\r\n".join([self.HEADER, *rows]) + "\r\n").encode()))[0]

    def test_only_target_nuclear_rows_are_used(self):
        rows = self.parse(self.row("00:00", gen="900"), self.row("01:00", use="20"), self.row("00:00", area="SE3", eic="B", gen="5"),
                          self.row("00:00", eic="C", kind="Fossil Gas", gen="7"), self.row("02:00", gen="100", res="PT15M"), self.row("02:15", gen="200", res="PT15M"))
        self.assertEqual(rows, {("2026-12-10", "FR", "A"): [900.0, 0.0, 150.0] + [None] * 21})

    def test_changed_columns_are_rejected(self):
        import io
        with self.assertRaises(ValueError):
            imp.parse_file(io.BytesIO(b"a\tb\n"))

    def test_months_are_found_in_zip_and_old_ones_skipped(self):
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "files.zip"
            with zipfile.ZipFile(path, "w") as z:
                for m in ("2023_12", "2024_01", "2024_02"):
                    z.writestr(f"{m}_ActualGenerationOutputPerGenerationUnit_16.1.A_r3.csv", "")
                z.writestr("2024_01_AggregatedGenerationPerType_16.1.B_C_r3.csv", "")
            self.assertEqual(list(imp.find_months([path], date(2024, 1, 1))), ["2024-01", "2024-02"])


class PlanTest(unittest.TestCase):
    def test_recent_always_and_backfill_newest_first(self):
        start = DAY - timedelta(days=20)
        have = {((DAY - timedelta(days=i)).isoformat(), c) for i in range(15) for c in ec.COUNTRIES}
        empty = {((DAY - timedelta(days=15)).isoformat(), "FR")}
        jobs = fe.plan_unit_days(have, empty, DAY, start, 5)
        self.assertEqual(len(jobs), 14 * len(ec.COUNTRIES) + 5)
        self.assertEqual({d for _, d in jobs[-5:]}, {DAY - timedelta(days=15)})
        self.assertNotIn(("FR", DAY - timedelta(days=15)), jobs)


class ClientTest(unittest.TestCase):
    def test_token_never_appears_in_errors(self):
        import types

        class Boom(Exception):
            pass

        def get(url, params, timeout):
            raise Boom(f"{url}?securityToken={params['securityToken']}")

        fake = types.SimpleNamespace(get=get, RequestException=Boom)
        with mock.patch.dict(sys.modules, {"requests": fake}), mock.patch.object(fe.time, "sleep"):
            with self.assertRaises(fe.ApiError) as cm:
                fe.Client("SECRET").get(documentType="A73")
        self.assertNotIn("SECRET", str(cm.exception))


class MasterTest(unittest.TestCase):
    def test_reactor_master_is_consistent(self):
        eics = [e for r in ec.REACTORS for e in r[4]]
        self.assertEqual(len(eics), len(set(eics)))
        self.assertEqual({r[0] for r in ec.REACTORS}, set(ec.COUNTRIES))
        self.assertTrue(all(r[3] > 0 and r[4] for r in ec.REACTORS))


if __name__ == "__main__":
    unittest.main()
