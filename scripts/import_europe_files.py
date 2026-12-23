"""ENTSO-E の File Library からダウンロードした号機別実績を data/europe に取り込む。

対象は ActualGenerationOutputPerGenerationUnit_16.1.A_r3 の月別ファイル（タブ区切りの .csv、または
それをまとめた .zip）。展開すると数十 GB になるため、ZIP のまま 1 行ずつ読んで原子力だけを抜き出す。
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import zipfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Dict, Iterable, List, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from europe_core import (
    _RESOLUTION_MIN,
    COUNTRIES,
    EUROPE_DIR,
    KNOWN_EICS,
    START_DATE,
    UnitRows,
    add_empty_days,
    list_unit_files,
    read_units,
    to_hourly,
    upsert_units,
)
from fetch_europe import EMPTY_AFTER_DAYS
from occto_core import make_output_safe

NAME_PATTERN = re.compile(r"(\d{4})_(\d{2})_ActualGenerationOutputPerGenerationUnit_16\.1\.A.*\.csv$")
COLUMNS = [
    "DateTime(UTC)", "ResolutionCode", "AreaMapCode", "GenerationUnitCode", "GenerationUnitName",
    "GenerationUnitType", "ActualGenerationOutput[MW]", "ActualConsumption[MW]",
]
WORKERS = 6


def parse_file(stream: BinaryIO) -> Tuple[UnitRows, Dict[str, str]]:
    """1 か月分を読み、対象国の原子力だけを {(日, 国, EIC): 24 時間分} と {EIC: 名称} で返す。"""
    header = stream.readline().decode("utf-8-sig").rstrip("\r\n").split("\t")
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        raise ValueError(f"想定した列がありません: {missing}")
    c_time, c_res, c_area, c_eic, c_name, c_type, c_gen, c_use = (header.index(c) for c in COLUMNS)

    # 行の大半は原子力以外なので、文字列に変換する前に落とす
    lines = (line.decode("utf-8") for line in stream if b"\tNuclear\t" in line)
    quarters: Dict[Tuple[str, str], Dict[datetime, float]] = defaultdict(dict)
    names: Dict[str, str] = {}
    for row in csv.reader(lines, delimiter="\t", quoting=csv.QUOTE_NONE):
        # スウェーデンは国 (SE) と入札地域 (SE3) で同じ行が 2 回出るため、国の行だけを使う
        if row[c_type] != "Nuclear" or row[c_area] not in COUNTRIES:
            continue
        if row[c_gen]:
            value = float(row[c_gen])
        elif row[c_use]:
            value = 0.0  # 停止中の所内消費
        else:
            continue
        start = datetime.strptime(row[c_time][:16], "%Y-%m-%d %H:%M")
        slots = quarters[(row[c_area], row[c_eic])]
        for k in range(_RESOLUTION_MIN[row[c_res]] // 15):
            slots[start + timedelta(minutes=15 * k)] = value
        names[row[c_eic]] = row[c_name]

    rows: UnitRows = {}
    for (country, eic), slots in quarters.items():
        by_day: Dict[date, Dict[datetime, float]] = defaultdict(dict)
        for t, v in slots.items():
            by_day[t.date()][t] = v
        for day, day_slots in by_day.items():
            rows[(day.isoformat(), country, eic)] = to_hourly(day_slots, day)
    return rows, names


def find_months(paths: Iterable[Path], start: date) -> Dict[str, Tuple[Path, str]]:
    """{月: (ファイル, ZIP 内の名前。CSV 単体なら空文字)} を返す。"""
    found: Dict[str, Tuple[Path, str]] = {}
    for path in paths:
        members = zipfile.ZipFile(path).namelist() if path.suffix.lower() == ".zip" else [""]
        for member in members:
            match = NAME_PATTERN.search(member or path.name)
            if match and (int(match[1]), int(match[2])) >= (start.year, start.month):
                found[f"{match[1]}-{match[2]}"] = (path, member)
    return dict(sorted(found.items()))


def _parse_job(job: Tuple[Path, str]) -> Tuple[UnitRows, Dict[str, str]]:
    path, member = job
    if not member:
        with path.open("rb") as stream:
            return parse_file(stream)
    with zipfile.ZipFile(path) as archive, archive.open(member) as raw:
        return parse_file(io.BufferedReader(raw, 1 << 20))


def missing_days(months: Iterable[str], have: Set[Tuple[str, str]], today: date) -> Set[Tuple[str, str]]:
    """取り込んだ月のうち、ファイルにも値がなかった古い (日, 国)。以後 API で問い合わせない。"""
    result = set()
    for month in months:
        day = date.fromisoformat(month + "-01")
        while day.isoformat()[:7] == month and (today - day).days > EMPTY_AFTER_DAYS:
            result.update((day.isoformat(), c) for c in COUNTRIES if (day.isoformat(), c) not in have)
            day += timedelta(days=1)
    return result


def run(paths: List[Path], base: Path, start: date, workers: int) -> None:
    months = find_months(paths, start)
    if not months:
        raise RuntimeError("取り込める号機別ファイル（..._16.1.A...csv または zip）が見つかりません。")
    print(f"📂 {len(months)} か月分を取り込みます: {next(iter(months))} 〜 {list(months)[-1]}")
    changed = 0
    unknown: Dict[str, str] = {}
    with ProcessPoolExecutor(workers) as pool:
        for month, (rows, names) in zip(months, pool.map(_parse_job, months.values())):
            n = upsert_units(rows, base)
            changed += n
            unknown.update({e: v for e, v in names.items() if e not in KNOWN_EICS})
            print(f"💾 {month}: {len(rows):,} 行（更新 {n:,}）", flush=True)
    have = {(k[0], k[1]) for path in list_unit_files(base) for k in read_units(path)}
    empty = missing_days(months, have, date.today())
    add_empty_days(empty, base)
    for eic, name in sorted(unknown.items()):
        print(f"::warning::未登録の発電機です。europe_core.py の REACTORS に追加してください: {eic} {name}")
    print(f"✅ 取り込み完了（{changed:,} 行を更新、値のない国 × 日: {len(empty)}）")


def main() -> None:
    parser = argparse.ArgumentParser(description="ENTSO-E File Library の号機別ファイルの取り込み")
    parser.add_argument("files", nargs="*", type=Path, help="zip または csv（既定: data フォルダ直下の zip）")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=START_DATE, help="取り込む最初の月")
    parser.add_argument("--data-dir", type=Path, default=EUROPE_DIR)
    parser.add_argument("--workers", type=int, default=WORKERS)
    args = parser.parse_args()
    make_output_safe()
    run(args.files or sorted((ROOT / "data").glob("*.zip")), args.data_dir, args.start, args.workers)


if __name__ == "__main__":
    main()
