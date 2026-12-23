# 開発と検証

## 手元で始める

### 1. WSL / Linux で作業コピーを作る

Linux の Bash で実行する。Windows は PowerShell の `wsl -l -v` で Ubuntu が WSL 2 と確認し、未導入なら `wsl --install -d Ubuntu`。作業コピーは Ubuntu の `~/baibai-loop` に置く（`/mnt/c` ではない）。Git、起動用 Python 3.11 以上、[uv](https://docs.astral.sh/uv/getting-started/installation/) を用意する。設定編集にはエディター（例: `nano`）を使う。

```bash
cd ~
git clone --depth=1 --single-branch --branch main https://github.com/koumatsumoto/baibai-loop.git
cd baibai-loop
```

既存の作業コピーは使い続ける。浅い履歴を広げる場合だけ `git fetch --deepen=50 origin main`、全履歴が必要なら `git fetch --unshallow origin` を使う。

### 2. 鍵なしで起動を確認する

`setup-dev.sh` はリポジトリ用の Python・uv・依存を [.python-version](../.python-version)・[pyproject.toml](../pyproject.toml)・[uv.lock](../uv.lock) に従って用意する。`.env` や本番storeは読まない。

```bash
bash tools/setup-dev.sh &&
  source .cache/dev/env.sh &&
  uv run baibai-engine --help &&
  uv run baibai-jobs --help
```

新しいシェルでは `env.sh` を再度読み込み、作業コピーを移動したらsetupをやり直す。Chromiumを使う検証ではsetupに `--with-browser` を付ける。

### 3. 運用する端末に `.env` を用意する

通常のfixtureやCLIの確認に `.env` は不要。運用するときは[設定例](../.env.sample)を正本とし、実値はパスワードマネージャーの保護されたノートで管理する。別端末ではGitに含まれないことを確認してから、必要な設定を移す。

```bash
cd ~/baibai-loop &&
  git check-ignore -- .env &&
  (umask 077; touch .env && chmod 600 .env && nano .env)
```

`.env` が追跡されている場合は値を貼り付けない。既存値を確認してから編集し、秘密をコマンド行・チャット・Gitへ出さない。

認証情報の読み込み、接続先、実行権限は[運用の実行前確認](../jobs/OPERATIONS.md#actions-write-boundary)へ。Appだけを読む場合は[空の作業領域へ `pull-app`](../jobs/OPERATIONS.md#application-db-を反映する)（AWS CLIが必要）。セットアップのために全DB取得・公開・本番バッチは実行しない。

## 変更を検証する

[責務と変更先](architecture.md#変更する場所)を確認し、変更したdomainと呼び出すCLI/Jobsを一時DBやfixtureで確かめる。 Pythonを変更したら、lintとは別に、push前に変更ファイルだけを `uv run --locked ruff format --check <変更ファイル...>` で一度確認する（下の `.` は全体を確認する場合）。

```bash
uv run pytest -n 0 tests/engine/primitives
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run lint-imports
```

| 変更した契約 | 最初のテスト |
| --- | --- |
| 受領の読戻しとseal | [JPX原本・投影のseal](../tests/jobs/publication/test_jpx_verification.py) |
| [経済指標の読取](../jobs/OPERATIONS.md#指標観測とregistryの修正) | [公表日で選ぶ系列と後日改定を含む系列の違い](../tests/engine/machine_analysis/observations/economic_indicators/test_indicator_owner_read.py) |
| 探索の問いとページ送り | [入力不足・分類・固定した個社比較](../tests/engine/investment_judgment/workflow/test_discovery_questions.py) |
| 日米の評価を記録・表示する境界 | [同じ本文の独立査読・保存と市場別読戻し](../tests/integration/test_opportunity_system.py) |

採用条件の反例は[入力の境界](architecture.md#external-input-contract)に従う。容量不足なら `df -h . "${TMPDIR:-/tmp}"` を確認し、空の実行専用一時領域を `TMPDIR` に指定して対象テストをやり直す。既存データのある場所を `--basetemp` にしない。

[Python CI](../.github/workflows/ci.yml)はmain向けPRと手動、[Web CI](../.github/workflows/web.yml)のPR検証はフロント・Worker・配信契約などの変更時に動く。[通常のfixture](../tests/conftest.py)は実通信を止める。[R2実通信テスト](../tests/integration/test_lake_r2_acceptance.py)は通常スキップし、明示承認された書込・削除用の専用非本番bucketでだけ `-n 0` を使う。固有prefixのうち作成が確かめられたkeyだけを掃除し、不明ならログのprefixを確認する。検証結果には、対象版、使った入口、正常例と反例、未確認の範囲を残す。CLIでは終了コードだけでなく、利用者が読む出力と、書込みを伴う場合は失敗時に残った状態まで確かめる。隔離fixture・CIの成功と本番の証拠は別に記録する。

<a id="webの確認"></a>
## Webの確認

[.node-version](../.node-version)のNodeと対応するnpmを使う。型検査・ビルドとは別に、Vitestで表示ロジックを検証する。

```bash
npm --prefix web/frontend ci
npm --prefix web/frontend run lint
npm --prefix web/frontend run build
npm --prefix web/frontend test
```

Workerや配信契約を変えたら、UIビルド後に次も実行する。配備はしない。

```bash
npm --prefix web/edge ci
npm --prefix web/edge run types:check
npm --prefix web/edge run typecheck
npm --prefix web/edge test
```

`npm --prefix web/frontend run dev` は画面資産だけを配信し、APIやSQLiteには接続しない。本番の配信は画面の見た目ではなく、認証済みAPIの本文を公開元と照合して確かめる。割安評価は[銘柄評価の運用](../jobs/OPERATIONS.md#reviewed-opportunities)、資産状況の表示更新は[資産状況の表示更新](../jobs/OPERATIONS.md#web-serving)へ。
