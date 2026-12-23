"""欧州（ENTSO-E Transparency Platform）の原子力発電実績を扱う共通モジュール。

保存形式（時刻はすべて UTC、値はその 1 時間の平均出力 MW = 発電量 MWh）:
- data/europe/units_YYYY-MM.csv.gz : 発電機別。1 行 = 1 日 × 1 発電機。空欄は未公表。
- data/europe/national.csv.gz      : 国別の原子力合計（日別 MWh と、値のある時間数）。
- data/europe/empty_days.csv       : 問い合わせても号機別データが無かった過去の日。
"""

from __future__ import annotations

import csv
import gzip
import io
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
EUROPE_DIR = PROJECT_ROOT / "data" / "europe"
API_URL = "https://web-api.tp.entsoe.eu/api"
START_DATE = date(2024, 1, 1)
HOURS = 24

Values = List[Optional[float]]
UnitRows = Dict[Tuple[str, str, str], Values]  # (日, 国, 発電機EIC) -> 24 時間分
NationalRows = Dict[Tuple[str, str], Tuple[float, int]]  # (日, 国) -> (MWh, 値のある時間数)

# 国コード -> (日本語名, ENTSO-E のエリアコード)
COUNTRIES = {
    "FR": ("フランス", "10YFR-RTE------C"),
    "ES": ("スペイン", "10YES-REE------0"),
    "SE": ("スウェーデン", "10YSE-1--------K"),
    "FI": ("フィンランド", "10YFI-1--------U"),
    "CZ": ("チェコ", "10YCZ-CEPS-----N"),
    "CH": ("スイス", "10YCH-SWISSGRIDZ"),
    "SK": ("スロバキア", "10YSK-SEPS-----K"),
    "BE": ("ベルギー", "10YBE----------2"),
    "BG": ("ブルガリア", "10YCA-BULGARIA-R"),
    "HU": ("ハンガリー", "10YHU-MAVIR----U"),
    "RO": ("ルーマニア", "10YRO-TEL------P"),
    "SI": ("スロベニア", "10YSI-ELES-----O"),
    "NL": ("オランダ", "10YNL----------L"),
}

# (国, 発電所, 号機, 定格 MW, 発電機EIC)。1 基に発電機が 2 台ある炉は EIC を 2 つ持つ。
# 定格は ENTSO-E の設備容量（A71）。発電所単位でしか載っていない国は基数で割った値、
# チェコは発電端の値で実績と合わず、閉鎖した炉は載っていないため、送電端の値を入れている。
REACTORS = [
    ("FR", "Belleville", "1", 1310, ("17W100P100P0090I",)),
    ("FR", "Belleville", "2", 1310, ("17W100P100P0091G",)),
    ("FR", "Blayais", "1", 910, ("17W100P100P0092E",)),
    ("FR", "Blayais", "2", 910, ("17W100P100P0093C",)),
    ("FR", "Blayais", "3", 910, ("17W100P100P0094A",)),
    ("FR", "Blayais", "4", 910, ("17W100P100P00958",)),
    ("FR", "Bugey", "2", 910, ("17W100P100P00966",)),
    ("FR", "Bugey", "3", 910, ("17W100P100P00974",)),
    ("FR", "Bugey", "4", 880, ("17W100P100P00982",)),
    ("FR", "Bugey", "5", 880, ("17W100P100P01004",)),
    ("FR", "Cattenom", "1", 1300, ("17W100P100P01012",)),
    ("FR", "Cattenom", "2", 1300, ("17W100P100P0103Z",)),
    ("FR", "Cattenom", "3", 1300, ("17W100P100P0104X",)),
    ("FR", "Cattenom", "4", 1300, ("17W100P100P0105V",)),
    ("FR", "Chinon", "1", 905, ("17W100P100P0106T",)),
    ("FR", "Chinon", "2", 905, ("17W100P100P0107R",)),
    ("FR", "Chinon", "3", 905, ("17W100P100P0108P",)),
    ("FR", "Chinon", "4", 905, ("17W100P100P0109N",)),
    ("FR", "Chooz", "1", 1500, ("17W100P100P01101",)),
    ("FR", "Chooz", "2", 1500, ("17W100P100P0112Y",)),
    ("FR", "Civaux", "1", 1495, ("17W100P100P0113W",)),
    ("FR", "Civaux", "2", 1495, ("17W100P100P0114U",)),
    ("FR", "Cruas", "1", 915, ("17W100P100P0115S",)),
    ("FR", "Cruas", "2", 915, ("17W100P100P0116Q",)),
    ("FR", "Cruas", "3", 915, ("17W100P100P0118M",)),
    ("FR", "Cruas", "4", 915, ("17W100P100P0119K",)),
    ("FR", "Dampierre", "1", 890, ("17W100P100P0120Z",)),
    ("FR", "Dampierre", "2", 890, ("17W100P100P0121X",)),
    ("FR", "Dampierre", "3", 890, ("17W100P100P0122V",)),
    ("FR", "Dampierre", "4", 890, ("17W100P100P0123T",)),
    ("FR", "Flamanville", "1", 1330, ("17W100P100P0126N",)),
    ("FR", "Flamanville", "2", 1330, ("17W100P100P0127L",)),
    ("FR", "Flamanville", "3", 1620, ("17W100P100P03639",)),
    ("FR", "Golfech", "1", 1310, ("17W100P100P0128J",)),
    ("FR", "Golfech", "2", 1310, ("17W100P100P0129H",)),
    ("FR", "Gravelines", "1", 910, ("17W100P100P0130W",)),
    ("FR", "Gravelines", "2", 910, ("17W100P100P0131U",)),
    ("FR", "Gravelines", "3", 910, ("17W100P100P0132S",)),
    ("FR", "Gravelines", "4", 910, ("17W100P100P0133Q",)),
    ("FR", "Gravelines", "5", 910, ("17W100P100P0135M",)),
    ("FR", "Gravelines", "6", 910, ("17W100P100P0136K",)),
    ("FR", "Nogent", "1", 1310, ("17W100P100P0137I",)),
    ("FR", "Nogent", "2", 1310, ("17W100P100P0138G",)),
    ("FR", "Paluel", "1", 1330, ("17W100P100P0139E",)),
    ("FR", "Paluel", "2", 1330, ("17W100P100P0140T",)),
    ("FR", "Paluel", "3", 1330, ("17W100P100P0141R",)),
    ("FR", "Paluel", "4", 1330, ("17W100P100P0142P",)),
    ("FR", "Penly", "1", 1330, ("17W100P100P0143N",)),
    ("FR", "Penly", "2", 1330, ("17W100P100P0144L",)),
    ("FR", "Saint-Alban", "1", 1335, ("17W100P100P0145J",)),
    ("FR", "Saint-Alban", "2", 1335, ("17W100P100P0146H",)),
    ("FR", "Saint-Laurent", "1", 915, ("17W100P100P0147F",)),
    ("FR", "Saint-Laurent", "2", 915, ("17W100P100P0148D",)),
    ("FR", "Tricastin", "1", 915, ("17W100P100P0149B",)),
    ("FR", "Tricastin", "2", 915, ("17W100P100P0150Q",)),
    ("FR", "Tricastin", "3", 915, ("17W100P100P0152M",)),
    ("FR", "Tricastin", "4", 915, ("17W100P100P0153K",)),
    ("ES", "Almaraz", "1", 1011.3, ("18WALZ1-12345-BT",)),
    ("ES", "Almaraz", "2", 1005.8, ("18WALZ2-12345-BJ",)),
    ("ES", "Ascó", "1", 995.8, ("18WASC1-12345-BD",)),
    ("ES", "Ascó", "2", 991.7, ("18WASC2-12345-B3",)),
    ("ES", "Cofrentes", "", 1063.9, ("18WCOF1-12345-B2",)),
    ("ES", "Trillo", "", 1003.4, ("18WTRL1-12345-BC",)),
    ("ES", "Vandellós", "2", 1045.3, ("18WVAN2-12345-BA",)),
    # Forsmark 1 の発電機は名称なしで公表される（EIC の並びと出力から特定）
    ("SE", "Forsmark", "1", 1103, ("46WGU0000000137O", "46WGU0000000138M")),
    ("SE", "Forsmark", "2", 1121, ("46WGU0000000139K", "46WGU0000000140Z")),
    ("SE", "Forsmark", "3", 1172, ("46WGU0000000053U",)),
    ("SE", "Oskarshamn", "3", 1400, ("46WGU0000000009X",)),
    ("SE", "Ringhals", "3", 1081, ("46WGU0000000146N", "46WGU0000000147L")),
    ("SE", "Ringhals", "4", 1134, ("46WGU0000000148J", "46WGU0000000149H")),
    ("FI", "Loviisa", "1", 496, ("44W-T-YV-1000003", "44W-T-YV-1000011")),
    ("FI", "Loviisa", "2", 496, ("44W-T-YV-100003Y", "44W-T-YV-100004W")),
    ("FI", "Olkiluoto", "1", 890, ("44W-T-YV-100005U",)),
    ("FI", "Olkiluoto", "2", 890, ("44W-T-YV-100006S",)),
    ("FI", "Olkiluoto", "3", 1600, ("44W-T-YV-100007Q",)),
    ("CZ", "Dukovany", "1", 468, ("27W-GU-EDUKB1--4",)),
    ("CZ", "Dukovany", "2", 471, ("27W-GU-EDUKB2--0",)),
    ("CZ", "Dukovany", "3", 468, ("27W-GU-EDUKB3--X",)),
    ("CZ", "Dukovany", "4", 471, ("27W-GU-EDUKB4--T",)),
    ("CZ", "Temelín", "1", 1027, ("27W-GU-ETEMG1--P",)),
    ("CZ", "Temelín", "2", 1029, ("27W-GU-ETEMG2--L",)),
    ("CH", "Beznau", "1", 365, ("12W-0000000431-4",)),
    ("CH", "Beznau", "2", 365, ("12W-0000000433-Z",)),
    ("CH", "Gösgen", "", 1020, ("12W-0000000945-0",)),
    ("CH", "Leibstadt", "", 1233, ("12W-0000000438-K",)),
    ("SK", "Bohunice", "3", 500, ("24WG--EBOG31---D", "24WG--EBOG32---8")),
    ("SK", "Bohunice", "4", 500, ("24WG--EBOG41---7", "24WG--EBOG42---2")),
    ("SK", "Mochovce", "1", 480.25, ("24WG--EMOG11---0", "24WG--EMOG12---W")),
    ("SK", "Mochovce", "2", 480.25, ("24WG--EMOG21---V", "24WG--EMOG22---Q")),
    ("SK", "Mochovce", "3", 480.25, ("24WG--EMOG31---P", "24WG--EMOG32---K")),
    ("SK", "Mochovce", "4", 480.25, ("24WG--EMOG41---J", "24WG--EMOG42---E")),
    ("BE", "Doel", "1", 445, ("22WDOELX1150076X",)),
    ("BE", "Doel", "2", 445, ("22WDOELX2150077N",)),
    ("BE", "Doel", "4", 1026, ("22WDOELX41500793",)),
    ("BE", "Tihange", "1", 962, ("22WTIHANG150239G", "22WTIHANG150240V")),
    ("BE", "Tihange", "3", 1030, ("22WTIHANG150242R",)),
    ("BG", "Kozloduy", "5", 1040, ("32W001100100016N",)),
    ("BG", "Kozloduy", "6", 1040, ("32W001100100017L",)),
    ("HU", "Paks", "1", 478.9, ("15WPAKSG1----STK", "15WPAKSG2----STC")),
    ("HU", "Paks", "2", 478.9, ("15WPAKSG3----ST4", "15WPAKSG4----STX")),
    ("HU", "Paks", "3", 478.9, ("15WPAKSG5----STP", "15WPAKSG6----STH")),
    ("HU", "Paks", "4", 478.9, ("15WPAKSG7----ST9", "15WPAKSG8----ST1")),
    ("RO", "Cernavodă", "1", 650, ("30WCERNCERN1---Y",)),
    ("RO", "Cernavodă", "2", 650, ("30WCERNCERN2---T",)),
    ("SI", "Krško", "", 696, ("28W-G-000000041W",)),
    ("NL", "Borssele", "", 485, ("49W000000000055V",)),
]
# 収録期間の途中で公表が始まった炉・閉鎖した炉の (最初の日, 最後の発電日)。実績データで確認した日付。
# この期間の外は、基数や設備利用率の分母に数えない。
LIFETIMES = {
    ("BE", "Doel", "1"): (None, "2025-02-14"),
    ("BE", "Doel", "2"): (None, "2025-11-30"),
    ("BE", "Tihange", "1"): (None, "2025-09-30"),
    ("FR", "Flamanville", "3"): ("2024-12-21", None),
    ("SK", "Mochovce", "4"): ("2026-11-11", None),
}
KNOWN_EICS = {eic for r in REACTORS for eic in r[4]}

_RESOLUTION_MIN = {"PT15M": 15, "PT30M": 30, "PT60M": 60, "PT1H": 60}


def get_token() -> str:
    """環境変数 ENTSOE_TOKEN を返す。Windows では、登録直後でもユーザー環境変数から読む。"""
    token = os.environ.get("ENTSOE_TOKEN", "").strip()
    if not token and sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                token = str(winreg.QueryValueEx(key, "ENTSOE_TOKEN")[0]).strip()
        except OSError:
            pass
    if not token:
        raise RuntimeError("環境変数 ENTSOE_TOKEN が設定されていません。")
    return token


def _tag(elem: ET.Element) -> str:
    return elem.tag.rsplit("}", 1)[-1]


def _parse_utc(text: str) -> datetime:
    return datetime.strptime(text.strip(), "%Y-%m-%dT%H:%MZ")


def no_data_reason(xml_bytes: bytes) -> Optional[str]:
    """データの代わりに返る Acknowledgement 文書なら、その理由を返す。"""
    root = ET.fromstring(xml_bytes)
    if _tag(root) != "Acknowledgement_MarketDocument":
        return None
    return " ".join((e.text or "").strip() for e in root.iter() if _tag(e) == "text") or "理由の記載なし"


def is_false_zero(before: Optional[float], after: Optional[float]) -> bool:
    """0 の区間の直前・直後の値から、誤って 0 と公表された区間かを判定する。

    原子炉は高出力から 0 になった直後に、1 コマで元の出力へは戻れない。
    前後が互いに 80% 以上の水準なら、停止ではなくデータの誤りとみなす。
    """
    if not before or not after:
        return False
    return min(before, after) >= 100 and min(before, after) >= 0.8 * max(before, after)


def blank_false_zeros(values: List[Optional[float]], max_run: int) -> List[Optional[float]]:
    """高出力に挟まれた max_run コマ以下の「0」を None（欠測）に置き換えて返す。"""
    out = list(values)
    i = 0
    while i < len(out):
        if out[i] != 0:
            i += 1
            continue
        j = i
        while j < len(out) and out[j] == 0:
            j += 1
        if i > 0 and j < len(out) and j - i <= max_run and is_false_zero(out[i - 1], out[j]):
            out[i:j] = [None] * (j - i)
        i = j
    return out


def _series_quarters(series: ET.Element) -> Dict[datetime, float]:
    """1 つの TimeSeries を 15 分ごとの MW に展開する。

    curveType A03 では、直前と同じ値のコマが省略されるため、区間の終わりまで値を引き継ぐ。
    """
    curve = next((e.text for e in series if _tag(e) == "curveType"), "A01")
    quarters: Dict[datetime, float] = {}
    for period in (e for e in series if _tag(e) == "Period"):
        info = {_tag(e): (e.text or "").strip() for e in period.iter()}
        resolution = _RESOLUTION_MIN.get(info["resolution"])
        if resolution is None:
            raise ValueError(f"未対応の時間間隔です: {info['resolution']}")
        start, end = _parse_utc(info["start"]), _parse_utc(info["end"])
        points: Dict[int, float] = {}
        for point in (e for e in period if _tag(e) == "Point"):
            p = {_tag(e): (e.text or "").strip() for e in point}
            points[int(p["position"])] = float(p["quantity"])
        value: Optional[float] = None
        for pos in range(1, int((end - start).total_seconds() // 60 // resolution) + 1):
            value = points.get(pos, value if curve == "A03" else None)
            if value is None:
                continue
            for k in range(resolution // 15):
                quarters[start + timedelta(minutes=(pos - 1) * resolution + 15 * k)] = value
    return quarters


def parse_generation(xml_bytes: bytes) -> Tuple[Dict[str, Dict[datetime, float]], Dict[str, str]]:
    """A73 / A75 の応答を {発電機EIC: {時刻: MW}} と {EIC: 名称} にする（A75 の EIC は空文字）。

    停止中の所内消費（outBiddingZone の系列）は発電量 0 として扱う。
    """
    generation: Dict[str, Dict[datetime, float]] = defaultdict(dict)
    consumption: Dict[str, Dict[datetime, float]] = defaultdict(dict)
    names: Dict[str, str] = {}
    for series in ET.fromstring(xml_bytes):
        if _tag(series) != "TimeSeries":
            continue
        eic = ""
        for resource in (e for e in series.iter() if _tag(e) == "PowerSystemResources"):
            for e in resource:
                if _tag(e) == "mRID":
                    eic = (e.text or "").strip()
                elif _tag(e) == "name":
                    names[eic] = (e.text or "").strip()
        is_out = any(_tag(e).startswith("outBiddingZone") for e in series)
        (consumption if is_out else generation)[eic].update(_series_quarters(series))
    for eic, quarters in consumption.items():
        for t in quarters:
            generation[eic].setdefault(t, 0.0)
    return dict(generation), names


def to_hourly(quarters: Dict[datetime, float], day: date, clean: bool = True) -> Values:
    """1 日分の 15 分値を 1 時間平均にする。1 コマも値がない時間は None。"""
    start = datetime(day.year, day.month, day.day)
    slots: List[Optional[float]] = [quarters.get(start + timedelta(minutes=15 * i)) for i in range(HOURS * 4)]
    if clean:
        slots = blank_false_zeros(slots, max_run=len(slots))
    hours: Values = []
    for h in range(HOURS):
        vals = [v for v in slots[h * 4 : h * 4 + 4] if v is not None]
        hours.append(round(max(0.0, sum(vals) / len(vals)), 1) if vals else None)
    return hours


# ---------------------------------------------------------------- 保存と読み込み


def _write_text(path: Path, text: str) -> None:
    """途中で止まっても壊れたファイルが残らないよう、書き終えてから置き換える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    data = text.encode("utf-8")
    # mtime=0: 内容が同じならファイルも同一になり、無駄なコミットが生じない
    tmp.write_bytes(gzip.compress(data, 9, mtime=0) if path.suffix == ".gz" else data)
    os.replace(tmp, path)


def _read_rows(path: Path) -> Iterable[List[str]]:
    raw = path.read_bytes()
    text = (gzip.decompress(raw) if path.suffix == ".gz" else raw).decode("utf-8")
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    return reader


def _to_csv(header: List[str], rows: Iterable[List]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def _num(v: Optional[float]) -> str:
    return "" if v is None else f"{v:g}" if v < 100000 else f"{v:.1f}"


def list_unit_files(base: Path = EUROPE_DIR) -> List[Path]:
    return sorted(p for p in base.glob("units_*.csv.gz") if re.fullmatch(r"units_\d{4}-\d{2}\.csv\.gz", p.name))


def read_units(path: Path) -> UnitRows:
    if not path.exists():
        return {}
    return {(r[0], r[1], r[2]): [float(v) if v else None for v in r[3 : 3 + HOURS]] for r in _read_rows(path)}


def upsert_units(rows: UnitRows, base: Path = EUROPE_DIR) -> int:
    """月別ファイルへ上書き保存し、値が変わった行数を返す。空欄で既存の値は消さない。"""
    by_month: Dict[str, UnitRows] = defaultdict(dict)
    for key, values in rows.items():
        by_month[key[0][:7]][key] = values
    changed = 0
    for month, new_rows in by_month.items():
        path = base / f"units_{month}.csv.gz"
        merged = read_units(path)
        for key, values in new_rows.items():
            old = merged.get(key)
            new = [o if v is None else v for v, o in zip(values, old)] if old else list(values)
            if new != old:
                merged[key] = new
                changed += 1
        header = ["day_utc", "country", "unit_eic"] + [f"h{h:02}" for h in range(HOURS)]
        _write_text(path, _to_csv(header, ([*k, *map(_num, merged[k])] for k in sorted(merged))))
    return changed


def read_national(base: Path = EUROPE_DIR) -> NationalRows:
    path = base / "national.csv.gz"
    if not path.exists():
        return {}
    return {(r[0], r[1]): (float(r[2]), int(r[3])) for r in _read_rows(path)}


def upsert_national(rows: NationalRows, base: Path = EUROPE_DIR) -> None:
    merged = read_national(base)
    for key, (mwh, hours) in rows.items():
        # 一部の時間しか返らなかった場合に、そろっている既存値を減らさない
        if key not in merged or hours >= merged[key][1]:
            merged[key] = (mwh, hours)
    _write_text(
        base / "national.csv.gz",
        _to_csv(["day_utc", "country", "mwh", "hours"], ([*k, f"{merged[k][0]:.1f}", merged[k][1]] for k in sorted(merged))),
    )


def read_empty_days(base: Path = EUROPE_DIR) -> Set[Tuple[str, str]]:
    path = base / "empty_days.csv"
    return {(r[0], r[1]) for r in _read_rows(path)} if path.exists() else set()


def add_empty_days(days: Set[Tuple[str, str]], base: Path = EUROPE_DIR) -> None:
    if days:
        _write_text(base / "empty_days.csv", _to_csv(["day_utc", "country"], sorted(read_empty_days(base) | days)))
