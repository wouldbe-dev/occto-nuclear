"""年別 gzip CSV (data/raw/occto_YYYY.csv.gz) から静的インタラクティブ HTML ダッシュボードを生成する。

出力ファイル:
- site/data/dashboard_data.js : グラフ描画用の日次全期間データ + 直近30日分の30分値データ
- site/index.html             : サーバー不要（GitHub Pages / ローカル file:// 両対応）のダッシュボード本体
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import shutil
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from occto_core import (
    DATA_RAW_DIR,
    KNOWN_OUTAGES,
    KWH_PER_MWH,
    SITE_DIR,
    SLOT_HOURS,
    SLOTS_PER_DAY,
    get_unit_meta,
    list_year_files,
    make_output_safe,
    slot_dt_to_business_date,
)

JST = timezone(timedelta(hours=9))
RECENT_30M_DAYS = 30
# 空欄の前後がどちらも定格のこの割合以上なら「停止」ではなく「欠測」とみなす
MISSING_NEIGHBOR_RATIO = 0.5


class BlankClassifier:
    """1 号機分のコマを時刻順に受け取り、空欄を「停止 (0)」と「欠測」に振り分ける。

    OCCTO では停止中の号機も空欄で公表されることがあり、空欄だけでは区別できない。
    原子炉は 30 分で 0 から定格近くへは戻れないため、空欄の直前と直後がどちらも
    高出力なら欠測と判断する。それ以外（出力降下後の空欄など）は停止とみなす。
    known_outages（公表資料で確認済みの停止期間）に入る空欄は、常に停止とする。
    """

    def __init__(self, capacity_mw: float | None, known_outages: List[Tuple[str, str]] | None = None) -> None:
        self.known_outages = known_outages or []
        self.threshold = capacity_mw * KWH_PER_MWH * SLOT_HOURS * MISSING_NEIGHBOR_RATIO if capacity_mw else None
        self.last_value: float | None = None
        self.pending: List[str] = []
        self.missing_runs: List[Tuple[str, str]] = []

    def feed(self, dt_str: str, value: float | None) -> List[str]:
        """1 コマ分を渡す。「停止」と確定した空欄コマの時刻リストを返す。"""
        if value is None:
            self.pending.append(dt_str)
            return []
        blanks, self.pending = self.pending, []
        prev, self.last_value = self.last_value, value
        if (
            blanks
            and self.threshold is not None
            and prev is not None
            and prev >= self.threshold
            and value >= self.threshold
        ):
            stopped: List[str] = []
            run: List[str] = []
            for blank_dt in blanks:
                if any(start <= blank_dt <= end for start, end in self.known_outages):
                    stopped.append(blank_dt)
                    if run:
                        self.missing_runs.append((run[0], run[-1]))
                        run = []
                else:
                    run.append(blank_dt)
            if run:
                self.missing_runs.append((run[0], run[-1]))
            return stopped
        return blanks

    def finish(self) -> List[str]:
        """末尾まで続く空欄は、続報が出るまで停止とみなす。"""
        blanks, self.pending = self.pending, []
        return blanks

    def is_missing(self, dt_str: str) -> bool:
        return any(start <= dt_str <= end for start, end in self.missing_runs)



def build_data_payload(raw_dir: Path, recent_days: int = RECENT_30M_DAYS) -> dict:
    """全 .csv.gz を読み込み、フロントエンド向けの軽量データ辞書を構築する。"""
    files = list_year_files(raw_dir)
    if not files:
        raise FileNotFoundError(f"データファイルが見つかりません: {raw_dir}")

    # (plant, raw_unit) -> メタ情報のキャッシュ & ユニーク号機一覧
    unit_key_to_meta: Dict[Tuple[str, str], dict] = {}
    # daily_kwh[(label, bdate)] = 合計 kWh
    daily_kwh: Dict[Tuple[str, str], float] = defaultdict(float)
    # daily_slot_count[(label, bdate)] = その号機のその日のレコード数
    daily_slot_count: Dict[Tuple[str, str], int] = defaultdict(int)
    classifiers: Dict[str, BlankClassifier] = {}
    first_date_by_label: Dict[str, str] = {}
    all_dates_set: set[str] = set()

    # 1パス目: 全期間の日次集計と最新日の特定
    print("📖 年別 CSV.gz を集計中...")
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) < 4:
                    continue
                dt_str, plant, raw_unit, val_s = row[0], row[1], row[2], row[3]
                key = (plant, raw_unit)
                meta = unit_key_to_meta.get(key)
                if meta is None:
                    meta = get_unit_meta(plant, raw_unit)
                    unit_key_to_meta[key] = meta
                label = meta["label"]
                bdate = slot_dt_to_business_date(dt_str)
                all_dates_set.add(bdate)
                first_date_by_label.setdefault(label, bdate)
                classifier = classifiers.get(label)
                if classifier is None:
                    classifier = classifiers[label] = BlankClassifier(
                        meta["capacity_mw"], KNOWN_OUTAGES.get((meta["plant"], meta["unit"]))
                    )
                val = float(val_s) if val_s else None
                if val is not None:
                    daily_kwh[(label, bdate)] += val
                    daily_slot_count[(label, bdate)] += 1
                for blank_dt in classifier.feed(dt_str, val):
                    daily_slot_count[(label, slot_dt_to_business_date(blank_dt))] += 1

    for label, classifier in classifiers.items():
        for blank_dt in classifier.finish():
            daily_slot_count[(label, slot_dt_to_business_date(blank_dt))] += 1

    if not all_dates_set:
        raise RuntimeError("有効なデータ行がありませんでした。")

    # ラベルごとに一意化して北→南＋日本原電順に並べる
    label_to_meta: Dict[str, dict] = {}
    for meta in unit_key_to_meta.values():
        label_to_meta.setdefault(meta["label"], meta)

    sorted_metas = sorted(label_to_meta.values(), key=lambda m: m["sort_key"])
    label_to_idx = {m["label"]: idx for idx, m in enumerate(sorted_metas)}

    for meta in sorted_metas:
        if not meta["capacity_mw"]:
            # GitHub Actions では実行結果の画面に警告として表示される
            print(f"::warning::定格出力が未登録の号機があります: {meta['label']}（occto_core.py の NUCLEAR_MASTER に追加してください）")

    first_date_str = min(all_dates_set)
    last_date_str = max(all_dates_set)
    first_d = date.fromisoformat(first_date_str)
    last_d = date.fromisoformat(last_date_str)

    # 連続した日付軸を作る（欠損日は null として視覚的に分かるようにする）
    dates: List[str] = []
    cur_d = first_d
    while cur_d <= last_d:
        dates.append(cur_d.isoformat())
        cur_d += timedelta(days=1)

    n_units = len(sorted_metas)
    n_dates = len(dates)

    # 日次 MWh 行列 (units x dates)。有効コマが 1 つもない日は null。
    # 一部のコマだけ欠けた日は、有効時間を partial_hours["号機idx|日付idx"] に持つ（それ以外は 24h）
    daily_mwh: List[List[float | None]] = [[None] * n_dates for _ in range(n_units)]
    partial_hours: Dict[str, float] = {}

    for d_idx, d_str in enumerate(dates):
        for u_idx, meta in enumerate(sorted_metas):
            label = meta["label"]
            cnt = daily_slot_count.get((label, d_str), 0)
            if cnt > 0:
                mwh = round(daily_kwh[(label, d_str)] / KWH_PER_MWH, 1)
                daily_mwh[u_idx][d_idx] = 0 if mwh == 0.0 else mwh
                if cnt < SLOTS_PER_DAY:
                    partial_hours[f"{u_idx}|{d_idx}"] = cnt * SLOT_HOURS

    # 2パス目: 直近 recent_days 日分の 30分値データを抽出
    recent_start_d = max(first_d, last_d - timedelta(days=recent_days - 1))
    recent_start_str = recent_start_d.isoformat()
    recent_years = {recent_start_d.year, last_d.year}

    recent_slots_map: Dict[Tuple[int, str], float] = {}
    recent_dts_set: set[str] = set()

    for path in files:
        # ファイル名 occto_YYYY.csv.gz から年を抽出して対象年だけ読む
        stem = path.name.replace("occto_", "").replace(".csv.gz", "")
        if stem.isdigit() and int(stem) not in recent_years:
            continue
        with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            next(reader, None)
            for row in reader:
                if len(row) < 4:
                    continue
                dt_str, plant, raw_unit, val_s = row[0], row[1], row[2], row[3]
                bdate = slot_dt_to_business_date(dt_str)
                if bdate < recent_start_str:
                    continue
                meta = unit_key_to_meta[(plant, raw_unit)]
                u_idx = label_to_idx[meta["label"]]
                recent_dts_set.add(dt_str)
                if not val_s and classifiers[meta["label"]].is_missing(dt_str):
                    continue
                val = float(val_s) if val_s else 0.0
                recent_slots_map[(u_idx, dt_str)] = val

    recent_dts = sorted(recent_dts_set)
    n_recent = len(recent_dts)
    recent_mwh: List[List[float | None]] = [[None] * n_recent for _ in range(n_units)]
    for t_idx, dt_str in enumerate(recent_dts):
        for u_idx in range(n_units):
            val = recent_slots_map.get((u_idx, dt_str))
            if val is not None:
                mwh = round(val / KWH_PER_MWH, 2)
                recent_mwh[u_idx][t_idx] = 0 if mwh == 0.0 else mwh

    # 発電所マスタ（ドロップダウン用）
    plants_order: List[dict] = []
    seen_plants: Dict[str, dict] = {}
    for u_idx, meta in enumerate(sorted_metas):
        p_name = meta["plant"]
        if p_name not in seen_plants:
            entry = {
                "co": meta["co"],
                "plant": p_name,
                "label": f"{meta['co']} {p_name}".strip(),
                "unit_indices": [],
            }
            seen_plants[p_name] = entry
            plants_order.append(entry)
        seen_plants[p_name]["unit_indices"].append(u_idx)

    units_out = [
        {
            "co": m["co"],
            "plant": m["plant"],
            "unit": m["unit"],
            "label": m["label"],
            "cap": m["capacity_mw"],
            "active": m["active"],
            "first": first_date_by_label[m["label"]],
        }
        for m in sorted_metas
    ]

    unit_key_map = {
        f"{plant}|{raw_unit}": label_to_idx[meta["label"]]
        for (plant, raw_unit), meta in unit_key_to_meta.items()
    }

    generated_at = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    return {
        "meta": {
            "generated_at": generated_at,
            "first_date": first_date_str,
            "last_date": last_date_str,
            "total_units": n_units,
            "total_days": n_dates,
            "recent_30m_start": recent_start_str,
            "recent_30m_days": recent_days,
            "max_30m_days": 7,
        },
        "units": units_out,
        "unitKeyMap": unit_key_map,
        "plants": plants_order,
        "daily": {
            "dates": dates,
            "partialHours": partial_hours,
            "mwh": daily_mwh,
        },
        # 空欄のうち欠測と判定した区間 [号機idx, 開始dt, 終了dt]
        "missingRuns": [
            [label_to_idx[label], start, end]
            for label, classifier in classifiers.items()
            for start, end in classifier.missing_runs
        ],
        "recent30m": {
            "dts": recent_dts,
            "mwh": recent_mwh,
        },
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex, nofollow, noarchive" />
  <title>原子力発電実績ダッシュボード | OCCTO Archive</title>
  <script src="https://cdn.plot.ly/plotly-2.35.2.min.js" charset="utf-8"
    integrity="sha384-cCVCZkAjYNxaYKbM8lsArLznDF/SvMFr1jcZrvOpSTCa0W40ZAdLzHCEulnUa5i7" crossorigin="anonymous"></script>
  <style>
    :root {
      --bg: #0b0f17;
      --surface: #131a26;
      --surface-2: #1a2333;
      --border: #263248;
      --text: #e6edf7;
      --muted: #8ea0b8;
      --accent: #00d4a0;
      --accent-dim: rgba(0, 212, 160, 0.14);
      --blue: #38bdf8;
      --amber: #fbbf24;
      --radius: 12px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Kaku Gothic ProN", "Yu Gothic UI", Meiryo, sans-serif;
      line-height: 1.5;
    }
    .container {
      max-width: 1480px;
      margin: 0 auto;
      padding: 18px 20px 40px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
    }
    .title-group h1 {
      margin: 0;
      font-size: 1.45rem;
      color: var(--accent);
      letter-spacing: 0.02em;
    }
    .title-group p {
      margin: 3px 0 0;
      font-size: 0.84rem;
      color: var(--muted);
    }
    .meta-badges {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.8rem;
    }
    .badge {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 4px 12px;
      color: var(--muted);
    }
    .badge strong { color: var(--text); }

    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .kpi-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px 16px;
    }
    .kpi-label {
      font-size: 0.78rem;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .kpi-value {
      font-size: 1.55rem;
      font-weight: 700;
      color: var(--text);
      letter-spacing: -0.01em;
    }
    .kpi-value.accent { color: var(--accent); }
    .kpi-sub {
      font-size: 0.76rem;
      color: var(--muted);
      margin-top: 2px;
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 16px;
      margin-bottom: 16px;
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 14px 20px;
    }
    .ctrl-group {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }
    .ctrl-label {
      font-size: 0.8rem;
      color: var(--muted);
      margin-right: 4px;
      font-weight: 600;
    }
    .seg {
      display: inline-flex;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 2px;
    }
    .seg button {
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 5px 11px;
      font-size: 0.82rem;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.15s;
    }
    .seg button:hover { color: var(--text); }
    .seg button.active {
      background: var(--accent-dim);
      color: var(--accent);
      font-weight: 600;
    }
    input[type="date"], select {
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 5px 10px;
      font-size: 0.84rem;
    }
    input[type="date"]::-webkit-calendar-picker-indicator {
      filter: invert(0.8);
    }
    .btn {
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 0.82rem;
      cursor: pointer;
      transition: all 0.15s;
    }
    .btn:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .btn-primary {
      background: var(--accent-dim);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 600;
    }
    .btn-primary:hover {
      background: var(--accent);
      color: #062118;
    }
    .controls-spacer { flex: 1; }

    .section-head {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
    }
    .section-head h2 {
      margin: 0;
      font-size: 1.05rem;
      color: var(--text);
    }
    .section-head .hint {
      font-size: 0.78rem;
      color: var(--muted);
    }
    .chart-box {
      width: 100%;
    }
    #heatmap-chart { height: 740px; }
    #national-chart { height: 300px; }
    #detail-chart { height: 420px; }

    .notice {
      font-size: 0.8rem;
      color: var(--amber);
      margin-top: 6px;
      display: none;
    }
    footer {
      text-align: center;
      font-size: 0.78rem;
      color: var(--muted);
      margin-top: 24px;
    }
    footer a { color: var(--blue); text-decoration: none; }
    footer a:hover { text-decoration: underline; }

    @media (max-width: 768px) {
      .container { padding: 12px 10px 30px; }
      #heatmap-chart { height: 640px; }
      .title-group h1 { font-size: 1.2rem; }
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>⚛️ 原子力発電実績アーカイブ</h1>
        <p>電力広域的運営推進機関（OCCTO）公開30分値実績の日次自動収集・可視化ダッシュボード</p>
      </div>
      <div class="meta-badges">
        <span class="badge"><a href="europe/index.html" style="color:var(--blue);text-decoration:none">🇪🇺 欧州版へ</a></span>
        <span class="badge">収録期間: <strong id="meta-range">-</strong></span>
        <span class="badge">最終ビルド: <strong id="meta-updated">-</strong></span>
      </div>
    </header>

    <section class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">抽出期間の総発電量 (<span id="kpi-range">-</span>)</div>
        <div class="kpi-value accent" id="kpi-total-mwh">-</div>
        <div class="kpi-sub" id="kpi-avg-mw">-</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">抽出期間の設備利用率（稼働実績あり号機）</div>
        <div class="kpi-value accent" id="kpi-active-cf">-</div>
        <div class="kpi-sub" id="kpi-active-sub">-</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">抽出期間の設備利用率（全基ベース）</div>
        <div class="kpi-value" id="kpi-all-cf">-</div>
        <div class="kpi-sub" id="kpi-all-sub">-</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">最新データ日 (<span id="kpi-latest-date">-</span>) の稼働状況</div>
        <div class="kpi-value" id="kpi-latest-units">-</div>
        <div class="kpi-sub" id="kpi-latest-sub">-</div>
      </div>
    </section>

    <section class="card">
      <div class="controls">
        <div class="ctrl-group">
          <span class="ctrl-label">指標</span>
          <div class="seg" id="seg-metric">
            <button data-val="capacity_factor" class="active">設備利用率 (%)</button>
            <button data-val="energy">発電量 (MWh)</button>
          </div>
        </div>

        <div class="ctrl-group">
          <span class="ctrl-label">粒度</span>
          <div class="seg" id="seg-gran">
            <button data-val="30min">30分</button>
            <button data-val="D" class="active">日別</button>
            <button data-val="W">週別</button>
            <button data-val="M">月別</button>
          </div>
        </div>

        <div class="ctrl-group">
          <span class="ctrl-label">期間</span>
          <div class="seg" id="seg-preset">
            <button data-days="7">7日</button>
            <button data-days="30" class="active">30日</button>
            <button data-days="90">90日</button>
            <button data-days="365">1年</button>
            <button data-days="all">全期間</button>
          </div>
        </div>

        <div class="ctrl-group">
          <input type="date" id="start-date" aria-label="開始日" />
          <span style="color:var(--muted)">〜</span>
          <input type="date" id="end-date" aria-label="終了日" />
        </div>

        <div class="controls-spacer"></div>

        <div class="ctrl-group">
          <button class="btn btn-primary" id="btn-csv">⬇️ CSV出力（表示中データ）</button>
          <select id="raw-year-select" aria-label="生データ年を選択"></select>
          <button class="btn" id="btn-csv-raw" title="選択した年の全30分値生データ（kWh）をExcel対応CSVでダウンロード">⬇️ 30分生データCSV</button>
        </div>
      </div>
      <div id="gran-notice" class="notice"></div>
    </section>

    <section class="card">
      <div class="section-head">
        <h2>🗺️ 全国 原子力発電所 稼働ヒートマップ</h2>
        <span class="hint">北から南＋日本原電順 ／ 濃い青ほど高出力・背景色のままの部分は欠測 ／ 行をクリックすると下の発電所別詳細が切り替わります</span>
      </div>
      <div id="heatmap-chart" class="chart-box"></div>
    </section>

    <section class="card">
      <div class="section-head">
        <h2>⚡ 全国合計 推移（総発電量 &amp; 稼働基数）</h2>
        <span class="hint">選択中の期間・粒度における全国合計値</span>
      </div>
      <div id="national-chart" class="chart-box"></div>
    </section>

    <section class="card">
      <div class="section-head">
        <h2>📈 発電所別 詳細推移（号機別折れ線）</h2>
        <div class="ctrl-group">
          <span class="ctrl-label">発電所</span>
          <select id="plant-select" aria-label="発電所を選択"></select>
        </div>
      </div>
      <div id="detail-chart" class="chart-box"></div>
    </section>

    <footer>
      出典: <a href="https://hatsuden-kokai.occto.or.jp/hks-web-public/disclaimer-agree" target="_blank" rel="noopener">電力広域的運営推進機関（OCCTO）発電実績公開システム</a>の公開データを編集・加工して作成（同機関が作成したものではありません） ・ 定格出力は JANSI 公表値に基づく
    </footer>
  </div>

  <script src="data/dashboard_data.js"></script>
  <script>
    (() => {
      const DATA = window.OCCTO_DATA;
      if (!DATA) {
        document.body.innerHTML = "<p style='padding:24px;color:#f87171;'>データファイル (data/dashboard_data.js) の読み込みに失敗しました。</p>";
        return;
      }

      if (!window.Plotly) {
        document.body.innerHTML = "<p style='padding:24px;color:#f87171;'>グラフ描画ライブラリ (Plotly) を読み込めませんでした。インターネット接続を確認して再読み込みしてください。</p>";
        return;
      }

      const { meta, units, unitKeyMap = {}, plants, daily, recent30m, missingRuns = [], rawFiles = [] } = DATA;
      const MAX_30M_DAYS = meta.max_30m_days || 7;
      const yearCsvCache = new Map();
      const rawFileByYear = new Map(rawFiles.map((f) => [String(f.year), f]));
      let renderSeq = 0;
      // Plotly.js には "GnBu" という名前の配色が無いため、値で指定する（濃い青ほど高出力）
      const HEAT_COLORS = [
        [0, "#f7fcf0"], [0.125, "#e0f3db"], [0.25, "#ccebc5"], [0.375, "#a8ddb5"], [0.5, "#7bccc4"],
        [0.625, "#4eb3d3"], [0.75, "#2b8cbe"], [0.875, "#0868ac"], [1, "#084081"],
      ];
      const state = {
        metric: "capacity_factor", // "capacity_factor" | "energy"
        gran: "D",                 // "30min" | "D" | "W" | "M"
        startDate: "",
        endDate: meta.last_date,
        selectedPlant: "",
      };

      // DOM elements
      const elStart = document.getElementById("start-date");
      const elEnd = document.getElementById("end-date");
      const elPlant = document.getElementById("plant-select");
      const elNotice = document.getElementById("gran-notice");
      const elRawYear = document.getElementById("raw-year-select");
      const elBtnRaw = document.getElementById("btn-csv-raw");

      // Populate yearly raw 30-min CSV selector (newest year first)
      if (rawFiles.length > 0) {
        rawFiles.forEach((f) => {
          const opt = document.createElement("option");
          opt.value = f.url;
          opt.dataset.year = f.year;
          opt.dataset.filename = f.filename;
          opt.textContent = `${f.year}年 (${f.size_mb} MB)`;
          elRawYear.appendChild(opt);
        });
      } else {
        elRawYear.style.display = "none";
        elBtnRaw.style.display = "none";
      }

      // Header metadata
      document.getElementById("meta-range").textContent = `${meta.first_date} 〜 ${meta.last_date} (${meta.total_days}日)`;
      document.getElementById("meta-updated").textContent = meta.generated_at;

      elStart.min = meta.first_date;
      elStart.max = meta.last_date;
      elEnd.min = meta.first_date;
      elEnd.max = meta.last_date;

      // Utility: ISO date shift
      function shiftIsoDate(iso, diffDays) {
        const d = new Date(iso + "T00:00:00Z");
        d.setUTCDate(d.getUTCDate() + diffDays);
        return d.toISOString().slice(0, 10);
      }

      function diffDaysIso(startIso, endIso) {
        const a = new Date(startIso + "T00:00:00Z");
        const b = new Date(endIso + "T00:00:00Z");
        return Math.round((b - a) / 86400000);
      }

      // その日の有効時間 (h)。行が無い日は 0、一部のコマだけ欠けた日は 24 未満
      function validHours(ui, di) {
        if (daily.mwh[ui][di] === null) return 0;
        return daily.partialHours[`${ui}|${di}`] ?? 24;
      }

      // 欠測時間 (h)。その号機の公表開始前は欠測に数えない
      function missingHours(ui, di) {
        return daily.dates[di] < units[ui].first ? 0 : 24 - validHours(ui, di);
      }

      function isMissingSlot(ui, dt) {
        return missingRuns.some(([u, start, end]) => u === ui && dt >= start && dt <= end);
      }

      // 手入力された範囲外の日付を収録期間内に収める
      function clampToRecorded(el) {
        if (el.value < meta.first_date) el.value = meta.first_date;
        else if (el.value > meta.last_date) el.value = meta.last_date;
      }

      function clamp30MinRange(anchor) {
        if (diffDaysIso(state.startDate, state.endDate) < MAX_30M_DAYS) return false;
        if (anchor === "start") {
          const maxEnd = shiftIsoDate(state.startDate, MAX_30M_DAYS - 1);
          state.endDate = maxEnd > meta.last_date ? meta.last_date : maxEnd;
        } else {
          const minStart = shiftIsoDate(state.endDate, -(MAX_30M_DAYS - 1));
          state.startDate = minStart < meta.first_date ? meta.first_date : minStart;
        }
        elStart.value = state.startDate;
        elEnd.value = state.endDate;
        return true;
      }

      function build30MinView(xLabels, mwhMatrix, metric) {
        const nU = units.length;
        const nT = xLabels.length;
        const cfMatrix = Array.from({ length: nU }, () => new Array(nT).fill(null));
        const totalMwh = new Array(nT).fill(0);
        const runningCounts = new Array(nT).fill(0);
        const missingUnits = new Array(nT).fill(0);
        const missingHoursMatrix = Array.from({ length: nU }, () => new Array(nT).fill(0));

        for (let ti = 0; ti < nT; ti++) {
          for (let ui = 0; ui < nU; ui++) {
            const v = mwhMatrix[ui][ti];
            if (v !== null) {
              totalMwh[ti] += v;
              if (v > 0) runningCounts[ti] += 1;
              if (units[ui].cap) {
                cfMatrix[ui][ti] = Math.round((v / (units[ui].cap * 0.5)) * 1000) / 10;
              }
            } else if (xLabels[ti].slice(0, 10) >= units[ui].first) {
              missingUnits[ti] += 1;
              missingHoursMatrix[ui][ti] = 0.5;
            }
          }
        }
        return {
          xLabels,
          values: metric === "capacity_factor" ? cfMatrix : mwhMatrix,
          mwhMatrix,
          cfMatrix,
          totalMwh: totalMwh.map((v) => Math.round(v * 10) / 10),
          runningCounts,
          missingUnits,
          missingHoursMatrix,
        };
      }

      async function fetchYearCsvText(yearStr) {
        if (yearCsvCache.has(yearStr)) return yearCsvCache.get(yearStr);
        const fileInfo = rawFileByYear.get(yearStr);
        if (!fileInfo) return "";
        if (typeof DecompressionStream === "undefined") {
          throw new Error("ご利用のブラウザは過去データの自動解凍 (DecompressionStream) に対応していません。");
        }
        const resp = await fetch(fileInfo.url);
        if (!resp.ok) throw new Error(`${yearStr}年データの取得に失敗しました (HTTP ${resp.status})`);
        const stream = resp.body.pipeThrough(new DecompressionStream("gzip"));
        const text = await new Response(stream).text();
        yearCsvCache.set(yearStr, text);
        return text;
      }

      async function loadHistorical30MinView(startDate, endDate, metric, onProgress) {
        const startYear = parseInt(startDate.slice(0, 4), 10);
        const endYear = parseInt(endDate.slice(0, 4), 10);
        const years = [];
        for (let y = startYear; y <= endYear; y++) years.push(String(y));

        const nU = units.length;
        // slotRows: Map<dt, Array<number|null>>
        const slotRows = new Map();
        const nextOfEnd = shiftIsoDate(endDate, 1);

        for (const y of years) {
          if (!yearCsvCache.has(y) && onProgress) onProgress(y);
          const csvText = await fetchYearCsvText(y);
          if (!csvText) continue;

          // CSV is sorted by dt ("YYYY-MM-DD HH:MM")
          let pos = csvText.indexOf("\n") + 1; // skip header
          const len = csvText.length;
          while (pos > 0 && pos < len) {
            let nl = csvText.indexOf("\n", pos);
            if (nl === -1) nl = len;
            const line = csvText.slice(pos, nl);
            pos = nl + 1;
            if (line.length < 18) continue;

            const dt = line.slice(0, 16);
            const rawDay = dt.slice(0, 10);
            if (rawDay > nextOfEnd) break;
            if (rawDay < startDate) continue;

            const bdate = dt.endsWith(" 00:00") ? shiftIsoDate(rawDay, -1) : rawDay;
            if (bdate < startDate || bdate > endDate) continue;

            const c1 = 16; // comma after dt
            const c2 = line.indexOf(",", c1 + 1);
            const c3 = line.indexOf(",", c2 + 1);
            if (c2 === -1 || c3 === -1) continue;

            const plant = line.slice(c1 + 1, c2);
            const rawUnit = line.slice(c2 + 1, c3);
            const ui = unitKeyMap[`${plant}|${rawUnit}`];
            if (ui === undefined) continue;

            const valKwh = parseFloat(line.slice(c3 + 1));
            let valMwh;
            if (Number.isFinite(valKwh)) valMwh = Math.round((valKwh / 1000) * 100) / 100;
            else valMwh = isMissingSlot(ui, dt) ? null : 0; // 空欄: 欠測でなければ停止

            let arr = slotRows.get(dt);
            if (!arr) {
              arr = new Array(nU).fill(null);
              slotRows.set(dt, arr);
            }
            arr[ui] = valMwh;
          }
        }

        const sortedDts = Array.from(slotRows.keys()).sort();
        const mwhMatrix = Array.from({ length: nU }, () => new Array(sortedDts.length).fill(null));
        sortedDts.forEach((dt, ti) => {
          const arr = slotRows.get(dt);
          for (let ui = 0; ui < nU; ui++) mwhMatrix[ui][ti] = arr[ui];
        });
        return build30MinView(sortedDts, mwhMatrix, metric);
      }

      function weekStartMonday(iso) {
        const d = new Date(iso + "T00:00:00Z");
        const day = d.getUTCDay(); // 0=Sun, 1=Mon, ...
        const offset = day === 0 ? -6 : 1 - day;
        d.setUTCDate(d.getUTCDate() + offset);
        return d.toISOString().slice(0, 10);
      }

      // Compute KPI for selected range (capacity-weighted) + latest day snapshot
      function renderKPIs() {
        const { startDate, endDate } = state;
        const nU = units.length;

        const unitSumMwh = new Array(nU).fill(0);
        const unitSumHours = new Array(nU).fill(0);
        const unitEverRan = new Array(nU).fill(false);

        let validDays = 0;
        let totalPeriodHours = 0;
        let sumDailyRunning = 0;
        let sumMissingHours = 0;

        for (let di = 0; di < daily.dates.length; di++) {
          const d = daily.dates[di];
          if (d < startDate || d > endDate) continue;
          let dayHasAny = false;
          let dayRunning = 0;
          for (let ui = 0; ui < nU; ui++) {
            const v = daily.mwh[ui][di];
            sumMissingHours += missingHours(ui, di);
            if (v !== null) {
              dayHasAny = true;
              unitSumMwh[ui] += v;
              unitSumHours[ui] += validHours(ui, di);
              if (v > 0) {
                unitEverRan[ui] = true;
                dayRunning += 1;
              }
            }
          }
          if (dayHasAny) {
            validDays += 1;
            totalPeriodHours += 24;
            sumDailyRunning += dayRunning;
          }
        }

        let periodTotalMwh = 0;
        let allCapHours = 0;
        let allCapMwh = 0;
        let activeCapMwh = 0;
        let activeCapHours = 0;
        let activeUnitCount = 0;
        let activeCapSum = 0;
        let totalCapSum = 0;

        for (let ui = 0; ui < nU; ui++) {
          const cap = units[ui].cap;
          periodTotalMwh += unitSumMwh[ui];
          if (cap) {
            totalCapSum += cap;
            allCapMwh += unitSumMwh[ui];
            allCapHours += cap * unitSumHours[ui];
          }
          if (unitEverRan[ui]) {
            activeUnitCount += 1;
            if (cap) {
              activeCapSum += cap;
              activeCapMwh += unitSumMwh[ui];
              activeCapHours += cap * unitSumHours[ui];
            }
          }
        }

        const avgMw = totalPeriodHours > 0 ? periodTotalMwh / totalPeriodHours : 0;
        const avgDailyMwh = validDays > 0 ? periodTotalMwh / validDays : 0;
        const activeCf = activeCapHours > 0 ? (activeCapMwh / activeCapHours) * 100 : 0;
        const allCf = allCapHours > 0 ? (allCapMwh / allCapHours) * 100 : 0;
        const avgRunningUnits = validDays > 0 ? sumDailyRunning / validDays : 0;

        document.getElementById("kpi-range").textContent = `${startDate} 〜 ${endDate}`;
        document.getElementById("kpi-total-mwh").textContent = `${Math.round(periodTotalMwh).toLocaleString()} MWh`;
        document.getElementById("kpi-avg-mw").textContent =
          `平均出力 ${Math.round(avgMw).toLocaleString()} MW（1日平均 ${Math.round(avgDailyMwh).toLocaleString()} MWh / ${validDays}日）` +
          (sumMissingHours > 0 ? ` ⚠️ 欠測 延べ${sumMissingHours.toLocaleString()}基・時間を含まない` : "");

        document.getElementById("kpi-active-cf").textContent = `${activeCf.toFixed(1)} %`;
        document.getElementById("kpi-active-sub").textContent =
          `対象 ${activeUnitCount} 基（${activeCapSum.toLocaleString()} MW・定検停止含む・容量加重）`;

        document.getElementById("kpi-all-cf").textContent = `${allCf.toFixed(1)} %`;
        document.getElementById("kpi-all-sub").textContent =
          `全${nU}基（${totalCapSum.toLocaleString()} MW）容量加重 ／ 期間平均 ${avgRunningUnits.toFixed(1)} 基稼働`;

        // Latest day snapshot
        const lastIdx = daily.dates.length - 1;
        const prevIdx = lastIdx - 1;
        const lastDate = daily.dates[lastIdx];
        let latestMwh = 0;
        let prevMwh = 0;
        let cmpMwh = 0;
        let cmpExcluded = 0;
        let latestRunning = 0;
        let latestMissing = 0;
        for (let ui = 0; ui < nU; ui++) {
          const v = daily.mwh[ui][lastIdx];
          const pv = prevIdx >= 0 ? daily.mwh[ui][prevIdx] : null;
          if (v !== null) {
            latestMwh += v;
            if (v > 0) latestRunning += 1;
          }
          if (missingHours(ui, lastIdx) > 0) latestMissing += 1;
          // 前日比は、両日とも 24 時間分そろっている号機だけで比べる
          if (prevIdx >= 0 && validHours(ui, lastIdx) === 24 && validHours(ui, prevIdx) === 24) {
            cmpMwh += v;
            prevMwh += pv;
          } else if (prevIdx >= 0) {
            cmpExcluded += 1;
          }
        }
        document.getElementById("kpi-latest-date").textContent = lastDate;
        document.getElementById("kpi-latest-units").textContent = `${latestRunning} / ${nU} 基稼働`;
        let diffText = "";
        if (prevIdx >= 0 && prevMwh > 0) {
          const pct = ((cmpMwh - prevMwh) / prevMwh) * 100;
          const sign = pct >= 0 ? "+" : "";
          diffText = `（前日比 ${sign}${pct.toFixed(1)}%${cmpExcluded > 0 ? `・欠測の${cmpExcluded}基を除く` : ""}）`;
        }
        document.getElementById("kpi-latest-sub").textContent =
          `${Math.round(latestMwh).toLocaleString()} MWh ${diffText}` + (latestMissing > 0 ? ` ⚠️ ${latestMissing}基に欠測あり` : "");
      }

      // Populate plant selector (default to first plant currently running on latest day)
      function initPlantSelect() {
        const lastIdx = daily.dates.length - 1;
        let defaultPlant = plants[0]?.plant || "";
        for (const p of plants) {
          const isRunning = p.unit_indices.some((ui) => (daily.mwh[ui][lastIdx] || 0) > 0);
          if (isRunning) {
            defaultPlant = p.plant;
            break;
          }
        }
        elPlant.innerHTML = "";
        plants.forEach((p) => {
          const opt = document.createElement("option");
          opt.value = p.plant;
          opt.textContent = p.label;
          elPlant.appendChild(opt);
        });
        state.selectedPlant = defaultPlant;
        elPlant.value = defaultPlant;
      }

      // Build aggregated series for current state
      // Returns: { xLabels: string[], values: (number|null)[][], mwhMatrix: (number|null)[][], cfMatrix: (number|null)[][], runningCounts: number[], totalMwh: number[] }
      function computeViewData() {
        const { gran, startDate, endDate, metric } = state;
        const nU = units.length;

        if (gran === "30min") {
          const idxs = [];
          for (let i = 0; i < recent30m.dts.length; i++) {
            const dt = recent30m.dts[i];
            const d = dt.endsWith(" 00:00") ? shiftIsoDate(dt.slice(0, 10), -1) : dt.slice(0, 10);
            if (d >= startDate && d <= endDate) idxs.push(i);
          }
          const xLabels = idxs.map((i) => recent30m.dts[i]);
          const mwhMatrix = Array.from({ length: nU }, (_, ui) => idxs.map((ti) => recent30m.mwh[ui][ti]));
          return build30MinView(xLabels, mwhMatrix, metric);
        }

        // Daily / Weekly / Monthly from daily table
        const buckets = new Map(); // bucketKey -> { dayIdxs: number[] }
        for (let di = 0; di < daily.dates.length; di++) {
          const d = daily.dates[di];
          if (d < startDate || d > endDate) continue;
          let bKey = d;
          if (gran === "W") bKey = weekStartMonday(d);
          else if (gran === "M") bKey = d.slice(0, 7);
          if (!buckets.has(bKey)) buckets.set(bKey, []);
          buckets.get(bKey).push(di);
        }

        const xLabels = Array.from(buckets.keys());
        const mwhMatrix = Array.from({ length: nU }, () => new Array(xLabels.length).fill(null));
        const cfMatrix = Array.from({ length: nU }, () => new Array(xLabels.length).fill(null));
        const totalMwh = new Array(xLabels.length).fill(0);
        const runningCounts = new Array(xLabels.length).fill(0);
        const missingUnits = new Array(xLabels.length).fill(0);
        const missingHoursMatrix = Array.from({ length: nU }, () => new Array(xLabels.length).fill(0));

        xLabels.forEach((bKey, bi) => {
          const dayIdxs = buckets.get(bKey);
          let runningSumOverDays = 0;
          let validDays = 0;

          dayIdxs.forEach((di) => {
            let dayRun = 0;
            let hasAny = false;
            for (let ui = 0; ui < nU; ui++) {
              const v = daily.mwh[ui][di];
              if (v !== null) {
                hasAny = true;
                if (v > 0) dayRun += 1;
              }
            }
            if (hasAny) {
              runningSumOverDays += dayRun;
              validDays += 1;
            }
          });
          runningCounts[bi] = validDays > 0 ? Math.round((runningSumOverDays / validDays) * 10) / 10 : 0;

          for (let ui = 0; ui < nU; ui++) {
            let sumMwh = 0;
            let sumHours = 0;
            let count = 0;
            dayIdxs.forEach((di) => {
              const v = daily.mwh[ui][di];
              if (v !== null) {
                sumMwh += v;
                sumHours += validHours(ui, di);
                count += 1;
              }
            });
            const lost = dayIdxs.reduce((sum, di) => sum + missingHours(ui, di), 0);
            missingHoursMatrix[ui][bi] = lost;
            if (lost > 0) missingUnits[bi] += 1;
            if (count > 0) {
              const mwhRounded = Math.round(sumMwh * 10) / 10;
              mwhMatrix[ui][bi] = mwhRounded;
              totalMwh[bi] += mwhRounded;
              if (units[ui].cap && sumHours > 0) {
                cfMatrix[ui][bi] = Math.round((sumMwh / (units[ui].cap * sumHours)) * 1000) / 10;
              }
            }
          }
        });

        return {
          xLabels,
          values: metric === "capacity_factor" ? cfMatrix : mwhMatrix,
          mwhMatrix,
          cfMatrix,
          totalMwh: totalMwh.map((v) => Math.round(v * 10) / 10),
          runningCounts,
          missingUnits,
          missingHoursMatrix,
        };
      }

      let lastView = null;

      async function renderAll(adjustedNotice = "") {
        const seq = ++renderSeq;
        renderKPIs();

        let view;
        if (state.gran === "30min") {
          const baseNotice = `ℹ️ 30分粒度は全期間（${meta.first_date} 〜 ${meta.last_date}）から最大 ${MAX_30M_DAYS} 日間を表示できます。${adjustedNotice}`;
          elNotice.style.display = "block";
          elNotice.textContent = baseNotice;

          if (state.startDate < meta.recent_30m_start) {
            try {
              view = await loadHistorical30MinView(
                state.startDate,
                state.endDate,
                state.metric,
                (y) => {
                  if (seq === renderSeq) {
                    elNotice.textContent = `⏳ ${y}年の30分データを読み込み・解凍中...（初回のみ数秒かかります）`;
                  }
                }
              );
              if (seq !== renderSeq) return;
              elNotice.textContent = baseNotice;
            } catch (err) {
              if (seq !== renderSeq) return;
              elNotice.textContent = `⚠️ 過去30分データの読み込みに失敗しました（ローカル直開き時はWeb版をご利用ください）: ${err.message}`;
              view = computeViewData();
            }
          } else {
            view = computeViewData();
          }
        } else {
          elNotice.style.display = "none";
          view = computeViewData();
        }

        if (seq !== renderSeq) return;
        lastView = view;
        renderHeatmap(view);
        renderNational(view);
        renderDetail(view);
      }

      function renderHeatmap(view) {
        const isCF = state.metric === "capacity_factor";
        // Plotly heatmap plots row 0 at bottom, so reverse to keep North at top
        const revIndices = units.map((_, i) => i).reverse();
        const yLabels = revIndices.map((i) => units[i].label);
        const z = revIndices.map((i) => view.values[i]);
        const customdata = revIndices.map((i) =>
          view.xLabels.map((_, xi) => {
            const m = view.mwhMatrix[i][xi];
            const c = view.cfMatrix[i][xi];
            return [
              m === null ? "欠測" : `${m.toLocaleString()} MWh`,
              c === null ? "-" : `${c.toFixed(1)} %`,
              units[i].cap ? `${units[i].cap.toLocaleString()} MW` : "未登録",
              units[i].plant,
            ];
          })
        );

        const trace = {
          type: "heatmap",
          x: view.xLabels,
          y: yLabels,
          z,
          customdata,
          colorscale: HEAT_COLORS,
          zmin: 0,
          zmax: isCF ? 100 : undefined,
          colorbar: {
            title: { text: isCF ? "%" : "MWh", side: "right" },
            thickness: 14,
            tickfont: { color: "#cbd5e1" },
          },
          hovertemplate:
            "<b>%{y}</b><br>" +
            "期間: %{x}<br>" +
            "発電量: %{customdata[0]}<br>" +
            "設備利用率: %{customdata[1]}<br>" +
            "定格出力: %{customdata[2]}<extra></extra>",
        };

        const isMobile = window.innerWidth < 768;
        const layout = {
          paper_bgcolor: "rgba(0,0,0,0)",
          plot_bgcolor: "#0e1522",
          font: { color: "#cbd5e1", size: isMobile ? 10 : 12 },
          margin: { l: isMobile ? 150 : 240, r: 50, t: 20, b: 50 },
          xaxis: { gridcolor: "#1e293b", type: state.gran === "M" ? "category" : undefined },
          yaxis: { gridcolor: "#1e293b", automargin: false },
        };

        const el = document.getElementById("heatmap-chart");
        Plotly.react(el, [trace], layout, { responsive: true, displaylogo: false });

        if (!el._clickBound) {
          el._clickBound = true;
          el.on("plotly_click", (ev) => {
            const pt = ev?.points?.[0];
            const plant = pt?.customdata?.[3];
            if (plant) {
              state.selectedPlant = plant;
              elPlant.value = plant;
              if (lastView) renderDetail(lastView);
              document.getElementById("detail-chart").scrollIntoView({ behavior: "smooth", block: "nearest" });
            }
          });
        }
      }

      function renderNational(view) {
        const unitLabel = state.gran === "30min" ? "MWh / 30分" : "MWh";
        const traces = [
          {
            type: "scatter",
            mode: "lines",
            name: `全国総発電量 (${unitLabel})`,
            x: view.xLabels,
            y: view.totalMwh,
            fill: "tozeroy",
            fillcolor: "rgba(0, 212, 160, 0.16)",
            line: { color: "#00d4a0", width: 2 },
            yaxis: "y",
            hovertemplate: "%{y:,.1f} MWh<extra>全国総発電量</extra>",
          },
          {
            type: "scatter",
            mode: "lines",
            name: state.gran === "D" || state.gran === "30min" ? "稼働基数 (基)" : "平均稼働基数 (基)",
            x: view.xLabels,
            y: view.runningCounts,
            line: { color: "#fbbf24", width: 2, dash: "dot" },
            yaxis: "y2",
            hovertemplate: "%{y:.1f} 基<extra>稼働基数</extra>",
          },
        ];
        // 欠測がある区間は合計が実際より少なくなるため、印を付けて知らせる
        const missingIdx = view.xLabels.map((_, i) => i).filter((i) => view.missingUnits[i] > 0);
        if (missingIdx.length > 0) {
          traces.push({
            type: "scatter",
            mode: "markers",
            name: "欠測あり（合計は過少）",
            x: missingIdx.map((i) => view.xLabels[i]),
            y: missingIdx.map((i) => view.totalMwh[i]),
            customdata: missingIdx.map((i) => view.missingUnits[i]),
            marker: { color: "#f87171", size: 7, symbol: "x" },
            yaxis: "y",
            hovertemplate: "%{customdata} 基<extra>欠測あり</extra>",
          });
        }

        const layout = {
          paper_bgcolor: "rgba(0,0,0,0)",
          plot_bgcolor: "#0e1522",
          font: { color: "#cbd5e1", size: 12 },
          margin: { l: 70, r: 60, t: 20, b: 45 },
          hovermode: "x unified",
          legend: { orientation: "h", y: 1.15, x: 0 },
          xaxis: { gridcolor: "#1e293b", type: state.gran === "M" ? "category" : undefined },
          yaxis: { title: `総発電量 (${unitLabel})`, gridcolor: "#1e293b", rangemode: "tozero" },
          yaxis2: {
            title: "稼働基数 (基)",
            overlaying: "y",
            side: "right",
            showgrid: false,
            rangemode: "tozero",
            range: [0, Math.max(20, ...view.runningCounts) + 2],
          },
        };

        Plotly.react("national-chart", traces, layout, { responsive: true, displaylogo: false });
      }

      function renderDetail(view) {
        const plantObj = plants.find((p) => p.plant === state.selectedPlant);
        if (!plantObj) return;

        const isCF = state.metric === "capacity_factor";
        const yTitle = isCF ? "設備利用率 (%)" : "発電量 (MWh)";
        const palette = ["#38bdf8", "#00d4a0", "#fbbf24", "#f472b6", "#a78bfa", "#fb923c", "#34d399"];

        const traces = plantObj.unit_indices.map((ui, idx) => ({
          type: "scatter",
          mode: "lines",
          name: units[ui].unit,
          x: view.xLabels,
          y: view.values[ui],
          line: { width: 2.2, color: palette[idx % palette.length] },
          hovertemplate: isCF ? "%{y:.1f} %<extra>" + units[ui].unit + "</extra>" : "%{y:,.1f} MWh<extra>" + units[ui].unit + "</extra>",
        }));

        const shapes = isCF
          ? [{
              type: "line",
              xref: "paper",
              x0: 0,
              x1: 1,
              yref: "y",
              y0: 100,
              y1: 100,
              line: { color: "#64748b", width: 1.2, dash: "dot" },
            }]
          : [];

        const layout = {
          paper_bgcolor: "rgba(0,0,0,0)",
          plot_bgcolor: "#0e1522",
          font: { color: "#cbd5e1", size: 12 },
          title: {
            text: `${plantObj.label} — ${yTitle}推移`,
            font: { size: 16, color: "#00d4a0" },
            x: 0.5,
          },
          margin: { l: 70, r: 30, t: 55, b: 50 },
          hovermode: "x unified",
          legend: { orientation: "h", y: 1.08, x: 0 },
          xaxis: { title: "日時", gridcolor: "#1e293b", type: state.gran === "M" ? "category" : undefined },
          yaxis: { title: yTitle, gridcolor: "#1e293b", rangemode: "tozero", range: isCF ? [0, 112] : undefined },
          shapes,
        };

        Plotly.react("detail-chart", traces, layout, { responsive: true, displaylogo: false });
      }

      // Preset range handler
      function applyPreset(daysVal) {
        state.endDate = meta.last_date;
        if (daysVal === "all") {
          state.startDate = meta.first_date;
        } else {
          const n = parseInt(daysVal, 10);
          const candidate = shiftIsoDate(meta.last_date, -(n - 1));
          state.startDate = candidate < meta.first_date ? meta.first_date : candidate;
        }
        elStart.value = state.startDate;
        elEnd.value = state.endDate;
        document.querySelectorAll("#seg-preset button").forEach((b) => {
          b.classList.toggle("active", b.dataset.days === String(daysVal));
        });
      }

      // Event bindings
      document.querySelectorAll("#seg-metric button").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.metric = btn.dataset.val;
          document.querySelectorAll("#seg-metric button").forEach((b) => b.classList.toggle("active", b === btn));
          renderAll();
        });
      });

      document.querySelectorAll("#seg-gran button").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.gran = btn.dataset.val;
          document.querySelectorAll("#seg-gran button").forEach((b) => b.classList.toggle("active", b === btn));
          let note = "";
          if (state.gran === "30min") {
            if (clamp30MinRange("end")) {
              document.querySelectorAll("#seg-preset button").forEach((b) => b.classList.remove("active"));
              note = ` （${MAX_30M_DAYS}日間に自動調整しました）`;
            }
          }
          renderAll(note);
        });
      });

      document.querySelectorAll("#seg-preset button").forEach((btn) => {
        btn.addEventListener("click", () => {
          const val = btn.dataset.days;
          applyPreset(val);
          // 7日超のプリセットを選んだときに30分粒度のままなら自動で日別に切替
          if (state.gran === "30min" && (val === "all" || parseInt(val, 10) > MAX_30M_DAYS)) {
            state.gran = "D";
            document.querySelectorAll("#seg-gran button").forEach((b) => b.classList.toggle("active", b.dataset.val === "D"));
          }
          renderAll();
        });
      });

      elStart.addEventListener("change", () => {
        if (!elStart.value) return;
        clampToRecorded(elStart);
        state.startDate = elStart.value;
        let note = "";
        if (state.gran === "30min") {
          if (!elEnd.value || elEnd.value < state.startDate || diffDaysIso(state.startDate, elEnd.value) >= MAX_30M_DAYS) {
            const maxEnd = shiftIsoDate(state.startDate, MAX_30M_DAYS - 1);
            state.endDate = maxEnd > meta.last_date ? meta.last_date : maxEnd;
            elEnd.value = state.endDate;
            note = ` （開始日から${MAX_30M_DAYS}日間に自動調整しました）`;
          } else {
            state.endDate = elEnd.value;
          }
        } else {
          if (!elEnd.value || elEnd.value < state.startDate) {
            state.endDate = state.startDate;
            elEnd.value = state.endDate;
          } else {
            state.endDate = elEnd.value;
          }
        }
        document.querySelectorAll("#seg-preset button").forEach((b) => b.classList.remove("active"));
        renderAll(note);
      });

      elEnd.addEventListener("change", () => {
        if (!elEnd.value) return;
        clampToRecorded(elEnd);
        state.endDate = elEnd.value;
        let note = "";
        if (state.gran === "30min") {
          if (!elStart.value || elStart.value > state.endDate || diffDaysIso(elStart.value, state.endDate) >= MAX_30M_DAYS) {
            const minStart = shiftIsoDate(state.endDate, -(MAX_30M_DAYS - 1));
            state.startDate = minStart < meta.first_date ? meta.first_date : minStart;
            elStart.value = state.startDate;
            note = ` （終了日まで${MAX_30M_DAYS}日間に自動調整しました）`;
          } else {
            state.startDate = elStart.value;
          }
        } else {
          if (!elStart.value || elStart.value > state.endDate) {
            state.startDate = state.endDate;
            elStart.value = state.startDate;
          } else {
            state.startDate = elStart.value;
          }
        }
        document.querySelectorAll("#seg-preset button").forEach((b) => b.classList.remove("active"));
        renderAll(note);
      });

      elPlant.addEventListener("change", () => {
        state.selectedPlant = elPlant.value;
        if (lastView) renderDetail(lastView);
      });

      document.getElementById("btn-csv").addEventListener("click", () => {
        if (!lastView) return;
        const rows = [["datetime", "company", "plant", "unit", "label", "capacity_mw", "energy_mwh", "capacity_factor_pct", "missing_hours"]];
        for (let xi = 0; xi < lastView.xLabels.length; xi++) {
          const dt = lastView.xLabels[xi];
          for (let ui = 0; ui < units.length; ui++) {
            const u = units[ui];
            const m = lastView.mwhMatrix[ui][xi];
            const c = lastView.cfMatrix[ui][xi];
            rows.push([
              dt,
              u.co,
              u.plant,
              u.unit,
              u.label,
              u.cap ?? "",
              m ?? "",
              c ?? "",
              lastView.missingHoursMatrix[ui][xi],
            ]);
          }
        }
        const csvStr = "\uFEFF" + rows.map((r) => r.map((v) => `"${String(v).replace(/"/g, '""')}"`).join(",")).join("\r\n");
        const blob = new Blob([csvStr], { type: "text/csv;charset=utf-8;" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `occto_${state.gran}_${state.startDate}_${state.endDate}.csv`;
        a.click();
        URL.revokeObjectURL(url);
      });

      elBtnRaw.addEventListener("click", async () => {
        const opt = elRawYear.selectedOptions[0];
        if (!opt) return;
        const url = opt.value;
        const year = opt.dataset.year;
        const origLabel = elBtnRaw.textContent;
        elBtnRaw.disabled = true;
        elBtnRaw.textContent = "⏳ 準備中...";
        try {
          if (typeof DecompressionStream !== "undefined") {
            const resp = await fetch(url);
            if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
            const decompressedStream = resp.body.pipeThrough(new DecompressionStream("gzip"));
            const csvText = await new Response(decompressedStream).text();
            const blob = new Blob(["\uFEFF", csvText], { type: "text/csv;charset=utf-8;" });
            const blobUrl = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = blobUrl;
            a.download = `occto_${year}_raw_30min.csv`;
            a.click();
            URL.revokeObjectURL(blobUrl);
          } else {
            throw new Error("DecompressionStream unavailable");
          }
        } catch (_err) {
          // file:// で直接開いた場合などは圧縮ファイル (.csv.gz) の直接ダウンロードにフォールバック
          const a = document.createElement("a");
          a.href = url;
          a.download = opt.dataset.filename || `occto_${year}.csv.gz`;
          a.click();
        } finally {
          elBtnRaw.disabled = false;
          elBtnRaw.textContent = origLabel;
        }
      });

      // Initialize
      initPlantSelect();
      applyPreset(30);
      renderAll();
    })();
  </script>
</body>
</html>
"""


def build_site(raw_dir: Path, site_dir: Path, recent_days: int = RECENT_30M_DAYS) -> None:
    payload = build_data_payload(raw_dir, recent_days=recent_days)

    # 年別30分生データ (.csv.gz) を site/data/raw/ にコピーし、年リストを動的登録（2027年以降も自動追加）
    site_raw_dir = site_dir / "data" / "raw"
    site_raw_dir.mkdir(parents=True, exist_ok=True)
    raw_files = []
    for src in sorted(list_year_files(raw_dir), reverse=True):
        dst = site_raw_dir / src.name
        shutil.copy2(src, dst)
        year_str = src.name.replace("occto_", "").replace(".csv.gz", "")
        raw_files.append({
            "year": year_str,
            "filename": src.name,
            "url": f"data/raw/{src.name}",
            "size_mb": round(src.stat().st_size / (1024 * 1024), 2),
        })
    payload["rawFiles"] = raw_files

    data_js_path = site_dir / "data" / "dashboard_data.js"
    html_path = site_dir / "index.html"
    data_js_path.parent.mkdir(parents=True, exist_ok=True)

    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_js_path.write_text(f"window.OCCTO_DATA={json_text};\n", encoding="utf-8")
    html_path.write_text(HTML_TEMPLATE, encoding="utf-8")
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    js_kb = data_js_path.stat().st_size / 1024
    print(f"✅ 静的サイト生成完了:")
    print(f"   - {html_path}")
    print(f"   - {data_js_path} ({js_kb:.1f} KB)")
    print(f"   - 生データコピー: {len(raw_files)} ファイル ({', '.join(f['year'] for f in raw_files)})")
    print(f"   - 収録期間: {payload['meta']['first_date']} 〜 {payload['meta']['last_date']} ({payload['meta']['total_days']}日 / {payload['meta']['total_units']}号機)")


def main() -> None:
    parser = argparse.ArgumentParser(description="OCCTO 静的インタラクティブ HTML ダッシュボード生成")
    parser.add_argument("--raw-dir", type=Path, default=DATA_RAW_DIR, help="入力データディレクトリ")
    parser.add_argument("--out-dir", type=Path, default=SITE_DIR, help="出力先サイトディレクトリ")
    parser.add_argument("--recent-days", type=int, default=RECENT_30M_DAYS, help="30分粒度の収録日数 (default: 30)")
    args = parser.parse_args()
    make_output_safe()
    build_site(args.raw_dir, args.out_dir, recent_days=args.recent_days)


if __name__ == "__main__":
    main()
