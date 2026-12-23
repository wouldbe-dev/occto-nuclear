"""data/europe から欧州版の静的ダッシュボード（site/europe/）を生成する。標準ライブラリのみ。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from build_site import HTML_TEMPLATE as JAPAN_TEMPLATE
from europe_core import (
    COUNTRIES,
    EUROPE_DIR,
    HOURS,
    KNOWN_EICS,
    LIFETIMES,
    REACTORS,
    NationalRows,
    Values,
    blank_false_zeros,
    list_unit_files,
    read_national,
    read_units,
)
from occto_core import SITE_DIR, make_output_safe

JST = timezone(timedelta(hours=9))
RECENT_HOURLY_DAYS = 14
# 定格のこの割合以上の平均出力があれば「稼働」と数える
RUNNING_RATIO = 0.01


def load_unit_hours(base: Path) -> Dict[str, Dict[str, Values]]:
    """{発電機EIC: {日: 24 時間分}} を返す。日をまたぐ誤った 0 も、つなげて判定し欠測にする。"""
    by_eic: Dict[str, Dict[str, Values]] = defaultdict(dict)
    for path in list_unit_files(base):
        for (day, _country, eic), values in read_units(path).items():
            by_eic[eic][day] = values
    for days in by_eic.values():
        flat: Values = []
        order = sorted(days)
        prev: Optional[date] = None
        gaps = []  # 日が飛んでいる所には None を挟み、離れた日どうしを隣り合わせにしない
        for d in order:
            cur = date.fromisoformat(d)
            if prev and (cur - prev).days > 1:
                flat.append(None)
            gaps.append(len(flat))
            flat.extend(days[d])
            prev = cur
        flat = blank_false_zeros(flat, max_run=48)
        for d, pos in zip(order, gaps):
            days[d] = flat[pos : pos + HOURS]
    return by_eic


def drop_unconfirmed_zeros(by_eic: Dict[str, Dict[str, Values]], national: NationalRows) -> int:
    """未公表の時間が 0 で埋められている分を、国別合計と照合して欠測に直す。直した時間数を返す。

    対象は、高出力から 1 時間で 0 になり、そのまま収録の末尾まで 0 が続く区間。本当の緊急停止と
    区別するため、国別合計が号機別の合計を、0 になった分の半分以上上回る日だけを欠測とする。
    """
    fixed = 0
    for country in COUNTRIES:
        eics = [e for r in REACTORS if r[0] == country for e in r[4] if e in by_eic]
        suspects: Dict[str, List[tuple]] = defaultdict(list)  # 日 -> [(EIC, 時, 直前の出力)]
        for eic in eics:
            zeros: List[tuple] = []
            level = 0.0
            for day in sorted(by_eic[eic], reverse=True):
                values = by_eic[eic][day]
                for h in range(HOURS - 1, -1, -1):
                    if values[h] == 0:
                        zeros.append((day, h))
                    elif values[h] is not None:
                        level = values[h]
                        break
                if level:
                    break
            if level >= 100:
                for day, h in zeros:
                    suspects[day].append((eic, h, level))
        for day, items in suspects.items():
            total, hours = national.get((day, country), (0.0, 0))
            if hours < HOURS:
                continue
            unit_sum = sum(v or 0 for e in eics for v in by_eic[e].get(day, []))
            if total - unit_sum >= 0.5 * sum(level for _, _, level in items):
                for eic, h, _ in items:
                    by_eic[eic][day][h] = None
                    fixed += 1
    return fixed


def combine(parts: List[Optional[Values]]) -> Values:
    """1 基に複数ある発電機の値を足す。1 台でも欠けている時間は None。"""
    if any(p is None for p in parts):
        return [None] * HOURS
    return [None if any(v is None for v in hour) else sum(hour) for hour in zip(*parts)]


def build_payload(base: Path) -> dict:
    national = read_national(base)
    if not national:
        raise RuntimeError("data/europe/national.csv.gz にデータがありません。")
    first = date.fromisoformat(min(d for d, _ in national))
    last = date.fromisoformat(max(d for d, _ in national))
    dates = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
    index = {d: i for i, d in enumerate(dates)}
    recent = dates[-RECENT_HOURLY_DAYS:]

    # 国別合計: 日別 MWh。24 時間に満たない日は partial に時間数を入れる
    nat_mwh = {c: [None] * len(dates) for c in COUNTRIES}
    nat_partial: Dict[str, Dict[int, int]] = {c: {} for c in COUNTRIES}
    for (d, c), (mwh, hours) in national.items():
        if c in nat_mwh:
            nat_mwh[c][index[d]] = round(mwh)
            if hours < HOURS:
                nat_partial[c][index[d]] = hours

    by_eic = load_unit_hours(base)
    fixed = drop_unconfirmed_zeros(by_eic, national)
    if fixed:
        print(f"ℹ️ 国別合計と合わない末尾の 0 を、データなしに直しました（発電機 × 時間: {fixed}）")
    for eic in sorted(set(by_eic) - KNOWN_EICS):
        print(f"::warning::未登録の発電機は欧州ページに表示されません: {eic}")

    units = []
    for country, plant, no, capacity, eics in REACTORS:
        mwh: List[Optional[int]] = [None] * len(dates)
        partial: Dict[int, int] = {}
        hourly: List[Optional[int]] = []
        days = sorted(set().union(*(by_eic.get(e, {}) for e in eics)) & set(index))
        cache = {}
        for d in days:
            values = combine([by_eic.get(e, {}).get(d) for e in eics])
            cache[d] = values
            valid = [v for v in values if v is not None]
            if valid:
                mwh[index[d]] = round(sum(valid))
                if len(valid) < HOURS:
                    partial[index[d]] = len(valid)
        for d in recent:
            hourly.extend(None if v is None else round(v) for v in cache.get(d, [None] * HOURS))
        units.append({
            "c": country, "plant": plant, "no": no, "cap": capacity,
            "from": (LIFETIMES.get((country, plant, no)) or (None, None))[0],
            "to": (LIFETIMES.get((country, plant, no)) or (None, None))[1],
            "label": f"{plant} {no}".strip(), "mwh": mwh, "partial": partial, "hourly": hourly,
        })

    unit_days = sum(1 for u in units for v in u["mwh"] if v is not None)
    return {
        "generatedAt": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "dates": dates,
        "recent": recent,
        "runningRatio": RUNNING_RATIO,
        "countries": [{"code": c, "name": name} for c, (name, _) in COUNTRIES.items()],
        "national": nat_mwh,
        "nationalPartial": nat_partial,
        "units": units,
        "unitDays": unit_days,
    }


def _from_japan(pattern: str) -> str:
    """日本版のテンプレートから、共通で使う部分（配色・スタイル・Plotly の読み込み）を取り出す。"""
    match = re.search(pattern, JAPAN_TEMPLATE, re.S)
    if not match:
        raise RuntimeError(f"build_site.py のテンプレートに {pattern} が見つかりません。")
    return match.group(1)


HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>欧州 原子力発電実績（ENTSO-E）</title>
  @@PLOTLY@@
  <style>
@@STYLE@@
    .badge a { color: var(--blue); text-decoration: none; }
    #national-chart { height: 380px; }
    #heatmap-chart { height: auto; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 0.84rem; white-space: nowrap; }
    th, td { padding: 6px 10px; border-bottom: 1px solid var(--border); text-align: right; font-variant-numeric: tabular-nums; }
    th { color: var(--muted); font-weight: 600; }
    th:first-child, td:first-child { text-align: left; }
    tbody tr { cursor: pointer; }
    tbody tr:hover, tbody tr.selected { background: var(--surface-2); }
    .late { color: var(--amber); }
    .linkish { background: none; border: 0; padding: 0; color: inherit; font: inherit; cursor: pointer; text-decoration: underline dotted; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>🇪🇺 欧州 原子力発電実績</h1>
        <p>ENTSO-E Transparency Platform の公開データによる 13 か国の号機別稼働状況（日付は UTC 区切り）</p>
      </div>
      <div class="meta-badges">
        <span class="badge"><a href="../index.html">🇯🇵 日本版へ</a></span>
        <span class="badge">国別合計の収録: <strong id="meta-range">-</strong></span>
        <span class="badge">最終ビルド: <strong id="meta-updated">-</strong></span>
      </div>
    </header>

    <section class="kpi-grid">
      <div class="kpi-card"><div class="kpi-label">期間の総発電量</div><div class="kpi-value accent" id="kpi-mwh">-</div><div class="kpi-sub" id="kpi-mwh-sub">-</div></div>
      <div class="kpi-card"><div class="kpi-label">期間の設備利用率</div><div class="kpi-value accent" id="kpi-cf">-</div><div class="kpi-sub" id="kpi-cf-sub">-</div></div>
      <div class="kpi-card"><div class="kpi-label">各国の最新日で稼働中</div><div class="kpi-value" id="kpi-run">-</div><div class="kpi-sub" id="kpi-run-sub">-</div></div>
    </section>

    <section class="card">
      <div class="controls">
        <div class="ctrl-group"><span class="ctrl-label">国</span><select id="country" aria-label="国を選択"></select></div>
        <div class="ctrl-group"><span class="ctrl-label">指標</span><div class="seg" id="seg-metric">
          <button data-val="cf" class="active">設備利用率 (%)</button><button data-val="mwh">発電量 (MWh)</button></div></div>
        <div class="ctrl-group"><span class="ctrl-label">粒度</span><div class="seg" id="seg-gran">
          <button data-val="H">1時間</button><button data-val="D" class="active">日別</button><button data-val="W">週別</button><button data-val="M">月別</button></div></div>
        <div class="ctrl-group"><span class="ctrl-label">期間</span><div class="seg" id="seg-preset">
          <button data-days="30">30日</button><button data-days="90" class="active">90日</button><button data-days="365">1年</button><button data-days="all">全期間</button></div></div>
        <div class="ctrl-group"><input type="date" id="start" aria-label="開始日" /><span style="color:var(--muted)">〜</span><input type="date" id="end" aria-label="終了日" /></div>
        <div class="controls-spacer"></div>
        <button class="btn btn-primary" id="btn-csv">⬇️ 号機別CSV（表示中）</button>
      </div>
      <div id="notice" class="notice"></div>
    </section>

    <section class="card">
      <div class="section-head"><h2>⚡ 国別合計の推移</h2><span class="hint" id="national-hint"></span></div>
      <div id="national-chart" class="chart-box"></div>
    </section>

    <section class="card">
      <div class="section-head"><h2>📋 国別の状況</h2><span class="hint">号機別データの最新日は国により異なります ／ 行を選ぶとその国に絞り込みます</span></div>
      <div class="table-wrap"><table>
        <thead><tr><th>国</th><th>号機別の最新日</th><th>稼働 / 基数</th><th>平均出力 (MW)</th><th>設備利用率</th><th>国別合計との差</th></tr></thead>
        <tbody id="country-table"></tbody></table></div>
    </section>

    <section class="card">
      <div class="section-head"><h2>🗺️ 号機別 稼働ヒートマップ</h2><span class="hint">濃い青ほど高出力・背景色のままの部分はデータなし ／ 行を選ぶと下のグラフが切り替わります</span></div>
      <div id="heatmap-chart" class="chart-box"></div>
    </section>

    <section class="card">
      <div class="section-head"><h2>📈 発電所別 詳細推移</h2><div class="ctrl-group"><span class="ctrl-label">発電所</span><select id="plant" aria-label="発電所を選択"></select></div></div>
      <div id="detail-chart" class="chart-box"></div>
    </section>

    <footer>
      出典: <a href="https://transparency.entsoe.eu/" target="_blank" rel="noopener">ENTSO-E Transparency Platform</a> の公開データを編集・加工して作成（ENTSO-E が作成・推奨するものではありません）<br />
      発電実績は、同サイトが CC BY 4.0 で自由な再利用を認めているデータの一覧に含まれていません。データを再利用する場合は、<a href="https://transparencyplatform.zendesk.com/hc/en-us/articles/40921911218961-Legal-Terms-and-Conditions" target="_blank" rel="noopener">ENTSO-E の利用規約</a>をご確認ください。<br />
      英国は ENTSO-E への掲載が終了しているため含みません。定格出力は同サイトの設備容量などに基づく参考値で、設備利用率が 100% を超えることがあります。<br />
      高出力の途中に現れる不自然な「0」や、国別合計と合わない末尾の「0」はデータの誤りとみなし、データなしとして扱っています。
    </footer>
  </div>
  <script src="data.js"></script>
  <script>
    (() => {
      const D = window.EUROPE_DATA;
      const fail = (m) => { document.body.innerHTML = `<p style='padding:24px;color:#f87171;'>${m}</p>`; };
      if (!D) return fail("データファイル (data.js) の読み込みに失敗しました。");
      if (!window.Plotly) return fail("グラフ描画ライブラリ (Plotly) を読み込めませんでした。インターネット接続を確認して再読み込みしてください。");
      const HEAT_COLORS = [@@HEAT@@];
      // 国どうしを見分けやすいよう、隣り合う色の明度を変えてある
      const PALETTE = ["#4f8df7", "#f5b642", "#2bb39a", "#e8718d", "#9a7bf0", "#7fc75a", "#e58a4b", "#53bfe3", "#c65fb8", "#b9a13a", "#6f86a8", "#d3574e", "#8fd3b6"];
      const LINES = ["#00d4a0", "#38bdf8", "#fbbf24", "#f472b6", "#a78bfa", "#fb923c"];
      const $ = (id) => document.getElementById(id);
      const { dates, units, countries, national, nationalPartial, recent } = D;
      const first = dates[0], last = dates[dates.length - 1];
      const nameOf = Object.fromEntries(countries.map((c) => [c.code, c.name]));
      // 閉鎖後・公表開始前の炉は、基数や設備利用率の分母に数えない
      const active = (u, i) => (!u.from || dates[i] >= u.from) && (!u.to || dates[i] <= u.to);
      const capOf = Object.fromEntries(countries.map((c) => { const us = units.filter((u) => u.c === c.code); return [c.code, dates.map((_, i) => us.reduce((a, u) => a + (active(u, i) ? u.cap : 0), 0))]; }));
      const fmt = (v, n = 0) => v.toLocaleString("ja-JP", { minimumFractionDigits: n, maximumFractionDigits: n });
      const state = { country: "", metric: "cf", gran: "D", start: "", end: last, plant: "" };
      const plantKey = (u) => `${u.c}|${u.plant}`;
      const shift = (iso, n) => { const d = new Date(iso + "T00:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
      const shownUnits = () => units.filter((u) => !state.country || u.c === state.country);
      const shownCountries = () => countries.filter((c) => !state.country || c.code === state.country);

      function bucketOf(iso) {
        if (state.gran === "M") return iso.slice(0, 7) + "-01";
        if (state.gran === "W") return shift(iso, -((new Date(iso + "T00:00:00Z").getUTCDay() + 6) % 7));
        return iso;
      }
      // 選択期間を粒度ごとの区間に分け、{x, idx: 日の番号の配列} の一覧にする
      function buckets() {
        const map = new Map();
        dates.forEach((d, i) => {
          if (d < state.start || d > state.end) return;
          const b = bucketOf(d);
          if (!map.has(b)) map.set(b, []);
          map.get(b).push(i);
        });
        return [...map].map(([x, idx]) => ({ x, idx }));
      }
      // 日別値を合計する。hours はデータのある時間だけを数える
      function sum(series, partial, idx) {
        let mwh = 0, hours = 0;
        idx.forEach((i) => { if (series[i] !== null) { mwh += series[i]; hours += partial[i] ?? 24; } });
        return { mwh, hours };
      }
      const value = (s, cap) => (s.hours === 0 ? null : state.metric === "cf" ? (100 * s.mwh) / (cap * s.hours) : s.mwh);

      const nationalSum = (code, idx) => sum(national[code], nationalPartial[code], idx);
      const nationalCapHours = (code, idx) => idx.reduce((a, i) => a + (national[code][i] === null ? 0 : capOf[code][i] * (nationalPartial[code][i] ?? 24)), 0);
      function nationalCf(code, idx) { const h = nationalCapHours(code, idx); return h ? (100 * nationalSum(code, idx).mwh) / h : null; }

      // 1 時間表示は直近分だけ。x と、号機ごとの値の取り出し方を返す
      function unitSeries() {
        if (state.gran !== "H") {
          const bs = buckets();
          return { x: bs.map((b) => b.x), y: (u) => bs.map((b) => value(sum(u.mwh, u.partial, b.idx), u.cap)),
                   hours: (u) => bs.map((b) => sum(u.mwh, u.partial, b.idx).hours), full: bs.map((b) => b.idx.length * 24) };
        }
        const pos = [];
        recent.forEach((d, i) => { if (d >= state.start && d <= state.end) for (let h = 0; h < 24; h++) pos.push([i * 24 + h, `${d} ${String(h).padStart(2, "0")}:00`]); });
        return { x: pos.map((p) => p[1]), y: (u) => pos.map(([p]) => (u.hourly[p] === null ? null : state.metric === "cf" ? (100 * u.hourly[p]) / u.cap : u.hourly[p])),
                 hours: (u) => pos.map(([p]) => (u.hourly[p] === null ? 0 : 1)), full: pos.map(() => 1) };
      }

      const base = () => ({
        paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", font: { color: "#e6edf7", size: 12 },
        margin: { l: 64, r: 16, t: 10, b: 44 }, hovermode: "x unified", hoverlabel: { bgcolor: "#1a2333", bordercolor: "#263248", font: { color: "#e6edf7" } },
        xaxis: { gridcolor: "#1f2a3d", type: "date" }, yaxis: { gridcolor: "#1f2a3d", rangemode: "tozero" }, legend: { orientation: "h", y: -0.16 },
      });
      const CONFIG = { responsive: true, displaylogo: false };
      const unitName = () => (state.metric === "cf" ? "%" : "MWh");

      function renderNational() {
        const list = shownCountries();
        const bs = state.gran === "H" ? (() => { const g = state.gran; state.gran = "D"; const r = buckets(); state.gran = g; return r; })() : buckets();
        const x = bs.map((b) => b.x);
        const layout = base();
        let traces;
        if (state.metric === "cf") {
          traces = list.map((c, k) => ({ x, y: bs.map((b) => nationalCf(c.code, b.idx)), name: c.name,
            mode: "lines", line: { width: state.country ? 2.4 : 1.6, color: PALETTE[countries.indexOf(c)] }, hovertemplate: "%{y:.1f}%" }));
          layout.yaxis.title = "設備利用率 (%)";
        } else {
          traces = list.map((c) => ({ x, y: bs.map((b) => value(nationalSum(c.code, b.idx), 1)), name: c.name, type: "bar",
            marker: { color: PALETTE[countries.indexOf(c)] }, hovertemplate: "%{y:,.0f} MWh" }));
          layout.barmode = "stack"; layout.bargap = 0.08; layout.yaxis.title = "発電量 (MWh)";
        }
        $("national-hint").textContent = "国別の公表値（号機別より早く公表されます）" + (state.gran === "H" ? " ／ このグラフは日別で表示" : "");
        Plotly.react("national-chart", traces, layout, CONFIG);
      }

      function renderHeatmap(s) {
        const list = shownUnits().slice().reverse();
        const labels = list.map((u) => `${u.c}　${u.label}`);
        const box = $("heatmap-chart");
        const height = Math.max(220, 90 + list.length * 16);
        box.style.height = height + "px";
        // 発電量表示でも号機の大小で色が決まらないよう、色は常に設備利用率で付ける
        const metric = state.metric;
        state.metric = "cf"; const z = list.map((u) => s.y(u)); state.metric = metric;
        const text = list.map((u) => { const y = s.y(u), h = s.hours(u); return y.map((v, i) => v === null ? "" : `${fmt(v, metric === "cf" ? 1 : 0)} ${unitName()}` + (h[i] < s.full[i] ? `<br>データのある時間: ${h[i]} / ${s.full[i]}` : "")); });
        const layout = { ...base(), height, hovermode: "closest", margin: { l: window.innerWidth < 600 ? 112 : 150, r: 10, t: 8, b: 40 } };
        layout.xaxis = { type: "date", showgrid: false }; layout.yaxis = { type: "category", showgrid: false, tickfont: { size: 11 }, dtick: 1 };
        Plotly.react(box, [{ type: "heatmap", x: s.x, y: labels, z, text, zmin: 0, zmax: 100, colorscale: HEAT_COLORS, hoverongaps: false,
          hovertemplate: "%{y}<br>%{x}<br>%{text}<extra></extra>", colorbar: { title: "%", thickness: 10, len: Math.min(1, 300 / height) } }], layout, CONFIG);
        box.removeAllListeners?.("plotly_click");
        box.on("plotly_click", (e) => { state.plant = plantKey(list[labels.indexOf(e.points[0].y)]); $("plant").value = state.plant; renderDetail(unitSeries()); $("detail-chart").scrollIntoView({ behavior: "smooth", block: "center" }); });
      }

      function renderDetail(s) {
        const list = units.filter((u) => plantKey(u) === state.plant);
        const layout = base();
        layout.yaxis.title = state.metric === "cf" ? "設備利用率 (%)" : "発電量 (MWh)";
        if (state.metric === "cf") layout.shapes = [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: 100, y1: 100, line: { color: "#8ea0b8", width: 1, dash: "dot" } }];
        Plotly.react("detail-chart", list.map((u, k) => ({ x: s.x, y: s.y(u), name: u.label, mode: s.x.length < 60 ? "lines+markers" : "lines", connectgaps: false,
          showlegend: true, line: { width: 2, color: LINES[k % LINES.length] }, marker: { size: 4 }, hovertemplate: state.metric === "cf" ? "%{y:.1f}%" : "%{y:,.0f} MWh" })), layout, CONFIG);
      }

      // 国ごとの、号機別データがある最新日（全号機に 20 時間以上の値がある日）
      const latest = Object.fromEntries(countries.map((c) => {
        const us = units.filter((u) => u.c === c.code);
        for (let i = dates.length - 1; i >= 0; i--) {
          const on = us.filter((u) => active(u, i));
          if (!on.length || !on.every((u) => u.mwh[i] !== null && (u.partial[i] ?? 24) >= 20)) continue;
          const mw = on.reduce((a, u) => a + (u.mwh[i] ?? 0) / (u.partial[i] ?? 24), 0);
          const running = on.filter((u) => u.mwh[i] !== null && u.mwh[i] >= u.cap * 24 * D.runningRatio).length;
          const nat = national[c.code][i] === null ? 0 : national[c.code][i] / (nationalPartial[c.code][i] ?? 24);
          return [c.code, { i, n: on.length, running, mw, diff: nat > 0 ? (100 * (mw - nat)) / nat : null }];
        }
        return [c.code, null];
      }));

      function renderTable() {
        $("country-table").innerHTML = countries.map((c) => {
          const l = latest[c.code], sel = state.country === c.code ? " class='selected'" : "";
          const name = `<button class="linkish" type="button">${c.name}</button>`;
          if (!l) return `<tr data-c="${c.code}"${sel}><td>${name}</td><td colspan="5">号機別データなし</td></tr>`;
          const late = dates.length - 1 - l.i >= 7 ? " class='late'" : "";
          return `<tr data-c="${c.code}"${sel}><td>${name}</td><td${late}>${dates[l.i]}</td><td>${l.running} / ${l.n}</td><td>${fmt(l.mw)}</td><td>${fmt((100 * l.mw) / capOf[c.code][l.i], 1)}%</td><td>${l.diff === null ? "-" : (l.diff > 0 ? "+" : "") + fmt(l.diff, 1) + "%"}</td></tr>`;
        }).join("");
      }

      function renderKpi() {
        const idx = dates.map((d, i) => i).filter((i) => dates[i] >= state.start && dates[i] <= state.end);
        let mwh = 0, capHours = 0, missing = 0;
        shownCountries().forEach((c) => { const s = nationalSum(c.code, idx); mwh += s.mwh; capHours += nationalCapHours(c.code, idx); missing += idx.length * 24 - s.hours; });
        $("kpi-mwh").textContent = mwh >= 1e6 ? `${fmt(mwh / 1e6, 1)} TWh` : `${fmt(mwh / 1e3, 0)} GWh`;
        $("kpi-mwh-sub").textContent = `${state.start} 〜 ${state.end}` + (missing ? ` ／ ⚠️ データなし 延べ${fmt(missing)}時間（国×時間）` : "");
        $("kpi-cf").textContent = capHours ? `${fmt((100 * mwh) / capHours, 1)}%` : "-";
        $("kpi-cf-sub").textContent = "国別合計 ÷ 当時の定格（データのある時間のみ）";
        const ls = shownCountries().map((c) => latest[c.code]).filter(Boolean);
        $("kpi-run").textContent = ls.length ? `${ls.reduce((a, l) => a + l.running, 0)} / ${ls.reduce((a, l) => a + l.n, 0)} 基` : "-";
        const ds = ls.map((l) => dates[l.i]).sort();
        $("kpi-run-sub").textContent = ds.length ? (ds[0] === ds[ds.length - 1] ? ds[0] : `${ds[0]} 〜 ${ds[ds.length - 1]}（国により異なる）`) : "-";
      }

      function fillPlants() {
        const seen = new Map();
        shownUnits().forEach((u) => seen.set(plantKey(u), `${nameOf[u.c]}　${u.plant}`));
        $("plant").innerHTML = [...seen].map(([k, t]) => `<option value="${k}">${t}</option>`).join("");
        if (!seen.has(state.plant)) state.plant = seen.keys().next().value;
        $("plant").value = state.plant;
      }

      function renderAll() {
        const notes = [];
        if (state.gran === "H") {
          if (state.end < recent[0]) { state.end = last; $("end").value = last; }
          if (state.start < recent[0]) { state.start = recent[0]; $("start").value = state.start; }
          notes.push(`1時間表示は直近 ${recent.length} 日分のみです。`);
        }
        const inRange = units.some((u) => u.mwh.some((v, i) => v !== null && dates[i] >= state.start && dates[i] <= state.end));
        const firstUnit = dates.find((_, i) => units.some((u) => u.mwh[i] !== null));
        if (firstUnit && state.start < firstUnit) notes.push(`号機別データは ${firstUnit} 以降を収録しています（過去分は順次追加）。`);
        if (!inRange) notes.push("この期間の号機別データはまだありません。");
        $("notice").textContent = notes.join(" "); $("notice").style.display = notes.length ? "block" : "none";
        const s = unitSeries();
        renderKpi(); renderNational(); renderTable(); renderHeatmap(s); renderDetail(s);
      }

      function setCountry(code) { state.country = code; $("country").value = code; fillPlants(); renderAll(); }
      function preset(days) { state.end = last; state.start = days === "all" ? first : shift(last, 1 - Number(days)); if (state.start < first) state.start = first; $("start").value = state.start; $("end").value = state.end; }
      function seg(id, fn) { $(id).addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; $(id).querySelectorAll("button").forEach((o) => o.classList.toggle("active", o === b)); fn(b); renderAll(); }); }

      $("country").innerHTML = `<option value="">全 ${countries.length} か国</option>` + countries.map((c) => `<option value="${c.code}">${c.name}</option>`).join("");
      $("country").addEventListener("change", (e) => setCountry(e.target.value));
      $("country-table").addEventListener("click", (e) => { const tr = e.target.closest("tr"); if (tr) setCountry(state.country === tr.dataset.c ? "" : tr.dataset.c); });
      $("plant").addEventListener("change", (e) => { state.plant = e.target.value; renderDetail(unitSeries()); });
      seg("seg-metric", (b) => { state.metric = b.dataset.val; });
      seg("seg-gran", (b) => { state.gran = b.dataset.val; });
      seg("seg-preset", (b) => {
        preset(b.dataset.days);
        // 全期間の日別表示は描画に数秒かかるため、週別に切り替える（日別は選び直せる）
        if (b.dataset.days === "all" && (state.gran === "D" || state.gran === "H")) {
          state.gran = "W";
          $("seg-gran").querySelectorAll("button").forEach((o) => o.classList.toggle("active", o.dataset.val === "W"));
        }
      });
      ["start", "end"].forEach((id) => {
        $(id).min = first; $(id).max = last;
        $(id).addEventListener("change", (e) => {
          const v = e.target.value || (id === "start" ? first : last);
          state[id] = v < first ? first : v > last ? last : v;
          if (state.start > state.end) state[id === "start" ? "end" : "start"] = state[id];
          $("start").value = state.start; $("end").value = state.end;
          $("seg-preset").querySelectorAll("button").forEach((o) => o.classList.remove("active"));
          renderAll();
        });
      });
      $("btn-csv").addEventListener("click", () => {
        const s = unitSeries(), list = shownUnits();
        const col = state.metric === "cf" ? "capacity_factor_percent" : "mwh";
        const rows = [`start_utc,country,plant,unit,capacity_mw,${col},valid_hours,period_hours`];
        list.forEach((u) => { const y = s.y(u), h = s.hours(u); s.x.forEach((x, i) => rows.push([x, u.c, u.plant, u.no, u.cap, y[i] === null ? "" : y[i].toFixed(state.metric === "cf" ? 2 : 0), h[i], s.full[i]].join(","))); });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob(["\ufeff" + rows.join("\r\n")], { type: "text/csv" }));
        a.download = `europe_nuclear_${state.gran}_${state.start}_${state.end}.csv`; a.click(); URL.revokeObjectURL(a.href);
      });

      $("meta-range").textContent = `${first} 〜 ${last}`;
      $("meta-updated").textContent = D.generatedAt;
      preset(90); fillPlants(); renderAll();
    })();
  </script>
</body>
</html>
"""


def render_html() -> str:
    parts = {
        "@@PLOTLY@@": _from_japan(r'(<script src="https://cdn\.plot\.ly/.*?</script>)'),
        "@@STYLE@@": _from_japan(r"<style>\n(.*?)\n\s*</style>"),
        "@@HEAT@@": _from_japan(r"const HEAT_COLORS = \[(.*?)\n\s*\];"),
    }
    html = HTML
    for key, value in parts.items():
        html = html.replace(key, value)
    return html


def build(base: Path, site_dir: Path) -> None:
    payload = build_payload(base)
    out = site_dir / "europe"
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    (out / "data.js").write_text(f"window.EUROPE_DATA={text};\n", encoding="utf-8")
    (out / "index.html").write_text(render_html(), encoding="utf-8")
    print(f"✅ 欧州ページ生成完了: {out / 'index.html'}")
    print(f"   - {payload['dates'][0]} 〜 {payload['dates'][-1]} / 号機別 {payload['unitDays']:,} 件 / data.js {len(text) / 1024:.0f} KB")


def main() -> None:
    parser = argparse.ArgumentParser(description="欧州版ダッシュボードの生成")
    parser.add_argument("--data-dir", type=Path, default=EUROPE_DIR)
    parser.add_argument("--out-dir", type=Path, default=SITE_DIR)
    args = parser.parse_args()
    make_output_safe()
    build(args.data_dir, args.out_dir)


if __name__ == "__main__":
    main()
