# 開発と検証

## 開発環境を用意する

### 1. Linux で作業コピーを作る

AIによる継続開発・通常のfixture検証は、基本的に認証情報を持ち込まないクラウドLinuxの作業コピーで行う。手元でWindowsを使う場合は、PowerShell の `wsl -l -v` で Ubuntu が WSL 2 と確認し、未導入なら `wsl --install -d Ubuntu`。WSLの作業コピーは Ubuntu の `~/baibai-loop` に置く（`/mnt/c` ではない）。LinuxのBash、Git、起動用 Python 3.11 以上、[uv](https://docs.astral.sh/uv/getting-started/installation/) を用意する。

```bash
cd ~
git clone --depth=1 --single-branch --branch main https://github.com/koumatsumoto/baibai-loop.git
cd baibai-loop
```

既存の作業コピーは使い続ける。浅い履歴を広げる場合だけ `git fetch --deepen=50 origin main`、全履歴が必要なら `git fetch --unshallow origin` を使う。

作業領域が失われたら、進行Issue・PRの記録から対象コミットを特定し、その版と下記のlocked環境を再作成する。過去の検証は記録したコミット、次の改善は現行mainを使う。必要な非秘密の固定証拠だけを認可された経路で受け取り、SHA-256・出典・受領時刻を照合する。未保存の証拠を現在値の再取得で代用しない。稼働中の本番処理は[既存run・attemptの確認](../jobs/OPERATIONS.md#check-action-run)から引き継ぎ、重ねて起動しない。

### 2. 鍵なしで起動を確認する

`setup-dev.sh` はリポジトリ用の Python・uv・依存を [.python-version](../.python-version)・[pyproject.toml](../pyproject.toml)・[uv.lock](../uv.lock) に従って用意する。`.env` や本番storeは読まない。

```bash
bash tools/setup-dev.sh &&
  source .cache/dev/env.sh &&
  uv run baibai-engine --help &&
  uv run baibai-jobs --help
```

新しいシェルでは `env.sh` を再度読み込み、作業コピーを移動したらsetupをやり直す。Chromiumを使う検証ではsetupに `--with-browser` を付ける。

### 3. 認証が必要な運用を分ける

通常のfixtureやCLIの確認に `.env` は不要。認可が必要なGitHub操作・取得・公開・データ受渡しは、許可済みの接続・認証端末または既存Actionsで行う。開発用の作業コピーに `.env`・秘密・App私有DBを持ち込まない。

運用端末に設定が必要な場合のみ、[設定例](../.env.sample)を正本とし、実値はパスワードマネージャーの保護されたノートで管理する。リポジトリルートで次を実行する。

```bash
git check-ignore -- .env &&
  (umask 077; touch .env && chmod 600 .env && nano .env)
```

`.env` が追跡されている場合は値を貼り付けない。既存値を確認してから編集し、秘密をコマンド行・チャット・Gitへ出さない。

認証情報の読み込み、接続先、実行権限は[運用の実行前確認](../jobs/OPERATIONS.md#actions-write-boundary)へ。Appだけを読む場合は[空の作業領域へ `pull-app`](../jobs/OPERATIONS.md#application-db-を反映する)（AWS CLIが必要）。セットアップのために全DB取得・公開・本番バッチは実行しない。

<a id="improvement-loop"></a>
## 基盤改善を一周ずつ閉じる

資産を増やすという[投資方針](doctrine.md)に沿って、大方針の策定から具体的な改善、その結果による方針の見直しまでを一周とする。完了条件は銘柄数・PR数・経過時間ではなく、**判断の質・根拠・到達速度の改善を確かめたか、変えない根拠を得たか**。期間や周回数を指定されたときは、今回の目標・期限・終了条件を一つの進行Issueに置く。途中の公開可能な根拠と原稿を保存し、中断時はそこから再開する。

1. **現状と前周を振り返り、大方針を決める。** 利用者が判断しにくかったこと、実際の投資仮説の支持・反証・未確認、前周の成果と残件から、今もっとも資産増大につながる改善の方向を選ぶ。現行の前提や仕組みにとらわれず、複数の方向を比較し、何を優先し何を今はしないかを決める。開発自体を目的にしない。
2. **大方針を具体的なゴールと優先順位に落とす。** 候補の発見・仮説の検証・現在価格での割安判定（取引報告の記録は別）に何が効くかを、実例と実際の読取結果に結び付ける。変更前に対象・対象外、必要な固定入力、期待する判断の差、不変の対照、受入条件を決める。日米双方への効果と[各層の責務・共通化の境界](architecture.md#責務を変えるときの設計原則)を確認し、L1の拡張やL2の計算が本当に必要か、L3の個社調査で足りるかを判断する。未来の価格や開示を過去の入力に混ぜない。
3. **六担当に独立した、持続的なゴールを渡す。** 各担当へ達成したい状態・優先順位・対象外・受入条件を渡し、分析・設計・反証・実装を並行して進める。論点に応じて担当を組み替え、役割・環境・モデルを固定せず、必要な能力と許可された手段で分担する。成果・詰まりに応じ別担当の検証や次の独立ゴールへ移り、個社調査・原本取得・本番writerを重複させない。変更を急ぐために独立査読を省かない。
4. **反証を踏まえて原因を直し、必要な本番受入まで行う。** 同じ問題が別銘柄・別経路でも起きるなら、その意味を所有する実装・test・使い方を一緒に直す。[設計・文書の原則](../AGENTS.md)と[変更の検証](#変更を検証する)に従う。機械的に防げる制約はlint・型・依存方向で防ぎ、独立査読は判断・責務・実害に集中する。過剰な防御・互換や不要な実装、test、説明は整理し、必要な現行の事実を保ち、データ移行と切替えを一組で完了する。表示は[情報構成・表示契約](../web/README.md#表示の意味)と[共通の文字・数値・可視化](../web/README.md#文字と数値)に沿う。依頼範囲の推奨案は確認待ちにせず進めるが、売買・権限変更・許可外の書込みや削除を意味しない。判断を変えない仮説は理由を明らかにして見送り、追加取得や恒久機能化をしない。

   同じ固定入力で前後を比較し、作者と別の担当が反例と通常経路を確かめる。判断を変え得る数値契約の変更はmain統合前に有限の保存済み実原本と同じ価格で再現し、不変の対照も確かめる。説明できない差分・未確認範囲は進行Issueに残す。原本解析を変える場合は、同じ取得契約の類似書式を含む有限の実例・反例を並行照合し、[共通日次](../jobs/OPERATIONS.md#daily)の計画固定前に同じ統合で採用できる検証済みの受領だけをまとめる（未確認の例のために受入を遅らせない）。採用済み差分（発行体・科目・提出版/期間）は既刊の現行配信と同一証券・株式クラスで先に突合し、評価の根拠・締切・仮定に効く場合だけ見直し、差分と突合結果を引き継ぐ。全件の再調査・再発行はしない。[運用手順](../jobs/OPERATIONS.md)に従い、test成功、main統合、保存先・利用側の読戻しを区別する。読取・変換だけの変更で本番の再取得・再配信を受入条件にしない。
5. **成果と失敗から大方針を見直し、次周へ返す。** 進行Issueに「大方針の妥当性／判断の前後差／根拠／採用・見送り・未確認／次の担当と再開条件」を残す。期待した効果がなかった理由、当初見落とした論点、より良い方向が見つかったかを独立に振り返り、次周の方針・優先順位に反映する。再利用できる原因と知見だけをこの手順か該当実装の説明に一度戻す。重複Issueは根拠と未完作業を受け皿へ移してから閉じる。

   投資判断の検証では、事前に固定した評価ID・決め手・再開条件と、比較先を置いた場合は当時の現金・代替候補を参照する。後日の実開示で仮説の支持・反証・未確認を区別し、比較期末価格と本人確認済み約定を価格結果と執行実績の根拠として別に扱う（未到来は未確認のまま）。評価時の価格を約定にせず、私有台帳の内容を進行Issueへ転記しない。

明示された全体監査は[AGENTS](../AGENTS.md)の全追跡file確認に従う。進行中の固定監査の確認条件・証跡は維持して、現在の受入と区別する。通常の一周ごとに全文監査や確認台帳を作り直さない。

毎時は上の周をやり直さず、六担当の実際の稼働、前回との差、詰まりと次に進めることだけを確認・報告する。変化なしはそのまま伝え、証拠の変わらない調査を繰り返さない。期間終了時は完了と残件・再開条件を示す。確認時刻や他の本番writerの終了を待たず、独立作業はクラウドで実装・査読し、許可済みの経路でdraft PRと通常CIまで進める。同一writerへの書込みは該当実行の終了・解放後に現行mainと差分を照合して進め、main統合の待機は各公開手順の境界に従う（[表示更新の手順](../jobs/OPERATIONS.md#web-serving)では長い固定日次中の統合は許容し、短い表示専用復旧の読戻し完了までは待つ）。

## 変更を検証する

[責務と変更先](architecture.md#変更する場所)を確認し、移動・削除する関数・型・メソッドや項目、変更する版識別子の参照元を逆引きして、変更したdomainと呼び出すCLI/Jobsを一時DBやfixtureで確かめる。 Pythonを変更したら、lintとは別に、push前に変更ファイルだけを `uv run --locked ruff format --check <変更ファイル...>` で一度確認する（下の `.` は全体を確認する場合）。

本番コードの責務移動や import の変更を伴う場合は、対象テストに先立って `uv run --locked lint-imports` を実行し、依存方向の契約違反を先に解消する。

六担当の並行作業中は、各担当の対象を絞ったテストを原則 `uv run --locked pytest -n 0 <対象>` で実行する。各担当が `-n auto` を重ねず、広いローカル検証や実原本による受入が必要な場合だけ実行範囲とworker数を調整する。他担当の分析・実装は止めない。通過表示だけでなく終了コード0を確認し、非0の結果は受入済みとしない。全体のテスト・カバレッジは通常CIで確認し、同じ全体検証を担当ごとに繰り返さない。

```bash
uv run pytest -n 0 tests/engine/primitives
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run lint-imports
```

| 変更した契約 | 最初のテスト |
| --- | --- |
| 公開CLIの追加・削除 | [CLIのコマンド契約](../tests/contracts/test_public_cli_contract.py) |
| Web配信ビュー・schemaVersion | [公開と私有入力の境界](../tests/web/test_serving_contract.py) |
| 受領の読戻しとseal | [JPX原本・投影のseal](../tests/jobs/publication/test_jpx_verification.py) |
| Lakeの差分再利用・公開 | [旧object再利用と別datasetの通常出力を一つの新sealでrelease作成・stage・読戻し](../tests/jobs/publication/test_public_page_day_objects.py) |
| 経済source登録・日次/名指し区分 | [経済取得入口](../tests/jobs/acquisition/test_economic_source_jobs.py)と、対象providerの固定計画入力→取得→受領の比較（[BOJ例](../tests/jobs/acquisition/test_boj_source_input.py)）。同providerの名指しsource追加時は、通常計画に混ざらないことも確かめる。 |
| [経済指標の読取](../jobs/OPERATIONS.md#指標観測とregistryの修正) | [公表日で選ぶ系列と後日改定を含む系列の違い](../tests/engine/machine_analysis/observations/economic_indicators/test_indicator_owner_read.py) |
| 探索の問いとページ送り | [入力不足・分類・固定した個社比較](../tests/engine/investment_judgment/workflow/test_discovery_questions.py) |
| 日米の評価を記録・表示する境界 | [同じ本文の独立査読・保存と市場別読戻し](../tests/integration/test_opportunity_system.py) |

採用条件の反例は[入力の境界](architecture.md#external-input-contract)に従う。容量不足なら `df -h . "${TMPDIR:-/tmp}"` を確認し、空の実行専用一時領域を `TMPDIR` に指定して対象テストをやり直す。既存データのある場所を `--basetemp` にしない。

[Python CI](../.github/workflows/ci.yml)はmain向けPRと手動、[Web CI](../.github/workflows/web.yml)のPR検証はフロント・Worker・配信契約などの変更時に動く。[通常のfixture](../tests/conftest.py)は実通信を止める。[R2実通信テスト](../tests/integration/test_lake_r2_acceptance.py)は現行と同じLake stage・Machine切替を検証し、通常スキップする。明示承認された書込・削除用の専用非本番bucketでだけ `-n 0` を使う。固有prefixのうち作成が確かめられたkeyだけを掃除し、不明ならログのprefixを確認する。検証結果には、対象版、使った入口、正常例と反例、未確認の範囲を残す。CLIでは終了コードだけでなく、利用者が読む出力と、書込みを伴う場合は失敗時に残った状態まで確かめる。隔離fixture・CIの成功と本番の証拠は別に記録する。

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
