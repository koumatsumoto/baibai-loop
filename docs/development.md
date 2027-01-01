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

改善の単位は銘柄数・PR数・経過時間ではなく、**判断を妨げていた一つの原因を解消したか、変えない根拠を得たか**。1〜2週間の期間を切る場合は、期限、解決したいこと、確認できれば終了する条件を一つの進行Issueに置く。投資判断の基準は[投資方針](doctrine.md)、取得・公開の実行は[運用手順](../jobs/OPERATIONS.md)を正本とする。

時間を区切った分析では、途中の公開可能な根拠・原稿を保存し、残り5〜10分を完成原稿の確定と保存に充て、中断時は保存済み原稿から再開する。

1. **実例からゴールを決める。** 利用者が判断できなかった点を、固定した本番入力と実際の読取結果で一つ示す。「何がどう変われば改善か」と、変わってはいけない対照例を実装前に決める。未来の価格や新しい開示を過去の入力に混ぜない。
2. **六つの担当に長く持てるゴールを渡す。** ①原本・データ契約（欠測と下限を区別）、②生成・統合（何を実際に採用したか）、③保存・移行（正本を一つに保つ）、④モデル・評価（拾い漏れと見かけの割安を減らす）、⑤アプリ・表示（読み手の判断を助ける）、⑥運用・手順（引継ぎと独立検証）。各担当には達成したい状態・対象外・受入条件を渡し、境界の相手が結果を再確認する。個社調査や本番取得を六重に行う必要はない。
3. **個票の修正より原因を直す。** 同じ誤りが別銘柄・別経路でも起きるなら、意味を所有する層の実装・テスト・使い方を一緒に変える。たとえば欠測をゼロ扱いする画面だけを隠さず、どの受渡しで両者が区別できなくなったかを調べる。論点は担当間で反例まで検討し、依頼範囲の推奨案は都度の確認待ちにせず実装する。これは売買・権限変更・許可外の書込みや削除を許すものではない。判断を変えない仮説は追加取得も恒久機能化もせず閉じる。旧形式が不要なら通常処理に互換分岐を増やさず、保存済みの事実を保った移行と切替えを一組で確かめる。
4. **本番は変更の受入に使う。** 同じ固定入力で変更前後を比較して別担当が反例と通常経路を確かめ、判断を変え得る数値契約の変更ではmain統合前に有限の保存済み実原本と同じ価格を変更先の実装に通して判断の境界と不変の対照を再現し、説明できない差分・未確認範囲を進行Issueに残す。テスト成功、main統合、保存先・利用側の読戻しを区別する。原本解析の変更では、最初の実例の実装と並行して、同じ取得契約の類似書式を含む有限の実例と反例を照合し、[共通日次](../jobs/OPERATIONS.md#daily)の計画固定前に同じ統合で採用できる検証済みの受領だけをまとめる（未確認の例のために受入を遅らせない）。原本解析の受入済み差分（発行体・科目・提出版/期間）は、既刊の現行配信と同一証券・株式クラスで先に突合し、根拠・評価締切・仮定に効く場合だけ見直す。差分と突合結果を引き継ぎ、全件の再調査・再発行は行わない。読取・変換だけの変更で、本番の再取得・再配信を受入条件にしない。売買結果を検証する場合も、評価時の価格を約定実績にしない。
5. **前に進んだ条件で閉じる。** 進行Issueに「判断の前後差／根拠／採用・見送り・未確認／次の担当と再開条件」を残す。重複Issueは根拠と未完作業を受け皿へ移してから閉じる。単なる件数削減はしない。次の周でも使える発見だけ、この手順か該当する実装側の説明へ一度反映する。 投資判断の検証では、事前に固定した評価ID・決め手・再開条件と、比較先を置いた場合は当時の現金・代替候補を参照し、後日の実開示で仮説の支持・反証・未確認を区別し、比較期末価格と本人確認済み約定は価格結果と執行実績の根拠として別に扱う（未到来は未確認のまま）。再利用できる判断の誤りや見逃しの原因だけ次の周の手順・実装へ戻し、私有台帳の内容は進行Issueへ転記しない。

固定した全体点検の30観点は、実利用経路でも補足確認する。①探索入口と選抜、②原典・銘柄・時点・単位、③L1→L2と七モデル、④L2→L3と条件別の価値・反証、⑤査読結果の公開と認証表示、⑥正本・責務・移行、⑦日次実行・失敗復旧と性能、⑧最終版の試験・実経路について、同じ実行結果・反例の根拠を関係する観点から参照する。実際の採用・未確認・再開条件は進行Issueに一度記し、旧固定台帳の確認条件・確認数は維持する。現行受入や将来の運用成果を旧台帳の完了としない。重複取得や新しい監査用DBは設けない。

毎時の確認では、上の周をやり直さず、六担当の実際の稼働、前回からの差、手順が実装と合うか、阻害された担当が今進められることを確認する。証拠の変わらない調査を繰り返さず、変化なしはそのまま伝える。依頼期間の終わりには、完了と残件の違い・再開条件を示す。確認時刻や他の本番writerの終了を待たず、独立作業はクラウドで実装・査読し、許可済みの経路でdraft PRと通常CIまで進める。同一writerへの書込みは該当実行の終了・解放後に現行mainと差分を照合して進め、main統合の待機は各公開手順の境界に従う（[表示更新の手順](../jobs/OPERATIONS.md#web-serving)では長い固定日次中の統合は許容し、短い表示専用復旧の読戻し完了までは待つ）。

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
