"""既存の SQLite データベース (occto_data.db) を年別 gzip CSV (data/raw/occto_YYYY.csv.gz) へ移行する。

移行時のクリーニング:
- 旧 fetch_worker のバグで紛れ込んだ「存在しない htdnRslt2430（翌日 00:30 の 0.0）」のうち、
  その日の他スロット（01:00〜24:00）が存在しない孤立レコードを自動除外する。
- 年別分割は OCCTO の対象日（00:30〜翌日00:00 = business_date）基準で行う。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from occto_core import (
    DATA_RAW_DIR,
    SLOTS_PER_DAY,
    list_year_files,
    make_output_safe,
    normalize_plant_name,
    slot_dt_to_business_date,
    write_year_csv,
    year_csv_path,
)


def migrate(db_path: Path, raw_dir: Path, force: bool = False) -> None:
    existing = list_year_files(raw_dir)
    if existing and not force:
        raise SystemExit(
            f"{raw_dir} にはすでに {len(existing)} 件の年別データがあります。\n"
            "移行すると古い DB の内容で上書きされるため中止しました（上書きする場合は --force を指定）。"
        )
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite DB が見つかりません: {db_path}")

    conn = sqlite3.connect(db_path)
    print(f"📖 SQLite 読み込み中: {db_path}")

    # まず日別のユニーク時刻数を調べて、00:30 だけ孤立したゴミ日を特定する
    day_times: dict[str, set[str]] = defaultdict(set)
    for (dt_str,) in conn.execute("SELECT DISTINCT dt FROM unit_timeseries"):
        bdate = slot_dt_to_business_date(dt_str)
        day_times[bdate].add(dt_str)

    orphan_days = {d for d, times in day_times.items() if len(times) <= 1}
    if orphan_days:
        print(f"🧹 孤立ゴミ日（旧バグ由来の 00:30 のみ）を除外します: {sorted(orphan_days)}")

    by_year: dict[int, dict[tuple[str, str, str], float]] = defaultdict(dict)
    skipped = 0
    total = 0

    for dt_str, htdns_nm, unit_nm, val in conn.execute(
        "SELECT dt, htdns_nm, unit_nm, value FROM unit_timeseries"
    ):
        bdate = slot_dt_to_business_date(dt_str)
        if bdate in orphan_days:
            skipped += 1
            continue
        year = int(bdate[:4])
        plant = normalize_plant_name(htdns_nm)
        by_year[year][(dt_str, plant, unit_nm or "")] = float(val or 0.0)
        total += 1

    conn.close()
    print(f"📦 有効レコード: {total:,} 件（除外: {skipped:,} 件）")

    for year, records in sorted(by_year.items()):
        out_path = year_csv_path(year, raw_dir)
        write_year_csv(out_path, records)
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"  ✅ {out_path} : {len(records):,} 行 ({size_mb:.2f} MB)")

    # 欠損日（48スロット未満の日）も報告しておく
    incomplete = sorted(
        (d, len(times))
        for d, times in day_times.items()
        if d not in orphan_days and len(times) < SLOTS_PER_DAY
    )
    if incomplete:
        print(f"⚠️ スロット不足の日が {len(incomplete)} 日見つかりました（fetch_occto.py --fill-gaps で自動補完されます）:")
        for d, c in incomplete[:10]:
            print(f"   - {d}: {c}/{SLOTS_PER_DAY} スロット")


def main() -> None:
    parser = argparse.ArgumentParser(description="occto_data.db を年別 gzip CSV に移行する")
    parser.add_argument("--db", type=Path, default=ROOT / "occto_data.db", help="移行元 SQLite DB")
    parser.add_argument("--out-dir", type=Path, default=DATA_RAW_DIR, help="出力先ディレクトリ")
    parser.add_argument("--force", action="store_true", help="既存の年別データがあっても上書きする")
    args = parser.parse_args()
    make_output_safe()
    migrate(args.db, args.out_dir, args.force)


if __name__ == "__main__":
    main()
