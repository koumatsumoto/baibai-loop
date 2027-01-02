# 運用手順

repository rootのBashで、依頼された対象だけを操作する。[architecture](../docs/architecture.md#store-authority)は正本と責務、[development](../docs/development.md)は環境、CLIのhelpはoptionを扱う。本書は開始・到達点・復旧を扱う。コマンド例は一括実行せず、目的の操作だけを選ぶ。`${名前:?}` は手元で指定する値で、未設定のまま実行しない。

| 目的 | 実行・確認する箇所 |
| --- | --- |
| 初めて実行する | [権限・秘密・対象storeの確認](#actions-write-boundary)。環境準備は[開発手順](../docs/development.md)。 |
| 日次の進行や失敗を見る | [日次の起動・到達点](#daily) → 最後に成功したphaseと同じrun/attemptで確認する。 |
| 取得・再抽出をやり直す | [経済](#economic-acquisition)／[JPX PDF](#jpx-pdf)／[外部評価](#external-assessment-acquisition)／[J-Quants](#jquants-native-operations)／[EDINET](#edinet-list-native-l1) |
| 個社調査の補助資料を読む | [記事](#article-acquisition)／[個社TradingView](#tradingview-expectations)。必要なときだけ参照し、日次の一括取得は行わない。 |
| 候補を調べ、割安かどうかを評価する | 候補・観測は[現在のRuns](#fixed-release-read)。日米とも[銘柄評価の保存・公開](#reviewed-opportunities)へ進む。台帳は不要。 |
| 反映が一部だけ成功した | [machine公開の結果不明](#machine公開の結果不明)／[seal・次input](#machine公開後の失敗再開)／[経済単独の再開](#経済単独公開と失敗再開)。日次を丸ごと再送しない。 |
| 米国株の日足・取扱銘柄一覧の進み具合を見る | [米国株の日次入力](#米国株の日次入力)。Alpacaの接続だけを確認する場合は[手動診断](../docs/reference/us-research-mvp.md#us-iex-live-acceptance)の既定は一覧件数のみ。IEX/SIP価格サンプルにはモードとNY立会日を明示する。いずれも保存しない。年別の日足取得は[別の手動経路](#us-sip-history)。 |
| 本人報告を台帳に保存する | [application DBの更新](#application-db-を反映する)。[ローカルcheckpointの確認](#inspect-local-application-db)とは異なる。 |
| Webだけを更新する | [表示の生成・原本との照合・配備](#web-serving)。表示失敗でcoreを巻き戻さない。 |

<a id="actions-write-boundary"></a>
## 実行前の確認

通常の取得・公開は既存Actions、application更新は認可環境の作業copyと正規CLIを使う。開発の依頼は本番更新・追加課金（runner・storage・APIを含む）・権限拡大・broker操作・未報告取引入力の許可ではない。コード撤去に伴って配備済みWorkerや原本を消さない。

非公開の`baibai-stores`の秘密・endpoint・原文・DB・原稿はGit・Issue・公開log/artifactに載せない。writer secretは取得/公開step、`DISCORD_WEBHOOK_URL`は通知stepだけに渡す。ローカルCLI・setupが`.env`を自動で読むとは限らない。必要な場合だけ、認可済みの値を[設定例](../.env.sample)に従ってBash用に引用し、repository rootで読み込む。`set -x`は使わない。

```bash
load_project_env() { local -; set -a; source ./.env; }
load_project_env
```

作業中のリポジトリの `.env` だけを読み込む。失敗したときは途中まで反映された設定で続けず、ファイルを直して新しいシェルでやり直す。

手動CLIでは、対象作業コピーの準備済み環境を新しいシェルで読み直す（[開発環境](../docs/development.md#開発環境を用意する)の `env.sh`）。認証・R2読取の前に、取得を行わない一覧コマンドのヘルプ `uv run --offline --no-sync baibai-jobs acquire-economic list --help` で起動を確かめ、版や依存の不一致ならここで止める。既存環境だけで操作する対象実行には `UV_OFFLINE=1 UV_NO_SYNC=1` を指定し、その場で同期・導入や版制約の解除をしない。Lake公開を担う手動CLI（`sources apply` を含む）は追跡ファイルに変更のない正規のGit checkoutで実行する。`git archive` の展開先は隔離抽出・試験用に限り、公開writerには使わない。

Actionsの起動と認証が必要な実行結果の読取では、読み込んだ `GH_ACTIONS_TOKEN` を対象の `gh` コマンドにだけ `GH_TOKEN` として渡す。`publish.sh` から起動するときも同じ。`.env` を読み込むだけでは `gh` の保存済みログインは切り替わらない。PR・pushの認証とは分け、常時exportやログイン変更はしない。

公開範囲のGitHubのrun・attempt・ジョブ結果は認証端末を待たずに読めるため、端末不通時もrunの完了と私有正本・認証済みAPIの読戻し未確認を分ける。本番writerの起動前は現行mainと稼働中／待機中の実行を確認し、実行元・対象SHAの定義・event/ref・実際の操作で判別する。[CI](../.github/workflows/ci.yml)と[WebのPR検証](#web-serving)は本番writerではない（main pushのWebはscopeで配備不要と確定するまでは配備し得る）。固定版の読取り・受入と鍵不要の開発・査読はPRのCIを待たず進め、同じ版の証拠を再利用する。読戻し未確認を本番の再起動で補わない。

`r2_transfer.sh` 自身が `.env` を読むのはR2の認証3項目のいずれかが不足するときだけ。この補完では指定済みのR2設定を優先し、未指定のアカウント・鍵・バケット等だけを同ファイルから使う。認証3項目が揃っている環境で隔離バケットを使う場合は、上記のように先に読み込むか、実行環境に対象バケットを明示する。

- **結果不明:** 固定plan・receipt・ID/hash・原bytes・実受領時計を保ち、現objectと照合する。正常空・partial・未試行・失敗を区別し、新UUID・日付変更・marker手修正・再送で埋めない。
- **拒否・障害:** 認証・403・429を別経路・hydrateの別GET・権限追加で回避しない。取得期限にはexport/stageの時間を残す。429で続行できないquota groupはそのpassを止める。`Retry-After`は最早時刻で自動再実行の指示ではない。R2で対象がないと判断するには、`NoSuchKey` や通常の読み取りで返る `None` だけでなく、明示された HTTP 404 が必要。`HeadObject failed`や不明なstatusは停止理由であり、応答本文・stderr・tracebackの公開やkey hashからの匿名性の推定をしない。
- **世代不一致:** schema・origin・CAS・必要なleaseが合わなければ止める。旧release・受領stage・移送証拠を保ち、旧copyは通常writerで移行しない。日次を全期間再取得・旧データ整理に使わない。不可逆な整理には対象keyと失う再開能力を固定した別承認が必要。

<a id="daily"></a>
<a id="日次実行と結果確認"></a>
## 日次と到達点

[共通日次](../.github/workflows/cloud-daily-batch-current.yml)の定期枠は毎日22:43 JST（13:43 UTC）。実際の起動は遅れることがある。`daily` は到着済みの入力から[Machineを公開](#machine-publication)する。[米国株の定期取得](#米国株の日次入力)は別の枠で動き、共通日次と互いを待たない。手動の `scope=daily` だけは、同じ実行内で `us-market` も動かす。公開に間に合わなかった入力は次の統合で使う。

**手動で動かすときは目的に合う一行だけを選ぶ。** 新規起動は現行 `main` を対象とし、先に[同じ対象日の実行](#check-action-run)を確認する。日本株の候補を更新する場合は基準日と[日足の受領](#price-native-l1)も確認する。

| 目的 | 実行するコマンド | 確認するジョブ |
| --- | --- | --- |
| 通常の日米日次を回す | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-daily-batch-current.yml --ref main -f scope=daily` | `daily` と `us-market` を別々に確認 |
| 届いた入力を使い、米国の取得は繰り返さずに候補を更新する | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-daily-batch-current.yml --ref main -f scope=saved-inputs` | `daily`。保存済みの米国入力は採用または維持の対象 |
| [米国入力だけを取得・復旧する](#米国株の日次入力) | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-us-market-inputs.yml --ref main` | `acquire`。Machine・Webは公開しない |

`edinet_metrics_acceptance` は後述のEDINET抽出切替時だけ指定し、通常は空欄にする。日次は[Runsの候補と観測](#fixed-release-read)を作り、Machine公開後に[資産状況の表示更新](#web-serving)を行う。個別銘柄の割安度は日次で評価せず、[別の手順で分析・査読・公開する](#reviewed-opportunities)。修正後の受入は、旧SHAで動く `Re-run jobs` や古いローカルcheckoutではなく、現行 `main` で起動する。

<a id="check-action-run"></a>
**起動済みのrunを確認する。** 対象workflowへの手動起動が実行URL（`.../actions/runs/<ID>`）を返したら、末尾のIDを `RUN_ID` に指定する。共通日次の起動前の確認・定期実行・手動起動でURLが返らない場合は `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow cloud-daily-batch-current.yml --branch main --limit 10 --json databaseId,event,headSha,createdAt,status,conclusion` で候補を探し、対象runの `databaseId` を使う。米国単独取得を確認する場合は `--workflow cloud-us-market-inputs.yml` に替え、ジョブ `acquire` を読む。現行SHAや結論では絞らず、下のattempt情報とログで対象日・ジョブを照合する。対象枠のrunが未登録なのと、登録済みrunのジョブが `skipped` なのは別。実行中の同じ処理は重ねて起動しない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh api --method GET "repos/koumatsumoto/baibai-loop/actions/runs/${RUN_ID:?対象のrun IDを指定}" \
  --jq '{id, html_url, event, head_sha, run_attempt, status, conclusion, created_at}'
```

GETが成功しても実行が完了したとは限らない。`status: completed` と `conclusion` を読み、表示された `run_attempt` を `ATTEMPT` に指定して上表のジョブを確認する。定期実行と `scope=saved-inputs` で共通日次の `us-market` がスキップされるのは正常。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh api --paginate --method GET "repos/koumatsumoto/baibai-loop/actions/runs/${RUN_ID:?対象のrun IDを指定}/attempts/${ATTEMPT:?対象のattempt番号を指定}/jobs" \
  --jq '.jobs[] | {name, html_url, status, conclusion, started_at, completed_at,
    failed_steps: [.steps[]? | select(.conclusion == "failure" or .conclusion == "cancelled" or .conclusion == "timed_out") | .name],
    timings: ([.steps[]? | select(.started_at and .completed_at and .conclusion != "skipped") |
      {number, name, started_at, seconds: ((.completed_at | fromdateiso8601) - (.started_at | fromdateiso8601))}] | sort_by(-.seconds))}'
```

**所要時間の読み方（UTC）**

- 共通日次の定期実行では、対象の定期枠から `created_at` までがrunの作成遅延。初回に限り、`created_at` から各ジョブの `started_at` までが開始待ち。先行runの待ちも含み、runner待ちとは限らない。再実行の `created_at` は初回のまま。
- ジョブの実行は `started_at` から `completed_at` まで。並列ジョブは合算せず、スキップを除く最後の終了までを見る。
- `timings` は完了した工程を所要秒数の長い順に示す。統合ログの `elapsed_seconds` は親工程に足さない。銘柄評価の公開・読み戻しは別runで測る。比較には `html_url` と対象日・取得範囲を添え、同条件の成功例を使う。

`failed_steps` は失敗・取消・時間切れの工程名。未実行は成功ではない。 `completed_with_deferred_inputs` の場合は `deferred_inputs` の理由と基準日を確認する。EDINET の `latest_document_list_delayed` は最新一覧が未受領という意味で、処理の成否は `status` と `exit_code`、使用した入力の基準日は `input_asof` と、出力にあれば `snapshot_asof` で別々に確認する。通常Commonの固定一覧で、実効基準日と受領した日本日付が同じ日についてEDINETが明示的な一覧未提供（本文404 Not Found）だけを返し、その日の有効一覧がない場合も `current_document_list_unavailable` として延期を記録する。[EDINETの過去分更新](https://disclosure2dl.edinet-fsa.go.jp/guide/static/disclosure/WZEK0090_001.html)では日付切替後の当日一覧が前日までの確定の証拠となるため、この原本を空の有効一覧や過去日確定にせず、取得元の失敗は別に残す。以降の実効日に未解消なら通常の過去日欠落として報告する。明示EDINET受入・厳密な原本再構築・個別TOB読取は従来の失敗契約を維持する。遅延だけを理由に日次を再送せず、次の取得・統合を確認する。`daily` は一部の取得失敗、次回の経済入力の保留、旧転送ファイルの削除未完でも `[DEGRADED]` になる。保有Web表示だけが失敗し、同じattemptでMachine公開・受領確定（seal）・lease解放が成功したら、[表示だけを再開する](#web-serving)。日次やAppは再送しない。各市場の新規採用か前回分の保持かは公開結果で判断し、`us-market` の失敗は[米国入力](#米国株の日次入力)として別に確認する。

通常の手動実行（`daily` / `saved-inputs`）の日本株の[要求日](src/baibai_jobs/schedule.py)は元の実行作成日（日本時間）、定期実行では元の実行作成時点の直近の定期枠の日。要求日は待機や再実行で動かず、watchdogもこの日を監視する。実際のモデル基準日（`asof`）は、lease内で照合した現行日本株Generationの基準日と要求日の新しい方。[遅延統合](#machine-publication)で両者が異なる場合は、ログの `requested_asof` が元の要求日を示す。日本株の価格は実際のモデル基準日を上限に、評価と入力固定の両時点で既に引けた直近取引日を使う。寄り前・取引中も日付指定は不要。米国の立会日は別に決まる。

### 起動先と公開の排他

呼出専用の `cloud-economic-source-current.yml` は手動起動先ではない。経済取得workflowが書くのはgroupと実行attemptに固有のprivate受領で、正本への反映は共有lease下の[共通日次](#daily)または[経済単独公開](#経済単独公開と失敗再開)（[新規sourceの初回履歴](#economic-first-history)を含む）だけ。

| 同じrun・attemptで確認する到達点 | 成功してもまだ保証しないこと |
| --- | --- |
| lease内で現行ポインタから同じMarket/Runsを一度取得し、SQLiteとLakeのorigin・EDINET指標契約を照合 | 完全hydrateや全データの受入ではない。不一致なら新規machineも経済L1も公開しない。 |
| 経済L1の正本を読み戻して受領を確定（seal） | 全系列の取得、[次回の経済取得入力の発行](#経済単独公開と失敗再開)、他の市場入力、L2、Web。後段が失敗しても経済L1を戻さない。 |
| 到着済みmarket受領を固定し、取得済みMarketをhydrate。固定原本の投影とEDINET抽出を適用 | 全providerの充足。個別の失敗/延期は残し、他sourceを進める。 |
| [モデル生成](src/baibai_jobs/integration/models.py)で候補外も含むGenerationとSelectionを保存し、対応するLakeとMarket/Runsを一組で公開 | 取扱銘柄一覧は、取得できた場合だけ同じ版をモデル生成と表示に使う。一覧取得の終了値3は警告で続行し、その他の異常終了は止める。不明な価格・財務を旧Market表で補わない。ローカル保存だけでは公開にならない。正本はポインタ本文を読戻し、[公開の結果不明時は停止](#machine公開の結果不明)する。 |
| 一組の公開後、同じreleaseを読戻して市場の受領をseal | 市場の受領確定は正本の選択と別。[seal失敗](#machine公開後の失敗再開)は表示や経済inputの再発行で埋めない。 |
| core成功後の[Web生成・転送](#web-serving)、lease解放、通知 | 受領・評価・取引の成否。表示はseal成功を条件にせず、表示・通知の失敗だけで正本を再公開しない。 |

Runsでは現在のGenerationとSelectionを読む。米国株でも新しく採用する入力がなければ、現に公表されている結果を新しい結果として出さない。現在の銘柄評価は[評価の公開経路](#reviewed-opportunities)で読む。本人報告の台帳は別Appで、評価の入力ではない。古いコピーから旧Generation・Selection・判断を復元しない。

EDINET revisionの明示受入（[#3190](https://github.com/koumatsumoto/baibai-loop/pull/3190)）に限り、隔離比較済みの[受入条件](src/baibai_jobs/integration/edinet_metric_acceptance.py)を `edinet_metrics_acceptance` に渡す。JSONの検証済み `as_of` を日本株のモデル基準日として一度だけ指定し、固定list/archive・revision・対象sampleの原本/保存結果のdigestを、同じ統合のモデル生成・Machine公開より**前**に照合する。partial/延期・入力交代・差異は停止し、後付け期待値で通さない。別runの最新データによる事後比較では代替できない。先行する経済L1・planの保持は取り消されず、公開後の実読戻し・L3の受入は別。

切り分けは同じrun/attemptで、対象job・止まった工程 → 正本の公開と読戻し → leaseの解放の順に確認する。手動の `scope=daily` で全体runが失敗しても、`daily` と `us-market` の片方が成功していることがある。通知の `[FAILED]` や監視の `MISSING` だけで未公開と判断しない。公開済みなら失敗工程だけを再開し、待ち時間超過で重複起動しない。成功runでもsourceの採用日・延期は別に確認する。公開受入の診断は `release_acceptance` の理由と登録dataset名だけとし、原本・識別子は出さない。候補0とデータ不足は[別に判断](../docs/reference/screening-runtime.md#入力不足と品質)する。

[watchdog](../.github/workflows/cloud-batch-watchdog.yml)の定期起動枠は毎日21:00 JST（市場・経済の取得）と翌01:00 JST（共通統合の `daily`）。[Actions履歴](src/baibai_jobs/observability/watchdog.py)から判定・通知するだけで、再実行や取消は行わない。`us-market`、入力鮮度、Machine・Web・銘柄評価の受入は別に確認する。経済の監視対象は全件取得（`economic all all`）だけ。[必要な系列だけを取り直して](#economic-acquisition)成功しても `MISSING` は解消しない。通知を消すために全件を再取得しない。

| 通知 | 確認すること |
| --- | --- |
| `MISSING` | 監視枠に対象日の成功・進行中のrunを確認できない。未公開の証拠ではない。市場取得では、確認できなかった取得枠名と対象日を表示する。各workflow最新100runまでを読み、過去日を明示して履歴が足りなければ判定せず失敗する。 |
| `DELAYED` | 対象日の成功がなく、初回 `daily` がqueueで210分超。再attemptや実行中の遅延は対象外。定時の判定であり、閾値超過時の即時通知ではない。 |

`check_date` を省くと実際の監視時刻、指定するとそのUTC日付の定時（12:00または16:00 UTC）までの履歴で判定する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-batch-watchdog.yml --ref main -f "check_date=${ASOF:?対象日をYYYY-MM-DDで指定}"
```

### 米国株の日次入力

[米国入力workflow](../.github/workflows/cloud-us-market-inputs.yml)の定期枠は翌06:43 JST（21:43 UTC、ニューヨークは冬16:43・夏17:43）。定期枠は起動の合図。対象は初回run作成時刻 `created_at` までにAlpaca PaperのNY立会暦上で引けた直近立会とし、ジョブ開始の待ちや再実行では変更しない。SIP受領の可否は実際の引けから16分以降に判定する。

米国の終値を次の定期枠より早く反映するなら、対象立会の実際の引けから16分以降に、[米国入力workflow](../.github/workflows/cloud-us-market-inputs.yml)を入力なしで起動する。休場日には新しい終値はなく、短縮立会はその日の引けを使う。 休場日にも前立会の未処理SEC提出の取得・財務準備は進むことがあるため、価格・銘柄一覧の維持とは別に確認する。同じ取得が進行中なら重ねて起動しない。取引足が一部あれば、残りが未確認でも取得ジョブは成功しうる。`sip_prices.unverified` が0なら再取得は不要。未確認分が調査に必要な場合だけ、同じ立会・同じ対象で再開する（確認済み分は再照会しない）。日付をまたいだ実行や後日の一覧で対象が変わった場合は、先の部分受領を保持する。復旧時は、対象NY立会に必要な入力が未保存なら単独取得、保存済みで現行Runsがまだ同じ入力を採用していなければ下記3の `saved-inputs`、採用済みなら[現行公開版の読戻し](#fixed-release-read)だけを行う。日本株用の `asof` で米国立会は指定しない。

米国企業の最新の定期報告書だけが欠けた場合は、[終値確認](#本番の米国株調査に必要な原本だけを取得する)と同じ非公開依頼のSHA-256を `-f research_request="$DIGEST"` で米国入力workflowに渡す。日次取得と同じwriterの排他を使い、指定した発行体のSECだけを取得する。暦・日足・銘柄一覧の再取得・財務準備・他の発行体の取得は行わない。`expected_date` は終値の対象日で、SECの取得では依頼の鮮度（ニューヨークの当日から7日前まで）の確認にだけ使う。提出番号や過去の決算期は指定できない。保存済みの現行Alpaca銘柄一覧と同じUS一覧の立会日・SHAに対応する検証済みSECディレクトリから対象を一意に照合し、Submissionsの最新決算期から対象の定期提出を1件選ぶ。原本採用に必要な直前通期の索引・CompanyFacts等は従来どおり同じ発行体だけを確認する。一覧・対応する発行体情報が未保存・不一致・曖昧なら再取得で補わない。年次報告書の訂正（10-K/A）は最新提出の選択対象外だが、取得済み最新四半期の直前年次に不足する訂正原本だけは、同じ発行体の個別取得の1枠で取得できる。

個別取得の完了は `sec_filings.research_latest` で確認する。`ready` は今回完了、`already_saved` は同じ提出の完了記録あり。`amendment_originals` は不足した直前年次訂正原本の取得完了で、財務採用の完了ではない。それ以外は非ゼロ終了となる。`no_eligible_filing` は最新決算期で対象を1件に確定できなかった結果で、過去の決算期への切替や開示なしを意味しない。必要な提出がこの経路の対象外なら、[保存済み原本またはSECの原典を読む](../docs/reference/us-research-mvp.md#secの原本と市場の材料を照合する)。この経路はL1原本の取得であり、市場全体の財務準備・Runsへの採用・銘柄評価配信は行わない。

日次の `sec_filings.attempted` は今回結果の出た提出の件数で、発行体数やHTTP要求数ではない。`ready` が0でも、訂正原本を取得できた場合（`amendment_originals`）と、比較に必要な原本が足りない場合は分けて読む。提出情報・番号の未確認なら発行体の提出一覧を、索引・本文の不足ならその提出の原本を確認する。通常日次は既知の未完提出と、現行一覧に対応する保存済みSubmissionsをまだ検査していない発行体を、同じ取得枠内で交互に進める。一方が尽きればもう一方に残枠を使う。発行体の検査で対象提出がない場合も枠を消費する。同一発行体の選択提出は従来どおりまとめ、未試行の旧提出の順序を保ち、不足原本は再試行に残す。最新四半期と直前年次の索引・数値が取得できても、同じ直前年次の訂正原本が未保存なら通常の未完キューに追加する。取得済み最新四半期を個別調査した場合は、その発行体の直前年次訂正原本を1枠で取得し、残る原本を同じキューに追加する。`amendment_pending` は残りの原本がある状態を示す。四半期を再取得しない。通常取得の `filing_budget_ms` は今回の提出取得に与えた残り時間、`elapsed_ms.filing_acquisition` は実処理時間であり、枠上限と時間切れのどちらで進捗が制限されたかを判断する参考にする。工程に入らなかった場合は出さず、0msや短時間は原本照会実施の証明とはみなさない。財務原本再読等の実時間は同じ `elapsed_ms` 内の別工程で読む。

`companyfacts_unavailable`（当期のCompanyFacts未確認）や `preceding_10k_unavailable`（直前の10-Kの索引・対応する数値などが未確認）でも、当期の本文は保存できていることがある。再実行の前に[保存済みの提出原本](../docs/reference/us-research-mvp.md#secの原本と市場の材料を照合する)を確認する。調査締切までに受領した同じ提出番号・期末の本文を読めれば、それだけを目的に再取得しない。機械比較用の不足は取得待ちのまま残る。

定時が遅れても初回の実際の作成時刻を使い、過去の定期枠の取り逃しは補ったとみなさない。作成からNY日付が1日変わった場合も価格対象は元の立会のまま。次の立会の銘柄一覧・SEC発行体情報は新規取得しない。2日以上過ぎた実行は取得前に `run_origin_expired` で停止する。必要な立会が保存済みでなく、実行中の同じ取得がないと確認した場合だけ、現時点の時刻で米国専用の新しいrunを起動する。

取得結果は次の順に読む。[認証情報と提供元の応答本文は公開しない](#actions-write-boundary)。[価格と履歴の採用基準](../docs/reference/model-observations.md#us-current-price-policy)は日足の比較とテクニカルに共通で、銘柄一覧は照会する記号を選ぶためだけに使う。

1. **SIP日足**：現地暦で確定した立会の無調整足は価格比較用、分割調整済み足はテクニカル用。`pending_historical_sip` は照会可能時刻の前、`sip_request_end_at` は照会の終端で公式終値ではない。同じ立会・照会範囲で[再取得するのは未確認（`unverified`）だけ](src/baibai_jobs/integration/us_daily_prices.py)。応答が完了した未返却（`missing`）や出来高ゼロ（`zero_volume`）を埋めるために再実行しない。`no_observations` は受領範囲を確認済みだが採用できる取引足なし、`prices_unavailable` は取得できず全件未確認。直近SIPの明示拒否は `provider_reason=recent_sip_data_not_permitted` で識別し、403だけで理由を決めない。別日・IEXでは補完しない。
2. **テクニカルと財務**：`split_technical` が不足なら成立しない指標を分ける。無調整足の照会が拒否や待機上限で止まった場合は、保存済みの調整済み足を利用できるが、同じrunで同じSIPへの照会を再開しない（`not_attempted:sip_paused`）。SECは発行体（`sec_identity`）・開示（`sec_filings`）・保存済み原本からの財務準備（`sec_prepared`）を別々に確認する。価格取得が成功しても、`not_attempted:r2_rejected` のSEC工程は未実行。これはR2の拒否で[残りのSEC処理を止めた結果](src/baibai_jobs/integration/us_market_daily.py)で、SECに開示がないという意味ではない。SEC照会は連絡先付きの `User-Agent` を使う。価格に依存する比較には引けまでの公表値を、それ以外の評価には調査締切までの公表値を使う。
3. **Runsへの採用**：米国専用の `acquire` は入力を保存するだけで、Runsを公開しない。保存済み入力は[共通日次の `saved-inputs`](#daily)で統合する。市場原本の引渡しは `market-plan` で固定する。米国の価格・財務は別に、モデル生成時に保存済みの入力を読み、評価時刻より後の入力は採用しない。採用結果は `daily` ジョブのモデル生成ステップの出力で確認する。`us_technical_publication` が `published` なら新規採用、`retained` なら前回の組と時刻を維持、`absent` なら米国の組はない。同じ出力の `screening_publications.JP` と `.US` が各市場のGeneration・Selection・基準日・評価時刻を示す。`published_at` はRuns内の選抜保存時刻であり、本番ポインタの切替時刻ではない。通知の `[OK]` や日本株の基準日だけで米国の更新を判断しない。

分割調整済み長期履歴の現行アーカイブも共通日次の入力確定時刻に従う。splitの原受領時刻より後でも、共通日次の確定時刻より前の秒に存在したことを同じobjectの `LastModified`・固定ETag・本文SHAで確認できれば従来どおり使用する。これは各価格点の受領時刻の証明ではない。同秒・後発・更新時刻不明の版は、確定時刻までに保存済みの同一split・同一継承境界の実採用履歴digestと、今回の採用履歴digestが一致する場合だけ使う。証明できないときや固定取得の競合では米国の前回組を維持し、前回組がなければ未採用とする。新たな履歴不足を見かけ上の短期足だけの再評価に置き換えない。同一split・同一継承境界に実採用履歴digestがあることを前回組から確認でき、今回はアーカイブを開けない場合も、その財務参照と評価時刻を含む前回米国組を維持する。新しい財務は履歴が読める次の統合で採用を判断する。前回の実採用履歴を証明できない場合や新価格・継承境界の短期足のみの経路は別であり、後日の照会で過去の確定履歴版を再構築しない。未変更splitの既存維持判定ではアーカイブを読まない。

`sec_prepared=updated` は固定原本の再読を完了し、新しい財務準備組を保存した結果。`unchanged` は同じsplitと財務参照を維持した結果で、不完全な組もあり得る。いずれも全銘柄の開示充足やRunsへの採用を示さない。`sec_prepared=partial` は今回の原本再読が不完全。通信障害だけで同じ根拠を再読できず、直前の完全な組を維持した場合は、その旨をログに残す。解析版の採用を確認するときは、同じ固定US Generationの財務入力参照にあるrecipe（不完全な再読では `:incomplete:` も付く）と個社財務モデルの `calculation_revision` を照合する。原本が不足していないなら、解析版の確認だけで再取得しない。

保存済みの原本だけで財務解析を更新する必要がある場合は、同じ米国入力workflowを手動で `-f scope=prepare-saved` として起動できる（定期・入力なしは従来の取得）。`research_request` とは併用しない。現在の保存済みsplitと同一SHA・同一立会/対象範囲の無調整SIP原本、および調査時刻までのSEC原本を固定し、外部APIへの再照会なしで財務準備を行う。原本・価格・受領時刻は書き換えない。原本再読の欠け・対象不一致・時間切れ・競合では新たな組を成功扱いしない。完全な再読と条件付き保存の確認が必要（全銘柄の資料が揃うという意味ではない）。新しい調査締切・準備時刻は実際の処理時刻で、原本の受領時刻や株価日付とは区別する。準備後のRunsへの採用は上記3と同じく別の共通日次で確認する。

保存済みの米国銘柄一覧とその同一立会日・対象SHAの検証済みSEC identityがあり、未取得の提出原本を進める必要だけがある場合は、同じ米国入力workflowを手動で `-f scope=acquire-sec-saved` として起動できる。日次と同じwriter queue・最大64枠・既存の手動再開2分の取得時間（確認済み原本を保存する時間を含む）、同じEDGAR index・未処理提出・未検査issuerの計画を使う。過去に対象提出がなかった発行体でも、提出索引・本文・CompanyFactsを持たずSubmissionsだけを保持し、現行identityに内容も時刻も新しいSubmissions受領がある場合は既存の未検査枠で再確認する。一覧とidentityの一致または照合対象を確認できなければ、外部再取得や既存pendingの再計画をしない。現在NY立会の暦・日足・Alpaca一覧・SEC identity全体の取得、財務準備・Runs反映はしない。個別`research_request`とは併用しない。`listing_session`は保存済み一覧の立会日であり終値日・最新開示日ではない。`sec_filings.status=checked`でも全件完了ではなく、`attempted/ready`・理由・`filing_budget_ms/elapsed_ms`と実際のcheckpoint受領で判断する（未検査issuerに対象提出がなければattemptedに数えない）。新原本が実際に増えて既存準備の入力が変わった場合だけ、必要な財務準備と採用を上記の既存ownerでまとめる。通常の日次と同時起動したり計測だけの再実行をしない。

取得と統合が別runなら、それぞれの対象attemptを確認する。取得側では立会日と受領件数、統合側では実際に採用した組を照合する。過去の一覧や旧IDは要らない。選ばれた銘柄や個別に指定された銘柄は、同じ[銘柄評価](#reviewed-opportunities)で調査・査読する。モデルに採用されても、評価の保存・配信はまだ行われていない。

**同一記号の別証券への再利用が公式に確認された場合**に限り、[Nasdaq ECA/DTNの受領](src/baibai_jobs/acquisition/us_history_boundaries.py)を手動で追加できる。公式文書が旧記号の履歴を継承しないと明示し、ECAの旧新証券と実効立会が一致する組だけを対象とする。原文HTMLを取得し、実受領時刻、HTTP応答200、URL、本文SHA-256とローカルファイル名を `dtn` / `eca` の各レコード（`received_at`, `http_status`, `url`, `sha256`, `file`）に記録する。現在の無調整SIP原本と対応するAlpaca一覧の固定受領をそのまま用い、次のコマンドで受領・照合結果を確認する。

```bash
uv run baibai-jobs us-history-boundary --receipts "$MANIFEST" --listing "$LISTING_FILE" --listing-sha256 "$LISTING_SHA256" --raw-day "$RAW_FILE" --raw-session "$NY_DATE" --raw-sha256 "$RAW_SHA256"
```

既存の本番書込許可がある運用者が、内容を確認後に同じコマンドへ `--save` を加えて非公開L1に保存する。通常の保存済み入力の統合で採用し、全市場の原本を再取得しない。Runsの `history_boundaries` 入力と該当銘柄の `symbol_reuse_effective_session` を読み戻す。原本/旧価格は残す。無料の公式通知を確認できた範囲であり、通知がないことは継承の証明ではない。定期収集や旧記号履歴の自動連結は行わない。

### 本番の米国株調査に必要な原本だけを取得する

取得元に接続できない作業環境では、[手動経路](../.github/workflows/us-iex-acceptance.yml)の `sip-close-proof` を使える。対象は依頼で指定するXNAS/XNYSの1銘柄。ティッカーを選んだ後の価格照会に取扱銘柄一覧は使わない。対象立会の確認済み引けから16分以降、次のNY立会の引け前に起動できる。NY暦日全体が遅延幅を過ぎるまでは同じ立会日内の取得終了時刻を固定する。手動発行時の確認は承認された1銘柄の要求を変えないためのもの。取得後の価格・銘柄評価の成立条件には使わない。日次・銘柄一覧・銘柄評価などの正本は変更しない。

終値の確認と[最新SEC提出の取得](#米国株の日次入力)には、同じ非公開依頼を使う。R2への書き込みを許可された運用者が、`nonce`（UUIDv4）、`ticker`、`venue`（XNAS／XNYS）、`expected_date`（NYの直近の対象立会日、YYYY-MM-DD）の4項目を用意する。[正規JSON](../engine/src/baibai_engine/primitives/json.py)（キーをソートし、空白・末尾改行なし）のUTF-8バイト列を `body`、そのSHA-256（小文字16進）を `digest` とする。

`baibai-stores` の非公開領域には、既存の [`put_private`](../engine/src/baibai_engine/storage/objects/json.py) を `put_private(store, request_key(digest), body, previous_etag=None)` として一度だけ呼ぶ。これで新規作成時にR2のユーザーメタデータ `sha256=digest` も付く。[読取側](src/baibai_jobs/integration/us_research_request.py)はメタデータと本文の両方を照合するため、ファイル本体だけのアップロードでは受理されない。Actionsに渡すのは `research_request` のダイジェストだけ。終値の確認に限り `feed=sip-close-proof` を併記し、銘柄・価格・依頼本文は入力、ログ、artifactに載せない。

`status=saved` は実受領したPaper Calendarと無調整SIP日足をrun/attemptで一度だけ保存し、その版を読み戻せたこと。確認できる価格はAlpacaのSIP日足終値であり、[取引所の公式終値](../docs/reference/us-research-mvp.md#nasdaqの公式終値を固定受領から読む)ではない。非公開の `proof_key` にある現行形式（`alpaca-sip-close-proof-v2`）の `members` から `calendar.json`、`capture.json`、`page-01.json` を同じ一時ディレクトリに元のUTF-8バイトで戻す。調査では[固定原本の `captured-close`](../docs/reference/us-research-mvp.md#現行対象の日足を作業用に取得する)でティッカー・原応答・最新立会を再確認する。市場指定だけで株式クラスを証明しない。取得成功は評価の公開や売買を意味しない。

<a id="us-sip-history"></a>
### 米国株の年別SIP資料を取得する

通常の日次とは別に、Alpacaの分割調整済みSIP日足を年単位で保存する。**日次の全対象には `sip-history-full`**、固定7銘柄の診断だけなら `sip-history` を使う。どちらも取得だけではL2・銘柄評価・Webを更新しない。銘柄別の価格・保存先・原本は私有R2で確認し、Git・Actionsログ・artifactには出さない。

#### 日次の全対象銘柄を取得・再開する

最初の有効な実行で現在のAlpaca一覧から照会対象を決める。過去の上場一覧は再現しない。通年なら完了したNY暦年を `HISTORY_YEAR` に指定し、`HISTORY_THROUGH` は空にする。年途中なら、その年内で現地の暦日が終わった最終対象立会日を `HISTORY_THROUGH` に指定する。ほかの期間も含め、全件取得が進行中なら重ねて起動しない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run us-iex-acceptance.yml --repo koumatsumoto/baibai-loop --ref main \
  -f feed=sip-history-full -f "history_year=${HISTORY_YEAR:?}" -f "history_through=${HISTORY_THROUGH:-}"
```

時間切れなら同じ年・終了日で未取得区画から再開する。受領のエラーや結果不明時は元のrunと保存状況を確かめ、期間を変えて起こし直さない。任意の `history_max_shards` は未完了期間の**計画全体**の区画数を制限し、超過時は `shard_limit_exceeded` で日足取得・新規保存前に止まる。完了済みの読取りには適用しない。料金の上限ではない。

新規完了は全対象区画の受領を照合し、未確認がなく取引足がある場合に確定する。取引あり・価格あり出来高ゼロ・確認済み未返却は別で、完了しても全銘柄・全立会に取引があったとは限らない。すでに完了マニフェストがある期間は、[保存時の集計を読み戻して](src/baibai_jobs/integration/us_history_full.py) `already_saved` を返す。今回の再取得や全区画の再検証ではない。現行の個社観測があれば、候補入りを問わず[その世代・証券IDの個社モデル](#reviewed-opportunities)を `opportunity evidence --market US --model technical_analysis` で読み、採用した価格窓を確認する（原本の受領や無調整の評価価格は別に確認する）。年途中の完了を通年の完了に数えない。

#### 固定7銘柄だけを確かめる

SPY・RSP・SOXX・XLF・XLI・NVDA・KOの検証用。全対象の代わりにはならない。同年の実行（`Alpaca SIP annual history <YYYY>`）を先に確認し、失敗や結果不明のまま次年へ進めない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run us-iex-acceptance.yml --repo koumatsumoto/baibai-loop --ref main \
  -f feed=sip-history -f "history_year=${HISTORY_YEAR:?完了したNY暦年を指定}"
```

私有R2への保存・読戻しは `saved`、保存済み資料の再利用は `already_saved`。公開Actionsで確認できるのは状態と集計であり、銘柄別の観測範囲や内容は私有の資料を使う。

<a id="fixed-release-read"></a>
## 現在の正本を読む

候補や観測の確認だけなら、バッチを起動しない。同じ公開版の作業コピーがあれば使い、なければ次から選ぶ。取得先は私有の隔離checkout。R2は読み取り鍵で足りるが、手元のDBは置き換わるため、別の作業中のコピーには実行しない。

| 確認したいもの | 必要な取得 |
| --- | --- |
| L2の観測と日米の候補 | `jobs/scripts/r2_transfer.sh pull-machine --research "$RESEARCH_DIR"`。専用の私有作業領域に同じポインタの `market.sqlite`・`runs.sqlite` の組を検証して取得する。Lakeの展開を行わず、候補・観測はRunsから読む。 |
| Marketの展開が必要な調査・作業 | `jobs/scripts/r2_transfer.sh pull-machine`。通常の作業用Market/Runsを取得し、Marketを展開する。日次用の `--daily-preflight` は付けない。 |
| 台帳、保存済みの途中調査・市場判断 | [Appだけを取得](#application-db-を反映する)。候補と観測は別途Runsから読む。 |
| [経済指標を読む](#指標観測とregistryの修正)ための原本だけ | `jobs/scripts/r2_transfer.sh pull-indicators`。Market・Runs・Appは取得しない。 |
| Market・Runsと経済原本 | [`jobs/scripts/pull.sh`](scripts/pull.sh) はMachine、経済DBの順に取得する。経済DBの取得だけが失敗したら、Machineはそのまま使い、経済原本だけを取り直す。 |

Lakeの公開版だけを知りたい場合は次を使う。確認するのはmanifestまでで、データ本体やRunsの確認にはならない。

```bash
uv run baibai-jobs snapshots resolve --mirror stores --bucket baibai-stores --format json
```

[Machine取得](src/baibai_jobs/publication/machine_pull.py)は同じreleaseのmanifest、Marketのorigin、Runsの現行選抜を照合し、両DBの検証後に作業DBを置き換える。研究用の取得ではこの照合までを行い、Marketの収録原本の取得・展開済みとはみなさない。必要な原典だけを別途読む。通常の取得はLakeを展開した後に作業DBを置き換える。取得後は[日米の候補と終値の日付](#reviewed-opportunities)を確認できる。

特定の日次と照合する場合は、同じattemptでMachine・Lakeの公開まで成功した工程の結果JSON（`models_ready=true` かつ既存世代維持ではないもの）の `lake.release_id`・`lake.release_manifest_sha256` と取得結果の `release_id`・`release_manifest_sha256` が一致する版を使う。`screening_publications.JP` または `.US` の `generation_id`・`selection_id` を下の `selection-context` に `--generation-id`・`--screening-selection-id` で渡す。`pull-machine` が返す両IDは日本株専用。基準日だけでは発行分を特定できない。 `lake.data_as_of` は収録データセットの基準日の最小値で、日米の終値日ではない。採用した終値日は[日米の候補と終値の日付](#reviewed-opportunities)で確認する。
後日同じ選抜と母集団を照合する場合は、現行のうちに版の一致を確かめた私有の `runs.sqlite` を照合が終わるまで次の取得で上書きせず、そのファイルを `--runs-path` に指定する。

<a id="local-release-hydrate"></a>
### 完全local mirrorからのhydrate

長期のローカル調査では `pull-machine --research "$RESEARCH_DIR"` で照合済みのMarket/Runsを取得し、返されたrelease IDとmanifest SHA-256を固定して**公開済み全object**を保持する。`snapshots mirror` はSQLiteへ展開しない。

```bash
uv run baibai-jobs snapshots mirror \
  --mirror "${MIRROR:?永続的なlocal mirrorを指定}" --bucket baibai-stores \
  --release "${RELEASE_ID:?固定するrelease IDを指定}" --manifest-sha256 "${MANIFEST_SHA256:?そのmanifestのSHA-256を指定}"
```

同じmirrorでは既存objectをサイズとSHA-256で照合し、正常な本文は再取得しない。bucketを省略するとlocalの完全性だけを照合する。成功は指定した固定公開グラフの全object保持を意味する（`dataset_coverage` のpartialは提供元の取得範囲であり、完全な取得へ変更しない）。別世代・未参照objectの削除、Lake外の独立native原本・App・経済DBの取得、R2への書込みは行わない。通常のオンラインhydrateは大きなobjectを退避せず削除する作業cacheを使うため、永続mirrorでは次のbucketなしの展開を使う。

Lake外の独立native原本は、確認済みの固定入力・原本受領から必要なkey、SHA-256、byte数を列挙した私有plan（`{"format":"native-mirror-plan-v1","entries":[{"key":"…","sha256":"…","bytes":123}]}`）だけを `uv run baibai-jobs mirror-native-inputs --plan "$PLAN" --plan-sha256 "$PLAN_SHA256" --mirror "$NATIVE_MIRROR" --bucket baibai-stores` で取得する。元のbyte数が不明な場合だけ `bytes:null` と提供元契約で確認した `max_bytes` を指定する。正常な既存本文は照合して再利用し、異なる本文を上書きしない。更新された同名のhead/checkpointは旧本文と非一致なら拒否する。全mirrorを複製せず、変更された同名ファイルだけを別の一時作業先で同じplan・SHA-256・byte数の条件で取得し、旧版を必要とする固定調査や読取・生成を閉じてから明示的に切り替える。immutable原本は同じ永続mirrorで共有する。取得済みの同一公開版・固定入力を再調査するときは全mirror・hydrate・pullを繰り返さない。Machineは現行pointerの組・memberのkey/ETag/byte数と受入時の手元SHAを照合し、Lake releaseだけの一致で同じRunsとみなさない。独立した経済DBは現行ETag・byte数・本文SHAと受入済みの手元を別途照合し、multipart ETagをMD5とみなさない。未反映のApp作業DBは上書きしない。閉じた不要な派生DBは、現行の確認済み正本・必要な固定原本・受領証跡を残し、作業中・未反映のデータがないことを確認してから明示整理する。同一本文だけでなく再生成可能で不要になった旧作業版も対象にできる。この取得操作での削除やR2の任意原本削除は行わない。

新しいJPのRuns世代を受け入れた直後に、その世代の `inputs.edinet.descriptor.selection_sha256` で固定選択を、選択内の `list_sha256`・`archive_sha256` で固定一覧・archive索引を照合する（`fixed-inputs/edinet/v1/{selections,lists,archives}/<SHA>.json`）。選択時刻だけの変更でも別keyが必要になるため、Lake mirrorの成功だけでEDINET原本読取可能とはみなさない。既存本文はSHA-256を照合して再利用し、不足する不変メタデータだけを上のnative planで増分取得する。個社のZIPも同じ固定索引・採用済み原本の識別から必要なものだけ確認し、不足時だけ取得する。現行headで代用せず、提供元や同じ受入済み世代の原本を再取得しない。

固定したreleaseの値を調べるには、[`snapshots hydrate`](src/baibai_jobs/publication/snapshot_write_cli.py)へそのIDと同じmanifestのSHA-256を**両方**渡す。
現在の正本の取得はportfolio用も含め、収録された全データセットを同じ現行契約で受け入れる。固定releaseを直接指定して展開する場合も、展開対象の契約に旧wireを補完しない。旧原本と公開済みobjectの識別子・内容は保持し、版の切替が必要なときだけ個別の明示移行を行う。

```bash
uv run baibai-jobs snapshots hydrate \
  --mirror "${MIRROR:?完全なlocal mirrorを指定}" --store "${MARKET_COPY:?検証用の作業DBを指定}" \
  --release "${RELEASE_ID:?固定するrelease IDを指定}" --manifest-sha256 "${MANIFEST_SHA256:?そのmanifestのSHA-256を指定}"
```

完全mirrorならbucket不要。必要なobjectをR2から読む場合は `--bucket baibai-stores` を加える。対象は現在の公開世代で、退役済みの世代を復元しない。作業DBに旧EDINET原受領cacheが残る場合も[照合](#edinet-list-native-l1)にbucketが必要。hydrateはlake所管tableを置換するため、対象契約に合う既存のmarket作業DBと一時snapshot容量が必要。空ファイルや唯一の未公開copyに実行しない。store-local取得coverageは作らない。未収録・欠損・破損を別release/providerで補わず、旧commitで過去の世代を復元しない。Parquetは[reader](../engine/src/baibai_engine/storage/snapshots/reader.py)の検証済みpathで読み、globで混ぜない。

外部評価原本は固定Lakeのimmutable objectに保持し、通常・完全hydrateは受領メタデータと型付き観測をMarketに展開する。同じoriginの作業DBと展開時のmirrorで固有のreceiptやattemptを指定する。旧Lakeの固定原本は読めるが旧全本文型Marketを現行へ戻さない。

ParquetのSQLite由来をコードでは `sqlite_snapshot` と呼ぶ。公開済みParquetの `baibai.source_kind` に保存した `legacy_sqlite_import` は、既存objectのSHA・key・固定releaseの読取を変えないためそのまま使う。物理タグの変更は既存releaseの読取を含む別の契約移行とし、通常publishで既存objectを書き換えない。

<a id="reviewed-opportunities"></a>
## 日米の候補を調べ、銘柄評価を保存・公開する

新しい候補を探すときは[現在のRuns](#fixed-release-read)を使う。研究用の取得では `PINNED_RUNS="$RESEARCH_DIR/runs.sqlite"`、展開付きの通常取得では `PINNED_RUNS=stores/screening/runs.sqlite`。`MARKET` は `JP` または `US`。台帳DBは使わない。
候補が読めないときは、未公開と判断する前に、`--runs-path` が手元のファイルを指し、[世代・選抜ID](#fixed-release-read)が対象の発行分と一致することを確認する。

```bash
uv run baibai-engine investment-judgment selection-context \
  --request '割安候補を探す' --scope discover_new \
  --market "${MARKET:?}" --runs-path "${PINNED_RUNS:?}"
```

**選抜がどの立会の終値を使ったか**は、上のコマンドに `--discovery-question universe` を加えて調べる。調査日や発行日を[終値の観測日](../docs/reference/model-observations.md#daily-price-bases)とみなさない。

- **日本株**：`discovery.rows[].observations` で観測日（`price_date`）と対象立会（`expected_price_date`）を比べ、`price_ready` で調整済み終値が使えるかを確認する。 件数差を銘柄別に調べるときは、同じ公開世代の `universe` を最終ページまで読み、観測日なし・対象日と不一致・日付は一致するが価格を使えない場合を分ける。同じ銘柄・立会の日足原本と照合し、原本に有効価格がないのか、あるのに投影・結合に届かなかったのかを切り分ける。原本集計と選抜の母数は別で、入力点検に載っただけでは割安候補に数えない。
- **米国株**：財務だけの更新でも[新規採用](#米国株の日次入力)になる。対象立会は `price_session`。[無調整・調整済みの両方](../docs/reference/screening-runtime.md#発行物を固定して読む)が使えるかは `subjects[].price_ready` で確認する。価格が欠けても、SECの開示があれば財務から調査できる。

日米とも1ページ最大24件は表示単位で、割安順でも調査上限でもない。問いに該当する候補を比べるときは、同じ発行分の全件ローカル出力または最終ページまでの読取で候補を確認してから、原典を読む銘柄を選ぶ。複数の問いに出た同じ銘柄（日本株は銘柄コード、米国株は `candidates[].instrument_id`）は一度だけ調べ、該当した理由はまとめて残す。調査枠は延べ件数ではなく、重複を除いた銘柄数で数える。

日本株で問いを省くと、問い別の件数が返る。`repeat_command_args` に選んだ問いの `discovery.questions[].append_args` を足して再実行し、`discovery.rows` から銘柄コードを選ぶ。続きは同じ `repeat_command_args` に `discovery.next_args` を足す。

同じ保存世代の候補を調べる順番は、コード順では決めない。決算期間・会計範囲・株式クラスや対象株数に照らして現金の帰属がそろう場合は、設備取得後の報告キャッシュと、同じ対象立会・価格基準の時価との比較を手掛かりにする。比較できない候補は別に残す。日本株の中間期で年FCFが未算出でも探索から外さず、例えば同じ `repeat_command_args` に `--discovery-question earning_power --all-screening-rows --out <local.json>` を足し、報告利益や需要・現金回収から有力な会社を選ぶ。通期＋当年中間−比較中間の同じ範囲の法定CFと設備支出を原本で確かめ、年FCFの欠測をゼロや未調査のままの見送りとしない。 年次のFCFも未算出なら、個社財務の `reported_cash_after_ppe` が返す原本の設備取得後部分額を調査の手掛かりにし、無形取得・リース元本・非支配株主への支払や報告期間に未確認部分があるときは原典で補い、完全な普通株主現金とはみなさない。会社予想・上方修正や一過性項目は別の手掛かりとし、報告値や予想を普通株主に毎年残る現金と見なさない。 日本株の `annual_ttm` 利益価格座標が大きいときは個社財務モデルの `earnings_basis` と `financial.operating_profit_ttm`、`forecast_ordinary_profit_yen`、`ocf_ttm` を同じ時価総額基準で比較し、差が判断を左右するなら優先請求・一時損益・回収の原典を確認する。資産売却益で高い場合も反復収益とは分け、実際の換価と普通株主への還元可能性を調べる。既刊と[既往の調査](../docs/reference/stock-assessment.md#観測と根拠)に照らし、同じ銘柄・株式クラスで価格や開示に判断を変える差がなければ重ねず、差があればそこだけ見る。有力な行の個社・共有観測を確認するなら下の `opportunity evidence` に直接進み、複数銘柄はまとめて読み、選抜理由・未生成の区別や保存済みの調査・判断の照合が必要な場合だけ、問いやページ番号を足さず `repeat_command_args` に `discovery.rows[].detail_args` を足して同じ世代を調べる。継続する設備・運転資金、親会社が使える現金、借入を確認する。運転資金の観測項目が一部だけなら、調整前後は同じ報告期間の感応であり、年率化した再現現金ではない。執行の調査は、同じ立会の未調整価格による仮の1単元の金額を、同じ世代の `market_context.price.turnover_window.median_yen`（売買代金の中央値）と先に比べ、観測数と当日の売買代金も確認する。出来高や約定確率を推定する値ではなく、取引費用・執行を深掘りする順番の手掛かりである。流動性が判断に効く場合は、取得済みの固定価格窓で仮数量と原表の日々の総出来高（`Vo`）を比べ、明示の無取引日も確かめる。仮数量と一日の総出来高が同じでも、その日の始値・終値で全量成立するとは限らない。この比較だけで候補を外したり昇格させたりせず、正式な選抜・スコア・採否は変えない。

米国株で**個社モデル付きの全候補を見る**場合は、問いなしで全ページを読む。財務・テクニカルの片方だけで見つかった候補も含まれ、理由は各行の `financial_screening` と `technical_state` で確認する。[財務を含む選抜](../docs/reference/screening-runtime.md#入力不足と品質)（`multi_path_discovery_only`）では、増益なら `--discovery-question earning_power`、営業回復なら `--discovery-question operating_recovery` を使う。**値動きだけでは拾えなかった候補**を調べるなら `--discovery-question financial_only` を使う。問いを替える場合も、同じRunsと下記の3項目を固定する。`technical_discovery_only` では問いを省く。財務の問いを指定すると、候補0件ではなく `invalid_source` になる。

米国株の入力を点検する `universe`・`input_gap` では `subjects[].instrument_id` を読む。候補と重なることがあり、点検対象に載っただけでは選抜実績に数えない。多数の行を手元で比較する場合は、日本株の選んだ問い、または米国株の `universe`・`input_gap` に `--all-screening-rows --out <local.json>` を足せば、固定した同じ選抜の全行を1回で保存できる。標準出力には世代・選抜ID、件数と保存先だけを返す。米国株の候補は `subjects[].admits_research` で取り出し、モデル根拠は従来通り個社のコマンドで調べる。財務を含む `universe` の全行から問いを重ねて絞る場合は、`admits_research=true` のうち、増益は `financial.growth.matched_paths` に `profit_growth`、営業回復は同欄に `operating_recovery` または `financial.operating_recovery` が非null、`financial_only`（テクニカル未判定も含む）は `technical_state != matched` の行を選ぶ（[正式な問いの絞り込み](../engine/src/baibai_engine/investment_judgment/workflow/us_selection_context.py)と同じ条件）。この索引比較だけなら個社モデル付きの各ページを繰り返し読まず、証券IDで重複を除いてから個社の根拠を調べる。通常のページ操作と選抜・順位は変えない。

米国株で成長・テクニカルだけでは出ない年次現金の調査先を確かめるときは、財務付きの同じ固定選抜に `--discovery-question reported_cash_generation --all-screening-rows --out <local.json>` を指定する。この問いはページごとの反復読取ではなく全行の縮約入力点検のみ（`subjects[].reported_annual_cash_generation` と `reported_cash_inspection_scope`）。最新10-Kまたは最新10-Qに対応して保持済みの直前10-Kの同じ通期・原本・USDの実報告CF/設備支出を読み、売上の欠測や同一原本内の科目の曖昧さだけでは現金の観測を落とさず、売上と対売上比は未確定のまま示す。最新累計は別期間である。時価や前年値の不明を補わず、保存済み表紙株数や貸借の原値も各測定日・原本付きで示す。該当証券だけの `reported_technical_adjusted_close` は同世代の固定立会・分割調整済み終値（値が未確認ならnull）で、無調整の評価価格や約定値・利回りに使わない。通常事業の持続CFや買付候補とみなさず、元の `admits_research` と分けて必要な個社だけ調べる。

日本株の価格座標を比べるときは同じ問い・経路・variant・算出基準をそろえ、必要に応じて業種内で比べる。 `--discovery-question reported_cash_generation` では利益や成長とは独立した設備取得後の年次報告CFを探せる。分子の年度・連結範囲・実際に普通株へ残り続ける額を[同じ書類から調べる](../docs/reference/screening-runtime.md#candidate-discovery)。成長経路の判定（`financial_state`）や表示区分（`screening_lane`、例えば `input_review`）だけで銘柄を外さず、同じ世代の問い別照会で独立した合致経路を調べる。米国株の普通株区分が未確認なら、[発行体の原典で確認する](../docs/reference/us-research-mvp.md#secの原本と市場の材料を照合する)。

米国株で続きを調べるには、同じRuns・問いを使い、初回応答の `research_as_of`、`input_known_at`、`screening_selection_id` と直前の `next_page` を渡す。対応する世代は選抜IDから決まる。別の記録の世代と照合したい場合だけ `--generation-id` を指定する。

既に読んだ銘柄の再確認だけなら、同じ市場・問い・絞り込み・現行版に限り、前回応答のページ番号（日本株は `discovery.page`、米国株は `page`）を `--screening-page` に渡す。新規探索や問い・絞り込みを替える場合は先頭から読む。

```bash
# 例：universe の続き。環境変数は上記の応答値。next_page が null なら最終ページ。
uv run baibai-engine investment-judgment selection-context \
  --request '割安候補を探す' --scope discover_new --market US --runs-path "$PINNED_RUNS" \
  --discovery-question universe --research-asof "$AS_OF" --known-at "$KNOWN_AT" \
  --screening-selection-id "$SELECTION_ID" --screening-page "$NEXT_PAGE"
```

個社の観測と、関連する業界・市場の観測だけを読むなら、App DBを指定・更新せず、同じRuns・世代で下のコマンドを使う（候補入りは不要で、保存済みの調査・判断や市場選抜の確認は別）。`SUBJECT` は日本株の半角英数字4文字の銘柄コード（`3454`、`156A` など。J-Quants原本の末尾 `0` 付きの5文字ではない）、または米国株の `instrument_id`。米国の指定銘柄で現行の証券IDだけが必要なら、最新取扱銘柄一覧の作業コピーを再利用し、なければ[最新一覧を読み取る](src/baibai_jobs/integration/listing_master_current.py)。US区画の取得元が `alpaca-assets` の場合に限り、ティッカーと主上場MICが一致する現役行から証券IDを取る。特定Runsの記録を照合する場合は、そのRunsの `universe` の `subjects` で `symbol` と `primary_mic` を確かめる。最新一覧は候補入り・株式クラス・価格の証拠ではない。

```bash
uv run baibai-engine opportunity evidence --market "$MARKET" --generation-id "$GENERATION_ID" \
  --subject "$SUBJECT" --runs-path "$PINNED_RUNS"
```

`--model` は指定した個社モデルだけを返す。同じ市場・世代の複数銘柄を比較する場合は `--model company_financials --subject 1301 --subject 1332` のように銘柄を繰り返し指定し、`observations` で銘柄ごとの観測と注意点を読む。観測なしは `observation: null` で、財務・価格のゼロや選抜からの除外を意味しない。重複した銘柄指定はエラーとし、観測が一件もなく当該モデルの予定も確認できない場合もモデル名の誤記と未収録を区別できないためエラーとする。EDINET補助原本は、現金創出の複数銘柄比較に限り下記の固定読取を共有する。日本株の財務では、CFの注意点を付けるために同じ世代の同じ銘柄の業種も参照する。日本株のFCF利回り・EV/EBITDAに `reported_annual_basis` が付く場合は、[対象年度と連結範囲](../docs/reference/model-observations.md#financial-periods)を確認する。直近12か月の営業CFと同じ期間とは限らない。

候補群で財務と売買代金・価格の根拠を同時に比べるときは、同じ命令に `--model company_financials --model market_context --subject 1301 --subject 1332` のように必要な個社モデルだけを繰り返す。一回の固定世代の読取で、`observations[]` に銘柄、各 `models[]` にモデルID・従来の個社観測・注意点を指定順に返す。未保存の個社モデルは `observation: null` とし、共有文脈や他社結果を補わない。調査順を決める材料で、割安認定や未調査の証明ではない。追加のEDINET原本照会では複数モデルを指定しない。

`--model` なしで同じ市場・世代の `--subject 1301 --subject 1332` を指定すると、全観点の個社・共有観測を一度で読む。共通の `subject_plan` と `models` は重複せず、`subjects` に指定順の銘柄・注意点・その銘柄の `observation_subjects`（L2が決めた個社と関連共有文脈のID）を返す。各銘柄の観測・planはそのIDで絞る。指定銘柄の観測が一件でもなければ全体をエラーとし、部分回答で未生成を補わない。

**正式評価に進むときは、**探索用の `--model` の抜粋だけに頼らず、上の `--model` なしの読取で対象銘柄ごとの範囲の `subject_plan` と `models` を照合し、[七観点](../docs/reference/stock-assessment.md#opportunity-report)の個社・共有観測を確認する。別の作業環境へ渡す場合は、同じ固定release・RunsのSHA-256・世代・評価時点と、対象銘柄の七観点に必要な公開情報由来の移送可能な観測・出典を、まとめて一度に渡す（App・台帳・認証情報は含めない）。抜粋にないこと（未移送）、固定世代で対象外又は未生成であること、原典が欠測であることを区別する。抜粋にないだけで未評価とせず、必要なら同じ固定世代の既存観測を補い、後日の値で過去の不足を埋めない。

観測は選抜済みの証明ではない。返された調整済み終値を評価価格に流用せず、同じ株式クラス・立会日の無調整終値を日足原本で確認する。`no saved issuer observation` は候補から外れたという意味ではない。モデル値や世代を補わず、発行体の開示とその銘柄の無調整価格、必要なら共有の市場資料を直接確認する。

日本株の法定原本を探すときは、まず手元の受領済み原本（対象文書・受領時刻・本文SHAを照合）、なければ同じ固定世代が参照する保管原本を再利用する。中間期の現金創出は下記の `--edinet-cash-flow` で保存済み通期・中間CSVを読む。公開済み評価の出典URLや原稿の査読署名は、本文の受領・保存を証明しない。判断を左右する未確認の原表・注記、対象期や後続の開示は、財務モデルの `financial.edinet_source_doc_id` や `financial.cash_bridge_sources` の `annual` / `interim` の `doc_id`（保存されている場合）から [EDINETの原本PDF](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YK5Y.pdf) 等の公式資料を必要な分だけ確認する。会計範囲・対象期・提出時刻と取得時点を区別し、取得した原本と受領記録を別担当の査読にも共有する。同一資料と分かっている場合は別掲載先から取り直さず、独立した裏付けにも数えない。

日本株の通期・中間期のキャッシュ創出や資本使途を調べるときだけ、上の読取に `--edinet-cash-flow` を付ける。その固定世代のEDINET入力・受領原本が私有local mirrorに揃っている場合は `--edinet-mirror PATH` を併用する。保存済み入力の選択・一覧・archive indexから対象原本の時刻・SHA・サイズを照合し、欠落時もR2や提供元へ接続しない。単銘柄ではモデルは指定しないか、`--model company_financials` を使う。同じ世代の候補群は `--model company_financials --edinet-cash-flow --subject 1301 --subject 1332` と指定でき、固定EDINETメタデータを一度だけ確認し、各銘柄で採用済みの原本を順次読み、銘柄ごとに従来と同じ補足額・欠測理由を返す。明示した銘柄以外の原本、新規取得、複数モデル・全観点の追加読取は行わない。原本の通常の欠測はその銘柄に限り、固定メタデータの失敗や認証・利用制限による中止後は追加の原本照会をしない。日次は固定原本の参照だけを保持する。通期・中間の参照選択と個社原本読取は、提出時刻より前又は入力cutoffより後の明示受領を採用しない。旧受領記録が日付だけの場合も提出UTC日より前・cutoff UTC日より後の保存は除くが、同日で未知の時刻を補わない。直前通期の受領条件が不成立でも、照合済み中間原本の独立した注記・株数事実・原セルを無効にせず、算術TTMは作らない。固定した世代に同一の発行体・連単・会計基準（日本基準／IFRS）の直前通期・当年中間の現物CSVがそろっていれば、同じ固定入力の2原本だけから算術TTM（通期＋当年中間−比較中間）と各期の出典を返す。 設備取得支出は直前通期から比較中間を控除した支出額が負になった項目だけ算術TTMを保留し、当年中間の支出で相殺しない。営業CFなど符号付き報告額と3期間の原値は維持する。法人税の支払・還付・純額や利息等は、3期全てで同じ標準科目を確認できた場合だけ算術TTMも返す。運転資金・合算や別掲の設備取得・資本配分・リース返済等の[調査用補足科目](../docs/reference/model-observations.md#edinet金額を評価へ使うとき)は各期の報告値で、必要なものだけを原典と照合し、自動で合算・TTM・FCFにしない。いずれも維持投資後の普通株主現金とは別である。日本基準の兼用科目の区分、税の純額と内訳、期限・訂正・証拠不明は原典を確認し、別の科目を自動合算・控除しない。通常読取は通信せず、補助額の欠測で選抜は変えない。中間との組がなく、既に選んだEDINET通期（120）の原本を固定入力で一意に確認できる場合は、同じ指定でそのtype=5原本だけを読み、`reported_edinet_annual_cash_flow`に原本識別・実期間と補足科目を示す。中間・TTMが得られたとは扱わず、既存L2の金額は再列挙しない。同じ原本で前通期の開始・終了と連続した年次範囲が明示され、比較値がある場合は `comparative_annual` に前期の報告額も示す。通期との組がなく、採用済みの中間（160）の原本だけを確かめられる場合も、`reported_edinet_interim_cash_flow` に実際の中間期・原本識別・同じ補足科目を示す。初連結・組未確定などで比較期がなくても当期の報告値は利用できるが、比較中間・TTM・年率化は行わず、既存L2の金額も再列挙しない。 固定ペアがあっても旧年度・比較期間・原本が整合しない場合は、同じ採用済み中間原本を独立に確認できる範囲だけこの補足に残す。TTMの不成立理由は併記し、正常ペアでは中間の重複別掲をしない。欠測を補わず、維持投資や運転資金の正常化を推定しない。旧受領時刻がない場合は保存日と固定選択時点を根拠とし、時刻を補わない。

既存CF補足科目以外の原値が判断を左右するときだけ、同じ個社読取に `--edinet-source-field jppfs_cor:PurchaseOfSoftwareInvCF InterimDuration` のように正確なQNameとcontextを指定する（複数の特定行はflagを反復）。項目名が空欄でも、例えば `--edinet-source-field jpcrp040300-ssr_E34866-000:LeaseLiabilitiesNewCL InterimInstant` のように[提出者別QName](https://disclosure2dl.edinet-fsa.go.jp/guide/static/disclosure/download/ESE140110.pdf#page=70)の年次asr・中間ssrを原本DEIのEDINETコードと一致する完全指定で読める。標準科目への読み替えや科目の会計的な意味の推定はしない。指定世代で採用した日本株の通期（120/130）または中間（160/170）のtype=5原本だけを固定し、原報告の値・単位・重複/競合行・原本と時計を `reported_edinet_source_fields` に返す。空欄・dashは解釈せず、`rows: []` はその原本のexact key未収録のみ、読取不能とは別。訂正版（130/170）は明示された訂正の有無・種別・訂正対象書類番号を確認し、`reported_amendment_target_doc_id` はその原本の記載を返す。元書類の探索・欠測補完・訂正版を含むCF補足の再構成はしない。中間書類の `filing_fiscal_period` は採用時の期間メタデータを保持し、年度末だけを意味しない。選択期間末が中間期末である原本は、同じDEIの明示HY・実中間期末・年度末が整合する場合だけ読む。指定原本を探索せず、CF補足と併用しても同じ原本・CSV解析は一回だけ。新規取得・数値採用・評価/選抜更新はしない。 日本基準の未訂正通期（120）で借入金等明細表の標準TextBlockと当期contextを明示した場合だけ、同じ固定入力のtype=1原本も提出・受領・発行体・連単・期間を照合し、`structured_annual_borrowing_tables`に原表の独立セル・単位・注記・原本SHAとtable locatorを返す。例えば5357の2026年3月期（S100YHT7）ではリース債務の1年以内および翌4年の各29,399千円と利息相当額控除前の注記を確認できる。中間期への繰越、利息・元本やFCFへの自動換算はせず、表が確認できない場合もCSV原セルはそのまま読む。

IFRS連結の未訂正通期で `--edinet-source-field jpigp_cor:NotesFinancialInstrumentsConsolidatedFinancialStatementsIFRSTextBlock CurrentYearDuration` を明示すると、同じ固定type=1原本の当期契約上の金融負債CF期日表と変動金利の借入金の金利が1%上昇した場合の税引前利益感応度の原表を `structured_annual_ifrs_financial_risk_tables` に保持する（4503 S100YBPK 2026年3月期）。帳簿価額・契約上CF・利息を含む返済予定額・新たな借換金利・中間の実残高を混同せず、元本・FCF・選抜に自動換算しない。

QName不明の原表科目は、同じ個社読取に `--edinet-source-label '自己株式の取得' InterimDuration --edinet-source-label '自己株式の取得' Prior1InterimDuration` のように原報告ラベルの文字列と正確なcontextを指定し、`reported_edinet_source_fields.label_matches` の実QName・値・単位・連単を確認する。文字列はliteral部分一致だけで、同名の全行を残す。空一致は原本にその条件の行を確認できなかった意味で、ゼロ・同義科目・標準QNameの証明ではない。同じ固定原本でexact fieldやCF補足と併用しても一回の読取・解析だけであり、別原本の探索はしない。

前払い等の三期間比較で直前通期原値も必要な場合は、`--edinet-cash-flow --edinet-source-prior-annual` と既存のfield/label指定を併用し、`CurrentYearDuration`（単体は対応するNonConsolidatedMember context）と当期・比較中間のcontextを明示する。現在の選択原本は従来のキーに、同じ成立済みCF bridgeの直前通期原本の照合済み原セルは別の `reported_edinet_prior_annual_source_fields` に同じ照会条件で返す。未収録 `rows: []` と原本/期間の未確認（nullと理由）は分け、dash/重複/符号を変更せず、最大二つの固定原本を各1回だけ読取・解析する。CF bridge不成立時や現在の原本が通期だけの場合に別年度を探索せず、追加原本取得・再選抜・TTM算定や重複控除はしない。

[主要顧客への売上集中](../docs/reference/stock-assessment.md#business-concentration)を調べるには、通期の「主要な顧客ごとの情報」を読む。単体の例は `--edinet-source-field jpcrp_cor:InformationForEachOfMainCustomersTextBlock CurrentYearDuration_NonConsolidatedMember`。前期も同じ科目を `Prior1YearDuration_NonConsolidatedMember` で指定する。中間が選択されている場合は上記の直前通期の読取を使う。行がないことと、注記に「10％以上の相手先なし」とあることは別で、前年の掲載先が当年の表にないだけでは売上ゼロとしない。[CSVの文字数上限](https://disclosure2dl.edinet-fsa.go.jp/guide/static/disclosure/download/ESE140133.pdf#page=25)で本文が途切れたときは同じ提出書類の原表を確認する。

保守・継続契約の調査では、同じ収益認識関係でも通期と中間のQNameが異なる。連結中間の例は `--edinet-source-field jpcrp_cor:NotesRevenueRecognitionSemiAnnualConsolidatedFinancialStatementsTextBlock InterimDuration`、連結通期は `jpcrp_cor:NotesRevenueRecognitionConsolidatedFinancialStatementsTextBlock` と対応する年次context。年度比較が一つの原セルに含まれる場合もある。直前通期がCF bridge不成立で読めないときは、原本未収録とせず、同じ提出書類を個別に確認する。例えば[3649中間報告p18–19](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YWBM.pdf#page=18)では当期の期間認識61.8%とサポート・クラウドの合計35.0%を区別する（後者も更新保証ではない）。[通期有報p69](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100XTNK.pdf#page=69)の残存履行義務は別の期末の開示である。

事業別の利益を必要投資と照らすときは、同じ通期書類の `snapshots edinet-segments` にある `source_context` を使い、`--edinet-source-field jpcrp_cor:DepreciationSegmentInformation CONTEXT --edinet-source-field jpcrp_cor:IncreaseInPropertyPlantAndEquipmentAndIntangibleAssets CONTEXT` を指定する。[589A通期有報p77](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZITA.pdf#page=77)の発達支援事業は経常利益39.478百万円に対し減価償却3.522百万円、有形・無形固定資産の増加19.901百万円（同じ単体年次contextの固定CSVで確認済み）。連単・期間・全社調整を揃え、この増加額を設備取得の現金支出や維持投資と読み替えず、減価との差を余剰CFとしない。未記載をゼロ又は投資不要としない。

重要な後発事象を調べるときは、連結通期なら `--edinet-source-field jpcrp_cor:NotesSignificantEventsAfterReportingPeriodConsolidatedFinancialStatementsTextBlock CurrentYearDuration`、連結中間なら `jpcrp_cor:NotesSignificantEventsAfterReportingPeriodSemiAnnualConsolidatedFinancialStatementsTextBlock InterimDuration` を使う。単体は対応する `FinancialStatementsTextBlock`（中間は `SemiAnnualFinancialStatementsTextBlock`）と `NonConsolidatedMember` 付きのcontextを指定する。例えば[476A通期有報p103–104](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZNOS.pdf#page=103)は、9月末借入61.22百万円とは別に、10月23日の現金対価3,999.999百万円の取得と借入2,000百万円の実行・変動金利・財務制限条項を12月16日の提出で報告している。この原セルは既存の連結年次contextで読める。決議・契約・実行日と公表・受領時計を分け、旧時点への遡及や期後残高への単純加算をせず、取得した資産・負債、後続の返済・資金移動は別に確かめる。原セルがなければ事象なしとせず、後続の四半期短信が判断を変える場合は[必要な原本](#jpx-pdf)だけを確認する。
期末までに締結して期後に実行する重要な契約は、後発事象欄に該当事項がなくても、重要な契約・追加情報を確認する。連結中間の追加情報は `--edinet-source-field jpcrp_cor:NotesAdditionalInformationSemiAnnualConsolidatedFinancialStatementsTextBlock InterimDuration` で読む（[3395中間p15–16](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZGG3.pdf#page=15)の吸収分割対価128億円）。契約額・実行開示・実際の支払・事後残高を分け、旧時点の現金を機械的に減額しない。

日本株の指定立会の価格を読むには、照合済みの固定Marketの作業コピーのパスを `PINNED_MARKET` に設定する。`close_yen` は保存されたJ-Quants日足の無調整終値（円/株）、`open_yen`・`session_low_yen`・`session_high_yen` は同じ日足の無調整始値・安値・高値、`volume` は株数、`turnover_value_yen` は実報告の円売買代金。安値・高値は一組で終値と整合する場合だけ示し、始値や範囲の欠測・不整合は補完しない。終値が成立しても日中の価格域は不明の場合がある。指値との比較はその日の実価格域との照合であり、過去の到達率を求めるなら同一株式単位・権利・立会の複数原表が必要。将来の到達確率・この数量の約定を保証しない。`--session` は立会日で、受領時刻や調査締切ではない。同日の有効値がなければ前日値や調整済み価格で補わず、再取得もしない。選抜採用・評価の公開・約定の証明ではない。固定releaseの部分復元等で、非空の当日受領記録があっても日足行が全部ない場合は、`retained_jp_price_rows_unavailable` が返る（銘柄の終値なしとは別）。照合済みの日足を持つ作業コピーか、下記の取得済み原本を使う。

```bash
uv run --offline --no-sync baibai-engine opportunity retained-jp-close --ticker 7131 \
  --session 2026-12-16 --market-path "$PINNED_MARKET"
```

日足行を持つ照合済みの固定Marketが手元にない場合（`pull-machine --research` のcompact Marketや `retained_jp_price_rows_unavailable` を含む）は、取得済みの全日足原本と照合したローカルの作業ファイルを先に使い、原価格確認だけのために全体を展開しない。そのファイルがあるなら、`uv run --offline --no-sync baibai-jobs jquants-observe-close --ticker 7131 --session 2026-12-16 --retained-attempt "$PINNED_JQ_ATTEMPT" "$PINNED_JQ_ATTEMPT_SHA"` を使う（取得時の `attempt-*.json` と確認済みファイルSHA-256）。指定銘柄を含む原応答ページの受領UTC・本文SHA-256と、全ページの受領終了UTCを返す。原本を追加取得せず、失敗しても照会し直さない。固定Marketも照合済み作業ファイルもない場合は、東証の同一普通株と対象立会日を別の一次資料で確認するか、新規観測が必要なら承認済みのJ-Quants利用範囲で引け後に同じコマンドを `--retained-attempt` なしで使う。指定銘柄・立会日を1回だけ照会し、原応答を保存しない。どちらも無調整終値（円/株）・出来高（株）を返すが、固定Marketや選抜への採用・評価の公開・約定の証明ではない。 同じ原本の無調整安値・高値がそろい終値と整合する場合だけ `session_low_yen` / `session_high_yen` を返す。補足として原表の `O`（無調整始値）を `open_yen`、`Va`（円売買代金）を `turnover_value_yen`、`AdjFactor` を `adjustment_factor`、`AdjC` を `provider_adjusted_close_yen` とし、それぞれ有効な正の数値があれば返す。始値が既報の有効な安値・高値と矛盾すれば省く。欠測や不正値はゼロ・調整なしの1で補わず、売買代金を終値×出来高で作らない。日次の調整係数と提供元が報告した調整済み終値は別の事実であり、現在の立会の原価格、調整済み終値から逆算した係数、過去からの株式単位の連続性を混同しない。係数が1でも過去の調整履歴がないとは言えない。指値への到達や流動性を調べる手掛かりで、約定を示さない。

取得済みの同じ全銘柄原本で候補を比較するときは、`--retained-attempt` と同時に `--ticker 1301 --ticker 1332` のように繰り返し指定できる。原本の全ページとSHAを一度検証し、`observations` に指定順の `quote`（単銘柄と同じ受領時刻・本文SHA・価格）を返す。行なし・有効な価格出来高なしは `quote: null` と理由で区別し、前日値で補わない。重複した銘柄や行識別の不整合はエラーとする。新規provider照会は単銘柄だけ。

過去の複数立会について原値・権利・株数単位を照合する場合は、対象期間を含む固定JP世代のRunsを一つ選んで、保存済み日足と暦の原本だけを読む。Market全体の展開・provider再取得・売買は行わない。

```bash
uv run --offline --no-sync baibai-jobs rebuild-price-native \
  --generation-id "${GENERATION_ID:?}" --runs-path "${PINNED_RUNS:?}" \
  --ticker 9414 --start "${START:?}" --end "${END:?}" --known-at "${KNOWN_AT:?}"
```

銘柄は反復指定可、期間は両端を含む暦日、`KNOWN_AT` はUTCオフセット付きの締切。指定世代の評価・採用原本の受領時計が締切後なら使用しない。現在headや別世代へ切り替えず、選択した暦・日足のoriginal packだけを各一度照合してJSONをstdoutに返す（このモードでは `--output`・`--work-directory`・`--saved-input` を指定しない）。暦のopen/closed/unknownと日足のprojection_status・complete・銘柄別stateを分ける。`reported_rows` は原報告の無調整 O/H/L/C/Vo/Va/AdjFactor/ExRT と Code/Date の該当キーだけで、全六価格活動欄の明示nullは引け後のno_trade、欠行・異常・引け前原本は別。completeでない日や株式行動・株式単位・銘柄同一性を証明できない期間を到達率等に混ぜない。実原本のprice_receipts/calendar_receiptsと採用・確認時計を読み、旧確認済み原本の時計を後着の同内容確認で置換しない。評価の初回公開、価格予測、約定・投資成績を示す結果ではない。

同じ固定世代のJ-Quants日足・暦の選択、月別メタデータとpack原本を私有local mirrorに保全している場合は、この選択読取に `--native-mirror "$MIRROR"` を加える。照合済みの同じRunsのdescriptorから求まるSHA-256で必要な原本だけを検証し、欠落・改変ならR2や提供元へ切り替えず停止する。通常の全期間再構築には使わない。

同じ窓で現実的な買付指値を比較する場合は、上のコマンドに `--buy-limit 9414=950 --buy-limit 9414=960` を追加する（指定済み銘柄とその比較価格の組を反復可）。原本の追加読取はなく、従来の出力に `buy_limit_comparisons` だけを追加する。過去立会の報告始値（`reported_open_comparison`）と安値（`reported_low_comparison`）についてそれぞれ指値を下回った回数・同値・上回った回数を分け、全立会無取引の明示行は独立したno_tradeとして開場日数に含める。休場・暦不明・欠行・混合/異常行・未完了原本・報告分割/併合・権利・価格比較根拠不明を区別し、開場日に共通の比較不能な日が一つでもあれば両比較をnullとする。原表の始値だけを一意に確認できない場合は始値比較のみnullとし、安値比較は変えない（比較不能な日を都合よく除外しない）。原表の主銘柄コードと明示された調整係数・権利の範囲の比較なので、対象の同一性や新たな株式行動が不明なら注文判断に流用しない。報告始値は当日の最初の成立価格であり、9時に注文が成立したことを示さない。安値の下回りと同値は当日の価格域の事実であり、注文順位・時刻・数量・経路の約定や将来の到達確率を示さない。価値から定めた買値・費用は別の査読評価で比較する。

<a id="shared-observations"></a>
**共有観測を調べる。** 個社の `opportunity evidence` にある共有本文は読み直さない。別の本文や入力の識別情報・未生成モデルを確認するには、同じ市場・Runs・世代の `uv run --offline --no-sync baibai-engine investment-judgment shared-context --market "$MARKET" --generation-id "$GENERATION_ID" --runs-path "$PINNED_RUNS"` に `--subject` で対象IDを渡す。IDが不明なときだけ `--subject` なしで一覧を読み、`subjects[].subject` から選ぶ。次の一覧ページに進むときだけ `next_after_subject` を `--after-subject` に渡す。

共有対象が0件でも、`scope_status` は固定計画の記録済み（`recorded`）を示す。旧形式や計画のない世代は読取エラーとなる。本文の `not_generated` は計画内だが未生成のモデルを示す。

<a id="company-research"></a>

**日本株の調査を途中で保存する場合**は、`baibai-engine investment-judgment company-research` を使う。手元だけで新しく始めるなら `APP_DB` に未作成の私有パスを指定し、続きは同じDBを使う。本番Appの調査を引き継ぐ場合は[Appの作業コピー](#application-db-を反映する)を使う。`scaffold --ticker <銘柄コード> --asof <日付> --db <APP_DB> --out <新規ファイル>` で原稿を用意し、調べた範囲・事実・残る問いを記す。`save <原稿> --db <APP_DB>` で保存し、返った `reference.research_id` を `get --research-id <ID> --db <APP_DB>` に渡して読み直せる。ここでは査読も公開も行わない。日米の最終評価は下の `opportunity` で別に作成し、途中調査の保存を前提にしない。

**日米共通の評価を書く。** 株式クラスと権利を確かめ、米国株では[原典で確認できた主上場市場](../docs/reference/us-research-mvp.md#secの原本と市場の材料を照合する)も `primary_mic` に記す。`quote_date` は無調整価格の現地立会日、`as_of` は公開日ではなく評価日とし、旧稿の初回公開日を手元の配信記録で確認できない場合は評価日だけを記す。休場日に評価しても価格の日付は変えない。[レポートの書き方](../docs/reference/stock-assessment.md#opportunity-report)と[評価・査読の形式](../engine/src/baibai_engine/opportunities/model.py)に従って原稿（`ASSESSMENT`）をJSONで作る。下の `digest --for-review` は保存時と同じ原稿の必須項目を査読前に検証し、査読用のSHA-256を返す。一株価値を付けた新規・更新稿には `report_context`（事業と強み、財務と成長）が必要。除外する分配の現在価値が未確認なら `ex_distribution_comparison` を省略し、比較未確認のまま査読する。条件と判断の扱いは[結論と価格](../docs/reference/stock-assessment.md#opportunity-report)に従う。企業概要は原典で確認した沿革・ブランド・経営理念などの短い背景を `report_context.company_background` に分け、確認できないときは省く。旧稿の背景だけを埋める再査読・再発行は行わない。`draft` は本文を整形して手元で読むときだけ使う。`draft --public-view --assessment "$ASSESSMENT"` では公開時と同じ一銘柄分の表示用データを確認できるが、査読・保存・発行は行わない。主要な原典に公開用の恒久URLがある場合は、査読前にこの `draft_public_view.evidence[].public_url` に残っていることを確かめる（公開対象外の出典はラベルのみでよい）。

```bash
uv run baibai-engine opportunity digest --for-review --assessment "$ASSESSMENT"
```

**独立に査読して保存する。** 別の担当が[独立に検証した原稿](../docs/reference/stock-assessment.md#independent-second-pass)について、`digest --for-review` の出力を `assessment_sha256` に記した査読ファイル（`REVIEW`）を作る。原稿を直したら再度査読する。`OPPORTUNITY_DB` には今回の依頼専用の新しいファイルを指定する。台帳や本番の正本は使わない。

```bash
(
  set -e
  uv run baibai-engine opportunity save --db "$OPPORTUNITY_DB" --assessment "$ASSESSMENT" --review "$REVIEW"
  uv run baibai-jobs publish-opportunities --store "$OPPORTUNITY_DB" --market "$MARKET"
)
```

**市場ごとに対象を確認する。** `save` が返した評価ID（査読した原稿の `digest`）を `ASSESSMENT_ID` に控える。一株価値を見積もれない原稿は[調査メモ](../docs/reference/stock-assessment.md#opportunity-report)に分け、今回の作業用DBに入れない。`market` が対象市場で、予行の `items` の件数と各 `assessment_id` が今回保存した対象市場の全評価と一致することを確かめる。主要な原典に公開用の恒久URLがある場合は、予行の `evidence[].public_url` に残っていることも確かめる。

**正本に保存する。** `--stage-reviewed` は評価IDで絞らず、指定市場の作業分をすべて非公開の正本に統合する。他の銘柄・株式クラスは正本に残る。既刊の改訂は同じ市場・銘柄・株式クラスを使う。同じ銘柄の別クラスしか正本にない場合は保存前に停止するため、誤記なら原稿を直して再査読し、原典で異なる証券であることを確認した追加登録だけ `--allow-new-share-class 銘柄 クラス`（必要な組だけ、繰り返し指定可）を使う。配信まで行う場合は、先に `command -v gh >/dev/null && [[ -n ${GH_ACTIONS_TOKEN:+set} ]]` でCLIとトークンの有無を確認する（権限は別途確認）。確認した `OPPORTUNITY_DB` と `MARKET` を変えずに保存し、正本のSHAを受け取る。配信する場合は、未作成の私有ファイル `PINNED_SOURCE_FILE` を指定し、保存時に読戻し済みの正本を同時に保持する（正本を変更しない場合も既存の照合済み本文を保持する）。

**保存・起動の直前。** 現行の `main`、対象市場の正本、稼働中・待機中のwriter（旧SHAを含む全実行元）を照合し、writerがあれば待つ。例外は、原稿・独立査読の署名・対象市場を固定済みで、唯一のwriterが現行`main`から起動した `cloud-external-assessment.yml` の一実行であり、実行名ではなく実際の操作が `collect` で、その実行元と呼び出し先の定義からKabumap・Monexの取得と引渡し（同一実行内の既知の `acquire` / `handoff` ジョブ）に限ると確認できた場合。`stage_confirmed_partial` や操作不明は対象外とし、外部評価の処理中のデータは原稿に取り込まない。共通統合・Market/Runsの切替・mainの更新やWeb配備・同市場の別writer・範囲不明の実行があれば待ち、市場別排他・正本SHA・旧行保持・読戻しは省略しない。

```bash
unset SOURCE_SHA
SOURCE_SHA=$(uv run baibai-jobs publish-opportunities --store "$OPPORTUNITY_DB" --market "$MARKET" \
  --stage-reviewed --staged-source-out "${PINNED_SOURCE_FILE:?}")
```

**配信は市場単位。** `SOURCE_SHA` で固定した非公開正本 `opportunities/current/{jp,us}.json` から、指定市場の表示を全件作り直す。正本の `records` のうち `assessment.current_value_per_share` が未算出（`null`）の評価は表示しない。算出値がゼロの評価や、割安度がマイナスの評価は表示する。公開済みかどうかにかかわらず、同じ `SOURCE_SHA` の固定正本で算出済み全件を配信してよいことを確認する。算出済み全件の `review.assessment_sha256` は、受け取った `SOURCE_SHA` に対応する上の私有コピー `PINNED_SOURCE_FILE`（正本を再取得せず利用）から下の例のように抽出し、新規の私有ファイル `EXPECTED_IDS_FILE` に控えてから進む。検証先のAPIや表示用R2ファイルから期待集合を作らない。表示の作り直しは非公開正本を書き換えず、もう一方の市場の配信にも触れない。

```bash
node -e 'const fs = require("node:fs");
try {
  const body = fs.readFileSync(0);
  if (require("node:crypto").createHash("sha256").update(body).digest("hex") !== process.argv[3]) throw Error();
  const {schema_version, market, records} = JSON.parse(body.toString("utf8"));
  if (schema_version !== 1 || market !== process.argv[1] || !records?.length) throw Error();
  const ids = records.filter(r => r.assessment.current_value_per_share !== null)
    .map(({assessment, review}) => typeof assessment.current_value_per_share === "string" ? review.assessment_sha256 : null);
  if (ids.some(id => typeof id !== "string" || !/^[0-9a-f]{64}$/.test(id)) || new Set(ids).size !== ids.length) throw Error();
  fs.writeFileSync(process.argv[2], JSON.stringify(ids) + "\n", {flag: "wx", mode: 0o600});
} catch { console.error("固定正本から期待IDを作成できません"); process.exitCode = 1; }' -- "${MARKET:?}" "${EXPECTED_IDS_FILE:?}" "${SOURCE_SHA:?}" < "${PINNED_SOURCE_FILE:?}"
```

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-opportunities.yml --ref main -f market="$MARKET" -f source_sha256="${SOURCE_SHA:?}"
```

**配信を確認する。** 起動応答で返った実行URLを、起動に指定した市場・`SOURCE_SHA` と一緒に控えてその実行だけを確認し、応答が不明でも依頼を再送しない。成功した `Publish the reviewed market and verify the serving readback` ステップが標準出力に返す生成IDを `VIEW_GENERATION` に使う（入力 `SOURCE_SHA256` ではない）。非公開正本の `SOURCE_SHA` や検証先のAPIから得た値は使わない。[閲覧用の `VIEW_PASSWORD`](#web-authentication) を環境に読み込み、更新した市場の[配信検証CLI](scripts/verify-opportunity-release.mjs)を実行する。同じ `SOURCE_SHA` で配信前に控えた `EXPECTED_IDS_FILE` をそのまま使う。

```bash
(umask 077; set -o noclobber; node jobs/scripts/verify-opportunity-release.mjs "$MARKET" "$VIEW_GENERATION" "$ASSESSMENT_ID" \
  --expected-ids-file "$EXPECTED_IDS_FILE" > "${VERIFICATION_RECEIPT:?}")
```

CLIは認証済みAPIの本文から `generation` を再計算し、指定の評価IDが含まれることと、全評価IDが期待集合と一致することを確かめる。ファイル指定を省くと指定IDの存在のみを確かめる。公開時刻は `generation` の計算に含まれず、公開中の `generation` と同じなら配信ファイルを書き換えないため、再実行しても公開時刻は変わらない。成功時の受領記録には配信本文の `collection_published_at` とAPI全照合後の実確認時刻 `verified_at`、期待集合を指定した場合はその整列済みJSON配列の `expected_ids_sha256` が含まれる。

**配信受入を完了する。** 実際の評価の有用性を後から比較するため、上の全件照合が成功したら通常の配信受入の一部として必ず同じ認証済み受領・固定正本・期待ID集合を [配信検証の記録](src/baibai_jobs/publication/opportunities.py) に渡す。受領は成功した検証CLIの標準出力をそのまま保存したものを使い、手で作成・時刻修正しない。最初の実配信受入では末尾の `--previous-body-sha256 ...` の代わりに `--baseline` を一度だけ使い、以後は同市場の直前の保存済み記録が返した `body_sha256` を使う。既刊をこのためだけに再配信しない。

```bash
uv run --offline --no-sync baibai-jobs publish-opportunities --record-verification \
  --market "$MARKET" --source-file "$PINNED_SOURCE_FILE" --source-sha256 "$SOURCE_SHA" \
  --expected-ids-file "$EXPECTED_IDS_FILE" --verification-receipt "$VERIFICATION_RECEIPT" \
  --previous-body-sha256 "${PREVIOUS_VERIFIED_BODY_SHA:?}"
```

入力から同じ配信本文・評価ID集合を再構成して照合し、非公開の `opportunities/verified-editions/<market>/<body_sha256>.json` に一件だけ記録する。全表示対象（価値0を含む）の署名済み原稿を、その版の実確認時点で比較できるよう初回のみ全件保持する。次回以降は同じ評価IDでも査読が異なれば原稿全体のハッシュで区別し、変更分だけ保持する。変更のない原稿は元記録を直接参照する。表示対象外の原稿は含めず、元の固定正本全体を復元できるとはみなさない。記録を繰り返しても同じ配信本文の先の確認時刻は置き換えない。成功時の `witness_sha256` と `body_sha256` を受入結果に控える。価格比較には確認できた実時刻より後の立会を使い、過去の初回公開時刻、約定、将来の成績を推定しない。原稿公開やAPI確認が成功して記録だけ失敗した場合は「配信確認済み・記録未完了」と区別し、配信はやり直さず、同じ固定正本・期待ID・元の成功受領で記録だけ再開する。先行記録を確認できない間は元の私有入力を保持し、過去の確認時計を現在値から補わない。

**公開受入**：固定した正本の算出済み評価が0件の場合だけ、上のコマンドの `"$ASSESSMENT_ID"` を `--empty` に替え、空のJSON配列 `[]` を渡す。未公開（404）や読取失敗は公開済み0件と区別する。空の配信や合成例は実銘柄の受入には使えない。

- **市場全体**：R2では配信用の `baibai-serving`（正本用の `baibai-stores` ではない）から、対象市場分の `opportunities/{jp,us}.json` だけを直接読む。公開時刻を含む認証済み `/api/opportunities/{jp,us}` の本文は、配信検証CLIが返す `body_sha256` と、別に取得したR2ファイルのSHA-256を照合し、APIを読み直さない。期待集合をCLIに渡さなかった場合は、このR2ファイルの全評価IDを別途固定正本と照合する。表示用のデータを正本に書き戻さない。
- **更新した銘柄**：次の内容を査読済み原稿と照合する。[画面表示](../web/README.md#表示の意味)の確認とは分ける。
  - 銘柄コード・ティッカー、株式クラス、通貨、基準価格と現地立会日、評価期間。社名と業種は原稿に記載がなければ省略する。米国の業種は図柄ではなくSICコードと原分類名で確かめる。
  - 推定一株価値、結論、最も強い反証、見直し条件、七モデルの強弱と信頼度。金額を見積もれない上振れ・下振れも、原稿にある成立条件が残っているかを確かめる。
  - 各シナリオの一株損益は期末価値と分配、基準価格から符号と金額を確かめる。未評価を中立、未算出をゼロで埋めない。

**失敗時**：正本のSHAが返らないだけでは、未保存とはみなさない。私有コピーへの出力に失敗した場合も保存済みの可能性があるため、正本を保存し直さず、確認済みの正本を使って続ける。事前に控えたETagがあればR2のHEADで版の変化だけを確かめ、正本の版と配信対象が確認できるまで配信しない。正本の保存後に配信だけが失敗したら、保存し直さず、上の配信コマンドで現行の `main` から対象市場だけを同じ `SOURCE_SHA` で新規起動する（元のActions実行は再実行しない）。別の評価で正本が進んでいれば、対象の評価と他銘柄が残ることを確かめ、上の「配信は市場単位」に従い、未配信分も含め全件を配信してよいと確認した版だけを使う。APIの本文が正しく画面だけに問題があれば、現行の入口を直して[Webを配備](#web-serving)する。評価の再公開や台帳の変更は不要。

### ETFの査読済み評価を独立配信する

インド・インドネシアへのETF投資は個社株の評価とは別に、取引所・上場通貨・対象指数・構造・費用・正規価格と楽天証券での取扱確認を根拠にする。GDP成長をETF収益率に置き換えず、基準価額と市場価格、指数と分配、通貨換算と費用を分ける。取扱・価格が未確認でも調査結果は残せるが、購入を支持する根拠にはしない。

[ETF評価の形式](../engine/src/baibai_engine/opportunities/funds.py)に従い、対象全件を固定した査読済み `FundArtifact` JSONをGit外の私有ファイルに用意する。独立査読が一致した全件だけを運用担当が現行 `main` で配信する。

```bash
set +x; umask 077
FUND_ARTIFACT_SHA=$(sha256sum < "$PRIVATE_FUND_ARTIFACT" | cut -d ' ' -f 1)
uv run --offline --no-sync baibai-jobs publish-funds \
  --artifact "$PRIVATE_FUND_ARTIFACT" --artifact-sha256 "$FUND_ARTIFACT_SHA" \
  --expected-current-wire-sha256 "$EXPECTED_FUND_WIRE_SHA" --receipt-dir "$PRIVATE_FUND_RECEIPT"
```

初回は配信物が未作成と確認して `EXPECTED_FUND_WIRE_SHA=absent` とし、次回は認証済み直前の本文全体のSHAを指定する。固定した正本を `baibai-stores/funds/artifacts/<artifact_generation>.json` に一度だけ保存し、ETagを条件に `baibai-serving/opportunities/etf.json` を置き換える。同じ正本・配信内容では書込みや公開時刻更新をしない。私有の新規receiptに正本と配信本文のSHAを残し、認証済み `/api/opportunities/etf` の本文と照合して受入する。未配信・失敗を空の表示で置き換えず、日米株、世界、戦略、App、日次の再公開を起動しない。実行不明なら読戻しを照合し、同じPUTを繰り返さない。

<a id="machine-publication"></a>
## 共通公開とmachineの復旧

Machineの正本は `lake/pointers/market/current.json` が指す一件のLake releaseと一組のMarket/Runs。同じ `model-integration` の日次writerだけがその組を更新する。固定Lakeのimmutable graphと、SQLiteの整合・origin・Generation/Selectionを照合した両DBを、再利用しない `machine/payloads/<UUID>/` に準備する。転送前の両DBのSHA-256とMD5、転送応答、HEADのETag・長さを照合する。lease内で取得時のポインタETagを条件に一回だけ切り替え、**ポインタ本文**を読み戻してから、そこに記録した前組UUIDの転送ファイル二件だけを除く。通常の日次writerは両DBを再GETしない。公開後の個別調査では同じ固定pairの両DBの実バイトを確認する。固定 `.bak` は作らず、旧Lake・原本は触らない。Lakeだけを現行へ切り替えるwriterは持たず、保存済みの旧Lake-only releaseは固定参照として読める。

新しいRunsの日本株には、そのreleaseのGenerationと現行政策のSelectionだけを入れる。日次の直前版は、固定releaseのGenerationと実際に保存された一つのSelection識別子を入力系譜として読む。政策変更前の候補本文を現行の探索には使わず、現行政策のSelectionを生成・公開する。遅着入力でも識別子が現行政策と異なれば既存世代を維持しない。米国株は[新規採用または前回分の維持](#米国株の日次入力)を別に判定する。直前のRunsは財務比較のseedとして読み、旧DBをcloneして新しい組へ持ち越さない。本人の取引・入出金は別正本であり、この切替で変更しない。`model-integration` の `--runs` には他のSQLite利用者を閉じた専用の作業copyを指定する。公開成功後に手元の置換だけ失敗した場合は `local_runs_refreshed=false` となるため、そのcopyを使う前に `pull-machine` で更新する。
保存済みの `storage_predecessor` は保存方式移行前の固定release・Runs・旧Selectionの発行記録である。評価日・評価時刻や判断を更新したことを示さず、新しい通常生成には引き継がない。

[運用者が読む場合](#fixed-release-read)と異なり、日次の `pull-machine --daily-preflight` はleaseと現行契約を確認して取得までを行う。

遅れて起動した共通統合は、元のrun対象日と原本の取得日時・対象日を保ったまま、照合済みRunsの日本株Generation基準日より統合・公開を逆戻りさせない。明示EDINET受入条件が現行より古ければ比較条件を変えず停止する。通常・手動の日次も、現行と同じ基準日の再実行（遅延runを含む）で同じ版の原本・モデル入力・対象期と既存の市場観測を確認でき、未sealの引渡しがないことを統合reportで確認できれば、既存Machineを維持して再生成・再公開を省く（`retained_current=true`）。同日訂正・追加原本・判断に効く時点の変化・未確認入力では通常の生成に進む。既存の公開を新規公開件数として数えず、取得失敗の報告・旧組の後処理・保有表示更新・lease返却は省略しない。生成元の全Git commitはLakeに残し、再利用の判断ではMarket/Runsの生成責務に属するコード・依存関係・実行環境のrecipeを照合する。独立したWeb・文書・試験・銘柄・ETFの評価公開専用域・World配信専用域だけの変更は再生成の理由にしない。Worldは同じ経済原本を読む別の公開であり、共有の取得元定義・観測・市場環境の計算は引き続きrecipeに含める。recipeを持たないか今回の境界変更前のrecipeを持つ既存世代は一度正規の生成で更新する（原本の再取得は不要）。

株式サイトの原本は、固定Lakeの原本objectを削除・再圧縮せず、その受領メタデータの全行を固定Marketへ展開して照合する。固定の受領メタデータ全行を照合し、全旧objectの同じ固定descriptorを保ち、同日・過去月も新規受領だけを追記する。新規objectの公開時の必須読戻し、旧objectの公開先の内容識別・容量確認は維持する。source sealでは新しい正規Machineと原本manifest・受領メタデータ全行の内容識別を照合し、採用した受領の実原本を検証する。未選択の旧本文を毎日読み直して検証する契約ではない。処理済み観測の変更月照合、source markerの確定条件、leaseと回復の境界は従来どおり。

経済L1の後、`hydrate-market-for-daily` はMarket内の同じoriginから展開し、currentを読み直さない。手元で全履歴の日足・立会暦を検証する `pull-portfolio-market` は固定Marketを取得する診断用。表示だけの公開は下記の一回読取を使う。正本の切替と衝突して取得できなければ、別世代の片方を混ぜず現行から取得し直す。

`push-indicators` と `upload-portfolio-views` には `PUBLICATION_LEASE_HANDLE` が必要。App更新とsource固有CASのnative L1はこのleaseの対象外。途中でownerが失効・交代したら次writeを止める。leaseのverifyは延長ではない。

```bash
with_publication_lease() (
  handle="$(mktemp "${TMPDIR:-/tmp}/baibai-publication-lease.XXXXXX.json")"
  rm -f "$handle"
  uv run python -m baibai_jobs.publication.lease acquire --purpose operator --handle "$handle" || return $?
  if PUBLICATION_LEASE_HANDLE="$handle" "$@"; then result=0; else result=$?; fi
  uv run python -m baibai_jobs.publication.lease release --handle "$handle" || return $?
  return "$result"
)
```

関数は処理の失敗後もreleaseを試す。解放失敗ではhandleを保持する。busyならowner/expiry/runを確認し、hard cancel後も元期限までは待つ。Actionsのqueueだけではlocal writerを排除できない。不正leaseは自動修復せず、全active/pending writerがいないと確認した明示復旧時だけexact keyを扱う。prefix削除や世代の書換えで古いwriterを通さない。

原本に基づく修正は隔離copyで先に比較し、承認済みの共通日次へ同梱する。MarketやRunsだけの上書きは行わない。経済だけの承認済み変更は `with_publication_lease jobs/scripts/r2_transfer.sh push-indicators` を使い、L2利用のための再pushは不要。App・経済の手動転送では、条件付きPUTに対するAWS CLIの通常リトライを行わない。応答不明・有効なETagなしでは、成功扱いせず正本を照合する。

保存済み入力によるMachine再生成には原則として[共通日次の `saved-inputs`](#daily)を使う。例外的に手動で `model-integration` を実行する場合も、新規の私有パス `PINNED_LISTING_MASTER` に `uv run python -m baibai_jobs.integration.listing_master_current --output "$PINNED_LISTING_MASTER"` で現行一覧を固定し、`--current-listing-master "$PINNED_LISTING_MASTER"` を渡す。終了値3で一覧を固定できない場合は `--listing-master-unavailable` を代わりに指定する。それ以外の失敗や指定ファイルの読取・形式エラーでは停止し、両方の省略や併用はできない。日本株の `master` がなければ価格が揃っていても候補母集団は独立した財務・価格証拠に限られ（`priced_company_financials`、対象0なら `market_context_only`）、テクニカルは `unavailable` になる。一覧を再取得したり旧一覧で補ったりしない。

### machine公開の結果不明

- 候補と実際のポインタが一致すると確認できるまで、公開成功とはみなさずseal/input/表示を進めない。通信拒否で別経路を使わず、応答不明のPUTを再送しない。旧ポインタが見えても、応答を失ったPUTがまだ到着し得る間は候補を削除しない。
- 現行を確認し、失敗したrunnerの作業copyを正本へ戻さずfresh pullで前進する。旧Machineの除去失敗は、確認済みの公開・seal・表示の成否と分ける。次の日次は同じ現行ポインタが記録した旧2キーの不在を確認するまで、新しいLake・Machineをstageしない。切替前に停止した未公開候補はこの前世代UUIDには含まれない。応答不明の送信が落ち着くまでは、404だけを削除の根拠にしない。Lake graphや原本の一掃は行わない。

日次の通常writerはMarket・ポインタを単一PUTし、上限超のRunsのみ固有キーへmultipartする。条件付き完成と応答不明時の停止、未完partの期限、実転送・独立読戻しは別のmultipart受入。模擬S3や縮小fixtureを実R2の証拠にはしない。

旧版のwriterや移行手順を現行の日次復旧に使わない。

### machine公開後の失敗再開

- machine成功/seal失敗: 元の固定planと完全な `applied.json` を私有の作業copyに保持している場合に限り、元の公開release・market/runsの組と照合してsealから再開する。通常のActionsは両ファイルをrunnerの一時領域にだけ保存し、公開ログでは読戻し計画を省く。runner終了後に元の証拠がなければ、同一attemptのsealは復元できない。既存のstageとmarkerを確認し、通常探索できる未seal分だけを新しい固定planで前向きに適用する。対象を特定できなければ止める。ログや現行値から旧計画を作らず、providerへ再GETしない。

JPXのsealはapplyで固定したbundle原本と、決算予定の全体/規制の対象日を公開releaseから読戻す。未公開applyや異なる本文/投影では成功markerを発行しない。旧applied.jsonに読戻し計画がなければ、元stageを保ってfresh正本へ同じplanを再applyし、通常の生成・公開・読戻しへ進む。現在の値から旧計画を補わない。

### 経済単独公開と失敗再開

[共通日次の経済統合](src/baibai_jobs/integration/economic_sources.py)で、**今回のモデルが読む正本**と**次回の取得に使う入力**を分けて確認する。正本は `indicators.sqlite`。最初の完全検証済み正本の作業コピーに、各受領が触れる系列の原本確認を同じtransactionで行う。更新候補はPUT前に全系列を確認し、条件付きPUT後に全文を読み戻して再確認する。不変なら同じETagで検証したコピーを使う。手動の同じ統合で `--canonical-copy PATH ETAG SHA256` を明示すると、前回の検証済み正本readbackの実bytes（論理的に同一なSQLiteではない）を現在の単一ETag（MD5）・サイズ・指定SHA256と照合して再利用できる。一致しない原本は従来通り固定GETし、lease・全体検証・更新後のreadbackは省かない。`l1_published` は正本の確認までで、受領確定（`l1_sealed`）や全系列の取得を意味しない。

| 同じ実行での結果 | 再開する箇所 |
| --- | --- |
| 正本の公開・読み戻しが不明 | 後段を止め、実際の内容を照合する。未確認のまま受領を確定せず、空DBや旧版を使わない。 |
| 正本更新後、受領確定前に停止 | 新しい作業先で現行正本に同じ未確定の受領を適用する。同じ取得元の後続分を先に確定しない。 |
| 次回の経済取得入力が「発行未確認」 | `inputs_publication_deferred` の `unconfirmed_group` は書込み済みの可能性があり、`not_attempted` は未試行。再送せず、次の共通日次で全グループを照合し、未完・変更分だけを発行する。 |
| 旧入力の整理が未完（`inputs_retirement_pending`） | `verified_successor` は新入力を確認済み。`advance_blocked`（切替を保留）はそのグループだけ前回分を維持する。他のグループは進めてよい。 |

「発行未確認」「切替を保留」は受領確定後の通知で、今回のL2は確認済みの正本で進められる。[次回の取得入力](src/baibai_jobs/acquisition/source_inputs.py)は内容・形式が同じなら再利用する。SQLite版やページ配置で本文SHAが異なる場合も、現行選択を固定して旧本文をSHA照合で読戻し、既存形式・全対象表の型と原値が一致するときだけ旧配信を維持する。記録されたETag・日付は発行時のもので、次の取得日は取得ジョブが決める。 `inputs_updated` / `inputs_reused` は次回の取得入力を新たに発行／再利用したグループを示し、今回の観測値の更新や採用を示さない。取得結果はグループごとの受領と失敗で、モデルが使った値は[同じ世代の共有観測](#shared-observations)で確認する。

[旧入力の整理](src/baibai_jobs/acquisition/economic_input_retirement.py)は日次に任せる。切替前に旧版の実行・待機・手動処理を終え、実行主体のR2 DeleteObject権限を確認する。同じleaseを使える旧版から再実行しない。固定した受領を別の版で補わず、共有中の原本や未公開のstageを手動で消さない。403・429、整合性やleaseの異常を一時的な保留とみなさない。

この統合の正本読戻し・受領確定・全入力確認が済み、取得失敗・回復要求・未確認・整理保留が残らない場合だけ、今回生成した `base.sqlite`・`candidate.sqlite`・`readback.sqlite` の不要な派生コピーを整理する。L2出力と正本読戻しがbyte一致しなければ、現行の正確な読戻しを残す。出力DB・受領原本・計画と結果は削除しない。失敗・未確定のときは作業資料を保ち、整理できない場合も確定済みの公開を失敗に変更せず、再送しない。

同値確認の後に値が変わり、一括公開が中断した場合は、本文を省いた中間の受領が `needs_explicit_recovery` になり得る。元のstage・ハッシュと中断時の読み戻し結果を現行正本・次の入力に照らし、元の時刻や確定記録は変更しない。新規取得の成功は旧受領の採用を証明しない。FREDの確認記録自体が欠けた場合は[再確認の手順](#経済原本)へ。

## application DB を反映する

Appは台帳と任意の調査記録の保存先で、[査読済みの銘柄評価](#reviewed-opportunities)とは別に扱う。

取得したDBとETag（既定は `stores/.r2-generations/baibai.sqlite.etag`）を同じ組で使う。版は取得した本文と同じ応答から取り、配置前に現正本と異なれば中止する。同じ作業領域に対する `pull-app` が重なった場合、後から来た取得はDB・取得世代を変えずに停止する。別の作業領域やR2側のwriterを止めるロックではない。更新済みの組があれば再pullしない。

1. **取得**: Appをまだ取得していない作業ツリーのルートで `R2_STORES_BUCKET=baibai-stores jobs/scripts/r2_transfer.sh pull-app` を実行する。読み取り鍵で足りる。取得後は `APP_DB="$PWD/stores/application/baibai.sqlite"` とし、各CLIに `--db "$APP_DB"` で渡す。`publish.sh` はこの固定パスを読むため、変数だけを変えても別のDBは反映できない。
2. **作業コピーに記録する**: [本人報告の取引・入出金](../.agents/skills/ledger-record/SKILL.md#確認と反映)、[日本株の途中調査](#company-research)、[明示依頼の市場判断](../.agents/skills/market-context-assessment/SKILL.md)は、それぞれの手順で保存し、同じDBから対象を読み戻す。
   公開前に確認だけ行う場合は `jobs/scripts/publish.sh --bucket baibai-stores --app-only --check` を使う。取得時のETagと現行のR2世代を照合し、作業コピーのスナップショットと台帳を検査する。R2への書込みやWeb更新の起動は行わない。
3. **本番反映**: 対象の作業コピーと取得時のETagを使い、`GH_TOKEN="${GH_ACTIONS_TOKEN:?}" jobs/scripts/publish.sh --bucket baibai-stores --app-only` を実行する。競合時は未反映の変更を保ち、最新の正本に適用し直す。結果が不明なら正本を読み戻し、同じ変更を重ねない。

Appの反映と資産状況の表示更新は別。Appの反映だけが成功したときは、Appを再送せず[表示生成](#web-serving)を再開する。

過去の提案・旧銘柄評価・作業管理等を現用Appから外した際の完全な原本は、私有R2の `app-archive/v31/<元本文SHA-256>.sqlite.gz` と本人所有の永続私有領域に同じ圧縮本文で保存した。元本文・圧縮本文のSHA、R2保存世代と現用表の受入結果は [切替実施記録](https://github.com/koumatsumoto/baibai-loop/issues/3926#issuecomment-8090461557) に残す。台帳の旧提案識別子はこの履歴原本への参照で、通常処理はarchiveを取得・更新しない。現行の割安評価は[査読済みの銘柄評価](#reviewed-opportunities)に一本化されている。

<a id="inspect-local-application-db"></a>
### ローカルの application DB を確認する

出所と時点を確認できるローカルcheckpointは、反映用のDBや取得ETagと分け、現行storeを置かない隔離checkoutのルートで読み取りだけ行う。確認するcheckpointのパスを `LOCAL_CHECKPOINT` に指定する。

```bash
test -f "${LOCAL_CHECKPOINT:?隔離したローカルcheckpointを指定}" || exit 1
uv run baibai-engine db info --db "$LOCAL_CHECKPOINT"
uv run baibai-engine portfolio ledger --db "$LOCAL_CHECKPOINT"
```

schemaが合わない・台帳を読めない場合に初期化や変換はしない。台帳表示は現在の正本や当時の時価を証明しない。旧checkpointで反映用Appを置換せず、現行の取得ETagを流用して再公開しない。訂正が必要なら、最新の正本に対して正規の手順で該当する事実だけを反映する。

<a id="sources"></a>
## source取得と再開

取得はproviderごとに独立し、共通日次から待ち合わせない。時刻はJSTの起動枠で、完了時刻ではない。

| 取得の入口 | 起動枠・受け渡し |
| --- | --- |
| [市場取得](../.github/workflows/cloud-market-sources.yml) | 16:43 市場・一覧、17:43 EDINET指標、18:13 財務（J-Quants財務は平日のみ）。[J-Quants](#jquants-native-operations)と[EDINET](#edinet-list-native-l1)はsource固有L1を確定し、[JPX原本packet](#jpx-pdf)は統合で投影する。 |
| [経済取得](../.github/workflows/cloud-economic-sources-current.yml) | 毎日16:43。group別に部分受領をstageし、共通日次の先頭で[経済正本を別途公開](#経済単独公開と失敗再開)する。 |
| [数値の外部評価](../.github/workflows/cloud-external-assessment.yml) | 19:13、23:13、翌07:13を同じサイクルとし、固定planで確認済みの集合（ready）を通常統合で採用する。 |
| [記事](#article-acquisition) | 必要時の調査だけ。新規の定期・手動一括取得や日次統合はなく、固定済みの出典は別経路で読む。 |

取得時には全market/applicationをhydrateしない。同source/groupのqueueと共有quotaを守り、L2不足だけで再GETしない。[経済のsource input](#経済単独公開と失敗再開)は経済統合から発行し、元bindingで再開する。計画材料が欠けたときは空seedや全DB取得で代用しない。形式変更時は対応readerを先行させ、非対応writerをdrainする。

取得の通知はジョブ成否とprivate stageの実受領を分ける。native L1を直接処理する場合はstage対象外で、未実行・取消・不明を受領成功に数えない。取得成功は正本採用・取得範囲全体の完了の証明ではない。

破損handoffは当該sourceの失敗として他を進める。経済等の正本やR2全体の障害では止まる。`needs_explicit_recovery`は元ID/hash/時計/markerを保った限定回復とし、正常nullや遅着を一律全期間取得で埋めない。

<a id="rakuten-us-universe-intake"></a>
### 旧楽天CSVの限定照合

現行の米国株対象は[Alpaca Assets](#米国株の日次入力)。楽天の全件調査やNasdaqの上場CSVとの照合は日次の条件ではない。既存の私有CSVを照合する場合だけ [照合CLIの入力契約](src/baibai_jobs/acquisition/rakuten_universe_check.py)を参照し、新しい旧方式の銘柄一覧は作らない。照合結果を現行銘柄の採用・注文可否の根拠にしない。日足・テクニカルの新規取得にはAlpaca Assetsの現行一覧だけを使い、旧楽天一覧を価格処理に使うのは取得時に保存したpacketの再読だけとする。

<a id="economic-acquisition"></a>
### 経済原本

[経済取得](../.github/workflows/cloud-economic-sources-current.yml)は休場日もグループ別に実行する。全体が失敗でも一部の受領が保存されることがある。[共通日次](#経済単独公開と失敗再開)の経済原本の確認で `completed_with_source_gaps` が出たら、統合は済んでいる。`source_gaps` で取得失敗と履歴の不足を分ける。

カタログの `acquisition: on_demand` は日次グループ・次回取得入力に加えず、L2・選抜・評価・Webにも自動採用しない。調査の判断を左右する系列は、保存済み実値の対象期（明示null・空日とは区別する）、公表版、実受領・再確認時刻と最新の公式公表を照合する。新たな必要版を確認し取得元にも反映済みなら、対象sourceだけを名指し取得し、同時に必要なsourceは下記の[隔離DBとcanonical統合](#economic-first-history)の既存手順でまとめる。反映・受領が未確認なら使用した版と時点を示して最新値と呼ばず、過去の指定日を現在版で復元しない。

16:43は実行予定であって取得完了時刻ではない。予定を過ぎても経済取得の実行履歴に当日分がなければ「未作成」とし、公開元の欠測や取得失敗とみなさない。特定のFRED系列だけを手動起動しても、後から通常枠が始まれば同じ系列を再照会する。グループの排他は同時実行を防ぐもので、二回目のGETを省くものではない。受入の証拠を作るだけの二重起動はせず、実行後に対象系列の受領、その後に経済正本への採用を確かめる。

**必要な取得元だけを再実行する。** [取得結果](src/baibai_jobs/integration/economic_handoff.py)の `group` を `ECONOMIC_GROUP`、`sources[].source_id` を `SOURCE_ID` に指定する。`provider` や通知の `economic-` 付き名称を転記しない（例：`boj-bank-lending-yoy` のグループは `boj_timeseries` ではなく `boj`）。`blocked_by_source_id` がある行は先行する失敗で未試行。拒否・制限中は再送しない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-economic-sources-current.yml --ref main \
  -f "group=${ECONOMIC_GROUP:?}" -f "source_id=${SOURCE_ID:?}"
```

グループ一覧は `uv run baibai-jobs acquire-economic groups`。世界経済の明示手動取得・固定原本packetの統合は[世界経済の観測契約](../docs/reference/world-economy.md#world-source-handoff)を参照し、通常の日次群には含めない。手動取得は指定しなければ実行作成日の日本日付が基準。過去の日付を照会できる取得元に限り、必要なら `-f asof=YYYY-MM-DD` を加える。手元の作業用DBで全履歴が必要な場合だけ `uv run baibai-jobs acquire-economic refresh "${SOURCE_ID:?}" --all-history --end "${END_DATE:?}" --db "${LOCAL_INDICATORS_COPY:?}"` を使う。

<a id="economic-first-history"></a>
**新規sourceの初回履歴を手動で採用する場合は、正本を事前にpullしない。** 既存の `stores/market_context/indicators.sqlite` がない隔離checkoutで、`PRIVATE_SOURCE_DB` を同じディレクトリの別名・未作成のファイルに指定し、上記の `refresh` の `--db` に渡す。今回の対象source IDを実行前に照合し、新規sourceだけを一度取得し、終了0、受領source ID・件数・期間が目的に合うことを確認してから次を実行する。失敗時は受領DBを保ち、pushしない。

```bash
LOCAL_INDICATORS_COPY="$PWD/stores/market_context/indicators.sqlite"
test ! -e "$LOCAL_INDICATORS_COPY" && test ! -L "$LOCAL_INDICATORS_COPY" &&
  mv -T -n -- "${PRIVATE_SOURCE_DB:?}" "$LOCAL_INDICATORS_COPY" &&
  test ! -e "$PRIVATE_SOURCE_DB" &&
  with_publication_lease jobs/scripts/r2_transfer.sh push-indicators
```

既存のpushがlease下の現行正本を取得・統合するので、新規sourceだけの作業DBで正本を置換せず、他sourceの受領・確認時計も保つ。pushが失敗しても作業DBを取り直さず、[公開結果と再開手順](#経済単独公開と失敗再開)を確認する。既存sourceで過去の受領を使う確認・回復には通常の `pull-indicators` を使う。
直前の実際の正本GET本文を閉じた私有ファイルに保持している場合に限り、同じGETのETagと受領本文のSHA-256を指定して `with_publication_lease jobs/scripts/r2_transfer.sh push-indicators --canonical-copy "$PINNED_CANONICAL" "$PRIOR_GET_ETAG" "$PRIOR_GET_SHA256"` で再読を省ける。lease内の現行HEADとETagが一致する32桁16進版について、別の私有作業コピーの長さ・MD5・指定SHAを照合する。未一致・不透明/multipart版・コピー不能なら従来どおり現行版を条件付きGETする。失敗した取得や変更後の作業DBをGET本文として扱わず、明示指定がない場合は従来経路。正本との照合・統合・条件付きPUT・本番読戻しは変えない。

同時に必要な複数の新規sourceは、同じ期間指定で取得できるなら上の `refresh` にsource IDを並べて同じ未作成DBへ取得し、sourceごとの成功・受領を確認して一回のpushにまとめる。既に別々のsource-only DBが揃っている場合は、対象source IDが重ならないことを確かめ、作業copyへ既存の [`merge_stores(source, target)`](src/baibai_jobs/integration/native_source_merge.py) で原本・run・確認を統合する。全表が各入力の行の和と一致することを確かめ、元DBを保ったまま上の通常pushを一度だけ行い、各sourceの受領を読み戻す。現行正本に対する `reconcile_stores` はpush担当に任せ、事前統合には使わない。必要なsourceが揃っていない場合も、別の成功済み受領の採用を一律遅らせない。

手動FRED取得の採用を共通日次より先に必要とする場合、取得実行の固定受領結果にある `stage_id` と `manifest_sha256` の組を指定する。全経済受領の事前一覧は不要。通常の共有leaseを使い、処理先と出力DBは新しい私有パスにする。

```bash
integrate_selected_fred() {
  uv run --offline --no-sync python -m baibai_jobs.integration.economic_sources \
    --asof "${ASOF:?}" --directory "${PRIVATE_INTEGRATION_DIR:?}" \
    --db "${PRIVATE_ECONOMIC_DB:?}" --lease-handle "$PUBLICATION_LEASE_HANDLE" \
    --fred-handoff "${FRED_STAGE_ID:?}" "${FRED_MANIFEST_SHA256:?}"
}
with_publication_lease integrate_selected_fred
```

現行FRED受領だけから元の採用順を確かめ、指定した組が先頭の有効な未確定受領でなければ正本を取得する前に止まる。先行・順序不明・遅着・別版・確定済みを飛ばして適用しない。後続FREDと他グループの受領は通常処理に残す。正本と受領確定、全グループの次回入力は[通常の経済単独公開](#経済単独公開と失敗再開)と同じ手順で確認する。L2・銘柄評価は更新しない。

H.15は[FRBのXML](https://www.federalreserve.gov/releases/h15/)を1回取得し、必要な観測日だけ保存する。旧CSVは当時の出典で読み、空・HTML・拒否を別経路で埋めない。

取得窓と確認はsource別[policy](../engine/src/baibai_engine/data_collection/acquisition/policy.py)に従い、欠落を空seedで埋めず一律の短期窓へ狭めない。FRED全CSVとBOJ四半期APIは窓を狭めても通信は減らない。窓外の返却も保存し、日付の穴ごとに同じ応答を取り直さない。FREDの有効な完全CSVから消えた既知日は、元の受領を残して現行値を欠測とする。BOJ四半期で未返却の期は保存済みの行と受領時刻を保ち、明示 `null` と区別する。提供元の撤回や全履歴の充足は断定しない。期間指定できる取得元の `history_recovery_required` は別の有限期間または全履歴で回復する。

FRED成功時のL1は従来のnative行とし、同値は原本を複写せず実確認時計を進め、本文変更・公表時計と分ける。完全応答の期間集合/hashを保ち、headerだけ/短い行を成功としない。GET後のdecode/CSV解析失敗でnative行を作れない場合だけ、requestsのresponse entity bodyを既存economic_source_documentsへ保全し、runは失敗のままにする。HTTP header/圧縮wireや成功応答全文のarchiveではなく、旧原文/時計も復元しない。確認欠落/遅着で通常pushを拒否されたときだけ、fresh正本を基点に実GETする。

```bash
with_publication_lease jobs/scripts/r2_transfer.sh push-indicators --recheck-source "${FRED_SOURCE_ID:?}"
```

失敗時は両copyを保つ。このrecheckを他sourceへ広げず、現値/完全応答/実確認/保持原本から過去の採用順を作らない。他のrecord sourceの確認は取得range内だけの証拠で、source全体の置換や明示nullを証明しない。旧rawの実時計を使い、捨てた時計をrun終了時刻で補わない。

同値確認欠落は[local診断](../tools/diagnostics/inspect_economic_confirmation_gaps.py)で調べる。閉じたcurrent-schema canonicalと、統合済みを含む明示stageのhandoff.json/receipts.sqlite/取得済みmarkerを私有copyへ固定する。認可済み環境で有限取得し、canonical SHA/ETag・manifest/receipt・markerの元identity/時計/statusを照合する。無制限prefix走査・旧schema移行・失敗copy上書きをせず、marker未供給だけで未統合と決めない。

```bash
uv run python -m tools.diagnostics.inspect_economic_confirmation_gaps \
  --canonical "${LOCAL_CANONICAL:?}" --canonical-sha256 "${FIXED_SHA256:?}" \
  --stage "${STAGE_ID:?}" "${MANIFEST_SHA256:?}" "${LOCAL_PACKET_DIRECTORY:?}" \
  --source-id nikkei-pbr --start "${OBSERVED_DATE:?}" --end "${OBSERVED_DATE:?}" \
  --received-since "${RECEIVED_AT_WITH_ZONE:?}" --received-until "${CUTOFF_WITH_ZONE:?}"
```

stage指定は必要分を繰り返す。終了0は固定copyの診断完了だけで、全stage網羅・remote headの現在性・保存済みL2への影響や回復を証明しない。canonicalのfetched_atは確認時計がなければ既知の下限にすぎない。欠落を空応答へ変えず、同時計衝突は要確認とする。

回復時だけcanonical確認時計以降〜固定cutoffのstage欠落/後続受領を人が調べる。原本が揃い一意なら再GETせず既存accept_rechecks/merge/verifyで別copyを準備する。不足時の限定再取得は現在の実確認であり、過去時計の復元や衝突解消の証明ではない。実公開は対応code、lease/CAS・全bytes読戻し・input再発行を別に確認し、元stage/marker・保存L2/L3を変えない。

current-onlyは実取得日を使い、他handoffの日付は動かさない。松井の過去asofを現在pageで埋めず、optionsの古い訂正は明示期間で取得する。

BLSの[アジア発米国向け航空貨物運賃指数](https://fred.stlouisfed.org/series/IC1312)（`fred-ic1312`、月次・季調なし・2000年=100）は明示取得専用の研究L1。[原定義](https://www.bls.gov/mxp/publications/factsheets/air-freight-facts.htm)上、米国到着方向の空港間取引運賃（燃油等の料金調整を含む）で、海上運賃・輸送量・個社支払額ではない。[2026年12月17日公表表](https://www.bls.gov/news.release/archives/ximpim_12172026.htm)の11月は236.6、前年同月比+29.6%。公表後3か月は改定され得る。[2025年10月の公表欠落](https://www.bls.gov/mxp/notices/2026/availability-of-oct-2025-mxpi-in-bls-database.htm)は補完せず、その月を分母とする前年比も算出しない。BLS via FREDを出典明記（[BLS利用条件](https://www.bls.gov/opub/copyright-information.htm)・[FRED利用条件](https://fred.stlouisfed.org/legal/terms/)）。既存全CSV応答・明示欠測・受領時計を保持し、固定DBから `acquire-economic read fred-ic1312 --start ... --end ... --fetched-at ... --db ...` で必要版の原値を読む。新たな必要公表版だけを名指し取得。運賃・燃料・取扱量と個社の実販売/仕入単価・転嫁を別途照合し、通常FRED計画・指標registry・選抜・評価に自動採用しない。

NY連銀の[担保付き翌日物調達金利（SOFR）](https://fred.stlouisfed.org/series/SOFR)（`fred-sofr`、日次・季調なし・年率%）は明示取得専用の研究用L1。米国債担保repo市場の取引量加重中央値で、FF実効金利・銀行Prime、Term SOFR・複利平均・企業の実適用金利を代用しない。[公表と訂正](https://www.newyorkfed.org/markets/reference-rates/additional-information-about-reference-rates)は取引日の翌営業日おおむね8:00 ET、一定条件の同日14:30頃に訂正され得る。FREDの観測日は取引日であり、初回公表時刻や保存受領は別。休場等の明示欠測は0や補間で埋めず、契約の基準、改定日、floor、spread、ヘッジと元本を原典で照合する。[初回履歴](#economic-first-history)は `refresh fred-sofr --start 2018-04-03 --end ...`。FREDの収録始期から全CSV応答を一度受領し、既存の欠測・原本・改定・確認時計の保持契約を使う。NY連銀直接公表の別系列や旧履歴とは接続しない。実値の提示ではNY連銀とFREDを出典とし、[NY連銀 Terms of UseのReference Rates節](https://www.newyorkfed.org/privacy/termsofuse)指定の告知を添える。通常FRED計画・L2・選抜・割安評価に自動採用しない。

FRBの米国30日非金融CP市場金利（[AA](https://fred.stlouisfed.org/series/RIFSPPNAAD30NB) `fred-rifsppnaad30nb`、[A2/P2](https://fred.stlouisfed.org/series/RIFSPPNA2P2D30NB) `fred-rifsppna2p2d30nb`、日次・季調なし・年率割引利回り%）は同じCommercial Paper公表系統の明示取得専用の研究L1。[算出定義](https://www.federalreserve.gov/releases/cp/about.htm)は発行側の実取引から額面加重で満期別金利を統計推定し、格付け・業種・満期を限定する。[FRB Q&A](https://www.federalreserve.gov/releases/cp/cp_technical_qa.htm)の割引利回りであり、銀行のSOFR連動金利や個社のCP実適用利率、長期社債の信用スプレッド・投資利回りではない。同じ日の両区分の数値がそろう場合のみ格付け層間差を参照し、[公表表](https://www.federalreserve.gov/releases/cp/)の取引データ不足（`n.a.`、FRED明示空欄等）は休場や市場閉鎖、0と断定せず、前日補間しない。一般に取引日の翌営業日おおむね13:00 ET公表、観測日・公表版・実受領は別である。個社のCP借換の判断は発行条件、近い満期、買手の引受状況、代替融資枠と財務制限を確認し、CPを裏付ける同じ回転枠を二重に足さない。[初回履歴](#economic-first-history)は各sourceを `refresh <source ID> --start 1997-01-02 --end ...` で個別に明示取得。同じ原典をH.15の別名（DCPN30）で重複登録せず、現在版を当時の公表値に読み替えない。値の提示はFRB（DTCC提供資料を基に算出）とFREDを出典にする。通常FRED計画・L2・選抜・割安評価へ自動採用しない。

同じFRB公表の[AA](https://fred.stlouisfed.org/series/NONFIN2140AAAMT)・[A2/P2](https://fred.stlouisfed.org/series/NONFIN2140A2P2AMT)非金融CPの21〜40日満期の新規販売額（`fred-nonfin2140aaamt` / `fred-nonfin2140a2p2amt`、日次・季調なし・百万米ドル）も、既存30日金利の取引量側を調べる明示取得専用の研究L1。[原表](https://www.federalreserve.gov/releases/cp/volumestats.htm)は金利計算対象区分の投資家への新規販売を満期帯別に集計し、流通取引・レポ等を除く。2026年12月24日AAの21〜40日発行額0、A2/P2 164（AA全満期は2,582）、AA30日金利は欠測、12月25日の両額は欠測。額の明示0・休場等の空欄・金利の取引不足を区別し、前日値で補わない。金利の30日点は推定値、額は21〜40日の別集計であり、当日の元本残高・純資金調達、他満期、個社の発行量・借換成否や格付けを代用しない。2008年9月の悪化期のように市場金利と実発行額を同じ区分で比較して、借換の仮説を個社の満期・代替枠と照合する。単日の0や発行額減を全市場閉鎖、増を資金繰り改善と断定しない。[初回履歴](#economic-first-history)は `refresh fred-nonfin2140aaamt fred-nonfin2140a2p2amt --start 2001-01-02 --end ... --db ...` を隔離DBに一度実行し、原観測行・公表版・実受領時計を保つ。値の提示にはFRB（DTCC提供資料を基に算出）とFREDを明記。通常取得計画・L2・選抜・割安評価へ自動採用しない。

FRB H.8の[非預金金融機関向け銀行貸出残高](https://fred.stlouisfed.org/series/LNFACBW027SBOG)（`fred-lnfacbw027sbog`、週次・季調済・10億ドル）は既存FRED取得に含める研究用L1。2025年以降の[報告区分変更](https://www.federalreserve.gov/releases/h8/h8notes.htm)を跨ぐ比較に注意する。非銀行全般への銀行貸出であり、私募融資の満期・償還・損失ではない。研究時は固定した経済DBの同source IDから採用済みnative行を読む。L2の指標registry・選抜・割安評価には追加しない。

FRBの[米国商業銀行・商業用不動産貸出の延滞率](https://fred.stlouisfed.org/series/DRCRELEXFACBS)（`fred-drcrelexfacbs`、四半期末残高比・季調済%）は明示取得専用の研究L1。[定義と集計方法](https://www.federalreserve.gov/releases/chargeoff/about.htm)上、米国内店舗の農地を除く商業用不動産貸出（建設・土地開発、集合住宅、非農業・非住宅不動産）の30日以上延滞している利息計上中の貸出または利息非計上貸出の残高比である。オフィス専用・全借り手・私募融資の延滞や実現損失ではなく、分母や償却・集計範囲変更でも動く。貸出態度調査や信用スプレッドとは別の実績の観測で、公表にも遅れがある。[公表表](https://www.federalreserve.gov/releases/chargeoff/delallsa.htm)の2026年第3四半期は1.48%（第2四半期1.52%、前年同期1.57%）。借換・信用損失の感応は個社の実残高と契約・引当等で確認し、この比率を個社に直代入しない。[初回履歴](#economic-first-history)は `refresh fred-drcrelexfacbs --start 1991-01-01 --end ...` で新規隔離DBに一度だけ実行する。[FRED表](https://fred.stlouisfed.org/data/DRCRELEXFACBS)の原座標は暦四半期初日だが期末の観測であり、初回利用可能日や保存受領時刻ではない。既存の全CSV応答・訂正・欠測・確認時計の保持契約を使い、次の公表版・訂正時に必要な場合のみ名指し取得する。通常FRED計画・L2・選抜・割安評価には自動採用しない。

FRBの[非農業・非住宅不動産担保貸出のSLOOS基準厳格化純割合](https://fred.stlouisfed.org/series/SUBLPDRCSN)（`fred-sublpdrcsn`、四半期・季調なし、回答割合差の公表単位%）は商業用不動産の借換条件を調べる明示取得専用の研究L1。[2026年10月調査の原表Q8](https://www.federalreserve.gov/data/sloos/sloos-202610-table-1.htm)では該当融資を扱う国内銀行57行のうち7行厳格化・2行緩和で純割合+8.8（[7月調査](https://www.federalreserve.gov/data/sloos/sloos-202607.htm)−11.3）。各調査の直前3か月のおおむねの変化で、現在の基準水準・貸出残高や金利、個社の申込承認率、全CRE／建設・土地開発／集合住宅の貸出態度ではない。商業銀行CRE貸出延滞率やC&I貸出態度とは別の母集団・観測であり、非住宅物件の売買・賃貸・借換を行う会社の契約条件と照合する。FRED 2026年10月1日行は10月調査の観測座標で、11月2日の公表・実受領時刻とは別（調査期間は概ね7–9月）。[原表時系列](https://www.federalreserve.gov/data/sloos/sloos-202610-chart-data.htm)の区分別公表始期から `refresh fred-sublpdrcsn --start 2013-10-01 --end ...` を一度行い、以前の全CRE系列・別銀行区分と接続せず、既存の全返却期間・原値・欠測・改定／確認時計を保持する。現在版を過去の公表版とせず、出典FRB/FREDを明記し、通常計画・L2・選抜・評価に自動採用しない。

銀行の信用問題が不動産以外の事業融資にも広がったかは、[米銀の商工業向け貸出（C&I）延滞率](https://fred.stlouisfed.org/series/DRBLACBS)で別に確認する。`fred-drblacbs` は明示取得専用の研究L1で、[FRB公表表](https://www.federalreserve.gov/releases/chargeoff/delallsa.htm)の全商業銀行・C&I列（四半期末の同区分の貸出残高に占める延滞残高、季調済%）。貸出基準の厳格化、償却損、私募融資自体の延滞や個社の借換成功率ではない。[初回履歴](#economic-first-history)は `refresh fred-drblacbs --start 1987-01-01 --end ...`。FRED行の日付は四半期初日だが観測は期末で、公表は[概ね期末の60日後](https://www.federalreserve.gov/releases/chargeoff/about.htm)。現在版の過去値を当時入手できた値と扱わない。

消費信用の負担をみるときは、[米銀のクレジットカード貸出延滞率](https://fred.stlouisfed.org/series/DRCCLACBS)（`fred-drcclacbs`、同じ四半期末残高比・季調済%）も明示取得できる。個人の消費用途のカード貸出残高のうち延滞にある割合で、[2026年12月1日公表版](https://www.federalreserve.gov/releases/chargeoff/delallsa.htm)は第3四半期2.83%（前期2.85%、前年2.98%、2019年第4四半期2.61%）。家計の返済負担率、全世帯の延滞率、カード発行会社の損失率、個社の消費減少率には置き換えない。NY連銀の[信用報告サンプルによる90日以上の新規延滞の年率](https://www.newyorkfed.org/newsevents/news/research/2026/20261110)とも定義が違う。消費関連株では所得層・販促・販売数量・利益率、貸手では個社の延滞・償却・引当を照合する。[初回履歴](#economic-first-history)は `refresh fred-drcclacbs --start 1991-01-01 --end ...`。C&Iと同じ取得・改定時計の扱いで、通常FRED計画・L2・選抜・評価に自動採用しない。

米国の消費者の既存債務負担を見るときは、FRBの[消費債務返済予定額の可処分個人所得比（Consumer DSR）](https://fred.stlouisfed.org/series/CDSP)（`fred-cdsp`、四半期・季調済%）を明示取得できる。[算出定義](https://www.federalreserve.gov/releases/DSR/about.htm)は、信用情報の報告予定返済額から消費債務（学生ローン、自動車ローン、信用枠等。住宅ローンを除く）の総額を推計し、NIPAの同期間の可処分個人所得総額で割る。実返済額・延滞率・貸倒率・借入金利・借入のある個人の平均負担率ではなく、賃貸借や所得層別・個社顧客の負担をこの比率で代用しない。[2026年12月16日公表](https://www.federalreserve.gov/releases/DSR/)第3四半期5.25%は前期5.22%から小幅増、前年同期5.33%や2019年第4四半期5.81%より低い（同じ現在版のFRED原値で比較）。消費関連株では支払負担の背景と実際の販売数量・価格・回収を別々に確認する。2024年第2四半期公表から信用情報ベースの方法へ移行した。[初回履歴](#economic-first-history)は `refresh fred-cdsp --start 2005-01-01 --end ...`、現行方式の2005年第1四半期以降に限り、1980年に始まる旧方式と接続しない。FRED原行の四半期初日は観測座標であり、公表日・実受領時刻ではない。現在版の過去値を当時公表された版とせず、出典FRB/FREDを明記する。通常FRED計画・L2・選抜・割安評価へは自動採用しない。

家計全体の既存住宅ローン負担を切り分けるには、同じFRBの[住宅ローン返済予定額の可処分個人所得比（Mortgage DSR）](https://fred.stlouisfed.org/series/MDSP)（`fred-mdsp`、四半期・季調済%）を明示取得する。上記の[新方式](https://www.federalreserve.gov/releases/DSR/about.htm)では返済予定額に組み込まれた固定資産税・保険のエスクロー支払も含む。分母は家計全体の所得で、住宅ローン保有世帯の平均負担、賃料、実支払額・延滞率・新規借入金利は示さない。[2026年12月16日公表](https://www.federalreserve.gov/releases/DSR/)の同一FRED版の第3四半期5.82%は前期5.76%から小幅増だが2019年第3四半期5.90%より低い。住宅取得・取引の減少と既存家計の支払負担を区別し、異なる受領版のCDSPと合算しない。[初回履歴](#economic-first-history)は未取得時だけ `refresh fred-mdsp --start 2005-01-01 --end ...`、新方式の全返却四半期・受領／確認時計を既存のFRED契約で保持し、公表日や当時の初版と混同しない。FRB/FREDを明記し、通常FRED計画・L2・選抜・評価に自動採用しない。

[FHFAの米国住宅価格指数（Purchase-Only）](https://fred.stlouisfed.org/series/HPIPONM226S)（`fred-hpiponm226s`、月次・季調済・名目・1991年1月=100）は明示取得専用の研究L1。Fannie MaeまたはFreddie Macが取得・証券化する適格な通常住宅ローンのsingle-family住宅売買取引から作る反復売買指数で、住宅着工・許可の戸数、借換時の評価額を含むAll-Transactions指数、商業用不動産価格・延滞率や個別物件の価格ではない。[FHFAの2026年12月29日公表](https://www.fhfa.gov/reports/house-price-index/2026/12)では10月441.90（前月比−0.6%、前年同月比+1.5%）、9月改定後444.58。地域差があり、単月下落を全国の不動産暴落・個社の売上や担保評価の確定値としない。[定義と改定](https://www.fhfa.gov/faqs/hpi)に従い、同版の観測月を比較し、月初の観測座標・公表日・実受領時刻を区別する。提供元FREDの観測月と改定版が更新されたことを確認後、[初回履歴](#economic-first-history)で `refresh fred-hpiponm226s --start 1991-01-01 --end ...` を新規隔離DBに一度実行する。12月29日公表のFHFA値と以前のFRED版（11月24日更新、9月444.44）を混ぜず、既存の全CSV応答・欠測・訂正・確認時計の保持契約を使う。通常FRED計画・L2・選抜・割安評価には自動採用しない。

BISの[日本の名目住宅価格指数](https://fred.stlouisfed.org/series/QJPN628BIS)（`fred-qjpn628bis`、四半期・季調なし・2010年=100、BIS系列Q:JP:N:628）は既存FRED取得に含める研究用L1。不動産担保や保有資産の価格下落感応を調べる用途で、取引量・新設着工・個社売上・東京都固有の価格ではない。[原系列の定義](https://www.bis.org/pages/statistics/pp-documentation.pdf#page=7)上、2008年第1四半期までは都市部住宅地の地価、同年第2四半期以降は住宅全体の価格指数であり、変更を跨いで同一対象とみなさない。公表・改定に遅れがあり、2026年12月23日更新版でも2026年第2四半期までなので先行指標にはしない。[国交省の月次指数](https://www.mlit.go.jp/totikensangyo/totikensangyo_tk5_000085.html)とは観測頻度・季調・公表時計が異なる。FREDの全履歴応答を既存の確認・改定の契約で一度受け取り、観測四半期初日の行を初回利用可能時刻とみなさない。出典は国別統計、[BIS住宅価格データベース](https://www.bis.org/statistics/pp.htm)、FREDを明記する。L2・選抜・割安評価へは自動採用しない。

総務省の[世帯消費動向指数（CTIミクロ、総世帯・実質）](https://dashboard.e-stat.go.jp/timeSeriesResult?indicatorCode=0704040300000290000)（`estat-dashboard-cti-household-real-2025`、全国・月次・季調値・2025年=100）も研究用L1。家計調査、家計消費状況調査、家計消費単身モニター調査の合成による一世帯平均の実質支出で、単身世帯も含む。供給側の日銀消費活動指数、世帯数変動を含む総消費動向指数、名目小売売上とは区別する。[2026年10月分（12月8日公表）](https://www.e-stat.go.jp/stat-search/file-download?fileKind=2&statInfId=000040543058#page=1)では季調済実質96.3（前月比+0.6%）、前年比−0.8%は原数値の比較であり、この系列から転記しない。季調値は毎年1月分公表時に遡及改定されるため、更新後は同じ2025年基準全期間を明示的に取得する。2015・2020年基準とは提供コードが異なり、旧基準を接続しない。観測月初は保存受領時刻や初回公表日ではない。L2の指標registry・選抜・割安評価には追加しない。

提供メタの始期は2017年1月（2016年以前は総世帯の月次指数を作成していない）。[新規sourceの初回履歴取得](#economic-first-history)でこの一系列だけ `uv run baibai-jobs acquire-economic refresh estat-dashboard-cti-household-real-2025 --start 2017-01-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"` を実行する。[通常の経済公開owner](#経済単独公開と失敗再開)で統合・読戻し後、変更されたe-Stat計画入力を発行・確認する。初回の直近分との二重取得はしない。

国交省の[住宅着工統計](https://dashboard.e-stat.go.jp/timeSeriesResult?indicatorCode=0802010103000010000)（`estat-dashboard-housing-starts`、全国・新設総戸数・月次原数値、戸）は既存e-Stat取得に含める研究用L1。取得時の原数値・速報確報区分・実受領時刻を保持する。例えば[2026年11月分](https://www.mlit.go.jp/report/press/joho04_hh_001405.html)は12月25日公表で、観測月末や取得した過去履歴の各月を初回利用可能日としない。前年同月や連続する同期間の戸数を比較し、不動産の成約価格・中古在庫や個社の受注とは区別する。L2の指標registry・選抜・割安評価には追加しない。導入時は[新規sourceの初回履歴取得](#economic-first-history)でこのsourceだけを `refresh --all-history` して統合する。[通常の経済公開owner](#経済単独公開と失敗再開)から新しいe-Stat計画入力を発行・読戻してから次の定期取得に進む。初回に直近分と全履歴を二重取得しない。

同じ調査の[持家](https://dashboard.e-stat.go.jp/timeSeriesResult?indicatorCode=0802010103010010010)（建築主の自己居住）、[貸家](https://dashboard.e-stat.go.jp/timeSeriesResult?indicatorCode=0802010103010010020)（賃貸目的）、[分譲住宅](https://dashboard.e-stat.go.jp/timeSeriesResult?indicatorCode=0802010103010010030)（建売・分譲目的）も独立した原数値を研究用L1に保持する。提供メタの始期は1983年1月。需要の違いを個社の販売先と照らす用途で、給与住宅を含まない3系列の合計を総戸数とはせず、分譲をマンションや戸建のどちらか一方の戸数とはみなさない。Dashboardの全国月次系列には分譲の細分がないため、必要時は国交省の[公表表](https://www.mlit.go.jp/report/press/content/kencha811.pdf#page=5)で同版・同期間を確かめる。

3系列の初回履歴は既存総戸数を取り直さず、[新規sourceの初回履歴取得](#economic-first-history)の隔離DBで一緒に取得する。既存ownerで統合・読戻し後、変更されたe-Stat計画入力を発行・確認する。

```bash
uv run baibai-jobs acquire-economic refresh \
  estat-dashboard-housing-starts-owner-occupied \
  estat-dashboard-housing-starts-rental estat-dashboard-housing-starts-for-sale \
  --all-history --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

国交省の[既存住宅販売量指数](https://www.mlit.go.jp/totikensangyo/totikensangyo_tk5_000210.html)（`mlit-existing-housing-volume`）は明示取得専用の研究L1。着工戸数・住宅価格・企業の売上ではなく、個人が購入した既存住宅の所有権移転登記から作る2010年平均100の季節調整指数で、原サンプル件数とは分ける。2023年4月以降は月次公表。全国総合・全国マンション30㎡以上・南関東圏マンション30㎡以上の公表月次値だけを `read_volume_series` で原本から照会する。最新ページの公表日・対象月とExcelリンクを確認し、同リンクのXLSX全文、実受領時刻、取得元URL、ページ本文SHAを既存の経済document receiptに残す。改版は同じ公表日でも原本を保持し、過去の取得不能版・欠測・年次を補わない。照会時は受領時刻が調査締切以前であること、原本の対象月が同じであることを確認する。出典は国土交通省「既存住宅販売量指数」、[利用条件](https://www.mlit.go.jp/link.html)。

必要な新公表版の取得は、上記の隔離DBで次を実行する。

```bash
uv run baibai-jobs acquire-economic refresh mlit-existing-housing-volume \
  --all-history --end "${ASOF:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

取得済みの固定経済DBからは、原本の公表日（JST）とUTCオフセット付きの受領締切を指定する。指定版の締切以前に実際に取得した最後の原本だけを、同じ3系列の値・原サンプル件数・セル位置・原本URL/SHA・受領時計と一緒にJSONで返す。原本がない、締切より後の受領しかない、指定版の原本が不正の場合も別版で補わない。通信、DB更新、L2登録はしない。

```bash
uv run --offline --no-sync baibai-jobs acquire-economic read mlit-existing-housing-volume \
  --published-on "${MLIT_PUBLICATION_DATE:?}" --cutoff "${CUTOFF:?}" \
  --db "${FIXED_INDICATORS_DB:?}"
```

既存の香港C&SD 310-31007／台湾DGBAS dataset 6689 原本から実質GDP以外の支出構成が必要な個社調査は、`acquire-economic read world_hk_csd_gdp --series-code private_consumption --cutoff "${CUTOFF:?}" --db "${FIXED_INDICATORS_DB:?}"`（台湾は `world_tw_dgbas_gdp`、同 `private_consumption` または `gross_capital_formation`）で、実受領済み`current`原本の直近20暦四半期だけを選ぶ。香港の公表0.0%に[φ3]がある場合は絶対0.05%未満、台湾総資本形成は総固定資本形成と別。季調連鎖実質水準と公表非年率前期比（台湾の公表前年同期比のみ）を返す。外需の確認は香港の `exports_goods` / `exports_services` / `imports_goods` / `imports_services`、台湾の `exports_goods_services` / `imports_goods_services` を同じ原本・締切で指定する。香港は財・サービスの連鎖水準を加算せず、台湾は財サービス計の原報告値だけを読む。企業売上・中国本土需要の代理ではない。新規通信・版間補完・World配信・他国の代理は行わない。

BISの保全済み月次物価（771、前年比%）・原表の月次政策金利（M、期末年率%）の長期調査は、`acquire-economic read world_bis_headline_cpi --series-code JP --start 2021-12-01 --end 2026-11-30 --cutoff "${CUTOFF:?}" --db "${FIXED_INDICATORS_DB:?}"`（政策金利は `world_bis_policy_rate`）で、固定受領版の完了暦月を最大60か月選ぶ。実原表の非数値は値nullと原状態、未返却月は `not_returned_periods` で区別し、日次最終値で月次原表を補わず、金利の制度差・系列断絶は定義に残す。EAはBISの集計定義、旧加盟国独自金利・日本の貸出金利・企業の借換条件・将来値とは別。再取得・World配信の拡張・過去初回公表版の推定は行わない。

国交省「建設工事受注動態統計調査」の `mlit-prime-construction-orders` は、上と同じコマンドの `refresh --recent` と `read --published-on ... --cutoff ...` で、[e-Statの月次公表](https://www.e-stat.go.jp/stat-search/files?layout=dataset&tclass1=000001168706&tclass2=000001168707&toukei=00600130&tstat=000001015811)から表Ⅰ-1「元請受注高」の公共機関・民間等を同版で読む。各公表時点のXLS（百万円、全国、名目、月次）を原本のまま保持する。表Ⅱの公共500万円以上、政府予算・出来高・個社売上とは別。調査日に実際に受領済みの版だけを使い、過去の公表版を復元しない。日次・L2・選抜へ自動投入しない。

工事の構成が判断に関係する場合は、同じ `read` に `--series-code public-civil --series-code private-building` 等を繰り返して、既存原本から公共・民間等それぞれの `public-civil` / `public-building` / `public-machinery` / `private-civil` / `private-building` / `private-machinery`（土木／建築・建築設備／機械装置等工事）の列を名指しする。総額の `public` / `private` も選べる（指定なしは従来の総額2列）。これらは同表の列鍵であり、住宅専用・新設のみ・公共500万円以上や工事完成額ではない。名目の原XLS値を保持し、丸められた公表PDF値や別集計による補完・実質数量への推定はしない。2026年12月10日公表の10月分の例では民間等総額の前年同月比+7.2%に対し土木+18.1%、建築・建築設備+8.8%、機械装置等−14.0%。再取得なしで同版の過去月と比較できる。

全国信用保証協会連合会の `zenshinhoren-credit-guarantee-performance` は、同じ `refresh --recent` と `read --published-on ... --cutoff ...` で[信用保証実績](https://www.zenshinhoren.or.jp/)の月次公表と原PDFを照合・保持する。保証承諾（期間のフロー）、保証債務残高（末時点）、代位弁済（元利合計の期間フロー）の件数と金額（百万円）を、月次・完了年度・当年度累計に分けて読む。保証対象の返済困難を示すが、件数は企業数ではなく、代位弁済は銀行の純損失でも全中小企業のデフォルト率でもない。金額比較には保証残高・保証制度変更を確認する。原本URLは上書き型のため、公表日と最新月が一致し実際に受領済みの版のみ利用し、過去時点を復元しない。日次・L2・選抜へ自動投入しない。

名目受注の増加を工事量の増加と読み違えないため、[建設工事費デフレーター（月別）](https://www.e-stat.go.jp/dbview?sid=0004055083)の建設総合・原系列（2020年度平均＝100）を `estat-construction-cost-deflator-2020` で明示取得する。これは全国の工事費の指数で、受注額を工種・発注者別に実質化する指数でも、個社の粗利率でもない。3か月移動平均・旧基準と接続しない。`refresh <source_id> --start ... --end ...` と `read <source_id> --start ... --end ...` は既存の e-Stat 経路。各月初は観測キーであり公表日ではない。改定され得る現行値の受領を過去時点の公表版として扱わない。

経済産業省の[第３次産業活動指数・月次原指数](https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid=000040272407)（`meti-ita-food-demand`）は同じ明示取得専用の研究L1。`DDCA200I`（食料・飲料卸売業）と`DJB0000I`（飲食店、飲食サービス業）の2系列は2019–2020年平均100の活動指数で、2020年基準の同版2018年1月以降を比較する。例えば12月16日13:30公表の2026年10月版では、食料・飲料卸売業の8–10月原指数平均は前年比−3.4%、飲食店等は+0.4%。家計支出、個社の販売数量・売上・仕入価格、粗利とは区別し、季節調整値や旧基準と混ぜない。[経済産業省、政府統計の総合窓口（e-Stat）の利用規約](https://www.e-stat.go.jp/terms-of-use)に従い加工・出典を明示する。公式表1の公開日時・対象月・唯一のExcelリンクを確かめ、一度の原本取得・実受領時計・原本と掲載ページのSHAを保持する。観測月初に利用できたとみなさず、欠測を0にせず、日次・L2・選抜へ自動採用しない。取得・固定読取は上記と同じ既存コマンドでsource IDを指定し（`refresh meti-ita-food-demand --all-history --end ...`、`read meti-ita-food-demand --published-on ... --cutoff ...`）、原本の公表版とセル位置を保つ。

経済産業省の[生産動態統計・各省共通集計表](https://www.e-stat.go.jp/stat-search/files?cycle=1&layout=dataset&page=1&tclass1=000001063661&toukei=00550205&tstat=000001063655) は `meti-plastic-film-production` を明示取得すると、最新公表の製品時系列表XLSX一冊を原本保持する。`refresh meti-plastic-film-production --recent --end ... --db ...`、`read meti-plastic-film-production --published-on ... --cutoff ... --db ...`（又は `--latest-retained`）。シート6210のプラスチック製包装用フィルム（軟質製品・0102）とラミネートフィルム（同・0103）のみ、生産数量・販売数量（t）、販売金額（千円）、月末在庫数量（t）を原セルのまま読む。最新25か月と5暦年の原値を別々に返し、年計の在庫は年末残高であり、月末在庫を加算しない。`X`=秘匿、`***`=調査なし、空欄=null、数値0=原表0（単位未満・実績なしを含む）。例えば[2026年10月版（12月14日公表）](https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid=000040550108)の4–9月同版前年比は包装用販売数量+1.46%・金額+16.29%、ラミネート数量+1.49%・金額+12.10%。販売金額／重量は品種構成込みの平均で、個社価格・需要・輸出・利幅を示さない。2025年までの出荷数量に対応する現行販売数量の同版だけで比較し、旧公表版やIIP・CGPIと接続しない。最新公表・対象月・e-Stat表ID／原本・受領時計を保持し、過去を現行版で復元しない。[e-Stat利用規約](https://www.e-stat.go.jp/terms-of-use)に従い出典と加工を明示する。日次・L2・選抜への自動採用なし。

METIの[商業動態統計速報・全国](https://www.e-stat.go.jp/stat-search/files?cycle_facet=tclass1&layout=dataset&result_back=1&tclass2val=0&toukei=00550030)（`meti-commerce-retail-channels`）は最新速報の掲載対象月・公表日・唯一のXLSXを照合し、1冊を原本保持する。`read meti-commerce-retail-channels --latest-retained --cutoff ... --db ...`（又は固定 `--published-on`）は第12表家電大型専門店・第15表ドラッグストア・第18表ホームセンターの品目別名目販売額（百万円）・店舗数と、調査変更等をリンク係数で調整した公式前年同月・同期比を分けて読む。原金額を単純に割った率と同一視せず、実販売数量・既存店増減、店舗を加算した四半期数ともしない。年・年度行とその他の原表は保存するが、月次・四半期の読取結果に混ぜない。原表の秘匿X、集計データなし***、空欄null、丸め又は実数0を保持する。確報や旧指定月を最新速報から復元せず、出典・加工を明示する。日次/L2・選抜への自動採用なし。

米国の新車販売金融では、FRB [G.19の金融会社の新車ローン平均融資額](https://fred.stlouisfed.org/series/DTCTLVENANM)（`fred-dtctlvenanm`、米ドル）と[融資額加重平均金利](https://fred.stlouisfed.org/series/RIELPCFANNM)（`fred-rielpcfannm`、%）を明示取得できる。[2026年12月7日公表表・注6](https://www.federalreserve.gov/releases/g19/20261207/)の金融会社（メーカー系列・非系列の大部分）が対象で、同版のFRED 12月8日更新原値は2025年9月40,802.54ドル・6.27%から2026年9月42,734.14ドル・6.35%に増えた。FREDの原観測座標は月次・季調なしだが有値は四半期末月で、他月の明示欠測や未返却月を補間しない。融資元本は車両価格・LTV・担保価値ではなく、平均額と加重金利は異なる統計量であり、集団の平均月払、銀行の新車ローン金利、中古車金融や企業の調達金利を算出・代用しない。公式表の満期・車両/顧客構成と、会社の新規契約・販促補助・実延滞・回収後損失を別々に照合する。[初回履歴](#economic-first-history)は `refresh fred-dtctlvenanm fred-rielpcfannm --start 2008-03-01 --end ...`。廃止旧系列や別公表版（G.20）と接続せず、既存FREDの返却期間・原値・欠測・改定/確認時計を保持する。現在版の過去値は当時の公表版ではなく、公表日・保存受領時刻と観測座標は別。出典FRB/FREDを明記し、通常計画・L2・選抜・割安評価に自動採用しない。

米国内の需要を分けるため、Censusの[建材・園芸用品店](https://fred.stlouisfed.org/series/RSBMGESD)（`fred-rsbmgesd`）、[健康・パーソナルケア店](https://fred.stlouisfed.org/series/RSHPCS)（`fred-rshpcs`）の月次季節調整済名目小売売上（百万米ドル）、BLSの[Temporary Help Services雇用者数](https://fred.stlouisfed.org/series/TEMPHELPS)（`fred-temphelps`、月次季節調整済千人）を明示取得できる。Census速報は改訂される。日本商業速報の品目別リンク調整前年比・店舗数とは対象・季調・通貨・定義が異なり、売上を数量、派遣雇用者数を求人・成約数・時間・料金、各国の数値をそのまま個社の売上・利益にしない。各国同版の推移と企業開示を照合し、FREDの原観測座標・受領／再確認時計と公式公表版を区別する。既存[隔離DBの取得・統合](#economic-first-history)で必要なsourceだけを一度取得し、日次/L2・選抜へ自動採用しない。

米国の[新築一戸建販売（HSN1F）](https://fred.stlouisfed.org/series/HSN1F)は契約／手付の件数（季節調整済・年率換算・千戸）、[月末売り出し在庫（HNFSEPUSSA）](https://fred.stlouisfed.org/series/HNFSEPUSSA)は季節調整済千戸の残高。引渡し済取引、契約取消、既存住宅との比較は別で、公式在庫月数（[Census/HUD発表](https://www.census.gov/construction/nrs/)）を独自計算値で代替しない。[家電・電子機器店売上（RSEAS）](https://fred.stlouisfed.org/series/RSEAS)は季節調整済名目百万米ドル、[家具・家電等の在庫売上比（MRTSIR4423XUSS）](https://fred.stlouisfed.org/series/MRTSIR4423XUSS)はより広い業種の月末在庫／売上比で分母が異なる。家電の親分類と内訳を重複加算せず、在庫比から個社在庫を算出しない。いずれもFRED経由公式系列の明示取得で、通常取得・L2／選抜に追加しない。

BEAの[実質個人消費（PCEC96）](https://fred.stlouisfed.org/series/PCEC96)（`fred-pcec96`、2017年連鎖価格の十億米ドル・月次季節調整済年率）は米消費の実需を追うため既存FRED通常取得に含める研究用L1。既存の全CSV応答と同じ原値・欠測・改定／確認時計の保持契約を用いる。月次の観測座標は公表日・実受領時刻ではなく、名目売上・物価や企業売上とも異なる。各国の統計水準・母集団・改訂版を混ぜず、現在版の過去値を当時入手できた版と扱わない。出典はBEA/FREDを明記し、L2・選抜・割安評価に自動採用しない。

HUD-codeの工場生産住宅（manufactured homes）は米Censusの[通常の住宅建設統計の対象外](https://www.census.gov/construction/soc/definitions.html)であり、その販売・着工の推移を代用しない。Census/HUDの[Manufactured Housing Surveyの全国新規出荷](https://fred.stlouisfed.org/series/SHTNSAUS)（`fred-shtnsaus`、月次・季調なし・千戸・年率換算なし）を別に明示取得できる。[原統計の定義・改定](https://www.census.gov/programs-surveys/mhs/about.html)では連邦検査を受けた新規HUD-code住宅のIBTS出荷集計で、販売契約・設置・貸出実行・個社出荷や在庫ではない。2026年12月7日更新の同版原値では2026年1–10月は前年同期88.8から86.4千戸（−2.70%）、7–9月は25.7から26.5千戸（+3.11%）。季節性・母集団の異なる住宅販売年率や金利と直接比較せず、製造住宅企業の出荷、販売金融、販売先信用・買戻保証と照合する。初回丸め値・前2か月の改定、公表日、観測月の初日、実受領時刻を区別する。[初回履歴](#economic-first-history)は `refresh fred-shtnsaus --start 1959-01-01 --end ...` を一度実行し、既存FRED原値・欠測・改定・確認時計の保持契約を使う。現在版から当時の公表版を再現せず、全期間が現行制度と同一定義とも仮定しない。出典Census/HUD・IBTS・FREDを明記し、通常取得・L2・選抜・割安評価に自動採用しない。

CICの `cic-installment-credit-statistics` は `refresh --recent --end ...` で[公式割賦販売統計](https://www.cic.co.jp/company/statistics/installment/)の当年度・前年度XLSXを原本のまま取得し、`read --fiscal-year 2026 --cutoff ...` 又は前年度を読める。同じ異動定義（61日以上または3か月以上延滞）の注記が明示された2025年度以降に限定し、旧年度の「3ヶ月以上」注記と混ぜて推移を評価しない。年度は4月起算、観測月20日、万件、包括/個別信用購入の残債有り契約とその異動件数を別々に比較する。全家計人数、全カード残高、銀行貸倒金額ではない。年度開始日を公表日時扱いせず、実受領版だけをcutoffで読む。日次・L2・選抜自動投入なし。

内閣府の[消費動向調査・直接長期時系列](https://www.e-stat.go.jp/stat-search/files?tstat=000001014549)（`estat-consumer-confidence-survey`）は二人以上の世帯の季節調整値（長期時系列表1-1、原XLSXの2表）。通常の経済取得に含める。必要な場合は名指し `refresh estat-consumer-confidence-survey --recent --end ... --db ...` で最新公表一冊のみ取得する。`read estat-consumer-confidence-survey --latest-retained --cutoff ... --db ...`（又は `--published-on`）は対象月・公表（更新）日・実受領・statInfId・原本SHAを分離し、安定キー `history` の同版原セルE列の2004年4月以降の月次だけを読む。それ以前の四半期は原本に保持し月次補間しない。2013年4月調査方法変更には不連続があり、2018年10月にも併用調査へ変更、季節調整値は年次遡及改訂される。既存CI個別系列L6は二次公表で約1か月遅く、両系列を混ぜず履歴の時点復元もしない。2026年11月の直接調査35.0（10月）→34.5（11月、12月2日公表）、8・9・10月はCI値と同一。既存L2 `jp.consumer_confidence` は直接調査の2013年4月以降のみを採用する。固定生成では対象日までに公表され、評価時刻までに実受領した最新版一冊を選ぶ（対象日後の実受領を対象日当時に知っていた値とみなさない）。旧CI L6は原本・過去受領をそのまま保持し名指し取得のみに変更、欠測を旧系列で埋めない。切替時は旧取得・統合の完了後、次の共通統合で新しい `economic-cao_consumer_confidence` と旧CIを除いた `economic-estat` の計画入力を発行・読戻ししてから次の経済取得へ進む。初回取得済みの原本を重ねて取得する必要はない。

厚労省の[有効求人倍率（一般職業紹介状況）](https://www.mhlw.go.jp/stf/newpage_78177.html)は統計ダッシュボードの全国・月次・季調値（`estat-dashboard-job-openings-ratio`、倍）から既存の `jp.job_openings_ratio` に読む。2026年12月31日の直接APIと[12月24日版CI C9](https://www.esri.cao.go.jp/jp/stat/di/1224ci2.xlsx)の1975年1月〜2026年10月の622か月が全て一致し、直接は1963年1月〜2026年11月の767か月（欠月なし、最新1.20、10月1.19）。旧CI sourceの原本は残して名指し取得のみに変更し、新旧原本・受領時計を接続しない。ダッシュボードは確報のみをL2で読み、求人倍率は求人数や個社採用費用とは区別する。初回は先に新sourceだけを登録し、隔離DBへ `refresh estat-dashboard-job-openings-ratio --start 1963-01-01 --end ... --db ...` で全期間を一度受領して既存の経済公開ownerで統合・読戻す。旧e-Stat取得writer・未確定受領・取得入力の未完整理を旧版で完了後、切替版によって旧CIの計画を除き新sourceの歴史coverageを含む `economic-estat` 計画入力を発行・読戻してから次の経済取得・現行生成を行う。旧生成を新受領で再計算しない。IIP、他の取得群、指標の算術、選抜規則は変更しない。

厚労省の[調剤MEDIAS月次版](https://www.e-stat.go.jp/stat-search/files?cycle=1&cycle_facet=tclass1%3Atclass2&layout=dataset&page=1&tclass1=000001138467&tclass3val=0&toukei=00450482&tstat=000001138427)（`mhlw-dispensing-medias`）は公表日・対象月・e-Stat表IDを照合し、電算処理分の最新「上」XLSX一冊を原本保持する。明示 `refresh mhlw-dispensing-medias --recent --end ... --db ...`、`read mhlw-dispensing-medias --latest-retained --cutoff ... --db ...`（又は `--published-on`）。全国全年齢の処方箋受付回数（万枚、シート1-2表Ⅰ-1）と技術料・薬剤料（億円、シート4表Ⅰ-3）だけを2018年度4月以降の公表済み月別原セルで読み、年・半期集計や未公表月の数値0を含めない。空欄／原表記号／公表済み0は区別し、医薬品数量・患者数、全調剤費総額、個別薬局の売上／利益率とは同一でない。[2026年8月版・12月25日公表](https://www.e-stat.go.jp/stat-search/files?layout=dataset&stat_infid=000040559031) の同版4–8月前年比は受付回数−0.87%・技術料+0.52%・薬剤料+3.10%。[2027年度の薬価改定](https://www.mhlw.go.jp/content/12401000/001782114.pdf)の市場乖離率4.4%の基準を個々の薬価・会社売上の一律減額率として扱わない。公表版・実受領時計・原本SHAを保持し、旧公表時点を現在版で復元しない。日次・L2・選抜への自動採用なし。

厚労省の `mhlw-labor-economy` は [e-Statの公表一覧](https://www.e-stat.go.jp/stat-search/files?cycle=2&layout=dataset&page=1&tclass1=000001018523&toukei=00450072&tstat=000001018522) の公開（更新）日・調査期と [公式図表XLSX](https://www.mhlw.go.jp/toukei/list/43-1a.html) の表示期を照合し、現制度（2025年8月以降）の最新・前年同月の最大2冊だけを原本保持する。`refresh mhlw-labor-economy --recent --end ... --db ...`、`read mhlw-labor-economy --published-on ... --cutoff ... --db ...`（又は `--latest-retained`）。調査は民営30人以上事業所の回答割合（労働者数による確率比例抽出・産業別復元）であり、企業の実売上・賃金額・転嫁率の加重平均ではない。表3/4の調査月1日現在の正社員等・パート別「不足−過剰」DI（短観と符号逆）、付属第1表の直前完了四半期の業況改善・悪化と各区分内の数量・販売価格・コスト要因を分ける（見込は混ぜない）。11月調査の表6のみ当年度人件費総額増加（見込含む）事業所内の転嫁割合を読む。非11月は同特別項目なし、旧11月を補完しない。原表の「－」は該当値なし、数値0は丸め表示で、構成比を再計算しない。2025年8月の業況項目変更と2025年11月の賃金項目新設より前に遡及接続しない。[公共データ利用規約](https://www.mhlw.go.jp/chosakuken/) に従い出典・加工を明示し、日次・L2・選抜への自動投入なし。

同じ受領済み月別原本から、企業向け・生活必需サービスの活動も取得し直さず比較できる。`read meti-ita-food-demand --published-on ... --cutoff ... --db ... --series-code DBCA000I --series-code DBCB000I` のように指定する（省略時は食関連の2系列）。対象はソフトウェア業 `DBCA000I`、情報処理・提供サービス業 `DBCB000I`、建設コンサルタント `DFEA100I`、職業紹介・労働者派遣業 `DFJ0000I`、医療業 `DIA0000I`、社会福祉・介護事業 `DIC0000I`。これは同版の活動指数で、個社の契約・売上、外注比率や将来の雇用ではない。2026年10月版の8–10月平均（前年比）はソフトウェア業+3.6%、情報処理・提供サービス業+0.1%、職業紹介・労働者派遣業−1.1%。「IT全体の成長」や人手不足だけで投資先の需要増を推定しない。

国交省の[建築物リフォーム・リニューアル調査 表2-2](https://www.e-stat.go.jp/stat-search/database?layout=dataset&statdisp_id=0003360930)の住宅・管理組合と非住宅・民間企業等の改装・改修／維持・修理の4系列（`estat-renovation-orders-housing-association-remodeling`、`estat-renovation-orders-housing-association-repair`、`estat-renovation-orders-nonhousing-private-remodeling`、`estat-renovation-orders-nonhousing-private-repair`）は明示取得専用の研究L1。名目受注高（億円、季節調整なし、元請工事の個別調査からの復元推定）で、住宅価格・施工完了・実数量・個社の売上や利益とは別である。[公表資料](https://www.mlit.go.jp/report/press/joho04_hh_001407.html)の2026年7–9月分は12月10日公表。発注者・工事種類を分け、サンプル誤差や大型案件の振れを踏まえて前年同期や複数四半期を比較する。半期から四半期に変わった2018年4月以降を対象とし、初回は[隔離DBとcanonical統合](#economic-first-history)で4つのsource IDを明示し `refresh ... --start 2018-04-01 --end ...` を一度実行する。次の公表版・訂正は必要時のみ名指し取得し、原値の欠測を0や他系列で補わない。日付は暦四半期初日で、公表日・実受領時刻と区別する。通常e-Stat取得計画・L2・選抜・割安評価には自動採用しない。

総務省[家計調査・用途分類（住居の所有関係別）表009](https://www.e-stat.go.jp/stat-search/database?layout=dataset&statdisp_id=0002070016)の全国・二人以上の勤労者世帯のうち持家・住宅ローン返済世帯の月次報告額（土地家屋借金返済と可処分所得、円）は、`estat-mortgage-household-debt-payments` と `estat-mortgage-household-disposable-income` の明示取得専用の研究L1として保持する。家計簿に返済の記入がある世帯の平均額であり、[内閣府の同一世帯区分の返済負担率](https://www5.cao.go.jp/keizai3/getsurei/2026/11kaigi.pdf#page=8)に沿って同じ12か月分を欠測なく揃え、可処分所得の合計が正のときに報告額の合計比で比較する（月次比率の単純平均ではない）。2025年と2025年10月–2026年9月の公表値はともに15.0%で、金利上昇を直ちに返済負担増とみなさない。[調査票上で元本と利子を区別しにくい](https://www5.cao.go.jp/keizai3/2022/0203nk/pdf/n22_5.pdf#page=109)ため、厳密な個別ローンの元利返済予定額・延滞率・借入金利や全世帯の返済負担とは別である。調査票変更に伴う可処分所得の断層を避け、初回は[隔離DBとcanonical統合](#economic-first-history)で2つのsource IDを明示し `refresh ... --start 2019-01-01 --end ...` を一度実行する。新しい公表版・訂正は必要時のみ名指し取得し、欠測月を0や他世帯で補わない。観測月初日・公表日・実受領時刻は区別する。通常e-Stat取得計画・L2・選抜・割安評価には自動採用しない。

日銀の[実質輸出入の動向](https://www.boj.or.jp/research/research_data/reri/index.htm)（`boj-reri`、月次・季調済・2020年平均=100、2020年価格）は、既存の同一XLSX応答から従来の `Data1`（総実質輸出入）と対応する年月の `Data2`（実質輸出の地域・財別内訳）を一緒に保持する。後者は同じ観測日の一意な原行だけを `detail`（元の `sheet`・`preamble`・`row`）に格納し、別の取得先やL2系列ではない。現行版の `Data2` は2000年1月以降で、B–F列が米国・EU・中国・NIEs/ASEAN等・その他地域、H–M列が中間財・自動車関連・情報関連・資本財・その他財・除くその他財。実際の列名と基準を照合して読む。これは財務省通関額を財別の輸出物価で実質化した指数であって、地域×財の交差表、個社の販売数量・海外現地売上・為替効果ではない。[2026年12月17日公表版](https://www.boj.or.jp/research/research_data/reri/reri.pdf)の7–9月季調前期比は自動車関連−1.6%・情報関連−4.5%・資本財+8.5%、10–11月は未完了四半期。企業の決算対象月を揃え、契約・市場・現地生産と原数値を区別する。

保持済み `read boj-reri --start ... --end ... --list-receipts` で受領を探し、`--fetched-at ...` で同じ受領に実際に含まれる原行だけを比較する。旧受領や不一致・欠落の `detail` は未保持であり、0や別受領で補わない。必要範囲が未保持の場合の初回明示取得は既存 `refresh boj-reri --start 2000-01-01 --end ... --db ...` のsource一つで、同じHTTP応答から取る。公表は貿易統計速報の翌営業日、観測月初・公表日・実受領を区別し、[2026年5月の方法見直し](https://www.boj.or.jp/research/research_data/reri/reri260520a.htm)等による遡及改定値を当初版とは扱わない。通常の総実質輸出L2読取・取得計画は従来どおりで、内訳をL2・選抜・評価に自動採用しない。出典は財務省、日本銀行と明記する。

日銀の[国内銀行・新規長期貸出約定平均金利](https://www.stat-search.boj.or.jp/ssi/mtshtml/ir04_m_1.html)（`boj-new-long-loan-rate`、IR04:DLLR2CIDBNL3、月次・年率%）は借換時の資金調達費用の感応を調べる研究用L1。[統計の定義](https://www.boj.or.jp/statistics/outline/exp/exyaku.htm)に従い、期間1年以上の円建て新規実行額（書替を含む）による加重平均で、企業・家計等が混在する。既存借入の適用金利、個社の借換条件、貸出審査・延滞・私募融資の観測ではない。大型案件で振れ、公表・改定も遅れるため、例えば12月3日更新版の最新観測は10月であり、観測月初を利用可能時刻としない。[新規sourceの初回全履歴](#economic-first-history)は、既存BOJの既定開始年1998年ではなく `uv run baibai-jobs acquire-economic refresh boj-new-long-loan-rate --start 1993-10-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"` で明示して統合する。[通常の経済公開owner](#経済単独公開と失敗再開)から新しいBOJ計画入力を発行・読戻す。初回の直近分との二重取得はしない。L2の指標registry・選抜・割安評価へ自動採用しない。

日銀同表のストック短期（`boj-stock-short-loan-rate`、IR04:DLLR2CIDBST2）と長期（`boj-stock-long-loan-rate`、IR04:DLLR2CIDBST3）は月末残高の平均約定金利（月次・年率%）。新規長期との差は既存残高への金利波及と借換負担を区別する参考であり、約定時の期間区分を残存期間とみなさず、家計・政府等も含む平均を個社借入に直代入しない。会社の固定・変動条件、返済予定、実支払利息を優先する。初回は新規長期と同じ公式表の始期1993年10月を明示し、必要時だけ両系列を名指し取得して既存ownerで単独公開する（通常のBOJ計画・L2への追加はしない）。明示null・改定・実受領時刻を保持する。

```bash
uv run baibai-jobs acquire-economic refresh \
  boj-stock-short-loan-rate boj-stock-long-loan-rate \
  --start 1993-10-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

日銀の[国内企業物価指数・事業用電力](https://www.boj.or.jp/statistics/outline/notice_2022/not220509a.htm)（`boj-business-electricity-price`、PR01:PRCG20_2202250001）は基本分類の品目原指数（月次・2020年平均=100、消費税込み、非連鎖方式）。2020年基準では産業・業務用の特別高圧・高圧と低圧の5品目を統合した。[2026年11月速報](https://www.boj.or.jp/statistics/pi/cgpi_release/cgpi2611.pdf)時点のAPI版は事業用電力159.0（前年11月130.9、前年比+21.5%）、10月147.4。低温物流などの個社の調達契約、季節料金、使用量・請求額、料金転嫁や利益を代用せず、実際の設備・契約・サーチャージと照合する。初回は既存BOJ研究期間1998年1月以降の日銀公式接続値を含め名指し取得し、原本の観測月・版・実受領・明示nullを保持する。別の税除外・連鎖・旧基準系列を自前接続しない。通常BOJ計画・L2・選抜へ自動採用しない。

日銀の[企業物価指数・基本分類](https://www.boj.or.jp/statistics/pi/cgpi_2020/)の「液化石油ガス」国内企業物価（`boj-lpg-domestic-producer-price`、PR01:PRCG20_2200650010）と円ベース輸入物価（`boj-lpg-import-yen-price`、PR01:PRCG20_2600550006）は、国内生産者段階（消費税込み）と輸入水際段階（原則CIF）の月次原指数・2020年平均=100で、明示取得専用の研究L1。[2026年11月速報・12月10日API版](https://www.boj.or.jp/statistics/pi/cgpi_release/cgpi2611.pdf)の2026年5–10月平均は国内242.77（前年175.55、+38.29%）、輸入255.32（前年192.87、+32.38%）、11月は261.2、265.5。原料高・販売価格の波及と一時的な在庫評価影響を、個社の実仕入条件、数量、気温、契約単価、回収・利益と切り分けて確認するための参考であり、指数差を個社の仕入原価、消費者価格、利幅または転嫁率に換算しない。初回は2020年1月以降の必要期間のみを名指し取得し、観測月・API版・実受領・明示nullを保持、別通貨・税除外・旧基準の系列を自前接続しない。通常計画・L2・選抜・評価への自動採用なし。

日銀の[国内企業物価指数・基本分類](https://www.boj.or.jp/statistics/pi/cgpi_2020/)の品目「植物油脂（除混合植物油脂）」（`boj-vegetable-oils-fats-price`、PR01:PRCG20_2200150040）と「鶏卵」（`boj-chicken-eggs-price`、PR01:PRCG20_2202050006）は月次原指数・2020年平均=100・消費税込み、明示取得専用の研究L1。[2026年11月公表の12月10日API版](https://www.boj.or.jp/statistics/pi/cgpi_release/cgpi2611.pdf)の4–9月同版平均前年比は植物油脂+7.16%（148.67→159.32）、鶏卵−8.36%（191.75→175.72）、9–11月はそれぞれ+10.17%・−5.13%で、11月170.2・187.9。鶏卵は高い指数水準の中でも前年から下がっており、原材料の全品同時高騰や個社の調達量、実購入価格、仕入契約の時差、在庫評価、価格改定・販売数量を一律に推定しない。企業の価格改定・回収と照合し、調合油脂、原料大豆/菜種、家計の小売価格とは区別する。初回は2020年1月以降の必要期間を名指し取得し、観測月・API版・明示null・実受領を保持、通常計画・L2・選抜・評価への自動採用なし。

日銀の[企業向けサービス価格指数・建物サービス](https://www.boj.or.jp/statistics/pi/sppi_2020/)の民間向け（`boj-building-service-private-price`、PR02:PRCS20_52S2550001）と官公庁向け（`boj-building-service-public-price`、PR02:PRCS20_52S2550002）は、受託先別の価格転嫁を比べるための研究用L1（月次原指数・2020年=100）。活動量・賃金・利益率とは別であり、個社の施設用途や売上を発注者別の契約構成とみなさない。実際の契約更新、単価・数量・人件費の変化と照合する。旧基準の系列と接続せず、初回は公式収録開始2020年1月を指定し、両系列を必要時だけ名指し取得のうえ既存ownerで単独公開する。通常BOJ計画・L2・選抜・割安評価には自動採用しない。観測月、API版・明示null・実受領時刻を保持する。

```bash
uv run baibai-jobs acquire-economic refresh \
  boj-building-service-private-price boj-building-service-public-price \
  --start 2020-01-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

日銀の[企業向けサービス価格指数・基本分類](https://www.boj.or.jp/statistics/pi/sppi_2020/)の品目「システム等管理運営受託」（`boj-system-management-operation-price`、PR02:PRCS20_5201450007）、「職業紹介サービス」（`boj-employment-service-price`、PR02:PRCS20_5202450001）も明示取得専用の研究L1（月次原指数・2020年=100・消費税を含む国内企業向け取引価格）。[12/24 API版](https://www.stat-search.boj.or.jp/ssi/docs/info/dload.html)では2026年11月108.5、120.9（前年105.1、115.8）、2026年4–9月の運営受託の前年同期平均比+2.09%、1–9月の職業紹介+5.31%。受託開発／派遣を同じサービスとみなさず、個社の契約更新・単価・取扱数量・人件費と照合する。METI ITA活動指数や短観回答比、他社価格を個社売上から機械的に差引かない。初回の当面の比較は2020年1月以降を名指し取得し、日銀公式接続・別税除外指数・旧基準を自前接続しない。通常計画・L2・選抜への自動採用なし、観測月／API版／明示nullと実受領時刻を保持する。

日銀の[企業向けサービス価格指数「事務所賃貸（東京圏）」](https://www.boj.or.jp/statistics/pi/sppi_2020/)（`boj-office-space-rental-tokyo-price`、PR02:PRCS20_5200450001、月次原指数・2020年平均=100・消費税込み）を明示取得できる。[調査定義](https://www.boj.or.jp/statistics/outline/exp/pi/sppi_2020/exsppi20e.pdf#page=14)は東京都・埼玉・千葉・神奈川・茨城県の事務所賃貸サービスで、新規と既存契約を含む平均賃料または特定テナントの継続賃料を調査し、物件の経年劣化等を品質調整する。2026年12月24日API版の4–9月同版平均は104.83から107.65（前年比+2.69%）、11月は105.3から109.2（+3.70%）、12月は明示null。[三鬼商事の都心5区の募集賃料](https://e-miki.com/rent/tokyo.html)の2026年11月前年比+14.93%とは地域・対象・価格の定義が異なる。契約改定期、保有棟数・稼働率、ホテル等の収益構成、個社賃料、仲介成約・再生販売・担保市場価値を分けて検証し、指数差を個社の価格・収益や資産価値へそのまま転写しない。初回の当面の比較は現行基準の2020年1月以降の必要期間を名指し取得し、旧基準・税除外指数を自前で接続しない。観測月・LAST_UPDATE・明示null／未返却と実受領を既存契約で保持し、通常計画・L2・選抜への自動採用なし。

日銀の[卸売サービス価格指数・飲食料品卸売](https://www.boj.or.jp/statistics/outline/exp/pi/sppi_2020/faq.htm)（`boj-food-beverage-wholesale-margin-price`、PR02:PRCS20_52S2730002_CQ、四半期原指数・2020年平均=100）と米国BLSの[Grocery and Related Product Wholesaler Services](https://fred.stlouisfed.org/series/PCU4244004244001)（`fred-pcu4244004244001`、月次原指数・2009年2月=100）を明示取得できる。いずれも商品そのものの卸価格ではなく、[取扱量当たり卸売サービスのマージン額](https://www.bls.gov/ppi/factsheets/producer-price-indexes-introduced-for-the-wholesale-trade-sector-naics-423-and-424.htm)を対象とする。日銀は2026年11月25日公表7–9月速報148.0（前年比+4.45%）、米国は12月15日版7–9月同版原指数平均前年比+2.83%、11月181.767。公表版・母集団・基準・原観測期間を区別し、会社の売上総利益率・売上数量・契約単価や原材料価格へ変換しない。日銀四半期は原典の返却期間全て（末月1日は検索座標、公開日ではない）、米国FREDは返却月・原値をそのまま保持し、実受領・改訂・未返却期を別に扱う。通常計画・L2・選抜への自動採用なし。

日銀の[企業向けサービス価格指数・基本分類](https://www.boj.or.jp/statistics/pi/sppi_2020/)の「テレビ広告（タイム）」（`boj-television-time-advertising-price`、PR02:PRCS20_5201950001）、「テレビ広告（スポット）」（`boj-television-spot-advertising-price`、PR02:PRCS20_5201950002）は月次原指数・2020年平均=100・消費税込みの企業向け取引価格、明示取得専用の研究L1。[品質調整の定義](https://www.boj.or.jp/statistics/outline/exp/pi/sppi_2020/exsppi20e.pdf#page=65)はタイムの放映時間当たり価格を視聴率変化の回帰推定で調整し、スポットは広告収入を延べ視聴率（GRP）で割る。2026年12月24日API版の2025年9月〜26年8月平均の前年同期比はタイム−1.30%、スポット+3.52%、2026年11月前年同月比は−6.30%・−9.17%（原指数107.1・142.6）。テレビ広告全体の価格指数であって個別の衛星・地上波、通販枠・番組スポンサーの実単価、広告量、売上、視聴者数、配信や広告代理店収入ではない。各社契約の更新時期・広告収入の形態・制作費を区別して検証し、価格指数から個社数量を機械的に逆算しない。初回は2020年1月以降の必要期間を対象に名指し取得、観測月・API版・実受領・明示nullを保持。別基準・税除外指数の自前接続、通常計画・L2・選抜・評価への自動採用なし。

日銀の[貸出先別貸出金・不動産業](https://www.boj.or.jp/statistics/dl/loan/ldo/index.htm)の国内銀行3勘定合算（銀行・信託・海外店国内向け）の総貸出残高（`boj-real-estate-loan-balance`、LA01:DLLILKG50_DLLI5DS2TFX）と設備資金残高（`boj-real-estate-equipment-loan-balance`、LA01:DLLILKG50_DLLI5DS3TFX）は四半期末の億円・明示取得専用の研究L1。[同じ集計範囲・期の差額](https://www.boj.or.jp/statistics/outline/exp/data/exmoney.pdf#page=52)が運転資金残高で、賃貸建物向け資金は設備、販売用の分譲土地・住宅は運転に入るが、運転資金の全額は販売在庫ではない。新規設備貸出のフロー、借換額・延滞率、個社の返済可能性とも別である。2026年11月17日版の9月末は総125.0316兆円・設備81.2337兆円・差43.7979兆円で、前年同期比はそれぞれ+7.7%、+6.6%、+9.7%。不動産価格・取引量の低下を貸出残高の減少と同一視せず、個社の在庫保有期間と売却キャッシュ、返済・担保・借換条件を確認する。

[統計注釈](https://www.boj.or.jp/statistics/outline/note/notest33.htm)上、1999年第2四半期の勘定範囲変更、2003年第1四半期・2009年第2四半期の業種分類変更、2018年第1四半期などの事業用資金再分類を跨ぐ単純比較に注意する。第1・第3四半期は速報で次回修正され、[2026年8月10日公表](https://www.boj.or.jp/statistics/outline/notice_2026/not260810a.htm)でも3勘定合算等に遡及訂正があった。APIの同一更新版（LAST_UPDATE）・原値／明示null・実受領時刻を保持し、四半期の末月初日を公表日とはしない。現在版の過去値は当時の公表版の復元ではない。初回は総残高の収録開始から2系列のみを[隔離DB](#economic-first-history)に取得する（設備資金は1977年第1四半期開始）。通常BOJ計画・L2・選抜・評価には自動採用しない。

```bash
uv run baibai-jobs acquire-economic refresh \
  boj-real-estate-loan-balance boj-real-estate-equipment-loan-balance \
  --start 1970-01-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

業種別の国内需給を比較する研究L1として、日銀短観の中小企業・最近の情報サービス業 `boj-tankan-sme-information-services-demand` と対個人サービス業 `boj-tankan-sme-personal-services-demand` を明示取得できる。[判断項目の定義](https://www.boj.or.jp/statistics/outline/exp/tk/extkre.htm)では、回答企業の主要サービスが属する国内業界の「需要超過」−「供給超過」（%ポイント、単純集計）。2026年12月14日公表の同調査は+11と−16（前年12月+5と−13）。個社売上の伸び率、先行きの会社予測、GDPではない。通常の短観取得とは別に `refresh <source_id> --recent --end ...` で取得し、元の四半期・実受領日時と同じ表の比較値を使う。L2・選抜へ自動採用しない。

仕入高と売価の方向を業態別に照合する研究には、日銀短観の中小企業・最近の卸売 `boj-tankan-sme-wholesale-output-price-up-share` / `boj-tankan-sme-wholesale-input-price-up-share` と小売 `boj-tankan-sme-retail-output-price-up-share` / `boj-tankan-sme-retail-input-price-up-share` を使う。[公式コード](https://www.stat-search.boj.or.jp/info/tankan_code.html)の第1選択肢（上昇）の回答社数構成比（%）で、DIや価格上昇幅ではない。2026年12月は卸売が販売52%・仕入67%、小売が販売54%・仕入62%（前年12月は36%・52%、40%・47%）。[日銀の説明](https://www.boj.or.jp/about/press/koen_2026/ko261126a.htm)のように両上昇回答比を転嫁の積極性の目安として比較できるが、丸められた社数比の単純集計であり個社の価格転嫁率、粗利、需要量ではない。2004年3月の中小企業区分変更に注意し、既存四半期nativeの明示取得・観測期・実受領を保持する。L2・選抜への自動採用なし。

日銀短観の中小企業・全産業・実績の[資金繰り判断DI](https://www.stat-search.boj.or.jp/ssi/mtshtml/co_q_7_en.html)（`boj-tankan-sme-funding-position`、CO:TK99F0000609GCQ03000）と[金融機関の貸出態度判断DI](https://www.stat-search.boj.or.jp/ssi/mtshtml/co_q_8.html)（`boj-tankan-sme-lending-attitude`、CO:TK99F0000612GCQ03000）を既存BOJ取得に含める研究用L1。ともに四半期・%ポイント。[定義](https://www.boj.or.jp/statistics/outline/exp/tk/extkre.htm)上、企業の資金繰り（「楽である」−「苦しい」）と企業からみた貸出態度（「緩い」−「厳しい」）の回答社数構成比の差であり、銀行の審査通過率、金利の水準、個社の現金や借入残高ではない。中小企業区分は2004年3月に常用雇用者数から資本金（2千万円以上1億円未満）へ変更されたため、それ以前と同一の母集団とはみなさない。例えば2020年6月は資金繰り−1・貸出態度+19、[2026年12月14日公表](https://www.boj.or.jp/statistics/tk/yoshi/tk2612.htm)は+8・+12。金利上昇と貸出制約・資金繰り悪化を分けて評価するための観測で、L2の指標registry・選抜・割安評価へ自動採用しない。

両系列の提供表の始期は1983年6月、2026年12月分の時系列更新は12月15日。初回は[新規sourceの初回履歴取得](#economic-first-history)に従い、新しい隔離DBでこの2系列だけを取得する。既存四半期APIはsourceごとに1回の期間無指定応答を取得し、実際の返却期・改定・明示null・実受領時計を保存する。四半期の末月初日は参照用座標で、公表日や過去履歴の初回利用可能時刻ではない。

```bash
uv run baibai-jobs acquire-economic refresh \
  boj-tankan-sme-funding-position boj-tankan-sme-lending-attitude \
  --start 1983-06-01 --end "${END_DATE:?}" --db "${PRIVATE_SOURCE_DB:?}"
```

既存ownerで統合・読戻し後、変更されたBOJ計画入力を発行・確認し、旧planを代用しない。初回の直近分との二重取得はしない。

顧客・取引先の資金繰りと需要を分けて調べる場合、日銀短観の中小企業・最近の食料品 `boj-tankan-sme-food-manufacturing-funding-position` と宿泊・飲食サービス `boj-tankan-sme-accommodation-food-services-funding-position` を明示取得できる（[公式コード](https://www.stat-search.boj.or.jp/info/tankan_code.html)、資金繰り判断DI・四半期・%ポイント）。2026年12月15日公表の[調査全容](https://www.boj.or.jp/statistics/tk/zenyo/2026/all2612.htm) p.16–17では食料品−12、宿泊・飲食サービス−11（9月−10、−19）で、全産業中小企業+8と異なる。食料品は製造業の分類、宿泊・飲食サービスは双方を含む分類であり、個社の顧客構成、実際の延滞率・貸倒率、金利、飲食店だけの状況とは異なる。[同じ定義](https://www.boj.or.jp/statistics/outline/exp/tk/extkre.htm)の回答社数構成比差である。

現行APIで食料品は1963年第4四半期、宿泊・飲食サービスは2004年第1四半期から返る。2004年3月の企業規模基準変更と2010年3月の業種区分見直し等に注意し、過去値を機械的に同一母集団の連続系列として接続・比較しない。初回は `refresh boj-tankan-sme-food-manufacturing-funding-position boj-tankan-sme-accommodation-food-services-funding-position --start 1963-12-01 --end ... --db ...` の既存期間無指定API取得を使い、原応答の全期・更新版（2026年12月分は12月15日）・実受領時刻を保存する。四半期の末月初日は観測座標で、公表日や過去の利用可能日ではない。出所を日本銀行と明記し、通常取得計画・L2・選抜・割安評価に自動採用しない。

<a id="frb-z1-private-credit"></a>
#### FRB Z.1の私募融資（公表版）

[FRBの四半期公表](https://www.federalreserve.gov/releases/z1/)から、私募融資の残高（F4.4.s、期末・非季調）と純取引フロー（F4.4.t、季調年率）を取得する。いずれも原単位は10億ドル。総計・BDC・私募融資ファンドの3区分だけを調査用L1に保存し、既存の日次FRED取得、L2選抜・指標スコア、L3個別評価、配信には接続しない。四半期表示、FRBの公表日、実際の取得時刻（UTC）を別扱いとし、当時未公表の値を利用可能だった値にしない。

対象公表日が両表で一致した正規の応答原本を保持し、実取得URL・取得時刻・SHA-256を記録する。公表日の推測で日付付きURLを作ったり、`current` の後続版で旧版を埋めたりしない。取得・照合が失敗した場合は正本と過去版を変えない。

受入はworkflow成功だけでなく、保管先の2原本からSHAと同じ公表版の値を再現できること。[9月版](https://github.com/koumatsumoto/baibai-loop/actions/runs/49226836628)・[12月版](https://github.com/koumatsumoto/baibai-loop/actions/runs/49226928996)は取得済み。再確認は下記の読戻しを使う。総フローの2026年Q2は9月版105.7、12月版91.1、Q3は12月版104.5。Q2の2版を上書きせず、前期差は同じ12月版同士で計算する。この統計は借り手別の満期や資金調達の成否、実現損失を示さない。

新たに保存する公表版、または訂正公表が確認できた版だけ、[取得workflow](../.github/workflows/cloud-frb-z1.yml)を手動で実行する（定期起動なし）。公表日と最新観測四半期を指定し、`source` は対象版が現行なら `current`、公式アーカイブを確認済みなら `archive`。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-frb-z1.yml --ref main \
  -f release_date="${RELEASE_DATE:?}" -f expected_quarter="${EXPECTED_QUARTER:?}" -f source="${Z1_SOURCE:?}"
```

保存済みの版を確認するときは既存の私有ストアから `economic-native/frb-z1/v1/releases/<公表日>/<原本ペアのSHA-256>/release.json` を読む。ペアのSHA-256は、残高のSHA-256、LF、フローのSHA-256、LFを連結したバイト列から計算する（各原本のSHA-256は小文字16進）。マニフェストは2原本（`stock.html`、`flow.html`）の書込みと読戻しが成功した後にだけ確定する。マニフェストの取得情報と同じパスの原本を照合し、成功runとattemptは別に記録する。書込みは既存キーを上書きしない。同一バイトの再取得は最初の取得時刻と出所を保持したマニフェストを再利用し、同じ公表日でも訂正で元のバイトが異なれば別のペアとして保存する。前の受領を読むためにFRBへ再取り込みしない。手元で取得・照合だけを行う場合は次を使う（出力先は存在していないディレクトリ）。本番保存は行わない。

```bash
node tools/experiments/z1-private-credit/acquire.mjs 2026-09-11 "${LOCAL_Z1_COPY:?}" archive 2026-Q2
```

<a id="pmi-public-articles"></a>
PMIはS&P公式PDFの日本/米国製造業headline・サービスBusiness Activity Index。ISM/Output/Composite、旧値/snippet、拒否後fallbackで代用しない。原文/抽出・速報/確報・対象月・公表/配信時計を分け、完全PITとしない。

<a id="指標観測とregistryの修正"></a>
登録系列の一覧にDBは不要（元系列コード・取得方式も一覧で確認できるが、登録は受領の証明ではない）。読取と検証では、既定で[取得した経済DB](#fixed-release-read)を使う。別の作業コピーを読む場合は、両方に同じ `LOCAL_INDICATORS_COPY` を渡す。

| 確認するもの | コマンド |
| --- | --- |
| L1の取得元（`source_id`） | `uv run baibai-jobs acquire-economic list --format json` |
| L1の保存済み原数値・原レコード | `uv run --offline --no-sync baibai-jobs acquire-economic read boj-new-long-loan-rate --start 2025-10-01 --end 2026-10-31 --db "${LOCAL_INDICATORS_COPY:?}"` |
| L2の経済系列（`series_id`、派生系列を含む） | `uv run baibai-engine market-context indicators list` |
| [指定日を基準に再計算した経済指標](../docs/reference/model-observations.md#reading) | `uv run baibai-engine market-context reading --asof "${ASOF:?}" ${LOCAL_INDICATORS_COPY:+"--db=$LOCAL_INDICATORS_COPY"}` |
| 保存済み経済原本の整合 | `uv run baibai-jobs validate-market-context-stores ${LOCAL_INDICATORS_COPY:+"--db=$LOCAL_INDICATORS_COPY"}` |

L1の範囲読取は指定した保持済みDBの現行読取規則（採用記録があればその原本、なければ保存済み最新受領）で観測日順に返す。読めたことは本番採用の証明ではない。正本または原本を保持するcopyを指定し、値を含まない取得計画seedの収録日を原数値とみなさない。各 `days[]` の保存受領 `fetched_at` と別確認 `checked_at`、未加工の `records` を保持する。行がない日、保存された空レコード（周期外の空日を含む）、原本の明示nullは別で、いずれも0に置き換えない。取得・公表日時が異なる点を同一公表版や過去時点の利用可能値とみなさない。[文書型の固定公表版読取](#economic-acquisition)（`--published-on` と `--cutoff`）と範囲読取は併用しない。保管中の最新公表版が必要なときは `uv run --offline --no-sync baibai-jobs acquire-economic read mlit-prime-construction-orders --latest-retained --cutoff "${CUTOFF:?}" --db "${LOCAL_INDICATORS_COPY:?}"` で、指定時刻までに受領済みの公表日鍵（既存住宅販売量・元請受注・信用保証協会・METI ITA・厚労省労働経済動向調査）の最大を選び、同じ固定版readerで公表日・受領時刻・本文SHAを返す。提供元の現行版を照会せず、CIC年度鍵やPMI等は対象外。

受領時刻が不明なら、範囲読取に `--list-receipts` を指定し、保持受領の時刻・日数・原レコード数と非空日の両端を確かめる。非空には原本の明示nullも含み、受領一覧は観測期の充足・採用・公表時点を示さない。

中国の不動産は明示取得専用の研究L1。

- [国家統計局の全国不動産開発・販売表1](https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966081.html)（`world_nbs_cn_property`）は2026年1–11月の年初来累計、投資・着工/新販売面積・開発企業到位資金と内訳国内貸出・既存住宅網簽面積の原数値（億元/万㎡）と公表の比較可能前年同期比を別に保持する。上海公表時計と実受領を分け、11月単月や住宅価格にはしない。[国家統計局利用条件](https://www.stats.gov.cn/wzgl/202302/t20230217_1912857.html)に沿い公表元を明記。Catalogの明示URLだけを取得し、次の新公表は公式表・定義を確認してURLを更新する。長期月次は正規の提供を確認するまで補わない。
- [BIS選択住宅価格](https://data.bis.org/topics/RPP)（`world_bis_cn_property_prices`）は公式ZIP原本の中国70都市既存住宅（[定義](https://www.bis.org/pages/statistics/pp-documentation.pdf)、2016Q1以降）の名目/実質・2010年=100指数と公表前年比を区別。2016年前年比は対象変更をまたぐため比較対象外、2017年以降を同定義の比較に使う。実受領以前の完了期全体を読み、最新期を古い要求で切り落とさない。[BIS利用条件](https://data.bis.org/help/legal)を守り出典・非公式翻訳を明示し、全国住宅価格や販売/企業財務ではない。
- 固定DBで各IDを `acquire-economic read <source-id> --latest-retained --cutoff "${CUTOFF:?}" --db "${LOCAL_INDICATORS_COPY:?}"`（NBSは最新報告期、BISはcurrent受領原本）または `--list-receipts --cutoff ...` で読む。原本採録は[初回履歴手順](#economic-first-history)または必要な版だけの名指し取得。両者は日次・World handoff・L2・選抜へ自動採用しない。

文書型で受領済みの旧公表鍵や訂正版が不明なら `uv run --offline --no-sync baibai-jobs acquire-economic read mhlw-labor-economy --list-receipts --cutoff "${CUTOFF:?}" --db "${LOCAL_INDICATORS_COPY:?}"` を使う。同月前年と当年の実公表鍵（2025-12-23／2026-12-22）など、実受領済みの `request_key`・`fetched_at`・URL・content type・metadata を、同一鍵の複数受領も含めて本文未読で列挙する。CICのキー（例 `FY2025`）も日付に変換しない。各原本の既存固定readerがある場合は対応する `--published-on` または `--fiscal-year` と列挙した受領時刻を `--cutoff` に指定して、その受領の本文を別途照合する。列挙だけでは本文・SHA・公表時点・L2採用を証明せず、取得計画seed・外部取得・欠測補完は行わない。観測範囲・他の文書読取modeとの併用なし。

同じ受領版だけを比較するときは、範囲読取に `--fetched-at "${FETCHED_AT:?}"`（タイムゾーン付き、実保持の `fetched_at`）を加える。指定source・範囲・受領時刻が完全一致する行と原レコードだけを返し、`not_retained_ranges` はその受領で行を保持していない暦日範囲（両端含む、経済観測期の欠測数ではない）。保存された空レコード・原本の明示nullはそのまま返す。後日の確認時計・現行採用値や別受領で補わず、過去時点の公表版や利用可能性を再現する機能ではない。文書型・`--cutoff` とは併用しない。

月次等の原行を見たいだけなら明示 `--nonempty` を範囲読取（現行採用または `--fetched-at`）に付ける。既存版選択後の空レコード日だけを出力から省き、明示null・0等を含む原行は残す。`empty_days_omitted` は省略した保存済み空レコード日数、固定受領の `not_retained_ranges` は省略前の全保持日から計算するため変わらない。欠測の補完・旧受領への切替え・完全性の認定ではなく読取表示だけの縮約。`--list-receipts`・文書型とは併用しない。

原本の整合確認はL2の算式やL3の判断の検証ではない。

原本の訂正は再取得か明示的な再構築で行う。取得条件はL1、系列や算式はL2で変更する。算式だけの変更で再取得しない。手元の削除はクラウドへ反映せず、経済原本を更新したときだけ公開する。

**PMIの公表翌週。** `uv run python -m tools.pmi_manifest --dry-run` は公式の掲載状況を照会するが、リポジトリの登録表は書き換えない。過去の月に欠けがあっても、検証できた最新の確報はその月だけ登録できる。間の月は欠測のまま残し、最新月の値で補完しない。確認だけならここで終える。更新する場合だけ `uv run python -m tools.pmi_manifest` を別に実行し、終了結果と差分を確認して対象月を取得し、公表値を照合してからcommitする。URL訂正/同URL差替えと抽出式変更を分け、式だけなら保存PDFを再読する。403で通知が省略されてもUNAVAILABLE/Actions失敗は残り、未公表と推定しない。

<a id="article-acquisition"></a>
### 記事

TSRデータインサイト・日銀新着の定期収集と、その他の媒体を含む手動一括取得は終了した。[必要時の企業調査](../docs/reference/stock-assessment.md#recent-news-research)で発表元の一覧から原文を読み、判断に使った出典を残す。[経済原本](#economic-acquisition)（日銀の経済数値を含む）と[数値の外部評価](#external-assessment-acquisition)は同じ入口で継続する。

日次は現行Marketから始める。旧releaseの記事本文・観測・抽出・投影は復元・再発行せず、移行・削除もしない。`baibai-engine articles` は固定releaseの `list`・`get`・`exact-evidence` だけを提供し、原本の新規保存・抽出の書込み・再投影は行わない。必要な出典だけを次の手順で読む。

Lakeに記録した出典は指定の固定releaseで同じID・hashを照合する。stageだけが分かる場合は、元のstage ID・manifest SHA・receipt ID・receipt SHAを指定する。固定パケットのDBを読み取り専用で開き、指定した受領の本文を私有ディレクトリに出す。304の原本は同じ内容の別受領ではなく、その304が指定する元200。

```bash
uv run baibai-jobs article-evidence --source "${SOURCE:?}" --stage-id "${STAGE_ID:?}" --manifest-sha256 "${MANIFEST_SHA256:?}" \
  --receipt "${RECEIPT_ID:?}" "${RECEIPT_SHA256:?}" --directory "${PRIVATE_OUTPUT:?}"
```

固定stageの読取は、Lakeへの所属や抽出成功の証明ではない。原本が照合できない場合は出典を未確認とし、現在のWeb本文で置き換えない。

### JPX PDF

JPX決算予定/規制は `uv run python -m baibai_jobs.integration.source_handoff acquire --source <SOURCE> --asof <DATE> --directory <PRIVATE_DIRECTORY>` で原本だけ取得する。SOURCEは `jpx-earnings` または `jpx-regulations`。部分受領も同じモジュールの `stage --source <SOURCE> --stage-id <UNIQUE_ID> --directory <PRIVATE_DIRECTORY>` で保存し、L2は通常の統合で作る。

決算予定・規制の加工表は、個別の銘柄評価が使わなくても[現行Lakeの必須データ](src/baibai_jobs/publication/policy.py)である。表示だけの時価更新はJPXのParquetを取得しないが、現行releaseが参照するmanifestは照合する。JPX原本のLake表には、監理・整理の確認や企業財務・資本異動に使う本文も混在する。これらを退役するなら取得・公開・読戻しを先に切り替え、現行参照と未統合の受領に不要になった対象だけを整理する。

JPXの `needs_explicit_recovery` は、まず原本と失敗記録を読み取り専用で照合する。次の `plan` は照会ではなく、指定した受領だけを選び、現行のEDINET一覧・ZIPの組を示すメタデータと選択時刻もR2に記録する。複数件は `--recover-jpx-stage` を繰り返す。

```bash
uv run python -m baibai_jobs.integration.sources plan --directory "${PRIVATE_RECOVERY_DIRECTORY:?}" \
  --recover-jpx-stage "${SOURCE:?}" "${EXACT_STAGE_ID:?}" "${EXACT_MANIFEST_SHA256:?}"
```

他の未処理分や外部評価は混ぜず、元のID・ハッシュ・受領時刻を保つ。未反映の変更を単独で再統合する場合は、最新の正本から同じ公開用leaseで `apply` し、`applied.json` の対象stageが `applied=true`・`failed=false` のときだけ `model-integration` → 読み戻し → `seal` へ進む。原本が揃っていないstageは再適用しない。`apply` や `seal` の終了値0だけでは個別の回復を示さない。同じ作業先を読む `baibai_jobs.integration.sources check` の `failed_handoffs` で対象の失敗を確認する。回復したstageには `recovered-<hash>.json` が残る。元の失敗記録は消さず、通常の計画・再開では再選択しない。

明示PDFは既知URLで取得済みの原本だけを`financial-pdf-source --receipts <JSON> --directory <NEW_PRIVATE_DIRECTORY>`へ渡し、daily自動取得へ加えない。HTTPなしで実UTC/bytes/hash等を検査するため、mtime/公表日で時計を作らない。生成後はintegration.source_handoff stageへ--source jpx-financial-pdfs（完了転換・確認済みの株式交換完了通知・法定事後開示・ToSTNeT-3による確認済み形式の普通株式取得結果・日本基準の通期・第1四半期決算短信の確認済み表形式による後発事象の普通株式払込完了・締結が明示された上場承継先への株式移転計画は--collection capital_actions/--source jpx-capital-actions）を渡す。株式移転計画は受領時点の開示として保持し、完了・発行株数・保有数量・上場廃止の実績には変換しない。未対応の訂正・撤回等も原本を保持して要確認とし、先行計画の存続を確認済みとは扱わない。現行はTDnet全日付の一覧を自動収集しない。保有・選抜銘柄の臨時報告（180/190）や題名は要確認の候補に留め、通常の適時開示は公式TDnet一覧の公表時刻・銘柄コード・開示ID・題名を照合する。法定事前・事後開示は通常の適時開示一覧と別の[縦覧書類［その他］](https://www.jpx.co.jp/listing/co-search/01.html)で銘柄コード・開示ID・題名・公式掲載記録を照合する。公表時刻が提供されない場合は署名日やPDF名から補わず、実受領時刻を保持する。いずれも該当PDFを有限受領する。一覧だけで計画を観測済みとせず、全銘柄の開示を網羅したとは扱わない。会社の業績予想だけを確認する取得済み原本は同じコマンドに `--purpose forecast` を付ける（`financial_statements` のみ、実績比較PDFと区別）。同じ `jpx-financial-pdfs` stage・readbackを使い、範囲/撤回/未開示等の観測結果と開示番号、通期、連単、本文SHAを確認して採用する。受領前の既発行世代は書き換えず、数値の幅を点へ変換しない。選択/訂正basisは[観測reference](../docs/reference/model-observations.md#reported-comparisons)へ。

EDINETの取得・facts・再抽出は[独立L1の手順](#edinet-list-native-l1)へ。

<a id="external-assessment-acquisition"></a>
### 外部評価

[数値の取得枠](../.github/workflows/cloud-external-assessment.yml)はMonexと株マップ。個社TradingViewは[必要時のL3調査](#tradingview-expectations)だけに使う。楽天・みんかぶの数値は[廃止判断](https://github.com/koumatsumoto/baibai-loop/issues/1820#issuecomment-6856119813)により新規取得・新しい評価への旧値採用をしない。旧原本や保持済みの隔離copyは読めるが、旧planから未試行pairを取得し直さない。ニュースやトウシル[記事](#article-acquisition)の扱いとは別。

通常TLS/proxyで有限銘柄を直列取得し、試行別private captureを診断用に保持できる。固定Marketへの直接importは廃止した。通常の統合は正規ready handoffからだけ原本と観測を採用する。

手元で新たに2銘柄を取得する例。`PRIVATE_CAPTURE` は未使用の保存先を指定する。

```bash
uv run baibai-jobs external-assessment collect --source monex --tickers 7203 4436 --output "${PRIVATE_CAPTURE:?}"
```

`collect` が非0でも `status: captured` なら受領済みのcaptureは保存されている。これは診断資料であり、公開原本・型付き観測への採用ではない。

通常は下記の同じcycleを使う。別の全銘柄計画を明示してMonexを取得する場合は、`GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-external-assessment.yml --ref main -f source=monex -f "batch_id=${BATCH_ID:?}"` の `batch_id` に別labelを指定する。上の2銘柄や手元のcaptureを指定する操作ではない。

19:13 JSTの定期枠が未起動・未完で、現在の同じcycle（日付Dの19:13〜翌19:13未満）を前倒しする必要がある場合は、同sourceの待機・実行がないことを確認して `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-external-assessment.yml --ref main -f source=all -f "batch_id=${ASOF:?現在cycleの日付をYYYY-MM-DDで指定}" -f manual_current_cycle=true` を使う。片方だけならsourceを指定する。別labelを作らず自然枠と同じsource別固定planを初期化または再開する。元のdispatch時刻とqueue後の現在cycleが指定日と一致しない場合は取得・手渡しを開始しない。過去の固定planの再開は従来の正確なsource plan IDを指定する。

新規取得はその時点で利用できる日本株の取扱銘柄一覧で照会先だけを決める。中断した取得は、同じ照会で未試行だった対象と使用する抽出方式だけを引き継ぐ。過去の一覧や取引暦の復元は行わない。依存不足を全market再取得で迂回しない。同sourceを重ねずqueue後cycleを確認し、plan再作成/hash手修正をせず期限内未試行pairだけを進める。保存済みの失敗pairは同じplanでは再取得しない。別labelで新規planを作ると失敗分だけでなくその時点の現行一覧全体を対象とするため、通常は次のcycleで扱う。HTTP 401/403はそのsourceの当該passを止め、次の通常slotでは未試行pairだけを進める。

[外部評価summary](src/baibai_jobs/acquisition/external_assessments/cohorts.py)のstate_counts/reason_countsと取得ログのfailed_http_status_countsは保存状態の集計。failed_http_status_countsは非200で失敗したpairだけの内訳で、正常欠測やHTTP 200の解析失敗を含まない。provider_requestsは今回の呼出し、http_requests/response_content_bytesは再開前を含む[cohortの記録](src/baibai_jobs/acquisition/external_assessments/daily.py)であり、本文の新規保存数とは分けて読む。

新原本はretainedにのみ保存する。旧参照でも同じretained原本が検証できれば再開できる。原本がなければ停止し、旧rawからの複写や現在の再取得で埋めない。

[通常取得](../.github/workflows/cloud-external-assessment-source.yml)は公開用leaseの外で `acquire` → `ready --cumulative` と進む。`ready` が保存済みのstageを調べるので、別途 `inspect` は不要。同一の全件取得済みplanを再開した場合だけ、`acquire` が既読stageでexact ready・ACK・原本集合を確認済みなら、成功した同jobの出力で重複handoffを省く。不一致・未完・失敗・timeout・明示部分終了では従来どおりhandoffする。`ready_for_integration` は引き渡し済みで、公開完了ではない。共通統合が固定した集合を公開し、読み戻してから受領を確定する（ack）。同じplanにreadyが一つだけで本文SHAに対応するackがあればstageを再点検しない。この既採用候補のplan・ready・ack読取のみ通常R2で最大4並列とし、判定が確定しない集合・複数履歴・完了印・部分終了は従来の直列検証へ戻す。拒絶/停止時は新たな読取を開始しない。同じ一覧で完了印が未掲載なら初回の不存在照会も省くが、掲載された完了印は本文を確認し、未採用の集合は従来どおり完了印を選択前後に確認する。複数なら包含関係を確認し、後着の小さい集合で上書きしない。401/403/429や未完を理由にplanを自動で閉じない。残りを取得せず確定分だけで計画を閉じる場合は、型付き観測（正常欠測を含む）が保存済みの取得元を一つ選び、手動なら元の `batch_id`、定期ならその取得元の既存plan IDを `batch_id` に指定し、`-f operation=stage_confirmed_partial` で共通統合に渡す。pointer更新後にterminalの記録が失敗したら現状を読み、未確定なら新たにhydrateして再適用する。再開に使うのは確定済みstageのみ。未確定の試行や期限切れ原本の復元は保証しない。`history_digests` は保存後の比較基準で、更新前の全履歴の保全を証明しない。

保存原本の再解析が必要なときは、対象の試行を `uv run baibai-engine external-assessment rebuild-raw --db "${LOCAL_MARKET_COPY:?}" --attempt-id "${ATTEMPT_ID:?}"` で再解析する。展開時と同じ `--mirror` を必ず指定する。選択原本がmirrorにない場合だけ `--bucket baibai-stores` を指定し、同じ固定releaseに属する検証済みobjectを読む。元の受領日、対象L2の差分、直前/直後cutoffの値を確かめて[共通公開](#machine-publication)へ進む。取得元HTTPを再試行せず、未公開の旧copyは本番へ戻さない。

<a id="tradingview-expectations"></a>
### 個社TradingView

候補から選んだ企業でも指定銘柄でも、外部の個社予想が一株価値の仮説を確かめる材料になる場合に限り、利用を認められた範囲で参照する。対象期・通貨・観測時点が比較できない値は、割安度や条件別の見返りの根拠にしない。予想が見つからなくても、企業の一次資料で調査を続ける。

個社の一括取得や旧巡回の再開、日次への取り込みは行わない。旧受領と他の取得元が混ざった計画は引き継がず、必要な他の受領だけを現行の計画で扱う。[多市場の補助観測](#判断直前の多市場補助観測)も定期取得しない。

保管済みの受領を個別に診断する場合だけ、元の `result.json` の `snapshot_date`・`receipt_ids` と、WALを反映済みの同じ `receipts.sqlite` を使う。次の読取は評価列の欠落と正常な欠測を区別する。再取得やL2への再取込は行わない。

```bash
uv run python -m baibai_jobs.integration.tradingview_receipts \
  --sqlite "${LOCAL_RECEIPTS_SQLITE:?}" --asof "${CYCLE_DATE:?}" --diagnose-receipt "${RECEIPT_ID:?}"
```

原本が既知の私有stageにだけある場合は、[固定取得](src/baibai_jobs/integration/source_handoff.py)の `download --source tradingview --stage-id <STAGE_ID> --directory <新しい私有ディレクトリ>` で読み出せる。

### 判断直前の多市場補助観測

[TradingView MCPの利用条件（第27条）](https://www.tradingview.com/policies/#mcp-server)に従い、個人が明示して依頼した調査への、人が読む非公開の補足に限って利用する。保管用の取得・定期収集は行わない。旧 [market-daily](../.github/workflows/cloud-tradingview-market-daily.yml) の収集は退役し、旧runも再実行しない。日本株日次と価格・経済の正規取得は別。受領・stage済みの手持ちは通常の経済統合が扱うが、元データの再取得はしない。

すでに保存された資料を利用条件内で照合する場合は、[market-evidence](src/baibai_jobs/acquisition/market_context.py) の `download` に `--stage-id`・`--manifest-sha256`、`read` に `--receipt-id`・`--sha256` を指定する。保存済みの原本・銘柄評価・配信物を書き換えず、欠測や遅延を前回値で補わない。受領時刻は取引時計や公式終値の証拠ではない。

<a id="jquants-native-operations"></a>
## J-Quants native L1

`jquants-<source>-native` は原本をL1に保存する。L2の生成・公開は別工程。原本のない新しい空の保存先に限り、一度だけ `initialize` する。既存のheadの消失や移行失敗を初期化で回避しない。

`plan` と `acquire` には新しい作業先を `--directory` で指定する。ただし、[銘柄一覧の `acquire --asof`](#master-native-l1)は作業先を自動で用意する。中断時の `resume` は保存先のheadを確認するだけで、取得は再開しない。受領記録（attempt）が手元にあれば、元の作業先で `commit-work` を実行する。

| source | 明示取得範囲 |
| --- | --- |
| financial / price / master / calendar | --start / --end。master/calendarの--forceは明示訂正だけ。 |
| margin-alerts / short-sale-reports | --asof、任意--start。休場も公表確認。 |
| margin-interest | --asof、有限backfillは--start / --end。固定calendarが必要。 |

銘柄一覧は照会対象を選ぶための入力で、一覧自体をL2に再構成しない。[取引暦の再計算](#calendar-native-l1)には固定した入力と出力先を指定する。

日足・財務・信用取引・空売りの `rebuild-<source>-native` は `--work-directory`・`--start`・`--end`・`--output` を受け取り、投影と `input.json` を作る。Generationに保存した入力を使う場合は、元のdescriptor付きInputSnapshotを `--saved-input` に渡す。head/summaryに付け替えず、新outputを使う。欠損/改変/partialのL2や不適格な[投影cache](src/baibai_jobs/integration/native_projection_cache.py)は同じ固定L1の必要原本を再読・照合して再生成し、取得元には再照会しない。ただし通常の日次で、信用日々公表・空売り残高の前回発行済み入力が未受領日のみ（採用済み日のpartial・failed・heldなし）と証明し、同一selection・現行投影版・ParquetとSQLiteの完全一致を確認できた場合は、同じ採用原本の日だけ再利用する。J-Quantsの受領はnative L1で完結する。旧定期SQL handoffの予約形式は[通常の探索](src/baibai_jobs/acquisition/receipts.py)で読まず、J-Quants SQLを含む旧planも再生しない。取得済み全原本を照合した意味でも、旧stageを削除する指示でもない。日足・取引暦・信用日々公表・空売り残高の旧SQL受領が現行実行用コピーに残る場合、通常の投影は削除・移行せず停止する。別sourceの保存原本には触れない。

日足・財務と、投影済みの信用・空売りでは、保存入力の投影版が未記録・不一致なら、その入力からの再計算を止める。取得範囲が同じでも投影結果が同じとは限らない。今の採用値を確認する場合は[公開中のMarket/Runs](#fixed-release-read)を読む。現行原本から新しく計算する場合は別の出力先を使い、保存済みの入力・Generation・Selectionに付け替えない。旧commitや旧releaseは復元しない。

<a id="price-native-l1"></a>
**日足。** 正常空L1と価格0行の公開拒否は別。native暦で休場を証明できる未試行日だけを公開coverageから除き、raw不足は残す。各日を固定L1から再投影する。同じ作業SQLiteは他のwriterと共有しない。

[J-Quantsの告知](https://jpx-jquants.com/ja/spec/release)により、2026-12-28に日足APIの `MktCap` キーがなくなる。市場入力は欠測のまま取り込む。企業財務モデルは提供元の時価総額を複製せず、確定終値と自己株式控除後株数から求める。バリュエーションAPIは無約定日に基準値段を使い、日足APIとは算出株数の定義も異なるため、その値で終値や時価総額を補わない。切替後は最初の通常取得・日次を確認し、この確認のための再取得はしない。

日足の冷再構成は `input.json` のある新出力だけを完了として扱う。中断でマーカーのない出力が残った場合は別の新規出力先を使う。保存入力に固定暦がないときは未試行日を休場扱いしない。

`--saved-input` を渡さない日足CLIは、開始時に現在のL1 headを一度固定する。`--work-directory` に置いた旧 `head.json` や過去のattemptは入力にならない。元の失敗attemptに結び付く保存InputSnapshotがなければ、元attemptの再現としてはそこで止める。現行headを診断する場合は別の新しい出力先を使い、同じ日付でも過去の選択に付け替えない。

**日本株の日足を確認・更新する。** いま不足している工程だけを選ぶ。

| 状況 | 次にすること |
| --- | --- |
| 保存済み日足の有無を確かめたい | 下の読取専用 `jquants-price-probe` で、指定日とその前6暦日の投影行数・受領状態を確認する。提供元への照会もR2への書込みもしない。 |
| 引け後の対象立会の日足がまだ届いていない | 正本の日足 `head.json` で対象日（`ASOF=YYYY-MM-DD`）の受領がなく、同日・同ソースの待機中・実行中の取得と、競合する書込みがないことを確認する。日足だけが必要なら、`GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-price -f "asof=${ASOF:?対象日を指定}"`。共通J-Quants取得queue内で対象日1日だけを確認し、採用済み原本から未解決のない非空投影を再現できれば `target_receipt=already_retained` として提供元へ照会しない。未確認なら対象日の日足を最後のページまで取得して正本R2に保存するだけで、Marketやモデルへの採用は別。保管原本の読取/整合失敗を未取得とみなして自動再照会しない。通常の市場入力一式が必要なら、[市場取得](../.github/workflows/cloud-market-sources.yml)を `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-market -f "asof=${ASOF:?対象日を指定}"` で起動する。 |
| 日足は受領済みだが選抜は更新前 | 取得を繰り返さず、到着後の[共通統合](#daily)で反映する。米国入力を取り直す必要がなければ `scope=saved-inputs` を選ぶ。 |

`jquants-price` は明示日付・予定引け後に限る。休場や未配信の正常空原本の受領と、非空の日足・採用の確認は別である。意図的に同日の訂正を再照会する場合だけ、認可済み環境で他のJ-Quants取得と重ねず、既存の `uv run --offline --no-sync baibai-jobs jquants-price-native acquire --start "$ASOF" --end "$ASOF" --revision-overlap-days 0 --directory "${WORK:?新規作業先を指定}"` を使う。

読取専用の確認例（`ASOF` はモデルの基準日ではなく、確認する日足の立会日）：

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-price-probe -f "asof=${ASOF:?確認日をYYYY-MM-DDで指定}"
```

probeは7日分を表示する。集計が合格するのは、指定日に採用済みの日足原本と投影の受領IDが一致し、投影が正常かつ非空で、失敗・保留・不完全な応答がない場合だけ。ほかの6日や全収録期間の充足は保証しない。通常取得の `received_raw_rows` は対象日の原本行数であり、全銘柄に有効な終値があるという意味ではない。選抜への反映は、[公開中のRuns](#fixed-release-read)で日本株の世代・選抜と対象立会の価格を確かめる。

<a id="financial-native-l1"></a>
**財務。** [`rebuild-financial-native --saved-input`](src/baibai_jobs/integration/financial_native.py)は、同じ投影版の固定native入力から財務の派生表を再構築する。日次が採用した財務は、そのGenerationの `inputs["financial"]` に固定したnative入力で確認する。旧Parquet `jquants.fin_summaries` は現行Lakeの必須データではない。`--saved-input` なしの診断は起動時の固定原本を現行版で投影し、公開値の読戻しとは区別する。

会社予想の改定や実績との差が買付判断に効く場合だけ、比較する公表日ごとに同じ固定入力を読む。`SAVED_INPUT_JSON` は対象Generationの `inputs["financial"]` 全体を保存したJSONとする。提供元への照会やR2への書込みはしない。

```bash
uv run --offline --no-sync baibai-jobs rebuild-financial-native \
  --saved-input "${SAVED_INPUT_JSON:?固定財務InputSnapshot}" \
  --start "${DISC_DATE:?公表日をYYYY-MM-DDで指定}" --end "$DISC_DATE" \
  --output "${NEW_OUTPUT:?新規出力先}" --work-directory "${WORK:?作業先}"
```

`financial_summaries.parquet` の `ticker` で絞り、`document_payload` の開示時刻・開示番号・書類種別・連単と対象期を揃える。[財務summaryの項目定義](https://jpx-jquants.com/ja/spec/fin-summary)に従い、前年度末の翌年度初期予想（例：`NxFOP2Q` / `NxFOP`）と期中予想（`FOP2Q` / `FOP`）、業績予想修正書類（非連結予想は `FNCOP2Q` / `FNCOP` など）、当期実績（`OP`）を分ける。空欄をゼロとせず、変更の有無は発行体原典で確かめる。中間期の営業利益の予想超過を通期の株主利益や株主に残る現金に自動加算しない。`financial_receipt_status.parquet` と `input.json` の受領・投影状態を確認し、保存されていない旧版は復元しない。現在の固定入力で読める数値が当時利用可能だったとは限らない。

定期財務取得は平日18:13 JSTの `financial-edinet-facts` 枠。Standard等の[公式更新目安](https://jpx-jquants.com/ja/spec/data-update)は18:00速報・翌00:30確報で、取得・統合への到着は保証されない。下の手動取得も同じ[通常計画](src/baibai_jobs/integration/source_handoff.py)を使い、`asof` の7日前から当日までの8暦日と、取得範囲内の欠落・失敗・保留日を再照会する。特定の一日だけを指定するコマンドではない。

早期更新が必要な場合は、手動取得の前に `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow cloud-market-sources.yml --branch main --limit 10 --json databaseId,event,headSha,createdAt,status,conclusion` で定期・手動の候補を探し、対象日の `jquants-financial` 取得ジョブを[同じrun・attemptで確認](#check-action-run)する。同じ取得が待機・実行中か、必要な原本が受領済みなら重ねて起動しない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-financial -f "asof=${ASOF:?基準日をYYYY-MM-DDで指定}"
```

[J-Quantsの財務訂正](https://jpx-jquants.com/ja/spec/fin-summary)には通常、新しい開示番号（`DiscNo`）が付くが、2026-11-16以降は同じ番号の値がフラグなしで上書きされる場合がある。過去日の訂正は差分cursorに現れず、通常計画も窓外の取得済み正常日までは再確認しない。調査対象の数値に影響する訂正は、まず発行体の原典と保存済みの受領を照合する。同じ開示番号で上書きされた訂正版が未受領で、L1への反映が必要なときだけ、認可された環境で他のJ-Quants取得と重ねず、元の開示日（`DiscDate`）を開始・終了の両方に指定して取り直す。受領済みの訂正が採用されたかは、手元の同じ固定世代を[個社照会](#reviewed-opportunities)で確認し、その版を読めなければ採用未確認とする。

```bash
uv run baibai-jobs jquants-financial-native acquire --directory "${NEW_WORK:?新しい作業先を指定}" \
  --start "${DISC_DATE:?元の開示日をYYYY-MM-DDで指定}" --end "$DISC_DATE"
```

新しい受領の日付・取得結果を確認し、必要な[日次統合](#daily)へ進む。再取得は今返る値の確認で、訂正前の値や訂正が反映された時刻は復元できない。日次の再実行だけでは財務を再取得しない。

財務summaryの[API枠](https://jpx-jquants.com/ja/spec/rate-limits)はプラン共通60要求/分で通常plan枠とは別。現行のJ-Quants共通queueはこれより保守的な実装上の直列化であり、時刻変更では外さない。`financial-edinet-facts`は枠名で、土日は従来どおりEDINET factsだけを取得する。

通常J-Quants取得のログでは、`target_receipt` は指定日の原受領、`jquants-market.independent_l1` と `jquants-financial.outcomes` は今回の取得全体の結果件数を示す。信用残の未確認日・未確定要求は件数（`unknown_calendar_days`・`unknown_incomplete_requests`）も確認する。未実行や結果生成前の停止を0件の正常受領とみなさず、L2採用とも区別する。

<a id="master-native-l1"></a>
<a id="calendar-native-l1"></a>
**取扱銘柄一覧と取引暦。** [外部評価](#external-assessment-acquisition)の照会対象と、価格・信用などが使う立会日は別に決める。定期取得では、原本で当日の現物休場を確認できたら一覧を照会せず、直近の一覧を保つ。暦が不明・一部受領なら休場とはみなさない。日付を指定した手動実行で過去日を処理しても、現行一覧は更新しない。定期枠が日付をまたいで遅れても、価格・信用などの対象日は変えない。実行当日の現物立会を暦原本で確認できたときは一覧だけを当日で取得する。当日が休場で、対象日が暦原本で確認できる直近の現物立会日なら、その日の一覧を使う。暦が不明なら現行一覧を更新しない。更新または同版確認時に出る `listing_master_current.session` は一覧の日付であり、価格の対象日とは異なりうる。`listing_master_current.status` は取得側の結果であり、実際の現行一覧は[取扱銘柄一覧の固定読取](src/baibai_jobs/integration/listing_master_current.py)で対象日・取得元・対象銘柄を確認する。

masterは明示した日付を取得し、過去L2を使わない。`jquants-master-native acquire --asof`は指定日の間を埋めず、未来日を拒否する。取引暦の日次取得は対象日の7日前から45日後までの未受領日だけを照会する。窓外の過去日に欠けがあっても当日分を止めない。過去の暦が必要な場合は `jquants-calendar-native acquire --directory <NEW_WORK> --start <DATE> --end <DATE>` で新しい作業先と期間を指定する。いずれも空応答や一部受領を完了とは扱わない。

日付不正で利用できないcalendar原本も残す。新しい価格の休場証拠は対象日・日別内容SHA・区分を採用原本と照合し、旧Selectionの再生は休場判定の要件にしない。日付契約の切替時は、既存headを固定して有効な採用日をすべて原本と照合する。価格の休場候補だけでなく、取引日を使う信用・取扱銘柄一覧等の経路も同じ暦を参照するため。旧取得処理が残っていないこととhead同一性を確認し、不一致があれば該当期間だけ新しい受領として明示訂正する。通常dailyで全期間は再取得しない。

新しく固定する暦の投影は、採用rangeの同じ読取で対象日・内容SHA・区分・受領時計を照合する。不一致は元の受領を保ち、休場ではなく不明とする。日次の価格証明・信用残の対象日判定は同じ検証結果を使い、信用残は週内の金曜まで必要な場合だけ参照する。保存済みの暦は現行の投影版だけを読み戻す。版の記録がない入力は再生せず、通常のモデル生成で、保持している原本から現行の暦を固定し直す。

保存済み入力で指定した取引暦を、新しい出力先に再構成する。銘柄一覧の取得は不要。

```bash
uv run baibai-jobs rebuild-calendar-native --saved-input "${SAVED_INPUT_JSON:?}" --output "${NEW_OUTPUT:?}"
```

取扱銘柄一覧そのものが必要な場合だけ、取得する日付を指定する。

```bash
uv run baibai-jobs jquants-master-native acquire --asof "${FIRST_SESSION:?}" --asof "${SECOND_SESSION:?}"
```

一覧の明示取得は成功時だけ一時workを整理する。失敗/未充足時に表示されるworkの日付directoryを保持し、受領済みattemptの公開結果を解決するには`jquants-master-native commit-work --directory <WORK>/<DATE>`を使う。元受領の時計/UUIDを変えず、公開結果が不明なまま再取得しない。machine自体が失われた場合のlocal work保持までは保証しない。

<a id="margin-alerts-native-l1"></a>
<a id="short-sale-reports-native-l1"></a>
**日々公表銘柄・空売り報告。** `--asof` は取得の終了日。[取得計画](../engine/src/baibai_engine/data_collection/providers/jquants/full_day_native.py)は直近の再照会に加え、保持範囲内の古い欠落・失敗・保留日も含む。特定の一日だけなら `--start` と `--asof` に同じ日を指定し、`plan` で対象日を確認する。

`commit-work` の `unresolved` に失敗・保留が残っていないかを確かめる。公開まで同じ入力の識別情報（selection/seal）を引き継ぐ。正常な空応答も受領済みだが、全期間で0行なら[公開条件](src/baibai_jobs/publication/policy.py)を満たさない。架空の行を補わない。

<a id="margin-interest-native-l1"></a>
**週次/全銘柄日次信用残。** 日次取得はL1に残すが、通常のモデルや選抜は残高を使わないためMachineへの投影・公開はしない。個別銘柄の需給調査は原本の5文字コードと残高日を指定し、現在採用している版を直接読む。

```bash
uv run baibai-jobs jquants-margin-interest-native read --directory "${NEW_READ_WORK:?}" \
  --code 70790 --balance-date 2026-12-28
```

採用原本の1日分だけを読み、原行と原本receipt・確認時刻を返す。再取得やR2への書込み、全銘柄の投影は不要。行の不在・失敗・保留は0残高とは区別し、原本0行も日次の取得充足とはみなさない。過去時点の採用版を復元するものではない。日次の残株数は信用取引の残高、金額は約定代金であり時価や将来の約定・空売り全体ではない。[公式仕様](https://jpx-jquants.com/ja/spec/mkt-margin-int)

期間比較や全銘柄の調査には下記の投影を使う。信用規制・空売り報告は別系列。取得・公表確認に必要なnative暦を先に保持する。planの暦不足を確認し、unknown_calendar_days/unknown_incomplete_requestsを休場にしない。週次は2026-09-18残高まで、日次は2026-09-25からを扱い、9月19〜24日の系列を作らない。

週次の空充足には実確認JST日より前の後続2営業日、日次には後続1営業日の暦を使い、日次空は不足のままにする。最終週は公表日後に再確認し、未充足を残す。有限backfillへ今日までの全暦を要求しない。

```bash
uv run baibai-jobs rebuild-margin-interest-native --work-directory "${NEW_READ_WORK:?}" \
  --start "${START_DATE:?}" --end "${END_DATE:?}" --output "${NEW_OUTPUT:?}"
```

通常は保存済みの信用残と暦を使い、提供元には再照会しない。新しく期間を固定すると、原本は変えず、未保存の入力記述子をR2に書く。特定の暦での調査には `--calendar-head <calendar-fixed.json>` を指定できる。同じ入力で再調査するには、上のコマンドに `--saved-input <NEW_OUTPUT>/input.json` を加え、別の新規出力先を指定する。この場合、R2は読み取りだけでよい。信用残の入力は通常のGenerationには含まれない。

調査に必要な原本の欠落を確認した場合だけ、該当期間を `jquants-margin-interest-native acquire --directory <NEW_WORK> --asof <DATE> --start <DATE> --end <DATE>` で取得する。

<a id="edinet-list-native-l1"></a>
## EDINETの独立L1

一覧→ZIP/scope→L2を分け、通常source/手動refresh/TOBはnativeへ原本を先に確定する。通常のnative archive取得はmarket DBを読まず、固定一覧原本とsource scopeからZIP候補を決める。明示の `maintain-market refresh-edinet-metrics` は固定一覧をmarket SQLiteへ投影し、その一覧行からCSV ZIP候補を選ぶ。どちらも抽出済みmetricsに依存しない。共通統合・モデル・publisherはplan/applied.jsonの同じ固定一覧/archive pairを使い、欠落を現在headや旧stageで埋めない。旧固定release readerと明示cold再構築は残す。

head欠落を空initializeで埋めない。原本のない隔離環境だけで新規取得を始める。一覧とZIPを同じ隔離bucketに初期構築するときだけ、次の順に実行する。一覧には環境変数、ZIPには `--bucket` で同じバケットを指定する。失敗時はそこで止め、保存済みの原本から必要な工程だけ再開する。

一覧の `--start` と指標の `--lookback-days` は省き、両方の対象期間を `asof` の540日前から当日までの541暦日（両端を含む）に揃える。過去日を `asof` にしても、一覧は実行当日（日本時間）を先に照会する。

```bash
R2_STORES_BUCKET="${ISOLATED_BUCKET:?}" uv run baibai-jobs edinet-list-native initialize --directory "${NEW_LIST_INIT_WORK:?}" &&
R2_STORES_BUCKET="${ISOLATED_BUCKET:?}" uv run baibai-jobs edinet-list-native acquire \
  --asof "${ASOF:?}" --directory "${NEW_LIST_WORK:?}" &&
uv run baibai-jobs edinet-archives-native initialize --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_ARCHIVE_INIT_WORK:?}" &&
uv run baibai-jobs edinet-archives-native acquire --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_METRICS_WORK:?}" \
  --group edinet-metrics --asof "${ASOF:?}" &&
uv run baibai-jobs edinet-archives-native acquire --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_FACTS_WORK:?}" \
  --group edinet-facts --asof "${ASOF:?}" --initialize-facts &&
uv run baibai-jobs edinet-archives-native freeze --bucket "${ISOLATED_BUCKET:?}" --directory "${READ_DIR:?}"
```

手動source=allは一覧/stage成功後にarchiveへ進む。一覧失敗時はall内archiveを止め、有効一覧を確認できる場合だけ同asofのarchiveを再実行する。metricsは取得窓の一覧に未受領日があっても、固定一覧で判明した許可CSVを先に保持する。未受領日はlist_unavailable_days、失敗受領日はlist_failed_daysへ残し、取得全体は失敗のままにする。明示refresh-edinet-metricsも既知CSVを先に保存する。要求窓内に未受領日または最新一覧の失敗日が残る場合は、先着の有効一覧があっても既存metrics/coverageを変えず失敗終了する。窓外の失敗は停止理由にしない。L2の完全window条件を緩めず、一覧回復後は保存済みZIPを再利用する。保持docID/typeを再GETせず、L2成否/revisionを取得条件にしない。年次訂正の未保存分は同じ年次取得で扱う。CSV/XBRLともHTTP 401/403と、HTTP 200本文のStatusCode 401で当該passを止め、保存済みの部分原本を保ち、次の通常取得は未保存docID/typeだけを進める。

大量保有報告（書類種別350/360）のZIPは通常のモデル・評価の入力ではないため、一括取得しない。保存済み原本は変更せず、必要な案件だけ原典を個別に確認する。

一覧/archive未到着はdeferred_inputsで適格保存値を使い、到着後に再抽出する。解析失敗/原本破損を延期で隠さず、不正dayは正常投影を保ちながらsource-check失敗を残す。延期だけの継続とpartial/日別成功を分ける。誤orphanは現年度CSVを確保して次統合で回復し、全期間GETを代行しない。

<a id="edinet-research-facts"></a>
### EDINET factsの取得と読取

**事業別の公開値と返済期限別元本**は、固定リリースに収録された年次書類を1件指定すると、全Lakeの展開なしに読むことができる。`--release`・`--manifest-sha256` は調査用に取得した同じ固定release、銘柄・書類ID・正確な提出日時は利用可能な年次書類の識別に使う。現在の財務モデルが中間期の場合、直前通期は `financial.cash_bridge_sources.annual` から特定できる場合がある。訂正書類の場合も実際に使う書類を指定し、最新版や中間期の値を推定しない。

```bash
uv run baibai-jobs snapshots edinet-segments \
  --mirror "${MIRROR:?作業用mirror}" --bucket baibai-stores \
  --release "${RELEASE_ID:?}" --manifest-sha256 "${MANIFEST_SHA256:?}" \
  --ticker "${TICKER:?}" --doc-id "${DOC_ID:?}" --submitted-at "${SUBMITTED_AT:?提出時刻JST}"
```

対象書類の提出JST月の `edinet.segment_facts` だけを読み、原典の事業名・外部/内部込み売上の区別・利益定義・期間・連単・通貨・locatorを保つ。`value` は通貨の単位額（JPYなら円）である。地理別や最新四半期の構成を推定しない。

借入金・社債の返済期限別元本は、同じ引数で `snapshots edinet-debt-schedule` を使う。提出JST月の `edinet.debt_schedule` だけを読み、貸借対照表日・連単・債務区分・同日からの返済期限（月単位、例えば0〜12は1年以内）・通貨・原典locatorを保つ。`principal` は報告された円の元本であり、リース債務・適用金利・借換の成否・5年超を含む全債務ではない。年次の返済期限は直近四半期や今日の残高・期日に読み替えない。

完全なlocal mirrorを使う場合はbucket不要。未収録・欠測はゼロではない。[固定リリースを作業用SQLiteに展開](#local-release-hydrate)済みなら、同表 `edinet_segment_facts` と `edinet_debt_schedule` を照会できる。いずれも[任意の補足資料](../docs/reference/model-observations.md#edinet-research-facts)である。

銘柄と提出日（JST）で絞り、[訂正・取下げ後も利用できる書類](../engine/src/baibai_engine/data_collection/providers/edinet/annual_filings.py)と `source_doc_id` を照合する。日末の一覧から日中の状態は分からず、対象外でも書類がないとは限らない。比較時は対象期・連結範囲・通貨を揃え、抽出行だけで全債務や資金余命を判断しない。

**年次XBRLの継続取得**は、銘柄を限定せず、対象書類がある状態で初回のL1取得に成功すると始まる。公開済みfactで足りない個社資料は発行体の原本を直接参照する。作業用SQLiteへ保存・投影する `refresh-edinet-facts --ticker` は新規取得と抽出を絞るが、全体の開始日・取得範囲や保存済み年次XBRLの複写範囲は狭めない。

次は隔離環境の例。`--sqlite-path` は作業用SQLiteの指定で、原本と取得範囲はR2に書き込む。コマンドで指定した `R2_STORES_BUCKET` は `.env` より優先され、どちらにも指定がなければ `baibai-stores` が使われる。

```bash
(
  export R2_STORES_BUCKET="${ISOLATED_BUCKET:?一覧とZIPを保存した隔離バケットを指定}" &&
  uv run baibai-jobs maintain-market refresh-edinet-facts \
    --asof "${ASOF:?}" --initialize --sqlite-path "${STAGED_MARKET_SQLITE:?}"
)
```

取得をやり直すときは、公開待ちの原本があれば[先に確定](#公開失敗の再開)し、同じコマンドで未保存分を取得する。L2の抽出に失敗しても、L1で確定した取得範囲は維持される。

**再抽出**は同じSQLiteで `extract-edinet-facts` を実行する。`--initialize` を付けても継続取得は始まらない。手動取得で新たに複写するZIPは年次対象のXBRLだけ。[固定した一覧と全ZIPの再構築](#zipscopeの通常取得と固定consumer)でも、保存されていない原本は取得しない。`stored_on` は初回保存日（UTC）であり、公表日ではない。抽出失敗や書式未対応による0行と、原本の鮮度は分けて確認する。

### 臨時報告書の個別原本取得

通常の決算・年次facts取得では対象外の臨時報告書から、株式発行等による主要株主の異動を調べるときだけ、固定一覧で対象の1書類（書類種別180、様式053000、第19条第2項第4号）を指定できる。これは調査候補の原本取得であり、一覧の提出理由だけで増資払込や株数変動を証明したものではない。既存のarchive headを使い、選択済み一覧の受領IDを指定する。通常取得、年次facts scope、財務モデル、選抜は変更しない。

```bash
uv run baibai-jobs edinet-archives-native acquire-capital-action --bucket "${BUCKET:?}" \
  --directory "${WORK:?}" --doc-id "${DOC_ID:?}" --list-day "${LIST_DAY:?}" \
  --list-receipt-id "${LIST_RECEIPT_ID:?}"
```

選択済み一覧が不成立・指定IDと不一致・対象行の訂正/取下げ等を示すときは取得しない。原本はType 1 XBRL ZIPのみ、既存原本があれば再取得しない。受領時刻とSHAを保持し、原本の本文・表を調べるまでは完了や株数を確定しない。他日の訂正や後続の資本変動の確認は別途必要である。失敗時は通常のarchive ownerの回復手順に従う。

<a id="edinet-metrics-revision"></a>
指標の抽出・選択の意味が変わるときだけ metric revision を更新する。配置・import・再試行の変更や facts revision とは分ける。[固定した一覧とZIP](#zipscopeの通常取得と固定consumer)で隔離比較し、想定外の差や失敗があれば止める。切替時は[日次の明示受入](#daily)で公開前に照合し、公開後は[現在の正本](#fixed-release-read)を読み戻す。比較用や旧版のDBで本番を上書きしない。

### 公開失敗の再開

元のworkがあれば、一覧・ZIPとも同じworkの `commit-work` で公開して読み戻す。pending中は再取得しない。workflowがprivate failure stageを残した場合は、元のbucket・stage ID・sourceを確認し、下のどちらか一方だけを新しい作業先で実行する。

一覧（`edinet-list`）:

```bash
R2_STORES_BUCKET="${BUCKET:?元stageのbucketを指定}" uv run baibai-jobs edinet-list-native commit-stage \
  --stage-id "${STAGE_ID:?}" --directory "${NEW_WORK:?}"
```

ZIP（`edinet-metrics` または `edinet-facts`）:

```bash
uv run baibai-jobs edinet-archives-native commit-stage --bucket "${BUCKET:?元stageのbucketを指定}" \
  --stage-id "${STAGE_ID:?}" --directory "${NEW_WORK:?}"
```

同UUID・実UTC・初回bytes/stored_on/scopeを保持し、CASは最新headとのunionで明示再試行する。部分workで失ったheadを再作成せず、旧stageは保全して調査する。killやlocal/private両保存失敗まで回復を保証しない。

<a id="zipscopeの通常取得と固定consumer"></a>
### 固定consumerと旧copy

[SQL adapter](src/baibai_jobs/integration/edinet_archive_native.py)のrebuild_fixed_edinet_inputは保存pairから全ZIP/stored_on/scopeを再構成するため、plannerには使わない。必要CSVだけの比較は次を使う。候補の完成/partialと延期/parse失敗を分け、生成を通常公開への採用としない。

```bash
uv run baibai-jobs rebuild-edinet-metrics --saved-input "${SAVED_INPUT_JSON:?}" --output "${NEW_SQLITE:?}" --asof "${ASOF:?}" --lookback-days "${LOOKBACK_DAYS:?}"
```

手動のTOB退出値は、成立した現金TOBの普通株1株あたりの参考価格で、実際の受取額ではない。`maintain-market build-tender-offer-exits --saved-input <INPUT.json> --asof <DATE> --sqlite-path <MARKET.sqlite>` は保存したEDINET一覧と必要なtype=5のZIPだけを使う。再構築には `--saved-input` が必須で、旧SQLや最新headで補わない。JPX上場廃止一覧は指定のSQLiteから読む。`--asof` は提出日と上場廃止日の上限で、受領時点を再現しない。

必要なEDINET原本を読めない場合やJPX一覧が未投影の場合は、処理を止めて旧値を保つ。正常終了時は確定分だけで全件を置き換える。`resolved=0` でも候補（`candidates`）があれば、価格や成否が不明だった場合など、採用しなかった理由を `rejections` で確認する。

手動TOB退出値と東証の資本政策一覧は任意の補助資料で、日次の銘柄評価の必須入力ではない。企業行動や株主の取得権が結論を変えるときに、該当する一次資料を確認する。

v43の物理切替では、確認済み旧releaseの最新受入日・対象と同じ固定EDINET原本から新しいderived metricsを再構築する。新しい現行Marketへ旧版の過去日別derived行を混在させない。過去のimmutable release・L1原本はそのまま保持し、必要な過去日の意味比較はその固定入力と明示的なrebuildで行う。現在のcacheから過去のPITを自動補完しない。

旧SQL原本を含む作業copyは固定pairのkey・内容・初回保存日・scopeが照合できた時だけ原本cacheを除く。範囲外のZIP/scopeやnativeより早いSQL受領日は捨てずに停止する。全ZIPの再取得は不要。旧一覧cacheのあるhydrateには`--bucket`が必要で、初回の全体確認・必要なcompactの容量を確保する。[日次](#daily)は `sources plan` でEDINETの一覧とarchiveの組を固定し、同じ `sources apply` の `applied.json` を同じ基準日の `model-integration --integration-report` に渡す。固定一覧を投影し、raw SQLの複製・Parquetの再出力はしない。個別の比較から別の公開経路は起動しない。

匿名の取消・訂正で過去の発行体が分からない場合、旧tickerや採用順を現在値から復元しない。単独の解析で元の同定が必要なら、同じ固定pairの一覧を[一覧の投影](src/baibai_jobs/integration/edinet_list_native.py)で明示materializeする。既存の隔離・出所・revision・時計・factsの0行/失敗理由を保ち、cold再構築をwarm履歴/PITの完全再現としない。

<a id="保持とgc"></a>
## ローカルmirrorの整理

容量を調べるだけなら、ローカルmirrorで `uv run baibai-jobs snapshots inventory --root stores` を実行する。削除候補の確認は次の読取だけでよい。猶予期間を過ぎた到達不能なobjectと `plan_hash` を返し、削除はしない。native L1・共有固定入力・R2はこのGCの対象外。

```bash
uv run baibai-jobs snapshots gc --mirror stores
```

実際に削除するときだけ、同じmirrorの読取・生成・公開を止めてplanを取り直す。候補を確認し、その `plan_hash` を `PLAN_HASH` に指定する。基準は現在のreleaseだけで、過去の調査が使ったreleaseは保護しない。必要な旧releaseがあるmirrorでは実行しない。ロックが防ぐのはGC同士の競合だけなので、実行が終わるまでmirrorを静止させる。

```bash
uv run baibai-jobs snapshots gc --mirror stores --apply --plan-hash "${PLAN_HASH:?確認したplan_hashを指定}"
```

問題releaseは正しいstoreから前向き発行し、immutable Bucket Lockとmutable pointer/stagingを混同しない。

## 定期maintenance

- [東証の資本コスト対応一覧](https://www.jpx.co.jp/equities/follow-up/02.html)は、月末分が翌月15日を目途に掲載される。更新後に必要なら `uv run baibai-jobs maintain-market refresh-tse-capital-policy --sqlite-path "${MARKET_COPY:?}"` で取得する。
- [JPX上場廃止一覧（株式）](https://www.jpx.co.jp/listing/stocks/delisted/index.html)は個別の廃止決定に応じて掲載される。銘柄を確認するだけなら同一覧を読み、作業用Marketに新しい観測が必要なときだけ、月次の更新を待たず `uv run baibai-jobs maintain-market refresh-jpx-delistings --sqlite-path "${MARKET_COPY:?}"` で取得する。

両コマンドは指定した作業用Marketに原本を保存し、観測表を更新する。本番には反映しない。保存済みのJPX原本を再投影するだけなら `uv run baibai-jobs maintain-market rebuild-jpx-snapshot --bundle-id "${BUNDLE_ID:?}" --sqlite-path "${MARKET_COPY:?}"` を使い、再取得しない。

全履歴監査を定例化しない。[指値の集計](../tools/experiments/measure_limit_outcomes.py)は、依頼があった場合に、日本時間の指定日までに発生した買付予約を台帳から一括集計する。個別注文や売付の確認には使わない。日足安値と指値の差は、約定可否・逸失利益や指値の効果を示さない。

通知webhookのrotationは新規/再生成→DISCORD_WEBHOOK_URL更新→通常通知確認。旧webhookはDiscord側で消すまで有効。実credential変更は別の依頼範囲に従い、過去Screeningを再実行しない。

## 世界経済の観測配信

世界は投資判断の前段の観測であり、戦略の固定比較・個社評価・資産台帳とは独立する。世界用の公式原本は既存の経済正本の受領・確認・時点契約で保存する。更新するのは、実GDPの同一四半期、CPI・政策金利、実際の金融取引、出典のある政策イベントの最小範囲を確認できたときだけ。国際収支の資金移動は資産残高や証券だけの資金流入と混ぜず、金融取引の比較四半期をGDPと別に示す。欠測・取得拒否・定義不一致をゼロで埋めず、公表日と実受領時刻を区別する。

正式原本を経済正本に受入済みの場合のみ、既存leaseを使う独立の表示更新を一回起動できる。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-materialize.yml --ref main -f view=world
```

新規原本取得やAppの取得・更新は行わない。確認済み経済正本の一時コピーを一度だけ取得してSHA・schema・実受領締切を確認し、公開範囲の成立と既存配信との照合後、意味のある世代変更のみ `views/world.json` に条件付きで書き込む。同じ世代なら前の本文と公開時刻を保つ。失敗時に空の世界表示で置き換えず、自動再実行しない。leaseと配信読戻しの成功、認証済み `/api/world` の本文を確認する。世代変更は戦略ラボやL3の再発行を起動しない。作業完了後は一時の派生DBを残さず、調査に必要な固定入力・受領証跡を同一版で重複保存しない。正本や必要な唯一の受領原本は保持し、R2の過去データを自動削除しない。

市場判断の調査に使う場合だけ、既存の認証情報で読み戻しを固定する。新しい私有ディレクトリ `WORLD_READBACK` はGit外に指定し、同時点の調査・査読で再利用する。取得後の時刻を過去の情報締切に仮置きしない。

```bash
uv run baibai-jobs world-view read --receipt-dir "${WORLD_READBACK:?}"
uv run baibai-engine investment-judgment market-context world-input \
  --view "$WORLD_READBACK/view.json" --receipt "$WORLD_READBACK/receipt.json" \
  --asof "${ASOF:?}" --known-at "${AWARE_DATETIME:?}"
```

為替は既存 `ecb-fx` の採用受領行から円/外貨1単位を同じ実参照日で計算する。直近実参照月と過去60か月の月内最後の実観測（最大61月）だけを配信し、1/3/5年は同じ暦月の原観測で比較する。日次全原本はL1に保持し、欠測月・通貨を補間・直近値で代替しない。`--fx INR 2026-12-31` のように実日付を名指しし、取引実効レートや過去初回公表を主張しない。新規・既存の長期貸出金利は同じ観測月だけを比較し、最新月は原系列ごとに明示する。中小企業短観（資金繰り・貸出態度）と米SLOOSの符号は異なる。 `--credit fred-drtscilm 2026-10-01` のように実観測座標で最新または対応比較の一点だけを選ぶ。現行L1原本・受領時刻/完全応答確認で読み、欠測は補わず、個社借換・売買判定へ直接反映しない。

財・サービス実質輸出入のOECD QNA P6/P7は同四半期の実観測をGDPと並べる（日本税関の名目・相手先貿易とは別）。`--macro IN real_exports_qoq 2026-07-01` のように原観測座標を選ぶ。日本の船舶・電力を除く民需機械受注と米国の航空機を除く非国防資本財受注は、既存採用原本の名目季調月次・同じ系列の前月/前年同月だけを比較する。`--orders jp.machinery_orders 2026-10-01` 等で最新又は対照の実観測を選び、原本SHA/受領/確認時計を保持する。未観測は補わず、自動売買や企業受注・設備投資への直接換算をしない。 日本の賃金は原系列の同月名目/実質指数・前年同月だけを比較する。`--wage real 2026-10-01` 等は実際の原系列観測だけを選ぶ。直近3か月平均対前3か月平均は既存実質賃金6か月すべてがある場合だけ算出し、雇用者総所得や可処分所得・CPI再計算とは区別する。

米国の実質可処分個人所得（BEA [DSPIC96](https://fred.stlouisfed.org/series/DSPIC96)、2017年連鎖ドル・十億ドル・季調年率）は既存FRED受領・完全応答確認を利用する指定月次on-demand系列（日次groupに追加しない）。既存実質個人消費PCEC96と水準を差し引かず、同月の前年比を比較する。所得は個人税引後・物価調整済の国全体量で中央値ではなく、伸び率差は家計借入・貯蓄取り崩しの証明にならない。`--personal-amount dpi 2026-11-01` 又は `--personal-amount pce 2026-11-01` で各原系列の実観測を固定受領とともに選ぶ。

この出力は従来の `AssessmentInput` であり、固定世代・本文SHA・読戻しの実時刻・観測出典を持つ。市場判断を自動作成・発行するものではない。個社への伝達経路は実際の売上先、調達元、費用、契約・借換の一次資料で確認する（[市場環境判断](../.agents/skills/market-context-assessment/SKILL.md)）。GDP、為替、政策から企業の増減収率や売買を一律に決めない。

<a id="strategy-review"></a>
## 戦略比較の準備と表示更新

戦略マップは現在の判断手順を説明する。ラボは査読済み評価の同一範囲に一つの条件変更を重ねたAIの机上比較と、実際に受入済みの探索方法の変更比較を分ける。通常・景気悪化の役割は元シナリオを読み、明示して固定する。条件成立件数は買い判定・勝率・約定・将来利益ではない。 試案買値上限は、配当抜き期末価格と既存の両側費用・設定した最低収益率から各条件の上限を逆算し、その最小値を表示単位（円・セント）で切り捨てた参考値で、取引所の呼値・注文価格ではない。必要な想定の対応付けが欠ける場合は未確認、全条件が−100%なら制限なし、正の上限が表示単位未満なら0と区別し、上限の追加自体は元の採否や収益率を変えない。事前の買値条件と後続価格を比較するときは、原稿・試案の両方が固定・確認された後に始まる立会だけを使い、一方でも当時の固定を確認できない場合は後付けの感応と区別する。探索方法の比較は同じ銘柄集合の追加観測・調査先の差であり、収益成績ではない。過去の価格観測は当時の固定選抜に対し、その公開を確認した後の最初の立会の無調整始値から最終立会の無調整終値までを別に集計する。株式単位・権利が変わった銘柄や同一と確かめられない銘柄、必要な日足が欠けた銘柄は未観測のまま集計に含め、配当・費用・実際の約定や将来の利益とは区別する。

2027年の需要の検証条件は、同じ定義・期間で読んだ過去の実質消費（日本のCTI・米国のPCEC96）と住宅着工の変化幅を参考に置く仮定である。金利の上振れは直近の市場・貸出金利の動きに照らした感応、円/ドルの低下は現行レートを起点にした円換算の感応とし、いずれも予測ではない。検証条件の数値は現行戦略マップの定義を正本とする。市場の数量や金利の仮定を会社の減収率・利益率・一律スコアへ直接移さず、売上構成・回収・費用・借換の契約条件から個社の感応に置き直す。数値を変更する場合は、根拠と反証を同じ定義・期間で読み直す。

国内景気の観測は、2027年の戦略上の想定とは別に、現行の読戻し済み経済正本から私有環境で縮約する。消費活動指数（季調・旅行収支調整済、2020年=100）と世帯消費動向指数（総世帯の一世帯平均実質支出・季調、2025年=100）、実効無担保コールO/N・10年国債金利（月内最終の実観測）、住宅着工（新設戸数の原数値・確報。最後に観測できた終了月までの連続3か月と前年同期を合計して単月の反動をならす）、BIS全国名目住宅価格指数（2008年第2四半期以降の同じ定義）と日銀の国内銀行・新規長期貸出約定平均金利を読み、後二つは直近24か月内の最新観測と同月・同四半期の前年値だけを比較する。消費の2系列は原指数を保持し、最初の共通観測月を100として推移を比べ、最新の共通終了月までの連続3か月平均と直前3か月平均の各変化率を同じ期間で示す。欠測を補わず、異なる基準の原指数水準や世帯平均と総量を同一視しない。住宅着工は成約価格や中古取引量ではない。既存住宅販売量は、読戻し済み経済正本にある国交省の同一公表版を既存の原本読取から縮約し、全国総合と30㎡以上マンション（全国・南関東圏）の最新連続3か月の季調指数平均を、同版の前年同期平均と比べる。指数の基準・観測月・公表日・保存受領を保ち、標本数・価格・前期比や異なる地域・系列と混ぜない。住宅価格の公表遅れ、新規実行額の加重平均と個社借入条件の違いを保つ。着工の各月の観測日と保存受領日時を保ち、3か月揃わない側は補わず、別期間にずらさない。他の観測も観測日と保存受領日時を保ち、未観測の月を補わない。新しい観測・訂正で表示内容が変わった場合にだけ、既存の経済取得後の読戻しを再利用する。逐日の自動更新・新規取得・選抜への反映はしない。

消費者態度指数（内閣府の直接公表表）・実質賃金指数・失業率、米国金利・信用スプレッド・円/ドル参考レートは、既存の登録観測を同じ正本から読む。月次は最新観測月、日次は観測月内の最終値を示し、個社借入条件や執行価格に読み替えない。米国実質個人消費（BEA PCEC96、2017年連鎖価格・季節調整済み年率）は、保存済みの研究用原本から同じ完全取得確認の前年同月だけを使う（変更点のみ保持する原値の保存受領時刻と完全取得を確認した時刻を区別）。これらの観測を自動的な選抜・シナリオの値にしない。個社の受注・数量・価格、借換時期・支払利息、普通株主の現金に効く経路を調べる材料である。

異なる経済正本の観測値を一つのSHAの下に継ぎ足さない。

```bash
uv run --offline --no-sync baibai-engine strategy observe-market \
  --db "${LOCAL_INDICATORS_COPY:?}" --asof "${ASOF:?}" --out "$PRIVATE_MARKET_OBSERVATION"
```

既刊との比較で実観測の日付・値・比較対象が同じなら更新しない。国内景気の観測を更新する場合は、受入済み私有正本（配信generationに対応するarchive、receiptの `archive_sha256` と照合済み）が現行のschemaで読めるとき、固定入力・試案・比較結果・レビューを保ち、現在のコードの戦略マップで次のように生成する。

```bash
uv run --offline --no-sync baibai-engine strategy build \
  --base-artifact "$PRIVATE_CURRENT_STRATEGY_ARTIFACT" \
  --market-observation "$PRIVATE_MARKET_OBSERVATION" --out "$PRIVATE_STRATEGY_ARTIFACT"
```

`--base-artifact` は個別の入力・試案・探索比較・価格観測・レビュー指定と混用しない。戦略マップだけが変わった場合は `--market-observation` を省略し、旧正本の観測をそのまま使う。同じschemaの観測更新で旧戦略マップに戻さない。schemaの切替や固定比較の変更では従来の明示入力を使う。マップ・観測のschemaだけを切り替える場合は、照合済み旧privateの固定入力・試案・探索比較入力・価格観測入力・レビューから新しいartifactを生成し、比較結果・入力SHA・レビューが一致することを確認してから旧wireのSHAとETagを条件に置き換える。現行のレポート集合へ自動追随させない。通常の戦略再発行でも現行の観測入力を引き継ぎ、変更のない表示を更新理由にしない。

円現金比較自体を変更しない明示入力での再生成（schema切替・別比較の追加・レビュー反映を含む）では、既刊または下書きの `yen_cash_input` を `--yen-cash-input` で引き継いで同じ比較結果を確認し、既刊の対応するレビューも保持する。
固定価格の[円現金比較](../docs/reference/screening-runtime.md)も保持する明示再生成では、同じ `historical_price_cash_comparison.assumptions` を `--price-cash-assumptions` で渡し、独立の `price_cash` レビューを引き継ぐ（通常の `--base-artifact` 更新は元の比較・査読を保持し、既刊の仮定や汎用 `--reviews` を置き換えない）。

[市場環境判断](../.agents/skills/market-context-assessment/SKILL.md)を更新したときは、同じ受付確認済みApp作業コピーから戦略表示を準備する。固定比較を維持する通常の `strategy build --base-artifact ...` に `--market-context-db "$APP_DB" --market-context-asof "$ASOF" --market-context-known-at "$KNOWN_AT"` をすべて指定し、実受付が締切以前の最新の判断と比較結果を照合する。対象の判断が未受付・不在なら準備を停止する。指定しないマップ更新では前の判断を保持する。固定比較を全入力から再構築する場合は、既存判断を引き継ぐため同じ3引数を明示する（base指定がないため自動保持しない）。表示は日時・根拠・反証・次の個社調査に限り、Appの判断を発行・変更せず、原本の再取得や株式の採否変更を行わない。

現行 `main` の私有作業環境で、照合済みの査読正本・配信本文・同じ範囲の役割指定を入力する。公開Git・Actionsの入力、artifact、ログに実レポートのID・金額・役割指定・比較結果・SHAを置かない。原本の再取得や現在の配信物への差し替えは行わない。

```bash
set +x; umask 077
uv run --offline --no-sync baibai-engine strategy bind \
  --reviewed-source "$PRIVATE_REVIEWED" --serving-source "$PRIVATE_SERVING" \
  --bindings "$PRIVATE_BINDINGS" --out "$PRIVATE_STRATEGY_INPUT"
uv run --offline --no-sync baibai-engine strategy build \
  --input "$PRIVATE_STRATEGY_INPUT" --out "$PRIVATE_STRATEGY_DRAFT"
```

変更案を明示する場合は `build` に `--proposal "$PRIVATE_PROPOSAL"` を付け、別の材料だけを追加する更新では既刊の試案・固定入力・結果が同一であることを確かめる。米国株を円現金と比較する場合だけ、同じ `strategy bind` で照合したUSの完全な固定範囲を `source` とし、`assumptions`（売買費用 `cost`、円現金の年率 `cash_annual_return`、仮の円/ドル `reference_jpy_per_usd`、片側換算費用 `fx_cost_jpy_per_usd`、円高率 `yen_strengthening_fraction`）を合わせた私有 `YenCashInput` を `--yen-cash-input "$PRIVATE_YEN_CASH_INPUT"` で追加する。評価日から期末までACT/365単利とし、配当抜き・費用後・税前の円現金との比較であり、為替予測・売買条件の採用ではない。既刊の試案を再利用するときの `--proposal` は、私有正本の `experiment` から `baseline`・`proposal`・`cost`・`change_reason` の4項目だけを取り出した `StrategyProposal` JSONとし、`experiment.proposal` 単体は渡さない。実際の探索経路の比較を追加する場合は、旧・新選抜の正本と同じ集合を独立に照合して作成した縮約入力に限り `--discovery-input "$PRIVATE_DISCOVERY_INPUT"` を付ける。過去価格の観測を追加する場合は、当時の選抜全行・公開受入時刻・後続の日足原本と株式単位／権利を独立に照合した縮約入力に限り `--price-observation-input "$PRIVATE_PRICE_OBSERVATION_INPUT"` を付ける。画面には各群の集計・観測範囲と選んだ調査例だけを出し、全行・個別価格・生成や選抜の内部識別子は私有正本だけに残す。出力はGit外の新規私有ファイル。下書きの比較結果を読んで、戦略レベルの判断・理由・次に検証することを私有 `StrategyReviews` JSONの policy / discovery / price_observation（米国株と円現金の比較を追加した場合だけ yen_cash）に記す（各 `comparison_sha256` は対応する正準結果のSHA、`conclusion`、`reason`、`next_action`）。同じ入力・提案・探索比較・価格観測・国内景気の観測を保ち `build --reviews "$PRIVATE_STRATEGY_REVIEWS" --out "$PRIVATE_STRATEGY_ARTIFACT"` で公開用を作る。比較がない欄はnull（任意の円現金比較は省略）。結果が変わったレビューやレビュー未記入の比較は公開できない。これは作者の判断であり、試算から自動で採用や買付けを決めない。確認した版だけ、単一の運用担当が既存の認証情報を使い私有環境で公開する。

```bash
STRATEGY_ARTIFACT_SHA=$(sha256sum < "$PRIVATE_STRATEGY_ARTIFACT" | cut -d ' ' -f 1)
uv run --offline --no-sync baibai-jobs publish-strategy \
  --artifact "$PRIVATE_STRATEGY_ARTIFACT" --artifact-sha256 "$STRATEGY_ARTIFACT_SHA" \
  --expected-current-wire-sha256 "$EXPECTED_STRATEGY_WIRE_SHA" --receipt-dir "$PRIVATE_RECEIPT_DIR"
```

初回だけ現行配信物がないことを確認して `EXPECTED_STRATEGY_WIRE_SHA=absent` とする。以後は直前に受入・読戻し済みの配信本文全体のSHA（私有receiptの `serving_sha256`）を指定する。配信物の書式が変わっても旧形式を解釈せず、指定した現行本文とETagが一致する場合だけ新しい厳密な配信物で置き換える。同じ新内容の正準配信物は初回の公開時刻を維持する。私有正本は縮約した固定入力と結果、認証済み配信 `/api/strategy` は結果と出典識別のみ。書込後は私有receiptとHTTP 200の本文を照合し、失敗時も日次Machine・App・個別評価を再公開しない。

過去価格観測を再計算する場合は、受入済み配信の `generation` から私有 `baibai-stores/strategy/artifacts/<generation>.json` を既存の [read_private](../engine/src/baibai_engine/storage/objects/json.py) で読み、私有receiptの `archive_sha256` と本文を照合する。[decode_artifact](../engine/src/baibai_engine/strategy_lab/artifact.py) は固定縮約入力と [価格観測](../engine/src/baibai_engine/strategy_lab/historical_price.py) の再計算を照合する。原証拠からも独立検証する観測では、旧・現行Generation header・Selection本文と旧公開の読戻しreceiptを私有作業先に保持し、現行headerの `inputs.price` / `inputs.calendar` と歴史観測lineageのSHAを照合して、同じ固定native入力の原本だけを読む。旧選抜の全銘柄・当時のlaneを保つ。固定暦のdescriptorが確認できても暦原本がなければ、その原本の独立検証まではできない。元資料を保有していない場合は確認できた範囲の縮約入力の再計算に留め、現在のhead・再選抜・再取得を過去の原証拠に代用しない。通常日次に古いRunsや原本の複写を増やさない。

<a id="web-serving"></a>
## 資産状況の表示更新

[表示生成](../web/backend/src/baibai_web/materialize.py)の入口は二つ。[日次](#daily)はMachine公開成功後、その作業MarketとL2が使った同じ私有の取扱銘柄一覧を渡す。表示だけの更新は `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-materialize.yml --ref main`。lease内でAppを取得し、同じ台帳と読取時刻に必要な銘柄・日付の日足／立会暦を固定Marketから読む（完了済み売買の照合と7日以内の株価、株式行動を含む）。読み取った部分を完全なMarketとして保存しない。Runsは読まない。取扱銘柄一覧も固定する。Marketの通常の欠落・読取失敗ではAppだけを配信し、株数変更を照合できない日跨ぎ保有・売却の数量基準と損益を未確定とする。runは失敗として記録する。ただしR2の明示拒否（403/429）または停止例外では表示生成・配信を止め、既存配信を維持する。Marketを確認でき、一覧が未保存または形式不一致で利用できない場合は、確認済みの価格と銘柄コードを使う。一覧の取得拒否など確認処理自体が失敗した場合は配信を更新しない。失敗はrunに残し、旧入力で埋めない。

**約定後の時価まで確認する場合:** 対象立会の引け後、運用担当者は、対象立会の価格原本が未受領なら[取得条件](#price-native-l1)を確認し、受領済み・現行Market未採用なら[日次の `saved-inputs`](#daily)で採用する。採用済みで表示だけが古いなら、上記の表示生成だけを行う。約定が見えることと時価の反映は別。認証済み配信本文の `holdings` で、対象保有の `market_price_as_of` が対象立会日と一致し、資産合計の `total_capital_yen` が `null` でないことを確認する。

両入口の表示公開は共通転送で必ず `main` を照合する。日次は最終工程の開始時ではなく、日次の起動時の版と照合する。固定入力を統合する長い日次のあいだは開発・査読・マージを続けてよい。ただし他の本番writerは待ち、表示専用復旧が必要な場合はその短い実行が読戻しを終えるまで次のマージを待つ。

日次の表示更新に失敗した場合、公開ログの `portfolio_views_failed_stage` でApp取得・表示生成・公開のどこで止まったかを確認する。公開段階の `portfolio_views_failed_phase=stale-main` だけは現行mainの正規SHAが日次の固定SHAと異なり、表示の書込み前に停止したことを示す。`before-put` は照会失敗や不正な応答等も含む一般の書込み前停止であり、`put`・`readback` と共にstale-main扱いしない。

**表示生成だけを実行した場合:** `Confirm current main before acquiring the lease` が `main changed` で失敗したら、lease取得・データ取得・公開は未実施。生成中の変更も検知するため、`Upload serving objects` の冒頭で `main` を再確認する。この工程で失敗したら、書込みの有無を確認してから復旧する。

日次の `stale-main` は、同じrun/attemptのMachine・Lake公開、source seal、lease返却が成功し、取消されていないことを確認後、同じ表示更新の稼働・復旧済みがなければ表示生成だけを現行の `main` で一度新規起動する。元の日次の失敗や情報源の不足は成功とみなさない。[再実行は元のSHAを使う](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)ため、成功済みのApp PUTや日次の再実行は不要。新しいrunで現在版の確認・表示アップロード・lease返却の成功を確かめる。表示専用復旧自体が失敗した場合は原因を確認し、自動で繰り返さない。

```bash
LOCAL_VIEWS="$(mktemp -d)" && uv run --offline python -m baibai_web.materialize \
  --root "${INPUT_WORKTREE:?確認するAppを置いた作業ツリーのルートを指定}" --output-dir "$LOCAL_VIEWS"
```

`--root` には、確認する `stores/application/baibai.sqlite` がある作業ツリーを指定する。省略時は現在のディレクトリを読む。出力は手元の表示だけで、Appの更新も本番配信もしない。取扱銘柄一覧を固定済みなら `--current-listing-master "$CURRENT_LISTING_MASTER"` で表示名を補える。[表示生成workflow](../.github/workflows/cloud-materialize.yml)は同じlease内でR2へ表示をアップロードし、取得し直した内容と生成物を照合する。実際の銘柄評価の受入は[市場別の評価を読み戻す手順](#reviewed-opportunities)で別に確認する。

**保有・約定履歴の配信本文を確認する。** どちらも認証済み `/api/dashboard` の同じ本文を使う。下の手順はHTTP 200と、現在のR2オブジェクトとのバイト一致だけを確認する。日米の銘柄評価には[市場別の配信検証](#reviewed-opportunities)を使う。

```bash
(
  set +x; set -euo pipefail; umask 077
  export AWS_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID:?}" AWS_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY:?}" AWS_DEFAULT_REGION=auto
  dir=$(mktemp -d); trap 'rm -rf -- "$dir"' EXIT
  aws s3api get-object --bucket baibai-serving --key views/portfolio-dashboard.json --endpoint-url "https://${R2_ACCOUNT_ID:?}.r2.cloudflarestorage.com" "$dir/r2" >/dev/null
  code=$(curl --disable -sS --max-time 30 -o "$dir/web" -w '%{http_code}' --header @- \
    "https://baibai-loop.koumatsumoto.workers.dev/api/dashboard" <<<"Authorization: Bearer ${VIEW_PASSWORD:?}")
  [[ $code == 200 ]] || { echo "/api/dashboard: HTTP $code（本文は未照合）" >&2; exit 1; }
  cmp -s "$dir/r2" "$dir/web" || { echo "/api/dashboard: HTTP 200だがR2と別内容" >&2; exit 1; }
  printf '/api/dashboard SHA-256: '; sha256sum < "$dir/r2"
)
```

次回は対象attemptの公開ステップ成功直後に実行し、既存の作業記録にrun ID・attempt・照合時刻・出力されたSHAだけを残す。これは照合時点の記録。通常のActionsには生成物のSHAが残らず、同一App世代や特定runが書いたことを後追いでは証明できない。

[Web workflow](../.github/workflows/web.yml)は `main` push後、UI・Worker・共有契約・Node版・workflowのWeb入力を比較し、変更があれば検証後にWorkerとUIを自動配備する。PRと `main` 以外での手動起動は検証だけ。配信データの公開とは独立しており、新しいデータ形式への切替中に一時的に表示が崩れることは許容する。これを理由に旧形式の互換実装を残さない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow web.yml --branch main --event push --commit "${TARGET_SHA:?}" --limit 5
```

自動配備の復旧や現行mainの再配備には `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run web.yml --ref main` を使う。自動・手動の本番配備は同じキューで直列実行する。

対象のrun IDを選び、[同じrunとattemptの結果](#check-action-run)を読む。WebのJobs APIでは `--jq` に `.jobs[].steps[] | select(.name == "Deploy Worker and UI assets") | {status, conclusion}` を指定し、対象ステップの完了・成功を確認する。待機中にmainのWeb入力が変わると配備はskipされるため、run成功だけで配備済みとしない。認証APIは対話terminalで`bash web/edge/scripts/verify-deployment.sh`を実行し、閲覧パスワードはpromptへ入力する。`WORKER_BASE_URL`で確認先を変える場合はHTTPS originだけを指定し、userinfo・path（末尾slashを含む）・query・fragment・空白を含めない。画面のDashboard・銘柄評価emptyまたは保存ID/基準日/発行時刻付き本文の表示受入は別に確認する。転送の照合は表示内容の正常性までは示さない。受入では台帳（`ledger_error`）、時価（`valuation_error`）、約定履歴を分けて確認し、読取失敗を0件として数えない。正常な表示はそのまま使う。旧object/secretは削除しない。

<a id="web-authentication"></a>
VIEW_PASSWORDをBearerとして使う。閲覧画面は空白なしの半角英数字・記号（印字可能ASCII）だけを受け付け、入力の前後空白を除くため、secretもこの範囲で用意する。実Workerのsecret更新は別途認可された操作として行い、秘密を本文・shell引数・logへ残さず、R2 credentialと混ぜない。
