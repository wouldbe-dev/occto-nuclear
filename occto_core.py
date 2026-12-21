"""OCCTO 原子力発電実績の共通マスタ・正規化・年別 gzip CSV ストレージ管理モジュール。

外部ライブラリに依存せず、Python 標準ライブラリのみで動作する。
"""

from __future__ import annotations

import csv
import gzip
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_RAW_DIR = PROJECT_ROOT / "data" / "raw"
SITE_DIR = PROJECT_ROOT / "site"
BASE_URL = "https://hatsuden-kokai.occto.or.jp/hks-web-public"
SYSTEM_START_DATE = date(2024, 3, 19)

KWH_PER_MWH = 1000.0
SLOT_HOURS = 0.5
SLOTS_PER_DAY = 48
# この日数以上データが途切れた号機は公表対象から外れたとみなし、欠損補完の対象にしない
RETIRED_AFTER_DAYS = 30

# 号機別定格出力（MW）。運転中・停止中の号機は JANSI 公表値（2026年9月時点、
# https://www.genanshin.jp/db/fm/plantstatusN.php ）に基づく。
NUCLEAR_MASTER = [
    {"co": "北海道電力", "plant": "泊", "units": [
        {"name": "1号機", "capacity_mw": 579, "active": True},
        {"name": "2号機", "capacity_mw": 579, "active": True},
        {"name": "3号機", "capacity_mw": 912, "active": True},
    ]},
    {"co": "東北電力", "plant": "東通", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": True},
    ]},
    {"co": "東北電力", "plant": "女川", "units": [
        {"name": "1号機", "capacity_mw": 524, "active": False},
        {"name": "2号機", "capacity_mw": 825, "active": True},
        {"name": "3号機", "capacity_mw": 825, "active": True},
    ]},
    {"co": "東京電力", "plant": "福島第一", "units": [
        {"name": "1号機", "capacity_mw": 460, "active": False},
        {"name": "2号機", "capacity_mw": 784, "active": False},
        {"name": "3号機", "capacity_mw": 784, "active": False},
        {"name": "4号機", "capacity_mw": 784, "active": False},
        {"name": "5号機", "capacity_mw": 784, "active": False},
        {"name": "6号機", "capacity_mw": 1100, "active": False},
    ]},
    {"co": "東京電力", "plant": "福島第二", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": False},
        {"name": "2号機", "capacity_mw": 1100, "active": False},
        {"name": "3号機", "capacity_mw": 1100, "active": False},
        {"name": "4号機", "capacity_mw": 1100, "active": False},
    ]},
    {"co": "東京電力", "plant": "柏崎刈羽", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": True},
        {"name": "2号機", "capacity_mw": 1100, "active": True},
        {"name": "3号機", "capacity_mw": 1100, "active": True},
        {"name": "4号機", "capacity_mw": 1100, "active": True},
        {"name": "5号機", "capacity_mw": 1100, "active": True},
        {"name": "6号機", "capacity_mw": 1356, "active": True},
        {"name": "7号機", "capacity_mw": 1356, "active": True},
    ]},
    {"co": "中部電力", "plant": "浜岡", "units": [
        {"name": "1号機", "capacity_mw": 540, "active": False},
        {"name": "2号機", "capacity_mw": 840, "active": False},
        {"name": "3号機", "capacity_mw": 1100, "active": True},
        {"name": "4号機", "capacity_mw": 1137, "active": True},
        {"name": "5号機", "capacity_mw": 1380, "active": True},
    ]},
    {"co": "北陸電力", "plant": "志賀", "units": [
        {"name": "1号機", "capacity_mw": 540, "active": True},
        {"name": "2号機", "capacity_mw": 1206, "active": True},
    ]},
    {"co": "関西電力", "plant": "美浜", "units": [
        {"name": "1号機", "capacity_mw": 340, "active": False},
        {"name": "2号機", "capacity_mw": 500, "active": False},
        {"name": "3号機", "capacity_mw": 826, "active": True},
    ]},
    {"co": "関西電力", "plant": "大飯", "units": [
        {"name": "1号機", "capacity_mw": 1175, "active": False},
        {"name": "2号機", "capacity_mw": 1175, "active": False},
        {"name": "3号機", "capacity_mw": 1180, "active": True},
        {"name": "4号機", "capacity_mw": 1180, "active": True},
    ]},
    {"co": "関西電力", "plant": "高浜", "units": [
        {"name": "1号機", "capacity_mw": 826, "active": True},
        {"name": "2号機", "capacity_mw": 826, "active": True},
        {"name": "3号機", "capacity_mw": 870, "active": True},
        {"name": "4号機", "capacity_mw": 870, "active": True},
    ]},
    {"co": "中国電力", "plant": "島根", "units": [
        {"name": "1号機", "capacity_mw": 460, "active": False},
        {"name": "2号機", "capacity_mw": 820, "active": True},
        {"name": "3号機", "capacity_mw": 1373, "active": False},
    ]},
    {"co": "四国電力", "plant": "伊方", "units": [
        {"name": "1号機", "capacity_mw": 566, "active": False},
        {"name": "2号機", "capacity_mw": 566, "active": False},
        {"name": "3号機", "capacity_mw": 890, "active": True},
    ]},
    {"co": "九州電力", "plant": "玄海", "units": [
        {"name": "1号機", "capacity_mw": 559, "active": False},
        {"name": "2号機", "capacity_mw": 559, "active": False},
        {"name": "3号機", "capacity_mw": 1180, "active": True},
        {"name": "4号機", "capacity_mw": 1180, "active": True},
    ]},
    {"co": "九州電力", "plant": "川内", "units": [
        {"name": "1号機", "capacity_mw": 890, "active": True},
        {"name": "2号機", "capacity_mw": 890, "active": True},
    ]},
    {"co": "日本原子力発電", "plant": "東海発電所", "units": [
        {"name": "1号機", "capacity_mw": 166, "active": False},
    ]},
    {"co": "日本原子力発電", "plant": "東海第二", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": True},
    ]},
    {"co": "日本原子力発電", "plant": "敦賀", "units": [
        {"name": "1号機", "capacity_mw": 357, "active": False},
        {"name": "2号機", "capacity_mw": 1160, "active": True},
    ]},
]

# OCCTO の空欄だけでは停止と判定できないが、公表資料で停止が確認できている期間。
# (発電所, 号機): [(停止した最初のコマ, 最後のコマ)]（コマは 30 分の終了時刻 dt）
KNOWN_OUTAGES = {
    # 第28回定期検査。発電停止 2025-03-02 10:58、並列 2025-05-23 18:00（福井県 原子力安全対策課 月例資料）。
    # この前後の空欄（2024-12-08〜 と 〜2025-06-25）は運転中で、OCCTO に値が無いだけ。
    ("美浜", "3号機"): [("2025-03-02 11:30", "2025-05-23 18:00")],
}

SORT_ORDER = [p["plant"] for p in NUCLEAR_MASTER]
PLANT_MASTER_MAP = {p["plant"]: p for p in NUCLEAR_MASTER}
PLANT_SORT_IDX = {plant: idx for idx, plant in enumerate(SORT_ORDER)}

_FULLWIDTH_TRANS = str.maketrans("０１２３４５６７８９", "0123456789")


def make_output_safe() -> None:
    """出力先の文字コードで表せない文字（Windows でリダイレクトしたときの絵文字など）で停止しないようにする。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")


def normalize_plant_name(raw_name: str) -> str:
    """OCCTOの発電所名を NUCLEAR_MASTER の plant 名に正規化する。"""
    s = str(raw_name or "").strip()
    for plant in SORT_ORDER:
        if plant in s:
            return plant
    return s


def extract_unit_number(unit_nm: str) -> Optional[int]:
    """unit_nm から号機番号(int)を抽出する。数字が見つからなければ None。"""
    if not unit_nm:
        return None
    normalized = unit_nm.translate(_FULLWIDTH_TRANS)
    m = re.search(r"(\d+)\s*号機", normalized)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)", normalized)
    return int(m.group(1)) if m else None


def active_units(plant_master: dict) -> List[dict]:
    return [u for u in plant_master["units"] if u.get("active", True)]


def resolve_unit(plant_master: dict, unit_name: str) -> Optional[dict]:
    """プラント内で unit_name に対応する号機辞書を返す。"""
    num = extract_unit_number(unit_name)
    if num is not None:
        for u in plant_master["units"]:
            if extract_unit_number(u["name"]) == num:
                return u
        return None
    active = active_units(plant_master)
    if len(active) == 1:
        return active[0]
    return None


def normalize_unit_label(plant_name: str, unit_nm: str) -> str:
    """表示用の号機名（「1号機」等）に正規化する。"""
    num = extract_unit_number(unit_nm)
    if num is not None:
        return f"{num}号機"
    pm = PLANT_MASTER_MAP.get(plant_name)
    if pm is not None:
        u = resolve_unit(pm, unit_nm)
        if u is not None:
            return u["name"]
    return unit_nm or ""


def get_unit_meta(plant_name: str, unit_nm: str) -> dict:
    """(plant_name, unit_nm) からメタ情報辞書を返す。"""
    pm = PLANT_MASTER_MAP.get(plant_name)
    unit_label = normalize_unit_label(plant_name, unit_nm)
    unit_num = extract_unit_number(unit_label) or 999
    if pm is not None:
        u = resolve_unit(pm, unit_nm)
        return {
            "co": pm["co"],
            "plant": pm["plant"],
            "unit": unit_label,
            "raw_unit": unit_nm,
            "label": f"{pm['co']} {pm['plant']} {unit_label}",
            "capacity_mw": u["capacity_mw"] if u else None,
            "active": bool(u.get("active", True)) if u else True,
            "sort_key": (PLANT_SORT_IDX.get(pm["plant"], 999), unit_num, unit_label),
        }
    return {
        "co": "",
        "plant": plant_name,
        "unit": unit_label,
        "raw_unit": unit_nm,
        "label": f"{plant_name} {unit_label}".strip(),
        "capacity_mw": None,
        "active": True,
        "sort_key": (999, unit_num, f"{plant_name} {unit_label}"),
    }


def parse_slot_value(val) -> Optional[float]:
    """OCCTO のコマ値 (kWh) を float にする。空欄など数値でないものは None（0 とは区別する）。"""
    if val is None:
        return None
    try:
        return float(str(val).replace(",", "").strip())
    except ValueError:
        return None


def slot_dt_to_business_date(dt_str: str) -> str:
    """30分終了時刻 dt ('YYYY-MM-DD HH:MM') を OCCTO 対象日 ('YYYY-MM-DD') に変換する。

    OCCTO の 1 日分（00:30 〜 24:00）は dt では当日 00:30 〜 翌日 00:00 となるため、
    00:00 のみ前日扱いとする（= dt - 30分 の日付）。
    """
    if dt_str.endswith(" 00:00"):
        d = date.fromisoformat(dt_str[:10]) - timedelta(days=1)
        return d.isoformat()
    return dt_str[:10]


def format_slot_dt(day_str: str, h: int, m: int) -> str:
    """対象日 ('YYYY-MM-DD') と (h, m) から 'YYYY-MM-DD HH:MM' を返す。"""
    base_dt = datetime.strptime(day_str, "%Y-%m-%d")
    return (base_dt + timedelta(hours=h, minutes=m)).strftime("%Y-%m-%d %H:%M")


def year_csv_path(year: int, raw_dir: Path = DATA_RAW_DIR) -> Path:
    return raw_dir / f"occto_{year}.csv.gz"


def list_year_files(raw_dir: Path = DATA_RAW_DIR) -> List[Path]:
    if not raw_dir.exists():
        return []
    return sorted(raw_dir.glob("occto_*.csv.gz"))


def read_year_csv(path: Path) -> Dict[Tuple[str, str, str], Optional[float]]:
    """年別 .csv.gz を読み込み {(dt, htdns_nm, unit_nm): value_kwh} 辞書を返す（空欄は None）。"""
    records: Dict[Tuple[str, str, str], Optional[float]] = {}
    if not path.exists():
        return records
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            return records
        for row in reader:
            if len(row) < 4:
                continue
            records[(row[0], row[1], row[2])] = float(row[3]) if row[3] else None
    return records


def write_year_csv(path: Path, records: Dict[Tuple[str, str, str], Optional[float]]) -> None:
    """{(dt, htdns_nm, unit_nm): value_kwh} をソートして年別 .csv.gz に書き出す。

    mtime=0 を指定することで、同一データ再生成時にバイナリ差分が出ないようにする。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".gz.tmp")
    with open(tmp_path, "wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, compresslevel=6, mtime=0) as gz:
            with _text_wrapper(gz) as text_f:
                writer = csv.writer(text_f, lineterminator="\n")
                writer.writerow(["dt", "htdns_nm", "unit_nm", "value"])
                for (dt_str, plant, unit), val in sorted(records.items()):
                    if val is None:
                        val_str = ""
                    elif val == 0.0:
                        val_str = "0"
                    else:
                        val_str = str(int(val)) if val.is_integer() else f"{val:.3f}".rstrip("0").rstrip(".")
                    writer.writerow([dt_str, plant, unit, val_str])
    tmp_path.replace(path)


def _text_wrapper(gz_file):
    import io
    return io.TextIOWrapper(gz_file, encoding="utf-8", newline="")


def upsert_records_by_business_year(
    new_records: Iterable[Tuple[str, str, str, Optional[float]]],
    raw_dir: Path = DATA_RAW_DIR,
) -> Dict[int, int]:
    """レコード (dt, htdns_nm, unit_nm, value) を business_date の年別ファイルへアップサートする。

    取得済みの発電量（0 以外）は、後から空欄が返ってきても消さない。

    戻り値: {year: 更新後の総行数}
    """
    by_year: Dict[int, List[Tuple[str, str, str, Optional[float]]]] = defaultdict(list)
    for dt_str, plant, unit, val in new_records:
        bdate = slot_dt_to_business_date(dt_str)
        year = int(bdate[:4])
        by_year[year].append((dt_str, plant, unit, val))

    summary: Dict[int, int] = {}
    for year, rows in sorted(by_year.items()):
        path = year_csv_path(year, raw_dir)
        existing = read_year_csv(path)
        for dt_str, plant, unit, val in rows:
            key = (dt_str, plant, unit)
            if val is None and existing.get(key):
                continue
            existing[key] = val
        write_year_csv(path, existing)
        summary[year] = len(existing)
    return summary


def find_incomplete_days(raw_dir: Path = DATA_RAW_DIR) -> Tuple[Optional[date], List[date]]:
    """全 .csv.gz を号機ごとに走査し、(データがある最新日, 行が不足している日のリスト) を返す。

    各号機は初出日から RETIRED_AFTER_DAYS 日以上途切れるまで、毎日 48 行あるはずとみなす。
    一部エリアだけ公表が遅れた日も検出できる。値が空欄の行は「公表済み」として数える。
    """
    unit_days: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for path in list_year_files(raw_dir):
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) >= 4:
                    unit_days[(row[1], row[2])][slot_dt_to_business_date(row[0])] += 1

    if not unit_days:
        return None, []

    latest = date.fromisoformat(max(max(days) for days in unit_days.values()))
    incomplete: set = set()
    for days in unit_days.values():
        last_seen = date.fromisoformat(max(days))
        retired = (latest - last_seen).days >= RETIRED_AFTER_DAYS
        d = date.fromisoformat(min(days))
        while d <= (last_seen if retired else latest):
            if days.get(d.isoformat(), 0) < SLOTS_PER_DAY:
                incomplete.add(d)
            d += timedelta(days=1)
    return latest, sorted(incomplete)
