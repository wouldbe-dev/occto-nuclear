# ⚛️ 原子力発電実績アーカイブ（日次自動収集 & Webダッシュボード）

電力広域的運営推進機関（OCCTO）が公開している全国の原子力発電所 30 分実績データを **GitHub Actions で毎日自動取得・蓄積**し、**GitHub Pages 上にインタラクティブな HTML ダッシュボードとして自動公開**するツールです。

---

## 主な機能

- **完全自動の日次更新**：毎日 JST 06:00 に GitHub Actions が自動起動し、公表済みの最新データ（および過去の欠損日）を OCCTO から取得して年別圧縮 CSV（`data/raw/occto_YYYY.csv.gz`）に保存します。
- **軽量アーカイブ**：200 MB 超あった SQLite DB を年別 gzip CSV に変換し、1 年あたり約 1.5〜2 MB（全期間でも約 5 MB）で Git 管理できます。
- **サーバー不要のインタラクティブ HTML ダッシュボード**：
  - 全国 KPI サマリー（選択期間の総発電量・設備利用率、最新日の稼働基数・前日比）
  - 全国 原子力発電所 稼働ヒートマップ（北→南＋日本原電順、行クリックで詳細グラフと連動）
  - 全国合計 推移グラフ（総発電量 & 稼働基数）
  - 発電所別 詳細折れ線グラフ（号機別・定格 100% ライン付き）
  - 指標切替（設備利用率 % / 発電量 MWh）、粒度切替（30分[全期間から最大7日間] / 日別 / 週別 / 月別）、期間指定、表示中データの CSV ダウンロード（`missing_hours` 列が 0 でない行は、欠測の分だけ発電量が少なくなっています）
- **ローカル単体でも閲覧可能**：`site/index.html` はサーバー不要で、ダブルクリックするだけでブラウザ表示できます（グラフ描画ライブラリの読み込みにインターネット接続が必要です。30 日より前の 30 分表示は Web 版のみ対応）。

- **欧州版ページ**：ENTSO-E の公開データから、欧州 13 か国の号機別稼働状況を `site/europe/index.html` に表示します（詳細は「欧州版」の節）。

---

## GitHub への公開・自動化セットアップ手順（初回のみ・約5分）

### 1. GitHub で新しいリポジトリを作成
1. GitHub にログインし、「New repository」を作成します（例：`occto-nuclear-dashboard`）。
   - **Public** リポジトリを推奨（無料プランで GitHub Pages が利用できます）。
   - README や `.gitignore` の自動生成は **チェックなし** のまま作成してください。

### 2. このフォルダを GitHub にプッシュ
このフォルダで PowerShell を開き、以下を実行します（`<ユーザー名>` と `<リポジトリ名>` はご自身のものに置き換えてください）：

```powershell
git init
git branch -M main
git add .
git commit -m "Initial commit: OCCTO daily automation and static dashboard"
git remote add origin https://github.com/<ユーザー名>/<リポジトリ名>.git
git push -u origin main
```

※ `.gitignore` により、`occto_data.db`（約 200 MB）は自動的に除外され、圧縮済みの `data/raw/occto_*.csv.gz`（合計約 5 MB）だけがプッシュされます。

### 3. GitHub Pages を有効化
1. GitHub リポジトリ画面の **Settings** → 左メニューの **Pages** を開きます。
2. **Build and deployment** の **Source** を **`GitHub Actions`** に変更します。

### 4. 初回の手動実行で最新データまで同期＆公開
1. リポジトリ上部の **Actions** タブを開きます。
2. 左の **Daily OCCTO Update & Deploy Pages** をクリックし、右側の **Run workflow** ボタンを押します（デフォルト設定のままで OK）。
3. 数分で完了すると、**2026-09-02 の欠損日および未取得期間が自動補完**され、`https://<ユーザー名>.github.io/<リポジトリ名>/` にダッシュボードが公開されます！

以降は **毎日 JST 06:00 に自動でデータ取得・グラフ更新** が走ります（PC の電源は不要です）。

---

## ローカルでのコマンド一覧

```powershell
# 1. 既存の SQLite DB から年別 CSV.gz へ移行（実施済み。既存データがあると中止します）
python scripts/migrate_sqlite_to_csv.py

# 2. OCCTO から差分データを取得（初回のみ: pip install -r requirements-ci.txt と playwright install chromium が必要）
python scripts/fetch_occto.py --fill-gaps

# 取得対象の日付範囲だけ確認（通信なし）
python scripts/fetch_occto.py --fill-gaps --dry-run

# 3. 静的 HTML ダッシュボードを再生成（Python 標準ライブラリのみで動作）
python scripts/build_site.py
# -> 生成された site/index.html をブラウザで開くだけで閲覧可能
```

---

## 欧州版（ENTSO-E）

[ENTSO-E Transparency Platform](https://transparency.entsoe.eu/) の API から、号機別（A73）と国別合計（A75）の原子力発電実績を取得します。

**準備**：同サイトで発行した API トークンを、次の名前で登録します。トークンをファイルに書いたりコミットしたりしないでください。

- 自動更新用：GitHub リポジトリの Settings → Secrets and variables → Actions に `ENTSOE_TOKEN`
- PC での実行用：Windows のユーザー環境変数 `ENTSOE_TOKEN`

```powershell
# 直近 14 日分の取り直しと、過去の未取得分の補完（件数 = 国 × 日）
python scripts/fetch_europe.py --max-backfill 150

# File Library からダウンロードした ZIP（data フォルダ直下）の取り込み
python scripts/import_europe_files.py

# ページの生成 -> site/europe/index.html
python scripts/build_europe.py
```

- **自動更新**：`europe_update.yml` が毎日 JST 3 時台に取得とデータの保存を行い、その後の日本版の更新と一緒に公開されます。欧州側が失敗しても日本版の更新は止まりません。
- **過去分**：API では号機別を 1 回に 1 か国 1 日分しか取得できないため、2024-01-01 以降は File Library の月別ファイル（`ActualGenerationOutputPerGenerationUnit_16.1.A_r3`）から取り込み済みです。その後に生じた抜けは、日次更新が自動で補完します。
- **公表の時期**：国別合計は前日分まで、号機別は国により数日〜1 週間以上遅れて公表されます。
- **日付**：UTC の 0 時で区切ります（日本時間の 9 時）。
- **停止と欠測**：停止中の号機は 0 や所内消費として公表されるため、値がない時間は「データなし」とします。高出力から突然 0 になり、直後に元の出力へ戻る区間は、原子炉では起こり得ないため「データなし」に直します。収録の末尾で突然 0 になり、国別合計と大きく合わない分も同じ扱いです。`data/europe` には、1 日の中で完結するものだけ直した値を保存し、日をまたぐものはページの生成時に直します。
- **英国**は 2021 年に ENTSO-E への掲載が終了したため含みません。
- **データの再利用について**：出典は ENTSO-E Transparency Platform で、`data/europe` はその公開データを編集・加工したものです（ENTSO-E が作成・推奨するものではありません）。発電実績（16.1）は、ENTSO-E が CC BY 4.0 で自由な再利用を認めているデータの一覧に含まれていません。再利用する場合は [ENTSO-E の利用規約](https://transparencyplatform.zendesk.com/hc/en-us/articles/40921911218961-Legal-Terms-and-Conditions)を確認してください。

---

## ディレクトリ構成

| パス | 役割 |
| :--- | :--- |
| `occto_core.py` | 発電所マスタ・号機名正規化・年別 gzip CSV の読み書き共通モジュール |
| `scripts/migrate_sqlite_to_csv.py` | 既存 `occto_data.db` → `data/raw/occto_YYYY.csv.gz` への移行ツール |
| `scripts/fetch_occto.py` | OCCTO からの自動差分取得・欠損補完 CLI（Playwright + requests） |
| `scripts/build_site.py` | `data/raw/` → `site/index.html` & `site/data/dashboard_data.js` の静的サイト生成 |
| `europe_core.py` | 欧州版の炉の一覧・ENTSO-E 応答の解析・データの読み書き |
| `scripts/fetch_europe.py` | ENTSO-E からの差分取得・過去分の補完 |
| `scripts/import_europe_files.py` | File Library の月別ファイル（ZIP / CSV）の取り込み |
| `scripts/build_europe.py` | `data/europe/` → `site/europe/` のページ生成 |
| `.github/workflows/europe_update.yml` | 欧州データの日次取得ワークフロー |
| `data/europe/` | 号機別 1 時間値（月別）と国別の日別合計 |
| `.github/workflows/daily_update.yml` | 毎日 JST 06:00 実行の GitHub Actions ワークフロー |
| `data/raw/occto_YYYY.csv.gz` | 蓄積された 30 分値生データ（年別 gzip 圧縮 CSV） |

---

## 注意事項

- GitHub Actions の実行サーバー（主に米国リージョン）から OCCTO サイトへのアクセスが、将来的にサイト側の仕様変更や地域制限等で失敗した場合は、Actions タブにエラー通知が届きます。その場合でもローカル環境から `python scripts/fetch_occto.py --fill-gaps` → `git push` を実行すれば、GitHub Pages への反映は引き続き自動で完了します。
- 前日分は当日 15:30 頃に公表されるため、朝の更新で反映される最新日は通常 **2 日前** です。最新日が 4 日以上前になると、Actions が失敗として通知します。
- サーバー負荷軽減のため、7 日チャンクごとに 1.5 秒の待機時間を設けています。
- 公表の遅れや訂正を取り込むため、直近 14 日分は毎日取り直します。一部の発電所だけ欠けている過去の日も自動で補完します。
- **欠測の扱い**：OCCTO では停止中の号機も空欄で公表されることがあります。空欄は `data/raw` にも空欄のまま保存し、前後のコマがどちらも定格の 50% 以上なら「欠測」、それ以外は「停止（0）」として集計します。公表資料で停止期間が確認できたものは `occto_core.py` の `KNOWN_OUTAGES` に登録します。欠測は発電量・設備利用率の計算に含めず、画面に印を表示します。

テストの実行：`python -m unittest discover tests`
