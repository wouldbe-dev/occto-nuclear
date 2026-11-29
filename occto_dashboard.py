import sqlite3
import threading
import time
import io
import pandas as pd
import plotly.graph_objects as go
from datetime import datetime, timedelta, date
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright
from dash import Dash, dcc, html, Input, Output, State, no_update, callback_context, clientside_callback
import dash_bootstrap_components as dbc

# --- 設定 ---
DB_PATH = Path(__file__).resolve().parent / "occto_data.db"
BASE_URL = "https://hatsuden-kokai.occto.or.jp/hks-web-public"
SYSTEM_START_DATE = "2024/03/19"

# 号機別定格出力（MW）。運転中・停止中の号機は JANSI 公表値（2026年9月時点、
# https://www.genanshin.jp/db/fm/plantstatusN.php ）に基づく。廃止済み号機は
# 各社公表資料に基づく参考値。出典不明・要確認の号機は capacity_mw=None とし、
# 設備利用率の計算対象から除外する。
# "active": OCCTO発電実績の計測対象になっている（廃止・未営業運転ではない）号機か。
# OCCTOのunit_nmは稼働号機が1基のプラントでは号機番号を出さず「単独」と表記するため、
# その場合は active な号機に自動で紐づける（get_capacity_mw参照）。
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
        {"name": "1号機", "capacity_mw": 524, "active": False},  # 2018年廃炉（参考値）
        {"name": "2号機", "capacity_mw": 825, "active": True},
        {"name": "3号機", "capacity_mw": 825, "active": True},
    ]},
    {"co": "東京電力", "plant": "福島第一", "units": [
        {"name": "1号機", "capacity_mw": 460, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 784, "active": False},  # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 784, "active": False},  # 廃止（参考値）
        {"name": "4号機", "capacity_mw": 784, "active": False},  # 廃止（参考値）
        {"name": "5号機", "capacity_mw": 784, "active": False},  # 廃止（参考値）
        {"name": "6号機", "capacity_mw": 1100, "active": False}, # 廃止（参考値）
    ]},
    {"co": "東京電力", "plant": "福島第二", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": False}, # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 1100, "active": False}, # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 1100, "active": False}, # 廃止（参考値）
        {"name": "4号機", "capacity_mw": 1100, "active": False}, # 廃止（参考値）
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
        {"name": "1号機", "capacity_mw": 540, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 840, "active": False},  # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 1100, "active": True},
        {"name": "4号機", "capacity_mw": 1137, "active": True},
        {"name": "5号機", "capacity_mw": 1380, "active": True},
    ]},
    {"co": "北陸電力", "plant": "志賀", "units": [
        {"name": "1号機", "capacity_mw": 540, "active": True},
        {"name": "2号機", "capacity_mw": 1206, "active": True},
    ]},
    {"co": "関西電力", "plant": "美浜", "units": [
        {"name": "1号機", "capacity_mw": 340, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 500, "active": False},  # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 826, "active": True},
    ]},
    {"co": "関西電力", "plant": "大飯", "units": [
        {"name": "1号機", "capacity_mw": 1175, "active": False}, # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 1175, "active": False}, # 廃止（参考値）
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
        {"name": "1号機", "capacity_mw": 460, "active": False},   # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 820, "active": True},
        {"name": "3号機", "capacity_mw": 1373, "active": False},  # 未営業運転のため参考値・非稼働扱い
    ]},
    {"co": "四国電力", "plant": "伊方", "units": [
        {"name": "1号機", "capacity_mw": 566, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 566, "active": False},  # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 890, "active": True},
    ]},
    {"co": "九州電力", "plant": "玄海", "units": [
        {"name": "1号機", "capacity_mw": 559, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 559, "active": False},  # 廃止（参考値）
        {"name": "3号機", "capacity_mw": 1180, "active": True},
        {"name": "4号機", "capacity_mw": 1180, "active": True},
    ]},
    {"co": "九州電力", "plant": "川内", "units": [
        {"name": "1号機", "capacity_mw": 890, "active": True},
        {"name": "2号機", "capacity_mw": 890, "active": True},
    ]},
    {"co": "日本原子力発電", "plant": "東海発電所", "units": [
        {"name": "1号機", "capacity_mw": 166, "active": False},  # 廃止（参考値、GCR）
    ]},
    {"co": "日本原子力発電", "plant": "東海第二", "units": [
        {"name": "1号機", "capacity_mw": 1100, "active": True},
    ]},
    {"co": "日本原子力発電", "plant": "敦賀", "units": [
        {"name": "1号機", "capacity_mw": 357, "active": False},  # 廃止（参考値）
        {"name": "2号機", "capacity_mw": 1160, "active": True},
    ]},
]

SORT_ORDER = [p["plant"] for p in NUCLEAR_MASTER]

import re

def _extract_unit_number(unit_nm):
    """unit_nm から号機番号(int)を抽出する。全角/半角数字、プラント名プレフィックス、
    「◯号機」「柏崎刈羽1号機」「女川原子力発電所2号機」等の表記ゆれに対応。
    数字が見つからなければ None（「単独」等）。
    """
    if not unit_nm:
        return None
    normalized = unit_nm.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    m = re.search(r'(\d+)\s*号機', normalized)
    if m:
        return int(m.group(1))
    m = re.search(r'(\d+)', normalized)
    return int(m.group(1)) if m else None

def _active_units(p):
    return [u for u in p["units"] if u.get("active", True)]

def _resolve_unit(p, unit_name):
    """プラント p の中で unit_name に対応する号機辞書を1つ返す。見つからなければNone。
    「単独」等、号機番号が取れない表記は、稼働中(active)号機がちょうど1基のときだけ
    その号機に自動で紐づける（複数ある場合はどれか判別できないため諦める）。
    """
    num = _extract_unit_number(unit_name)
    if num is not None:
        for u in p["units"]:
            if _extract_unit_number(u["name"]) == num:
                return u
        return None
    active = _active_units(p)
    if len(active) == 1:
        return active[0]
    return None

def get_capacity_mw(plant_name, unit_name):
    """プラント名(htdns_nm)・号機名(unit_nm)から定格出力(MW)を引く。未登録はNone。
    htdns_nm は DB 格納時に SORT_ORDER（=NUCLEAR_MASTER の plant 名）へ正規化済みのため
    プラント側は完全一致で照合する。unit_nm は表記ゆれが大きい（全角数字、
    「柏崎刈羽1号機」のようなプラント名プレフィックス、稼働号機が1基だけのプラントは
    「単独」等）ため、_resolve_unit で号機を特定してから出力を返す。
    """
    for p in NUCLEAR_MASTER:
        if p["plant"] == plant_name:
            u = _resolve_unit(p, unit_name)
            return u["capacity_mw"] if u else None
    return None

def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS unit_timeseries (dt TEXT, htdns_nm TEXT, unit_nm TEXT, value REAL, UNIQUE(dt, htdns_nm, unit_nm));
        CREATE INDEX IF NOT EXISTS idx_dt_name ON unit_timeseries(dt, htdns_nm);
    """)
    return conn

def safe_float(val):
    if val is None: return 0.0
    s = str(val).replace(',', '').strip()
    try: return float(s) if s not in ["", "-", "None"] else 0.0
    except: return 0.0

def handle_24h_format(day_str, h, m):
    base_dt = datetime.strptime(day_str, "%Y-%m-%d")
    return (base_dt + timedelta(hours=h, minutes=m)).strftime("%Y-%m-%d %H:%M")

def fetch_worker(mode, log_cb):
    try:
        conn = init_db()
        today = date.today() - timedelta(days=1)
        res = conn.execute("SELECT MAX(dt) FROM unit_timeseries").fetchone()
        latest_db = pd.to_datetime(res[0], errors='coerce').date() if res and res[0] else None
        start = datetime.strptime(SYSTEM_START_DATE, "%Y/%m/%d").date() if mode == "full" else (latest_db + timedelta(days=1) if latest_db else datetime.strptime(SYSTEM_START_DATE, "%Y/%m/%d").date())
        
        if start > today:
            log_cb("✅ 最新です。")
            return

        log_cb("🌐 認証実行中...")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"{BASE_URL}/disclaimer-agree")
            page.check("input[type='checkbox']")
            page.click("button:has-text('進む')")
            time.sleep(2)
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in browser.contexts[0].cookies()])
            browser.close()

        s = requests.Session()
        cur = start
        while cur <= today:
            nxt = min(cur + timedelta(days=7), today)
            log_cb(f"⏳ {cur.strftime('%Y/%m/%d')}〜 同期中...")
            payload = [("tgtDateDateFrom", cur.strftime("%Y/%m/%d")), ("tgtDateDateTo", nxt.strftime("%Y/%m/%d")), ("hatudenHosikiCheckbox", "01")]
            for a in [f"{i:02}" for i in range(1, 11)]: payload.append(("areaCheckbox", a))
            res = s.post(f"{BASE_URL}/info/hks/search", data=payload, headers={"Cookie": cookie_str, "User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest"})
            
            items = res.json().get("data", {}).get("items", [])
            for item in items:
                day_str = str(item.get("tgtDate")).replace("/", "-")
                raw_h = str(item.get("htdnsNm"))
                h_nm = raw_h
                for p_m in SORT_ORDER:
                    if p_m in raw_h:
                        h_nm = p_m
                        break
                u_nm = item.get("unitNm") or ""
                for h in range(0, 25):
                    for m in [0, 30]:
                        if h == 0 and m == 0: continue
                        val = safe_float(item.get(f"htdnRslt{h:02}{m:02}"))
                        dt_str = handle_24h_format(day_str, h, m)
                        conn.execute("INSERT OR REPLACE INTO unit_timeseries (dt, htdns_nm, unit_nm, value) VALUES (?,?,?,?)", (dt_str, h_nm, u_nm, val))
            conn.commit()
            cur = nxt + timedelta(days=1)
            time.sleep(1.5)
        log_cb("✅ 同期完了。表示更新ボタンを押してください。")
    except Exception as e: log_cb(f"❌ エラー: {e}")

# --- GUI ---
app = Dash(__name__, external_stylesheets=[dbc.themes.CYBORG])
_logs = []

app.layout = dbc.Container([
    # ブラウザの可視状態を監視する隠し要素
    html.Div(id="dummy-container", style={"display": "none"}),
    # 期間・粒度・表示指標が同じ間は再計算しないための計算結果キャッシュ
    dcc.Store(id="display-df-store"),
    
    html.H4("⚛️ 原子力発電実績アーカイブ", className="mt-4 mb-4", style={"color": "#00d4a0"}),
    dbc.Card(dbc.CardBody([
        dbc.Row([
            dbc.Col([
                dbc.Button("🔄 差分更新", id="btn-update", color="success", size="sm", className="mb-2 w-100"),
                dbc.Button("🚀 全同期", id="btn-full", color="danger", size="sm", className="w-100"),
            ], width=2),
            dbc.Col([
                dcc.RadioItems(id="granularity", options=[{"label": " 30分 ", "value": "30min"}, {"label": " 日別 ", "value": "D"}, {"label": " 週別 ", "value": "W-MON"}, {"label": " 月別 ", "value": "ME"}], value="D", labelStyle={"display": "inline-block", "margin-right": "15px"}),
                dcc.DatePickerRange(id="view-range", start_date=date.today()-timedelta(days=7), end_date=date.today()-timedelta(days=1), display_format="YYYY/MM/DD"),
                dbc.Button("📊 表示更新", id="btn-refresh", color="info", size="sm", className="ms-3"),
            ], width=10),
        ]),
        html.Hr(className="my-2"),
        dbc.Row([
            dbc.Col([
                html.Span("表示指標：", className="me-2"),
                dcc.RadioItems(
                    id="value-mode",
                    options=[
                        {"label": " 発電量 (MWh) ", "value": "energy"},
                        {"label": " 設備利用率 (%) ", "value": "capacity_factor"},
                    ],
                    value="energy",
                    labelStyle={"display": "inline-block", "margin-right": "15px"},
                ),
            ], width=6),
            dbc.Col([
                dbc.Button("⬇️ CSV: 表示中データ（整形）", id="btn-csv-display", color="secondary", size="sm", className="me-2"),
                dbc.Button("⬇️ CSV: 生データ（DB全体）", id="btn-csv-raw", color="secondary", size="sm", outline=True),
                dcc.Download(id="download-csv-display"),
                dcc.Download(id="download-csv-raw"),
            ], width=6, className="text-end"),
        ], className="mt-1"),
    ])),
    dcc.Loading(dcc.Graph(id="status-heatmap", style={"height": "650px"}), type="circle"),
    dbc.Card([
        dbc.CardHeader(html.H5("📈 発電所別詳細 (折れ線)", className="text-warning mb-0")),
        dbc.CardBody([
            dcc.Dropdown(id="plant-dropdown", placeholder="発電所を選択...", style={"color": "#000"}),
            dcc.Graph(id="detail-line-chart")
        ])
    ], className="mt-4"),
    html.Hr(), dcc.Textarea(id="log-area", style={"width":"100%", "height":"80px", "backgroundColor":"#1e1e1e", "color":"#00ff00"}, readOnly=True),
    
    # ログ更新タイマー（初期設定5秒間隔）
    dcc.Interval(id="log-timer", interval=5000, disabled=False)
], fluid=True)

# 【重要】クライアントサイド（ブラウザ側）でタブの可視性を判定し、タイマーを止める
app.clientside_callback(
    """
    function(n_intervals) {
        if (document.hidden) {
            return true; // バックグラウンド時はタイマーを無効(disabled=True)にする
        }
        return false; // アクティブ時は有効にする
    }
    """,
    Output("log-timer", "disabled"),
    Input("log-timer", "n_intervals")
)

@app.callback(Output("log-area", "value"), Input("log-timer", "n_intervals"))
def update_logs(n): return "\n".join(_logs[-5:])

@app.callback(Output("btn-refresh", "n_clicks"), [Input("btn-full", "n_clicks"), Input("btn-update", "n_clicks")], prevent_initial_call=True)
def trigger_fetch(n_f, n_u):
    mode = "full" if callback_context.triggered[0]['prop_id'] == "btn-full.n_clicks" else "update"
    threading.Thread(target=fetch_worker, args=(mode, lambda m: _logs.append(m)), daemon=True).start()
    return no_update

def get_sort_key(h_nm):
    for i, name in enumerate(SORT_ORDER):
        if name in h_nm: return i
    return 999

def _normalize_unit_label(unit_nm, plant_master=None):
    """表示用に号機名を正規化する。数字が取れれば「N号機」。
    数字が取れない場合（「単独」等）は、対応する NUCLEAR_MASTER エントリが
    分かればそこから active な号機名を解決し、それも無理なら元の表記のまま返す。
    """
    num = _extract_unit_number(unit_nm)
    if num is not None:
        return f"{num}号機"
    if plant_master is not None:
        u = _resolve_unit(plant_master, unit_nm)
        if u is not None:
            return u["name"]
    return unit_nm

def get_full_label(h_nm, u_nm):
    for p in NUCLEAR_MASTER:
        if p["plant"] in h_nm: return f"{p['co']} {p['plant']} {_normalize_unit_label(u_nm, p)}"
    return f"{h_nm} {_normalize_unit_label(u_nm)}"

# OCCTO公開データの value は30分値の積算電力量で、単位は kWh（htdnRslt* の生値そのまま）。
# 画面表示・CSV出力は分かりやすさのため MWh に変換して扱う。
KWH_PER_MWH = 1000.0
# 30分値(kWh)からその区間の平均出力(MW)に直すための係数。
# handle_24h_format で0分開始データを除外しているため、1レコード=30分値。
SLOT_HOURS = 0.5

def build_display_df(vs, ve, gran, value_mode):
    """指定期間・粒度・表示指標で、ヒートマップ/折れ線/CSV共通の整形済みDataFrameを作る。
    戻り値の列: dt, htdns_nm(発電所名/OCCTO表記), unit_nm, label(社名+発電所+号機), value(表示単位), capacity_mw

    パフォーマンス上の注意：get_full_label/get_capacity_mw は (htdns_nm, unit_nm) の
    組み合わせ（プラント×号機、たかだか数十通り）にしか依存しない。行数分（数万〜）
    呼び出すと重いので、まずユニークな組み合わせだけに対して計算し、
    その結果を merge でDataFrame全体に反映する（行ごとの .apply は使わない）。
    """
    conn = init_db()
    df = pd.read_sql(f"SELECT dt, htdns_nm, unit_nm, value FROM unit_timeseries WHERE dt BETWEEN '{vs}' AND '{ve} 23:59'", conn)
    if df.empty:
        return pd.DataFrame(columns=["dt", "htdns_nm", "unit_nm", "label", "value", "capacity_mw"])

    df["dt"] = pd.to_datetime(df["dt"], format='mixed')

    # (htdns_nm, unit_nm) のユニーク組み合わせに対してのみラベル・定格出力を解決し、mergeで反映
    combo = df[["htdns_nm", "unit_nm"]].drop_duplicates()
    combo["sort_idx"] = combo["htdns_nm"].apply(get_sort_key)
    combo["label"] = combo.apply(lambda x: get_full_label(x["htdns_nm"], x["unit_nm"]), axis=1)
    combo["capacity_mw"] = combo.apply(lambda x: get_capacity_mw(x["htdns_nm"], x["unit_nm"]), axis=1)
    df = df.merge(combo, on=["htdns_nm", "unit_nm"], how="left")

    df = df.sort_values(["sort_idx", "htdns_nm", "unit_nm"], ascending=[False, True, True])
    df["value_mwh"] = df["value"] / KWH_PER_MWH

    if value_mode == "capacity_factor":
        # 30分値(MWh) / (定格出力MW × 0.5h) × 100 = その区間の設備利用率(%)
        df["raw_value"] = df["value_mwh"] / (df["capacity_mw"] * SLOT_HOURS) * 100
        agg = "mean"  # 期間集計時は平均利用率
    else:
        df["raw_value"] = df["value_mwh"]
        agg = "sum"  # 期間集計時は発電量合計(MWh)

    label_order = df["label"].unique()
    df["label"] = pd.Categorical(df["label"], categories=label_order, ordered=True)

    # label × 期間 でまとめて resample する（label 数だけ groupby ループする代わりに、
    # pd.Grouper を使い pandas 側でベクトル演算させる）
    grouped = df.set_index("dt").groupby(["label", pd.Grouper(freq=gran)], observed=True)["raw_value"]
    resampled = (grouped.mean() if agg == "mean" else grouped.sum()).reset_index()
    resampled.columns = ["label", "dt", "value"]

    # label ごとの htdns_nm/unit_nm/capacity_mw（1対1対応）を付け直す
    meta = df.drop_duplicates(subset=["label"])[["label", "htdns_nm", "unit_nm", "capacity_mw"]]
    out = resampled.merge(meta, on="label", how="left")
    out["label"] = pd.Categorical(out["label"], categories=label_order, ordered=True)
    out = out.sort_values(["label", "dt"])
    return out

@app.callback(
    Output("display-df-store", "data"),
    [Input("btn-refresh", "n_clicks"), Input("granularity", "value"), Input("view-range", "start_date"), Input("view-range", "end_date"), Input("value-mode", "value")]
)
def update_display_df_store(n, gran, vs, ve, value_mode):
    """build_display_df の計算結果を1回だけ実行し、ヒートマップ・折れ線・CSVダウンロードの
    3つのコールバックで使い回す（Dashのコールバックはそれぞれ独立に発火するため、
    Storeを介さないと同じ重い計算＝NUCLEAR_MASTER照合＋resampleを3回走らせてしまう）。
    """
    if not vs or not ve:
        return None
    out = build_display_df(vs, ve, gran, value_mode)
    if out.empty:
        return None
    # label は表示順を保持した Categorical だが JSON化すると順序が失われるため、
    # 復元用に整数の順位列(label_order)を別途持たせておく。
    label_order = list(out["label"].cat.categories)
    out2 = out.copy()
    out2["label"] = out2["label"].astype(str)
    out2["label_order"] = out2["label"].map({l: i for i, l in enumerate(label_order)})
    return out2.to_json(date_format="iso", orient="split")

def _load_display_df(store_data):
    """update_display_df_store が保存したJSONをDataFrameに復元する。label のカテゴリ順も戻す。"""
    if not store_data:
        return pd.DataFrame()
    df = pd.read_json(io.StringIO(store_data), orient="split")
    if df.empty:
        return df
    df["dt"] = pd.to_datetime(df["dt"])
    label_order = [l for _, l in sorted(set(zip(df["label_order"], df["label"])))]
    df["label"] = pd.Categorical(df["label"], categories=label_order, ordered=True)
    return df.sort_values(["label", "dt"])

@app.callback(
    [Output("status-heatmap", "figure"), Output("plant-dropdown", "options")],
    Input("display-df-store", "data"),
    State("value-mode", "value")
)
def refresh_chart(store_data, value_mode):
    out = _load_display_df(store_data)
    if out.empty: return go.Figure(layout=dict(template="plotly_dark", title="データがありません")), []

    pivot = out.pivot_table(index="label", columns="dt", values="value", observed=True)
    final_labels = list(out["label"].cat.categories)[::-1]
    # 定格出力未登録などで全区間 NaN の号機も行として残す（pivot_table は全NaN行を落とすため reindex で復元）
    pivot = pivot.reindex([l for l in final_labels if l in out["label"].cat.categories])
    # 表示上は「データなし」と「0%/0MWh」を区別しないため、ヒートマップ描画のみ0埋め
    z_values = pivot.fillna(0).values

    is_cf = value_mode == "capacity_factor"
    fig = go.Figure(data=go.Heatmap(
        z=z_values, x=pivot.columns, y=pivot.index,
        colorscale='GnBu', zmin=0, zmax=100 if is_cf else None,
        colorbar=dict(title="%" if is_cf else "MWh"),
    ))
    title = "設備利用率 (%)" if is_cf else None
    fig.update_layout(template="plotly_dark", margin=dict(l=300, t=30 if not title else 50), uirevision=True,
                       title=dict(text=title, x=0.5) if title else None)

    options = [{"label": f"{p['co']} {p['plant']}", "value": p['plant']} for p in NUCLEAR_MASTER]
    return fig, options

@app.callback(
    Output("detail-line-chart", "figure"),
    [Input("plant-dropdown", "value"), Input("display-df-store", "data")],
    State("value-mode", "value")
)
def update_line(plant, store_data, value_mode):
    if not plant: return go.Figure(layout=dict(template="plotly_dark", title="発電所を選択してください"))
    out = _load_display_df(store_data)
    if out.empty: return go.Figure()

    plant_df = out[out["htdns_nm"].str.contains(plant, regex=False)]
    if plant_df.empty: return go.Figure()

    co_name = next((p["co"] for p in NUCLEAR_MASTER if p["plant"] == plant), "")
    is_cf = value_mode == "capacity_factor"
    y_title = "設備利用率 (%)" if is_cf else "発電量 (MWh)"

    fig = go.Figure()
    for unit, group in sorted(plant_df.groupby("unit_nm")):
        fig.add_trace(go.Scatter(x=group["dt"], y=group["value"], name=unit, mode='lines'))

    if is_cf:
        fig.add_hline(y=100, line_dash="dot", line_color="gray", annotation_text="定格出力")

    fig.update_layout(
        template="plotly_dark",
        title=dict(text=f"<br><b style='font-size:24px; color:#00d4a0;'>{co_name} {plant} {y_title}推移</b>", x=0.5, xanchor='center', y=0.95),
        xaxis_title="日時", yaxis_title=y_title,
        legend=dict(title="号機名", x=1.02, font=dict(size=14)),
        margin=dict(l=60, r=120, t=100, b=60),
        hovermode="x unified", uirevision=True
    )
    return fig

@app.callback(
    Output("download-csv-display", "data"),
    Input("btn-csv-display", "n_clicks"),
    [State("display-df-store", "data"), State("view-range", "start_date"), State("view-range", "end_date"), State("value-mode", "value")],
    prevent_initial_call=True
)
def download_csv_display(n, store_data, vs, ve, value_mode):
    out = _load_display_df(store_data)
    if out.empty: return no_update

    value_col = "capacity_factor_pct" if value_mode == "capacity_factor" else "value_mwh"
    export = out.rename(columns={
        "dt": "datetime", "htdns_nm": "plant", "unit_nm": "unit",
        "label": "label_full", "value": value_col, "capacity_mw": "capacity_mw",
    })[["datetime", "plant", "unit", "label_full", "capacity_mw", value_col]]

    mode_tag = "capacity_factor" if value_mode == "capacity_factor" else "energy"
    fname = f"occto_display_{mode_tag}_{vs}_{ve}.csv"
    return dcc.send_data_frame(export.to_csv, fname, index=False, encoding="utf-8-sig")

@app.callback(
    Output("download-csv-raw", "data"),
    Input("btn-csv-raw", "n_clicks"),
    [State("view-range", "start_date"), State("view-range", "end_date")],
    prevent_initial_call=True
)
def download_csv_raw(n, vs, ve):
    if not vs or not ve: return no_update
    conn = init_db()
    df = pd.read_sql(
        f"SELECT dt, htdns_nm, unit_nm, value FROM unit_timeseries WHERE dt BETWEEN '{vs}' AND '{ve} 23:59' ORDER BY dt, htdns_nm, unit_nm",
        conn
    )
    if df.empty: return no_update
    # value は OCCTO 公開データの生値（30分積算電力量、単位 kWh）をそのまま出力する。
    df = df.rename(columns={"dt": "datetime", "htdns_nm": "plant", "unit_nm": "unit", "value": "value_kwh"})
    fname = f"occto_raw_{vs}_{ve}.csv"
    return dcc.send_data_frame(df.to_csv, fname, index=False, encoding="utf-8-sig")

if __name__ == "__main__":
    # debug=False に設定し、バックグラウンドでの不要な監視を停止
    app.run(debug=False, port=8050, dev_tools_ui=False, dev_tools_props_check=False)