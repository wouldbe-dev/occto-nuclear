"""OCCTO 原子力発電30分実績データを自動取得し、年別 gzip CSV へ蓄積する CLI スクリプト。

主な仕様:
- GitHub Actions (UTC 環境) でもズレないよう、日付判定は常に JST (UTC+9) 基準で行う。
- OCCTO 1日分は 00:30〜24:00 の 48 コマ（旧コードの 24:30 ゴミ書き込みバグを修正済み）。
- サーバー負荷軽減のため、7日チャンク間に 1.5 秒の待機時間を設ける。
- --fill-gaps 指定時、途中にスロット不足の日（例: 過去の手動更新時の欠損）も自動補完する。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from occto_core import (
    BASE_URL,
    DATA_RAW_DIR,
    SLOTS_PER_DAY,
    SYSTEM_START_DATE,
    format_slot_dt,
    inspect_date_coverage,
    normalize_plant_name,
    safe_float,
    upsert_records_by_business_year,
)

JST = timezone(timedelta(hours=9))
CHUNK_DAYS = 7
REQUEST_DELAY_SEC = 1.5
MAX_RETRIES = 3

# 1日の有効スロット: 00:30, 01:00, ..., 23:30, 24:00 の 48 コマ
VALID_SLOTS: List[Tuple[int, int]] = [
    (h, m)
    for h in range(0, 25)
    for m in (0, 30)
    if not (h == 0 and m == 0) and not (h == 24 and m == 30)
]


def jst_yesterday() -> date:
    return datetime.now(JST).date() - timedelta(days=1)


def compute_fetch_ranges(
    raw_dir: Path,
    mode: str,
    fill_gaps: bool,
    date_from: date | None,
    date_to: date | None,
) -> List[Tuple[date, date]]:
    """取得すべき (start_date, end_date) のリストを計算する。"""
    end_limit = date_to or jst_yesterday()

    if date_from is not None:
        if date_from > end_limit:
            return []
        return [(date_from, end_limit)]

    if mode == "full":
        return [(SYSTEM_START_DATE, end_limit)]

    latest_complete, day_counts = inspect_date_coverage(raw_dir)
    if latest_complete is None:
        return [(SYSTEM_START_DATE, end_limit)]

    target_days: set[date] = set()

    # 1. 最新の完全データ日の翌日〜end_limit を追加
    cur = latest_complete + timedelta(days=1)
    while cur <= end_limit:
        target_days.add(cur)
        cur += timedelta(days=1)

    # 2. --fill-gaps 時は、データ開始日〜latest_complete の中で 48 スロット未満の日を検出
    if fill_gaps and day_counts:
        first_existing = date.fromisoformat(min(day_counts.keys()))
        # システム稼働直後（2024-03-19〜2024-03-24）は一部プラントのみ公開だった可能性があるため、
        # スロット数（ユニーク時刻数）が 48 未満の日のみ対象とする
        d = first_existing
        while d <= latest_complete:
            if day_counts.get(d.isoformat(), 0) < SLOTS_PER_DAY:
                target_days.add(d)
            d += timedelta(days=1)

    if not target_days:
        return []

    # 連続（または近接：1日以内）した日付をレンジにまとめる
    sorted_days = sorted(target_days)
    ranges: List[Tuple[date, date]] = []
    r_start = sorted_days[0]
    r_end = sorted_days[0]
    for d in sorted_days[1:]:
        if (d - r_end).days <= 2:
            r_end = d
        else:
            ranges.append((r_start, r_end))
            r_start = d
            r_end = d
    ranges.append((r_start, r_end))
    return ranges


def acquire_occto_cookie() -> str:
    """Playwright で免責同意ページを通過し、Cookie ヘッダ文字列を取得する。"""
    from playwright.sync_api import sync_playwright

    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            print(f"🌐 OCCTO 認証中... (試行 {attempt}/{MAX_RETRIES})")
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                )
                page = context.new_page()
                page.set_default_timeout(30000)
                page.goto(f"{BASE_URL}/disclaimer-agree", wait_until="domcontentloaded")
                page.wait_for_selector("input[type='checkbox']")
                page.check("input[type='checkbox']")
                page.click("button:has-text('進む')")
                page.wait_for_load_state("networkidle", timeout=15000)
                time.sleep(1.5)
                cookies = context.cookies()
                browser.close()

            if not cookies:
                raise RuntimeError("認証 Cookie を取得できませんでした。")
            cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            print("✅ 認証 Cookie 取得完了")
            return cookie_str
        except Exception as exc:
            last_err = exc
            print(f"⚠️ 認証失敗 (試行 {attempt}/{MAX_RETRIES}): {exc}")
            if attempt < MAX_RETRIES:
                time.sleep(3 * attempt)

    raise RuntimeError(f"OCCTO 認証に {MAX_RETRIES} 回連続で失敗しました: {last_err}")


def fetch_chunk(session, cookie_str: str, start_d: date, end_d: date) -> List[Tuple[str, str, str, float]]:
    """指定期間（最大7日）の原子力発電30分実績を取得してレコード一覧を返す。"""
    payload = [
        ("tgtDateDateFrom", start_d.strftime("%Y/%m/%d")),
        ("tgtDateDateTo", end_d.strftime("%Y/%m/%d")),
        ("hatudenHosikiCheckbox", "01"),  # 01 = 原子力
    ]
    for a in range(1, 11):
        payload.append(("areaCheckbox", f"{a:02}"))

    headers = {
        "Cookie": cookie_str,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{BASE_URL}/info/hks/init",
    }

    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.post(
                f"{BASE_URL}/info/hks/search",
                data=payload,
                headers=headers,
                timeout=30,
            )
            resp.raise_for_status()
            body = resp.json()
            items = body.get("data", {}).get("items", [])
            records: List[Tuple[str, str, str, float]] = []
            for item in items:
                raw_date = item.get("tgtDate")
                if not raw_date:
                    continue
                day_str = str(raw_date).replace("/", "-")
                h_nm = normalize_plant_name(item.get("htdnsNm", ""))
                u_nm = str(item.get("unitNm") or "").strip()
                for h, m in VALID_SLOTS:
                    val = safe_float(item.get(f"htdnRslt{h:02}{m:02}"))
                    dt_str = format_slot_dt(day_str, h, m)
                    records.append((dt_str, h_nm, u_nm, val))
            return records
        except Exception as exc:
            last_err = exc
            print(f"⚠️ 取得失敗 {start_d}〜{end_d} (試行 {attempt}/{MAX_RETRIES}): {exc}")
            if attempt < MAX_RETRIES:
                time.sleep(3 * attempt)

    raise RuntimeError(f"{start_d}〜{end_d} の取得に {MAX_RETRIES} 回失敗しました: {last_err}")


def run_fetch(
    raw_dir: Path,
    mode: str,
    fill_gaps: bool,
    date_from: date | None,
    date_to: date | None,
    dry_run: bool,
) -> int:
    ranges = compute_fetch_ranges(raw_dir, mode, fill_gaps, date_from, date_to)
    if not ranges:
        print("✅ データはすでに最新です。取得の必要はありません。")
        return 0

    total_days = sum((e - s).days + 1 for s, e in ranges)
    print(f"📅 取得対象レンジ ({len(ranges)} ブロック / 計 {total_days} 日分):")
    for s, e in ranges:
        print(f"   - {s.isoformat()} 〜 {e.isoformat()}")

    if dry_run:
        print("ℹ️ --dry-run のため実際の取得はスキップしました。")
        return 0

    import requests

    cookie_str = acquire_occto_cookie()
    session = requests.Session()

    buffered: List[Tuple[str, str, str, float]] = []
    total_saved_records = 0

    try:
        for r_start, r_end in ranges:
            cur = r_start
            while cur <= r_end:
                nxt = min(cur + timedelta(days=CHUNK_DAYS - 1), r_end)
                print(f"⏳ 取得中: {cur.isoformat()} 〜 {nxt.isoformat()} ...")
                chunk_records = fetch_chunk(session, cookie_str, cur, nxt)
                print(f"   -> {len(chunk_records):,} レコード取得")
                buffered.extend(chunk_records)

                # 概ね 1 ヶ月分たまるごとに中間保存して、途中失敗しても進捗を失わないようにする
                if len(buffered) >= 50000:
                    summary = upsert_records_by_business_year(buffered, raw_dir)
                    total_saved_records += len(buffered)
                    print(f"💾 中間保存完了: {summary}")
                    buffered.clear()

                cur = nxt + timedelta(days=1)
                if cur <= r_end or (r_start, r_end) != ranges[-1]:
                    time.sleep(REQUEST_DELAY_SEC)
    finally:
        if buffered:
            summary = upsert_records_by_business_year(buffered, raw_dir)
            total_saved_records += len(buffered)
            print(f"💾 保存完了: {summary}")
            buffered.clear()

    print(f"✅ 同期完了（取得レコード計 {total_saved_records:,} 件）")
    return total_saved_records


def parse_date(s: str | None) -> date | None:
    if not s:
        return None
    return date.fromisoformat(s)


def main() -> None:
    parser = argparse.ArgumentParser(description="OCCTO 原子力発電30分実績の自動差分取得")
    parser.add_argument("--mode", choices=["update", "full"], default="update", help="取得モード (default: update)")
    parser.add_argument("--fill-gaps", action="store_true", help="過去の欠損日（48スロット未満）も自動検出し補完する")
    parser.add_argument("--from", dest="date_from", type=parse_date, default=None, help="開始日 (YYYY-MM-DD)")
    parser.add_argument("--to", dest="date_to", type=parse_date, default=None, help="終了日 (YYYY-MM-DD)")
    parser.add_argument("--raw-dir", type=Path, default=DATA_RAW_DIR, help="年別 CSV.gz の保存先")
    parser.add_argument("--dry-run", action="store_true", help="取得対象範囲の確認のみ行い通信しない")
    args = parser.parse_args()

    run_fetch(
        raw_dir=args.raw_dir,
        mode=args.mode,
        fill_gaps=args.fill_gaps,
        date_from=args.date_from,
        date_to=args.date_to,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
