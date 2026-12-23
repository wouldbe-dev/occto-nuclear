"""ENTSO-E から欧州の原子力発電実績（号機別・国別合計）を取得して data/europe に蓄積する。

- 直近 REFETCH_DAYS 日は毎回取り直す（国により公表が数日〜1 週間以上遅れ、訂正もあるため）。
- それより古い未取得の日は、新しい順に --max-backfill 件（国 × 日）まで補完する。
- 号機別データ（A73）は 1 回 1 日分しか取れないため、少数の並列で順次取得する。
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from europe_core import (
    API_URL,
    COUNTRIES,
    EUROPE_DIR,
    KNOWN_EICS,
    START_DATE,
    NationalRows,
    UnitRows,
    add_empty_days,
    get_token,
    list_unit_files,
    no_data_reason,
    parse_generation,
    read_empty_days,
    read_national,
    read_units,
    to_hourly,
    upsert_national,
    upsert_units,
)
from occto_core import make_output_safe

REFETCH_DAYS = 14
# これより古い日に「データなし」と返ったら、以後は問い合わせない
EMPTY_AFTER_DAYS = 45
STALE_DAYS = 4
WORKERS = 5
MAX_PER_MINUTE = 200
MAX_RETRIES = 4
SAVE_EVERY = 60


class ApiError(RuntimeError):
    pass


class Client:
    """トークンをエラー文に出さず、呼び出し頻度を抑えて再試行する API クライアント。"""

    def __init__(self, token: str) -> None:
        import requests

        self._requests = requests
        self._token = token
        self._lock = threading.Lock()
        self._calls: deque = deque()

    def _wait_turn(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._calls and now - self._calls[0] > 60:
                    self._calls.popleft()
                if len(self._calls) < MAX_PER_MINUTE:
                    self._calls.append(now)
                    return
            time.sleep(1)

    def get(self, **params: str) -> bytes | None:
        """応答の XML を返す。該当データが無ければ None。"""
        error = ""
        for attempt in range(1, MAX_RETRIES + 1):
            self._wait_turn()
            try:
                resp = self._requests.get(API_URL, params={"securityToken": self._token, **params}, timeout=90)
                if resp.status_code == 200:
                    reason = no_data_reason(resp.content)
                    if reason is None:
                        return resp.content
                    if "No matching data" in reason:
                        return None
                    error = reason
                elif resp.status_code in (401, 403):
                    raise ApiError(f"ENTSO-E の認証に失敗しました (HTTP {resp.status_code})。ENTSOE_TOKEN を確認してください。")
                else:
                    error = f"HTTP {resp.status_code}"
            except self._requests.RequestException as exc:
                # 例外の文面には URL（トークンを含む）が入るため、種類だけを残す
                error = type(exc).__name__
            except SyntaxError:  # xml.etree の ParseError
                error = "XML として読めない応答"
            if attempt < MAX_RETRIES:
                time.sleep(5 * attempt)
        raise ApiError(error)


def _stamp(d: date) -> str:
    return d.strftime("%Y%m%d0000")


def fetch_units_day(client: Client, country: str, day: date) -> Tuple[UnitRows, Dict[str, str]]:
    xml = client.get(
        documentType="A73", processType="A16", psrType="B14", in_Domain=COUNTRIES[country][1],
        periodStart=_stamp(day), periodEnd=_stamp(day + timedelta(days=1)),
    )
    if xml is None:
        return {}, {}
    generation, names = parse_generation(xml)
    rows = {(day.isoformat(), country, eic): to_hourly(q, day) for eic, q in generation.items()}
    return {k: v for k, v in rows.items() if any(x is not None for x in v)}, names


def fetch_national(client: Client, country: str, start: date, end: date) -> NationalRows:
    """end を含む期間の国別合計を日別 MWh で返す（1 回の取得は 1 年以内）。"""
    xml = client.get(
        documentType="A75", processType="A16", psrType="B14", in_Domain=COUNTRIES[country][1],
        periodStart=_stamp(start), periodEnd=_stamp(end + timedelta(days=1)),
    )
    if xml is None:
        return {}
    quarters = parse_generation(xml)[0].get("", {})
    rows: NationalRows = {}
    day = start
    while day <= end:
        hours = [v for v in to_hourly(quarters, day) if v is not None]
        if hours:
            rows[(day.isoformat(), country)] = (round(sum(hours), 1), len(hours))
        day += timedelta(days=1)
    return rows


def plan_unit_days(
    have: Set[Tuple[str, str]], empty: Set[Tuple[str, str]], end: date, start: date, max_backfill: int
) -> List[Tuple[str, date]]:
    """取得する (国, 日) を新しい順に返す。直近分は必ず含め、古い分は max_backfill 件まで。"""
    jobs: List[Tuple[str, date]] = []
    backfill = 0
    day = end
    while day >= start:
        recent = (end - day).days < REFETCH_DAYS
        for country in COUNTRIES:
            key = (day.isoformat(), country)
            if recent:
                jobs.append((country, day))
            elif key not in have and key not in empty and backfill < max_backfill:
                jobs.append((country, day))
                backfill += 1
        day -= timedelta(days=1)
    return jobs


def run(base: Path, end: date, start: date, max_backfill: int, workers: int) -> None:
    client = Client(get_token())
    failures: List[str] = []

    # 1. 国別合計。初回は START_DATE から、以後は直近だけ
    national = read_national(base)
    jobs = []
    for country in COUNTRIES:
        days = [d for d, c in national if c == country]
        cur = start if not days else max(start, min(date.fromisoformat(max(days)), end - timedelta(days=REFETCH_DAYS - 1)))
        while cur <= end:
            nxt = min(cur + timedelta(days=180), end)
            jobs.append((country, cur, nxt))
            cur = nxt + timedelta(days=1)
    print(f"📅 国別合計: {len(jobs)} 回の取得")
    with ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(fetch_national, client, *job): job for job in jobs}
        for future in as_completed(futures):
            country, a, b = futures[future]
            try:
                national.update(future.result())
                upsert_national(future.result(), base)
            except (ApiError, ValueError) as exc:
                failures.append(f"国別合計 {country} {a}〜{b}: {exc}")

    # 2. 号機別
    have = {(k[0], k[1]) for path in list_unit_files(base) for k in read_units(path)}
    unit_jobs = plan_unit_days(have, read_empty_days(base), end, start, max_backfill)
    print(f"📅 号機別: {len(unit_jobs)} 件（国 × 日）")
    buffer: UnitRows = {}
    empty: Set[Tuple[str, str]] = set()
    unknown: Dict[str, str] = {}
    succeeded = changed = 0

    def flush() -> None:
        nonlocal changed
        if buffer:
            changed += upsert_units(buffer, base)
            buffer.clear()
        add_empty_days(empty, base)
        empty.clear()

    pool = ThreadPoolExecutor(workers)
    try:
        futures2 = {pool.submit(fetch_units_day, client, c, d): (c, d) for c, d in unit_jobs}
        for n, future in enumerate(as_completed(futures2), 1):
            country, day = futures2[future]
            try:
                rows, names = future.result()
            except (ApiError, ValueError) as exc:
                failures.append(f"号機別 {country} {day}: {exc}")
            else:
                succeeded += 1
                buffer.update(rows)
                unknown.update({k[2]: names.get(k[2], "") + f" ({country})" for k in rows if k[2] not in KNOWN_EICS})
                if not rows and (end - day).days > EMPTY_AFTER_DAYS:
                    empty.add((day.isoformat(), country))
            if n % SAVE_EVERY == 0:
                flush()
                print(f"💾 {n}/{len(unit_jobs)} 件まで処理（失敗 {len(failures)}）", flush=True)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        flush()

    for eic, name in sorted(unknown.items()):
        print(f"::warning::未登録の発電機です。europe_core.py の REACTORS に追加してください: {eic} {name}")
    for text in failures[:20]:
        print(f"⚠️ {text}")
    print(f"✅ 号機別 {succeeded}/{len(unit_jobs)} 件を取得、{changed} 行を更新（失敗 {len(failures)} 件）")
    # 個別の失敗は次回に補われる。半分以上失敗したときだけ異常とする
    if unit_jobs and succeeded * 2 < len(unit_jobs):
        raise RuntimeError("ENTSO-E からの取得が半分以上失敗しました。")


def check_fresh(base: Path, today: date) -> None:
    """国別合計の最新日が古い国が 3 か国以上あれば RuntimeError を送出する。"""
    latest: Dict[str, str] = {}
    for d, c in read_national(base):
        latest[c] = max(d, latest.get(c, ""))
    stale = [c for c in COUNTRIES if c not in latest or (today - date.fromisoformat(latest[c])).days >= STALE_DAYS]
    if len(stale) >= 3:
        raise RuntimeError(f"データが {STALE_DAYS} 日以上更新されていない国があります: {', '.join(stale)}")
    print(f"✅ 欧州データの最新日: {max(latest.values())}" + (f"（遅れている国: {', '.join(stale)}）" if stale else ""))


def main() -> None:
    parser = argparse.ArgumentParser(description="ENTSO-E 原子力発電実績の自動差分取得")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, default=START_DATE, help="さかのぼる最初の日")
    parser.add_argument("--to", dest="end", type=date.fromisoformat, default=None, help="最後の日（既定: UTC の昨日）")
    parser.add_argument("--max-backfill", type=int, default=150, help="古い未取得分を補う件数（国 × 日）")
    parser.add_argument("--workers", type=int, default=WORKERS, help="同時に取得する数")
    parser.add_argument("--data-dir", type=Path, default=EUROPE_DIR)
    parser.add_argument("--check-fresh", action="store_true", help="取得せず、更新が止まっていないかだけ確認する")
    args = parser.parse_args()
    make_output_safe()
    today = datetime.now(timezone.utc).date()
    if args.check_fresh:
        check_fresh(args.data_dir, today)
        return
    run(args.data_dir, args.end or today - timedelta(days=1), args.start, args.max_backfill, args.workers)


if __name__ == "__main__":
    main()
