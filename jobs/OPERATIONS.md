# 運用手順

repository rootのBashで、依頼された対象だけを操作する。[architecture](../docs/architecture.md#store-authority)は正本と責務、[development](../docs/development.md)は環境、CLIのhelpはoptionを扱う。本書は開始・到達点・復旧を扱う。コマンド例は一括実行せず、目的の操作だけを選ぶ。`${名前:?}` は手元で指定する値で、未設定のまま実行しない。

| 目的 | 実行・確認する箇所 |
| --- | --- |
| 初めて実行する | [権限・秘密・対象storeの確認](#actions-write-boundary)。環境準備は[開発手順](../docs/development.md)。 |
| 日次の進行や失敗を見る | [日次の起動・到達点](#daily) → 最後に成功したphaseと同じrun/attemptで確認する。 |
| 取得・再抽出をやり直す | [経済](#economic-acquisition)／[JPX PDF](#jpx-pdf)／[外部評価](#external-assessment-acquisition)／[J-Quants](#jquants-native-operations)／[EDINET](#edinet-list-native-l1) |
| 個社調査の補助資料を読む | [記事](#article-acquisition)／[個社TradingView](#tradingview-expectations)。必要なときだけ参照し、日次の一括取得は行わない。 |
| 候補を調べ、割安かどうかを評価する | 候補・観測は[現在のRuns](#fixed-release-read)。日米とも[銘柄評価の保存・公開](#reviewed-opportunities)へ進む。旧App・台帳は不要。 |
| 反映が一部だけ成功した | [machine公開の結果不明](#machine公開の結果不明)／[seal・次input](#machine公開後の失敗再開)／[経済単独の再開](#経済単独公開と失敗再開)。日次を丸ごと再送しない。 |
| 旧Appの売買提案を検証する | 銘柄評価とは別に、旧提案が明示的な対象のときだけ[旧提案の受入](#production-proposal-acceptance)を使う。 |
| 米国株の日足・取扱銘柄一覧の進み具合を見る | [米国株の日次入力](#米国株の日次入力)。Alpacaの接続だけを確認する場合は[手動診断](../docs/reference/us-research-mvp.md#us-iex-live-acceptance)の既定は一覧件数のみ。IEX/SIP価格サンプルにはモードとNY立会日を明示する。いずれも保存しない。年別の日足取得は[別の手動経路](#us-sip-history)。 |
| 提案・台帳を保存する | [application DBの更新](#application-db-を反映する)。[ローカルcheckpointの確認](#inspect-local-application-db)とは異なる。 |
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

Actionsの起動と実行結果の読取では、読み込んだ `GH_ACTIONS_TOKEN` を対象の `gh` コマンドにだけ `GH_TOKEN` として渡す。`publish.sh` から起動するときも同じ。`.env` を読み込むだけでは `gh` の保存済みログインは切り替わらない。PR・pushの認証とは分け、常時exportやログイン変更はしない。

`r2_transfer.sh` 自身が `.env` を読むのはR2の認証3項目のいずれかが不足するときだけ。この補完では指定済みのR2設定を優先し、未指定のアカウント・鍵・バケット等だけを同ファイルから使う。認証3項目が揃っている環境で隔離バケットを使う場合は、上記のように先に読み込むか、実行環境に対象バケットを明示する。

- **結果不明:** 固定plan・receipt・ID/hash・原bytes・実受領時計を保ち、現objectと照合する。正常空・partial・未試行・失敗を区別し、新UUID・日付変更・marker手修正・再送で埋めない。
- **拒否・障害:** 認証・403・429を別経路・hydrateの別GET・権限追加で回避しない。取得期限にはexport/stageの時間を残す。429で続行できないquota groupはそのpassを止める。`Retry-After`は最早時刻で自動再実行の指示ではない。R2の存在判定は明示404だけを不在とする。`HeadObject failed`や不明なstatusは停止理由であり、応答本文・stderr・tracebackの公開やkey hashからの匿名性の推定をしない。
- **世代不一致:** schema・origin・CAS・必要なleaseが合わなければ止める。旧release・受領stage・移送証拠を保ち、旧copyは通常writerで移行しない。日次を全期間再取得・旧データ整理に使わない。不可逆な整理には対象keyと失う再開能力を固定した別承認が必要。

<a id="daily"></a>
<a id="日次実行と結果確認"></a>
## 日次と到達点

[共通日次](../.github/workflows/cloud-daily-batch-current.yml)の定期枠は毎日22:43 JST（13:43 UTC）。実際の起動は遅れることがある。`daily` は到着済みの入力から[Machineを公開](#machine-publication)し、`us-market` は米国の入力を取得する。両ジョブと各[取得枠](#sources)は互いを待たない。公開に間に合わなかった入力は次の統合で使う。

**手動で動かすときは目的に合う一行だけを選ぶ。** 現行 `main` のSHAと同じ工程の実行有無を確認する。日本株の候補を更新する場合は基準日と[日足の受領](#price-native-l1)も確認する。

| 目的 | 実行するコマンド | 確認するジョブ |
| --- | --- | --- |
| 通常の日米日次を回す | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-daily-batch-current.yml --ref main -f scope=daily` | `daily` と `us-market` を別々に確認 |
| 届いた入力を使い、米国の取得は繰り返さずに候補を更新する | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-daily-batch-current.yml --ref main -f scope=saved-inputs` | `daily`。保存済みの米国入力は採用または維持の対象 |
| [米国入力だけを取得・復旧する](#米国株の日次入力) | `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-us-market-inputs.yml --ref main` | `acquire`。Machine・Webは公開しない |

`edinet_metrics_acceptance` は後述のEDINET抽出切替時だけ指定し、通常は空欄にする。日次で作るのは[Runsの候補と観測](#fixed-release-read)まで。割安度の分析・査読・公開は[日米の銘柄評価](#reviewed-opportunities)で行う。修正後の受入は、旧SHAで動く `Re-run jobs` や古いローカルcheckoutではなく、現行 `main` で起動する。

<a id="check-action-run"></a>
**起動済みのrunを確認する。** 再起動は不要。Actions画面で対象runのIDを確認する。手動の日次なら `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow cloud-daily-batch-current.yml --branch main --event workflow_dispatch --limit 5` でも直近の候補を探せる。先頭のrunを決め打ちせず、対象のworkflow・起動時刻・SHAを確認して `RUN_ID` に指定する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh api --method GET "repos/koumatsumoto/baibai-loop/actions/runs/${RUN_ID:?対象のrun IDを指定}" \
  --jq '{id, head_sha, run_attempt, status, conclusion}'
```

GETが成功しても実行が完了したとは限らない。`status: completed` と `conclusion` を読み、表示された `run_attempt` を `ATTEMPT` に指定して上表のジョブを確認する。`scope=saved-inputs` で `us-market` がスキップされるのは正常。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh api --method GET "repos/koumatsumoto/baibai-loop/actions/runs/${RUN_ID:?対象のrun IDを指定}/attempts/${ATTEMPT:?対象のattempt番号を指定}/jobs" \
  --jq '.jobs[] | {name, status, conclusion}'
```

手動の `asof` は日本株の[モデル基準日](src/baibai_jobs/schedule.py)で、米国の立会日や全sourceの観測日ではない。省略時は元の実行作成日（日本時間）。日本株の価格はこの日を上限に、評価と入力固定の両時点で既に引けた直近取引日を使う。寄り前・取引中も前日指定は不要で、別の日を評価したいときだけ `-f asof=YYYY-MM-DD` を加える。定期実行では元の実行作成時点の直近の定期枠を使い、待機や再実行で基準日は動かない。

### 起動先と公開の排他

呼出専用の `cloud-economic-source-current.yml` は手動起動先ではない。経済取得が書くのはgroupと実行attemptに固有のprivate受領で、正本へ反映するのは共有leaseを取得した日次だけ。

| 同じrun・attemptで確認する到達点 | 成功してもまだ保証しないこと |
| --- | --- |
| lease内で現行ポインタから同じMarket/Runsを一度取得し、SQLiteとLakeのorigin・EDINET指標契約を照合 | 完全hydrateや全データの受入ではない。不一致なら新規machineも経済L1も公開しない。 |
| 経済L1の受領を公開・読戻し・sealし、次の経済取得inputを発行 | 他のmarket入力、L2、Web。後段が失敗しても経済L1を戻さない。 |
| 到着済みmarket受領を固定し、取得済みMarketをhydrate。固定原本の投影とEDINET抽出を適用 | 全providerの充足。個別の失敗/延期は残し、他sourceを進める。 |
| [モデル生成](src/baibai_jobs/integration/models.py)で候補外も含むGenerationとSelectionを保存し、対応するLakeとMarket/Runsを一組で公開 | 取扱銘柄一覧は、取得できた場合だけ同じ版をモデル生成と表示に使う。一覧取得の終了値3は警告で続行し、その他の異常終了は止める。不明な価格・財務を旧Market表で補わない。ローカル保存だけでは公開にならない。正本はポインタ本文を読戻し、[公開の結果不明時は停止](#machine公開の結果不明)する。 |
| 一組の公開後、同じreleaseを読戻して市場の受領をseal | 市場の受領確定は正本の選択と別。[seal失敗](#machine公開後の失敗再開)は表示や経済inputの再発行で埋めない。 |
| core成功後の[Web生成・転送](#web-serving)、lease解放、通知 | 受領・提案・取引の成否。表示はseal成功を条件にせず、表示・通知の失敗だけで正本を再公開しない。 |

Runsでは現在のGenerationとSelectionを読む。米国株でも新しく採用する入力がなければ、現に公表されている結果を新しい結果として出さない。現在の銘柄評価は[評価の公開経路](#reviewed-opportunities)で読む。旧提案・旧案件・台帳はAppであり、評価の入力ではない。古いコピーから旧Generation・Selection・判断を復元しない。

EDINET revisionの明示受入（[#3190](https://github.com/koumatsumoto/baibai-loop/pull/3190)）に限り、隔離比較済みの[受入条件](src/baibai_jobs/integration/edinet_metric_acceptance.py)を `edinet_metrics_acceptance` に渡す。同じ明示 `asof` を指定し、固定list/archive・revision・対象sampleの原本/保存結果のdigestを、同じ統合のモデル生成・Machine公開より**前**に照合する。partial/延期・入力交代・差異は停止し、後付け期待値で通さない。別runの最新データによる事後比較では代替できない。先行する経済L1・planの保持は取り消されず、公開後の実読戻し・L3の受入は別。

切り分けは同じrun/attemptで、対象job・止まった工程 → 正本の公開と読戻し → leaseの解放の順に確認する。全体runが失敗しても、`daily` と `us-market` の片方が成功していることがある。通知の `[FAILED]` や監視の `MISSING` だけで未公開と判断しない。公開済みなら失敗工程だけを再開し、待ち時間超過で重複起動しない。成功runでもsourceの採用日・延期は別に確認する。公開受入の診断は `release_acceptance` の理由と登録dataset名だけとし、原本・識別子は出さない。候補0とデータ不足は[別に判断](../docs/reference/screening-runtime.md#入力不足と品質)する。

[watchdog](../.github/workflows/cloud-batch-watchdog.yml)の定期起動枠は毎日21:00 JST（市場・経済の取得）と翌01:00 JST（共通統合の `daily`）。対象日と結果は[Actions履歴から確認](src/baibai_jobs/observability/watchdog.py)する。`us-market`、入力鮮度、Machine・Web・新規提案の受入は別に確認する。監視は実行・cancel・再dispatchを行わない。

| 通知 | 確認すること |
| --- | --- |
| `MISSING` | 監視枠に対象日の成功・進行中のrunを確認できない。未公開の証拠ではない。市場取得では、確認できなかった取得枠名と対象日を表示する。各workflow最新100runまでを読み、過去日を明示して履歴が足りなければ判定せず失敗する。 |
| `DELAYED` | 対象日の成功がなく、初回 `daily` がqueueで210分超。再attemptや実行中の遅延は対象外。定時の判定であり、閾値超過時の即時通知ではない。 |

`check_date` を省くと実際の監視時刻、指定するとそのUTC日付の定時（12:00または16:00 UTC）までの履歴で判定する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-batch-watchdog.yml --ref main -f "check_date=${ASOF:?対象日をYYYY-MM-DDで指定}"
```

### 米国株の日次入力

共通日次の定期枠は22:43 JST（ニューヨークは冬08:43、夏09:43）。米国の通常立会の引け前なので、日本株と同じ日付の米国終値はまだ取得しない。立会は元runの時刻とAlpaca PaperのNY立会暦で決まり、起動が遅れても別の立会には切り替えない。

米国の終値を次の定期枠より早く反映するなら、対象立会の実際の引けから16分以降に、[米国入力workflow](../.github/workflows/cloud-us-market-inputs.yml)を入力なしで起動する。休場日には新しい終値はなく、短縮立会はその日の引けを使う。対象立会の日足が保存済みなら再取得せず、同じ取得が実行中なら重ねて起動しない。保存結果を確認してから、下記3の `saved-inputs` でRunsへの採用を確認する。日本株用の `asof` で米国立会は指定しない。

個別調査で最新の米国定期提出だけが欠けた場合は、[米国株調査](#本番の米国株調査に必要な原本だけを取得する)と同じ非公開依頼のSHA-256を `-f research_request="$DIGEST"` で米国入力workflowに渡す。取扱一覧とSECディレクトリで銘柄を同定し、その場で受領したSubmissionsの最新決算期だけを通常の取得・保存経路に載せる。取得対象の選択だけを替え、原本・キュー・保存先を分けない。過去の日次索引は再生しない。原本取得の成否は `sec_filings.research_latest` で分かる。`ready` は今回の取得完了、`already_saved` は同じ提出の完了記録あり。それ以外の指定結果は、価格取得が成功していても非ゼロ終了となる。`sec_prepared` は市場全体の別結果で、対象銘柄の収録・L2採用・提案配信を示さない。入力なしの日次取得は従来どおり。

`run_origin_expired` は、定期起動が遅れるなどして、固定したNY日付を使えなくなったときの終了理由。元のrunを再試行しても固定時刻は変わらない。必要な立会が保存済みでなく、実行中の同じ取得がないと確認した場合だけ、現時点の時刻で米国専用の新しいrunを起動する。

取得結果は次の順に読む。[認証情報と提供元の応答本文は公開しない](#actions-write-boundary)。[価格と履歴の採用基準](../docs/reference/model-observations.md#us-current-price-policy)は日足の比較とテクニカルに共通で、銘柄一覧は照会する記号を選ぶためだけに使う。

1. **SIP日足**：現地暦で確定した立会の無調整足は価格比較用、分割調整済み足はテクニカル用。`pending_historical_sip` は照会可能時刻の前、`sip_request_end_at` は照会の終端で公式終値ではない。同じ立会・照会範囲で[再取得するのは未確認（`unverified`）だけ](src/baibai_jobs/integration/us_daily_prices.py)。応答が完了した未返却（`missing`）や出来高ゼロ（`zero_volume`）を埋めるために再実行しない。`no_observations` は受領範囲を確認済みだが採用できる取引足なし、`prices_unavailable` は取得できず全件未確認。直近SIPの明示拒否は `provider_reason=recent_sip_data_not_permitted` で識別し、403だけで理由を決めない。別日・IEXでは補完しない。
2. **テクニカルと財務**：`split_technical` が不足なら成立しない指標を分ける。SECは発行体（`sec_identity`）・開示（`sec_filings`）・保存済み原本からの財務準備（`sec_prepared`）を別々に確認する。価格取得が成功しても、`not_attempted:r2_rejected` のSEC工程は未実行。これはR2の拒否で[残りのSEC処理を止めた結果](src/baibai_jobs/integration/us_market_daily.py)で、SECに開示がないという意味ではない。SEC照会は連絡先付きの `User-Agent` を使う。価格に依存する比較には引けまでの公表値を、それ以外の評価には調査締切までの公表値を使う。
3. **Runsへの採用**：米国専用の `acquire` はRunsを公開しない。保存済み入力を採用する場合は[共通日次の `saved-inputs`](#daily)を使う。共通統合の `daily` は米国取得を待たず、その評価時点で使える入力を統合する。`screening_publications` で同じRunsの日米のGeneration・Selection・基準日・評価時刻・発行時刻を読む。米国は新規採用（`published`）・前回維持（`retained`、時刻も元のまま）・対象なし（`absent`、米国の組は `null`）を区別する。通知が `[OK]` でも新規採用とは限らず、基準日だけでは終値を確認できない。

受入には同じrun/attemptの立会日、受領範囲・件数、新規採用か維持かを使う。過去の一覧や旧IDは要らない。選ばれた銘柄や個別に指定された銘柄は、同じ[銘柄評価](#reviewed-opportunities)で調査・査読する。モデルに採用されても、評価の保存・配信はまだ行われていない。


### 本番の米国株調査に必要な原本だけを取得する

取得元に接続できない作業環境では、[手動経路](../.github/workflows/us-iex-acceptance.yml)の `sip-close-proof` を使える。対象は依頼で指定するXNAS/XNYSの1銘柄。ティッカーを選んだ後の価格照会に取扱銘柄一覧は使わない。対象立会の確認済み引けから16分以降、次のNY立会の引け前に起動できる。NY暦日全体が遅延幅を過ぎるまでは同じ立会日内の取得終了時刻を固定する。手動発行時の確認は承認された1銘柄の要求を変えないためのもの。取得後の価格・提案の成立条件には使わない。日次・銘柄一覧・提案などの正本は変更しない。

終値の確認と[最新SEC提出の取得](#米国株の日次入力)には、同じ非公開依頼を使う。R2への書き込みを許可された運用者が、`nonce`（UUIDv4）、`ticker`、`venue`（XNAS／XNYS）、`expected_date`（NYの直近の対象立会日、YYYY-MM-DD）の4項目を用意する。[正規JSON](../engine/src/baibai_engine/primitives/json.py)（キーをソートし、空白・末尾改行なし）のUTF-8バイト列を `body`、そのSHA-256（小文字16進）を `digest` とする。

`baibai-stores` の非公開領域には、既存の [`put_private`](../engine/src/baibai_engine/storage/objects/json.py) を `put_private(store, request_key(digest), body, previous_etag=None)` として一度だけ呼ぶ。これで新規作成時にR2のユーザーメタデータ `sha256=digest` も付く。[読取側](src/baibai_jobs/integration/us_research_request.py)はメタデータと本文の両方を照合するため、ファイル本体だけのアップロードでは受理されない。Actionsに渡すのは `research_request` のダイジェストだけ。終値の確認に限り `feed=sip-close-proof` を併記し、銘柄・価格・依頼本文は入力、ログ、artifactに載せない。

`status=saved` は実受領したPaper Calendarと無調整SIP日足をrun/attemptで一度だけ保存し、その版を読み戻せたこと。非公開の `proof_key` にある現行形式（`alpaca-sip-close-proof-v2`）の `members` から `calendar.json`、`capture.json`、`page-01.json` を同じ一時ディレクトリに元のUTF-8バイトで戻す。調査では原本・銘柄の同一性・最新立会を通常の入口で再確認する。取得成功は提案の受け入れや売買を意味しない。

<a id="us-sip-history"></a>
### 米国株の年別SIP資料を取得する

通常の日次とは別に、Alpacaの分割調整済みSIP日足を年単位で保存する。**日次の全対象には `sip-history-full`**、固定7銘柄の診断だけなら `sip-history` を使う。どちらも取得だけではL2・提案・Webを更新しない。銘柄別の価格・保存先・原本は私有R2で確認し、Git・Actionsログ・artifactには出さない。

#### 日次の全対象銘柄を取得・再開する

最初の有効な実行で現在のAlpaca一覧から照会対象を決める。過去の上場一覧は再現しない。通年なら完了したNY暦年を `HISTORY_YEAR` に指定し、`HISTORY_THROUGH` は空にする。年途中なら、その年内で現地の暦日が終わった最終対象立会日を `HISTORY_THROUGH` に指定する。ほかの期間も含め、全件取得が進行中なら重ねて起動しない。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run us-iex-acceptance.yml --repo koumatsumoto/baibai-loop --ref main \
  -f feed=sip-history-full -f "history_year=${HISTORY_YEAR:?}" -f "history_through=${HISTORY_THROUGH:-}"
```

時間切れなら同じ年・終了日で未取得区画から再開する。受領のエラーや結果不明時は元のrunと保存状況を確かめ、期間を変えて起こし直さない。任意の `history_max_shards` は未完了期間の**計画全体**の区画数を制限し、超過時は `shard_limit_exceeded` で日足取得・新規保存前に止まる。完了済みの読取りには適用しない。料金の上限ではない。

新規完了は全対象区画の受領を照合し、未確認がなく取引足がある場合に確定する。取引あり・価格あり出来高ゼロ・確認済み未返却は別で、完了しても全銘柄・全立会に取引があったとは限らない。すでに完了マニフェストがある期間は、[保存時の集計を読み戻して](src/baibai_jobs/integration/us_history_full.py) `already_saved` を返す。今回の再取得や全区画の再検証ではない。L2が実際に採用した窓は[現行Runsの選抜](../docs/reference/screening-runtime.md#発行物を固定して読む)で確認する。年途中の完了を通年の完了に数えない。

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
| L2の観測と日米の候補 | `jobs/scripts/r2_transfer.sh pull-machine`。同じポインタのMarket/Runsを取得し、Marketを展開する。日次用の `--daily-preflight` は付けない。 |
| 提案・進行中の判断・台帳 | [Appだけを取得](#application-db-を反映する)。Webの表示生成ではRunsを取得できない。 |
| 経済原本も含む作業コピー | [`jobs/scripts/pull.sh`](scripts/pull.sh) はMachine取得後に経済DBを取得する。経済だけ失敗したら、Machineを取り直さず `jobs/scripts/r2_transfer.sh pull-indicators` を使う。 |

Lakeの公開版だけを知りたい場合は次を使う。確認するのはmanifestまでで、データ本体やRunsの確認にはならない。

```bash
uv run baibai-jobs snapshots resolve --mirror stores --bucket baibai-stores --format json
```

[Machine取得](src/baibai_jobs/publication/machine_pull.py)は両DBとLakeの検証・展開が済んでから作業DBを置換する。確かめたい版を取得できなければ、別の版を同じ結果とはみなさない。

<a id="local-release-hydrate"></a>
### 完全local mirrorからのhydrate

固定したreleaseの値を調べるには、[`snapshots hydrate`](src/baibai_jobs/publication/snapshot_write_cli.py)へそのIDと同じmanifestのSHA-256を**両方**渡す。
固定指定なしの全体hydrate（日次を含む）と転送用dehydrateは、照合済みのrelease manifestでEDINET metricsの現行契約を要求する。固定releaseの調査、EDINET metricsを展開しないportfolio用hydrate、個別の移行手順は別経路。

```bash
uv run baibai-jobs snapshots hydrate \
  --mirror "${MIRROR:?完全なlocal mirrorを指定}" --store "${MARKET_COPY:?検証用の作業DBを指定}" \
  --release "${RELEASE_ID:?固定するrelease IDを指定}" --manifest-sha256 "${MANIFEST_SHA256:?そのmanifestのSHA-256を指定}"
```

完全mirrorならbucket不要。必要なobjectをR2から読む場合は `--bucket baibai-stores` を加える。対象は現在の公開世代で、退役済みの世代を復元しない。作業DBに旧EDINET原受領cacheが残る場合も[照合](#edinet-list-native-l1)にbucketが必要。hydrateはlake所管tableを置換するため、対象契約に合う既存のmarket作業DBと一時snapshot容量が必要。空ファイルや唯一の未公開copyに実行しない。store-local取得coverageは作らない。未収録・欠損・破損を別release/providerで補わず、旧commitで過去の世代を復元しない。Parquetは[reader](../engine/src/baibai_engine/storage/snapshots/reader.py)の検証済みpathで読み、globで混ぜない。

ParquetのSQLite由来をコードでは `sqlite_snapshot` と呼ぶ。公開済みParquetの `baibai.source_kind` に保存した `legacy_sqlite_import` は、既存objectのSHA・key・固定releaseの読取を変えないためそのまま使う。物理タグの変更は既存releaseの読取を含む別の契約移行とし、通常publishで既存objectを書き換えない。

<a id="reviewed-opportunities"></a>
## 日米の銘柄評価を保存して読み戻す

銘柄が未指定なら、[固定したRuns](#fixed-release-read)から候補と問いを読む。`MARKET` には `JP` または `US` を指定する。この一覧は割安順ではなく、調査の入口。口座・保有や旧AppのDBは渡さない。

```bash
uv run baibai-engine investment-judgment selection-context \
  --request '割安候補を探す' --scope discover_new \
  --market "$MARKET" --runs-path "$PINNED_RUNS"
```

日本株の初回出力は問いと件数。`repeat_command_args` に選んだ問いの `discovery.questions[].append_args` を足して再実行し、`discovery.rows` から銘柄コードを選ぶ。

米国株は問いによって配列が異なる。通常の候補（問いなし、`earning_power`、`operating_recovery`）は `candidates[].instrument_id`、全対象（`universe`）と材料不足（`input_gap`）は `subjects[].instrument_id` を読む。後者に `candidates` がないのは候補0件という意味ではない。点検で見つけた銘柄は個別に調査できるが、一覧にあるだけでは選抜実績に数えない。

米国株の応答は1ページ最大24件で、割安順ではない。続きを調べるには、最初と同じコマンド・問い・Runsを使い、初回応答の `research_as_of`、`input_known_at`、`generation_id`、`screening_selection_id` を固定し、直前の `next_page` を渡す。

```bash
# 例：universe の続き。環境変数は上記の応答値。next_page が null なら最終ページ。
uv run baibai-engine investment-judgment selection-context \
  --request '割安候補を探す' --scope discover_new --market US --runs-path "$PINNED_RUNS" \
  --discovery-question universe --research-asof "$AS_OF" --known-at "$KNOWN_AT" \
  --generation-id "$GENERATION_ID" \
  --screening-selection-id "$SELECTION_ID" --screening-page "$NEXT_PAGE"
```

選んだら、同じRunsファイル・世代の観測を下記の `opportunity evidence` で読む。銘柄を指定された場合は候補選抜を経由しない。

執筆と査読は[日米共通のレポートの書き方](../docs/reference/stock-assessment.md#opportunity-report)に従う。口座情報、旧App、正式な売買提案は使わない。

`opportunity evidence --market "$MARKET" --generation-id "$GENERATION_ID" --subject "$SUBJECT" --runs-path "$PINNED_RUNS"` は、同じ世代にある個社と関連する業界・市場の観測をまとめて読む（日本は銘柄コード、米国はRunsの証券ID）。個社の特定モデルだけが必要な場合に限って `--model` を付ける。その指定では共有の市場観測は返らない。観測は選抜済みの証明でも、売買可能な価格の証明でもない。指定銘柄で `no saved issuer observation` が出る場合は、候補から外れたと判断しない。発行体の開示とその銘柄の無調整価格、必要なら共有の市場資料を別に確認し、下の下書き・査読に進む。存在しないモデル値や世代を埋めない。

日本株の単体IFRS企業で、中間期のキャッシュ創出を調べるときだけ、上の単銘柄読取に `--edinet-cash-flow` を付ける。固定した世代に直前通期・当年中間の現物CSVがそろっていれば、同じR2の2原本だけから算術TTM（通期＋当年中間−比較中間）と各期の出典を返す。これは報告FCFや維持投資額ではない。連結・訂正・証拠不足は手で原典を調べる。通常読取は通信せず、補助額の欠測で候補・順位は変えない。

```bash
uv run baibai-engine opportunity draft --assessment "$ASSESSMENT"
uv run baibai-engine opportunity digest --assessment "$ASSESSMENT"
# 別の査読者が同じ本文を確かめ、上のdigestを含む査読を用意する。
uv run baibai-engine opportunity save --db "$OPPORTUNITY_DB" --assessment "$ASSESSMENT" --review "$REVIEW"
uv run baibai-engine opportunity list --db "$OPPORTUNITY_DB"
```

`OPPORTUNITY_DB` は査読済み評価を渡すための**専用の作業ファイル**で、台帳でも本番の正本でもない。旧提案の「買い」「見送り」や口座残高から評価を変換しない。Market の日足・会社の財務原本と Runs の観測は現役の入力としてそのまま使い、今回の評価日の価格・株式クラス・権利を確かめて新規に評価・査読する。移行のために一次資料を取り直したり旧Appを書き換えたりしない。

**保存して公開する**。一市場ずつ、次の順で実行する。例の `MARKET=JP` を `US` に変えても手順は同じ。

```bash
MARKET=JP
# 公開を指定しない予行はローカルにある評価だけ。既に本番保存済みの他銘柄を含む全件一覧ではない。
uv run baibai-jobs publish-opportunities --store "$OPPORTUNITY_DB" --market "$MARKET"
# 査読済み評価を既存の非公開正本に加える。他銘柄は保持する。成功時の正本SHAを次へ渡す。
SOURCE_SHA=$(uv run baibai-jobs publish-opportunities --store "$OPPORTUNITY_DB" --market "$MARKET" --stage-reviewed) &&
  GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-opportunities.yml --ref main -f market="$MARKET" -f source_sha256="$SOURCE_SHA"
```

公開後は、[閲覧用の `VIEW_PASSWORD`](#web-authentication) を環境に読み込み、更新した市場だけを[配信検証CLI](../web/edge/scripts/verify-opportunity-release.mjs)で読み戻す。

```bash
node web/edge/scripts/verify-opportunity-release.mjs "$MARKET" "$VIEW_GENERATION" "$ASSESSMENT_ID"
```

`VIEW_GENERATION` は公開側で確認した表示内容のSHA-256、`ASSESSMENT_ID` は保存した査読済み評価のID。照合するWeb応答から期待値を採らず、非公開正本の `SOURCE_SHA` を配信版に流用しない。片市場の更新で他市場を再公開する必要はない。

| 初回切替・復旧 | 完了条件 |
| --- | --- |
| 1. 新経路を配備 | 新しい書込・読取を先に配備し、通常の閲覧入口はまだ動かさない。評価元は既存の非公開ストアの `opportunities/current/{jp,us}.json`。Web向け `opportunities/{jp,us}.json` は表示用で、正本への書戻しには使わない。 |
| 2. 初回の評価を投入 | 日米それぞれで実際の銘柄を評価・査読し、保存する。旧提案、台帳、注文、過去レポートは移さない。未公開・読取エラー・正当な評価0件を区別し、空の配信や合成例では受け入れない。 |
| 3. 読戻して入口を切替 | 対象とした非公開正本の版から作った**全評価IDの集合**と認証済みAPI `/api/opportunities/jp`・`/api/opportunities/us` の市場別集合が一致することを確認する。[画面](../web/README.md#表示の意味)でも各市場の評価ID・銘柄・株式クラス・価格/価格日・評価期間・結論が保存値と一致してから通常の入口を切り替える。片市場だけの成功やバッチ成功だけで両市場を完了扱いにしない。 |
| 4. 書込後に配信だけ失敗 | 新規保存や旧版の再投入はせず、**同じ正本SHA**で上記ワークフローを再実行する。別の書込が進みSHAが変わった場合は旧版を強制せず、新しい正本に対象の評価と他銘柄が残っていることを確認して最新の版を公開する。片方の失敗で他市場を巻き戻さない。 |
| 5. 表示だけを切り戻す | 入口変更だけを取り消したPRを現在のmainから作り、通常のWeb配備で戻す。古いrunの再実行は最新mainとの照合でスキップされ得る。旧App・新正本・市場原本のリセット、配信物やバケットの削除、恒久的な二重書込は不要。 |

<a id="production-proposal-acceptance"></a>
## 本番データで新規の売買提案を受け入れる

以下は旧Appの売買提案自体を検証する場合に限る。割安評価の受入には[日米の銘柄評価](#reviewed-opportunities)を使い、この経路を経由しない。旧提案は次の市場別の手順で作成・独立査読し、同じ提案IDを使って[本番Appへの反映](#application-db-を反映する)と[認証Webの読戻し](#proposal-delivery-readback)を照合する。入力の揃った認可済み環境なら、DBを取り直す必要はない。

- **米国株**：[USDの分析・査読](../docs/reference/us-research-mvp.md#usdの調査比較を査読して保存する正式提案は発行しない)から[隔離Appへの提案保存](../docs/reference/us-research-mvp.md#隔離appに米国株の判断を保存する)へ進む。分析の保存だけでは正式提案にならない。
- **日本株**：[Investment Judgment](../.agents/skills/investment-judgment/SKILL.md)を使う。以下は日本株の固定入力から保存・表示を確かめる手順。

日本株の候補・終値の確認は[Market/Runsの読取](#fixed-release-read)、米国株の終値は[保存したSIP日足の読取](../docs/reference/us-research-mvp.md#alpaca-sipの日足終値で比較する)。いずれも提案の作成・公開は不要。

1. 検証CLIのcommitと日次runのcommitを別々に記録し、日次の同一run/attempt、[現行ポインタ](#machine-publication)のETag・Lake release ID・manifest SHA・Machine UUIDとMarket/Runsの各SHAを固定する。同じポインタに合うMarketのorigin、RunsのGenerationとSelectionを確認する。現行が進んで元の組を取得できない場合は、元runの再現とはみなさない。Appは別正本なので、[取得元・取得版・時刻を固定した作業copy](#application-db-を反映する)を使う。保存先は隔離Appのみ。必要な入力を同じ出所で読めない場合は、別日や最新のデータで補わず、そこで止める。
2. 隔離Appを指定して `operation --db <APP_DB> --format json show --status active` を先に確認する。同じ案件は[保存したOperation IDで再開](../.agents/skills/investment-judgment/SKILL.md#完了と再開)し、別案件なら新規の `prepare` は止める。受入のためだけに別案件を閉じず、本番Appも変更しない。
   新規案件は `selection-context` にそのGeneration・Selection・研究基準日・情報締切を明示し、`selection-context` と `prepare` には同じ `--runs-path` を渡して[選定と調査・評価の保存](../.agents/skills/investment-judgment/SKILL.md#開始と固定対象)へ進む。正式終値と一次資料は別に照合し、終値の価格日と資料の公表時刻を記録する。選定・prepare・評価保存・Operation操作にも同じ隔離Appを `--db` で明示する。価値と価格の差、市場・同業との比較、欠測、判断を変える条件を確認し、評価を独立査読する。買いを件数目標にしない。
3. [Appの反映手順](#application-db-を反映する)の「作成・査読・App保存」の日本株の列に従い、`--db` には隔離Appを指定する。[`operation complete`](../.agents/skills/investment-judgment/SKILL.md#完了と再開)に同じ提案ID・結果・次の手を渡し、保存された同じ提案IDを読戻す。ここでは本番に反映しない。
4. 隔離checkoutでローカル表示を生成し、同じAppと提案IDで照合する。複数ケースは各提案がそのAppのlatestのうちに照合する。同じIDで保存・Operation完了・表示を確認できても、売買や資金配分の判断の有無までは分からない。
   発行した提案の `research_scope.outcomes[].status` と `items[].action` を銘柄コードで照合する。買い・売り・保有継続・根拠のある見送り（`no_action`）と、査読後も判断を保留した対象（`reviewed` / `defer`）、調査未完の対象（`unfinished` / `defer`）を分けて報告する。表示側の未完理由と参照は `items[].unfinished` を確認する。調査未完は評価済みに数えず、発行した提案の全項目が保留なら「経路は確認済み、売買判断は未確認」とする。対象0件で提案なしのOperation完了は、正式提案の受入には数えない。
   受入で見つけた問題は、根拠と再現条件を残して修正後に同じ入力で再確認する。実配信まで確認する場合は[正本との照合](#proposal-delivery-readback)を行う。

作業は検証するcommitの隔離checkoutで行い、そのルートを `WORK_ROOT` とする。DBだけのディレクトリは使えない（[ルートの判定](../engine/src/baibai_engine/storage/paths.py)は `pyproject.toml` と `engine/src/baibai_engine/` を必要とする）。固定した入力の作業コピーは、そのcheckoutの `stores/application/baibai.sqlite`、`stores/market/market.sqlite`、`stores/screening/runs.sqlite` に置く。執筆ファイルと表示出力は `.cache/` 配下に置く。これらはGit管理外で、本番正本への書戻しは行わない。

縮小転送されたMarket作業コピーに日足・立会暦が未展開なら、コピーのoriginと同じ固定releaseからこの2種だけを展開する。取扱銘柄一覧はこの展開に不要。別release・旧Market表・別の取得元で欠損を補わない。

```bash
(
  cd "${WORK_ROOT:?検証用の隔離checkoutを指定}" || exit
  uv run baibai-jobs snapshots hydrate-portfolio \
    --mirror .cache/proposal-acceptance/lake --store stores/market/market.sqlite \
    --release "${RELEASE_ID:?同じMarketのrelease IDを指定}" \
    --manifest-sha256 "${MANIFEST_SHA256:?同じrelease manifestのSHA-256を指定}"
)
```

取得済みのmirrorを使うならその場所を指定し、認可済みR2から不足分を読む場合に限り `--bucket baibai-stores` を追加する。

表示名などの補助に最新の取扱銘柄一覧を使う場合だけ、同じ隔離checkoutで固定する。未取得ならこの手順を省ける。既に固定したファイルは `CURRENT_LISTING_MASTER` に絶対パスを指定し、旧一覧を探して補わない。提案の根拠原本と取引しない検証範囲は変えない。

```bash
CURRENT_LISTING_MASTER="$(
  umask 077
  cd -- "${WORK_ROOT:?検証用の隔離checkoutを指定}" >&2 || exit
  mkdir -p .cache/proposal-acceptance &&
    pin="$(mktemp -d "$PWD/.cache/proposal-acceptance/listing.XXXXXX")/current.json" &&
    uv run python -m baibai_jobs.integration.listing_master_current --output "$pin" >&2 &&
    printf '%s\n' "$pin"
)"
```

```bash
(
  set -eu
  umask 077
  cd "${WORK_ROOT:?検証用の隔離checkoutを指定}"
  PRIVATE_OUTPUT=".cache/proposal-acceptance/${PROPOSAL_ID:?照合する提案IDを指定}"
  listing_args=()
  if [[ -n "${CURRENT_LISTING_MASTER:-}" ]]; then
    listing_args=(--current-listing-master "$CURRENT_LISTING_MASTER")
  fi
  uv run python -m baibai_web.materialize --root . --output-dir "$PRIVATE_OUTPUT" "${listing_args[@]}"
  uv run python -m tools.diagnostics.check_served_proposal \
    --db stores/application/baibai.sqlite --latest-json "$PRIVATE_OUTPUT/views/latest-proposal.json" \
    --proposal-id "$PROPOSAL_ID" --require-completed
)
```

<a id="machine-publication"></a>
## 共通公開とmachineの復旧

Machineの正本は `lake/pointers/market/current.json` が指す一件のLake releaseと一組のMarket/Runs。日次の `model-integration` だけがその組を更新する。固定Lakeのimmutable graphと、SQLiteの整合・origin・Generation/Selectionを照合した両DBを、再利用しない `machine/payloads/<UUID>/` に準備する。転送前の両DBのSHA-256とMD5、転送応答、HEADのETag・長さを照合する。lease内で取得時のポインタETagを条件に一回だけ切り替え、**ポインタ本文**を読み戻してから、そこに記録した前組UUIDの転送ファイル二件だけを除く。通常の日次writerは両DBを再GETしない。一回切替の受入は別に両DBの実バイトを確認する。固定 `.bak` は作らず、旧Lake・原本は触らない。

新しいRunsの日本株には、そのreleaseのGenerationとSelectionだけを入れる。米国株は[新規採用または前回分の維持](#米国株の日次入力)を別に判定する。直前のRunsは財務比較のseedとして読み、旧DBをcloneして新しい組へ持ち越さない。準備済みOperation、提案・報告・実績はAppに残る。古い世代を指したままAppに未保存の `selection.json` は、現行へ切り替わったら現行の入力で選び直す。`model-integration` の `--runs` には他のSQLite利用者を閉じた専用の作業copyを指定する。公開成功後に手元の置換だけ失敗した場合は `local_runs_refreshed=false` となるため、そのcopyを使う前に `pull-machine` で更新する。

[運用者が読む場合](#fixed-release-read)と異なり、日次の `pull-machine --daily-preflight` はleaseと現行契約を確認して取得までを行う。経済L1の後、`hydrate-market-for-daily` はMarket内の同じoriginから展開し、currentを読み直さない。`pull-portfolio-market` はMarketだけを取得し、そのreleaseの日足・立会暦を展開する。取扱銘柄一覧は別の私有ファイルとして固定する。正本の切替と衝突して取得できなければ、別世代の片方を混ぜず現行から取得し直す。

取得結果の `generation_id` と `selection_id` は日本株のもの。日本株の `selection-context` ではそれぞれ `--generation-id` と `--screening-selection-id` に渡す。[米国株の探索](../docs/reference/us-research-mvp.md)では、`selection-context --market US --scope discover_new --request '保存済みの候補を確認'` に、同じRunsの `--runs-path`、NY基準日の `--research-asof`、時差付きの `--known-at` を渡す。出力の米国株 `generation_id` と `screening_selection_id` を使う。対象がすでに決まった受入では、手元の同じMarket/Runsとその市場の両IDを指定する。IDを省くと同じ基準日・締切でも別の発行分を読むことがある。過去の組は復元しない。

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

### machine公開の結果不明

- 候補と実際のポインタが一致すると確認できるまで、公開成功とはみなさずseal/input/表示を進めない。通信拒否で別経路を使わず、応答不明のPUTを再送しない。旧ポインタが見えても、応答を失ったPUTがまだ到着し得る間は候補を削除しない。
- 現行を確認し、失敗したrunnerの作業copyを正本へ戻さずfresh pullで前進する。旧Machineの除去失敗は、確認済みの公開・seal・表示の成否と分ける。次の日次は同じ現行ポインタが記録した旧2キーの不在を確認するまで、新しいLake・Machineをstageしない。切替前に停止した未公開候補はこの前世代UUIDには含まれない。応答不明の送信が落ち着くまでは、404だけを削除の根拠にしない。Lake graphや原本の一掃は行わない。

日次の通常writerはMarket・ポインタを単一PUTし、上限超のRunsのみ固有キーへmultipartする。条件付き完成と応答不明時の停止、未完partの期限、実転送・独立読戻しは別のmultipart受入。模擬S3や縮小fixtureを実R2の証拠にはしない。

旧版のwriterや移行手順を現行の日次復旧に使わない。

### machine公開後の失敗再開

- machine成功/seal失敗: 元の固定planと完全な `applied.json` を私有の作業copyに保持している場合に限り、元の公開release・market/runsの組と照合してsealから再開する。通常のActionsは両ファイルをrunnerの一時領域にだけ保存し、公開ログでは読戻し計画を省く。runner終了後に元の証拠がなければ、同一attemptのsealは復元できない。既存のstageとmarkerを確認し、通常探索できる未seal分だけを新しい固定planで前向きに適用する。対象を特定できなければ止める。ログや現行値から旧計画を作らず、providerへ再GETしない。

JPXのsealはapplyで固定したbundle原本と、決算予定の全体/規制の対象日を公開releaseから読戻す。未公開applyや異なる本文/投影では成功markerを発行しない。旧applied.jsonに読戻し計画がなければ、元stageを保ってfresh正本へ同じplanを再applyし、通常の生成・公開・読戻しへ進む。現在の値から旧計画を補わない。

### 経済単独公開と失敗再開

fresh正本＋固定handoffの受入→条件付きPUT/全bytes読戻し→seal→経済の全group inputの順。byte不変時は同ETag/leaseを確認し、初回検証済みの正本copyを再利用する。seal/input直前にも同ETag/leaseを確認し、読戻し経済入力からモデルを作る。取得グループの計画body/形式が同じなら、正本ETagや統合日だけが変わっても既発行stageをそのまま読む。そのETag・日付は発行時の記録で、次回取得の日付は取得ジョブが指定する。対象groupの本文・形式が変わった場合や未発行・欠損の組は発行する。L2失敗でL1を再PUT/rollbackしない。

取得用の経済scoped inputは、現pointerのmanifestとそこから実際に参照するSQLiteだけを使う。新pointerに直前manifestの正確なID/hashを1件だけ記録し、その新しい固定stageの全文を読戻してから、共通leaseのまま旧物件を退役する。新旧が同じ物理bodyなら消さない。異なるときは旧bodyの不在確認を先に行い、旧manifestは最後に消す。切り離した物件だけの一時的な通信失敗や不在未確認は `inputs_retirement_pending` に記録し、確認済みの正本利用と他groupの更新は続ける。該当groupだけ、次の世代へ進む前に同じ債務を解消する。切り離した物件へのGET/HEAD/DELETEは各一回だけ送る。そこでの403/429や分類できない応答、lease/現pointer/現役読戻しの異常はそのまま停止する。新旧に関係ないraw/別groupを探索・退役しない。pointer切替前に中断した未公開stageは別で、自動探索は行わない。

有効化前に、稼働・待機中の旧checkout（v2 leaseを使える旧dailyを含む）とlocal手動処理を排出し、以後旧版からの経済公開・元SHAのActions再実行を行わない。v2 lease自体は旧v2対応publisherを止めない。取得側も#2965以前の送受信中のcopyを排出する。実行主体のR2 DeleteObject権限を別途確認する。新readerは選択済み旧stageの明示不在と実際のpointer前進に限り一度だけ最新へ移れる。固定stageの読戻しは別の版にすり替えない。

- 公開/readback失敗: 後段を止め、実bytesを照合する。未確認ではsealせず空DB/旧値へfallbackしない。
- PUT後/seal前: fresh runnerで未sealの同じ不変stageを再適用する。同sourceの後続watermarkを先に進めない。
- seal後/input途中: 次cycleのfresh copy・新attemptで全groupを照合し、未完・差分だけを発行する。旧local出力を上書きしない。
- A→同値A→Bの一括公開後の中断: 本文省略の中間stageがneeds_explicit_recoveryになり得る。元stage/hash・中断runのreadback・現正本/次inputを照合し、元時計/markerを変更しない。最新B/inputから前進できるが、新取得成功を旧stage採用の証明にしない。

FRED確認state自体の欠落は[通常recheck-source](#経済原本)へ。他sourceへ同じ確認方式を広げない。

## application DB を反映する

空の作業領域へpullし、DBとstores/.r2-generations/baibai.sqlite.etagを同じ組で使う。版は取得した本文と同じ応答から取り、配置前に現正本と異なれば中止する。同じ作業領域に対する `pull-app` が重なった場合、後から来た取得はDB・取得世代を変えずに停止する。別の作業領域やR2側のwriterを止めるロックではない。更新済みの組があれば再pullしない。

日米とも、提案の作成・査読とWebへの反映は別です。この手順での `r2_transfer.sh` は取得用。本番反映には `publish.sh` を使う。内部のDB転送だけではWeb更新は起動しない。

1. **取得**: `R2_STORES_BUCKET=baibai-stores jobs/scripts/r2_transfer.sh pull-app`。この段階は読み取り鍵で足りる。
2. **作成・査読・App保存**: `--db`（米国株手順の `$APP_COPY`）には取得した `stores/application/baibai.sqlite` を指定する。起動方法と引数は各市場の手順を参照。

   | 作業 | [日本株の手順](../.agents/skills/investment-judgment/SKILL.md#trade-proposal) | [米国株の手順](../docs/reference/us-research-mvp.md) |
   | --- | --- | --- |
   | 原稿と独立査読 | `trade-proposal-context` → `trade-proposal-check` → 提案査読 → 再度 `trade-proposal-check`（`valid=true`、`review_binding=match`） | `draft-digest` → 分析査読 → `save`（私有の分析ファイルだけ）→ `proposal-digest` → 判断査読 |
   | App保存 | `trade-proposal-publish` | `proposal-save`。出力されたIDは `proposal-show` の `--proposal-id` に指定して読戻す。 |

   日本株は準備済みのOperationから始め、3コマンドには同じApp・Market（`--db`、`--sqlite-path`）を指定する。現在の取扱銘柄一覧を使う場合は3コマンドに同じ `--current-listing-master` を渡す。未取得なら省略できる。どちらのApp保存もR2への反映や発注は行わない。
3. **本番反映（日米共通）**: App保存が返した `proposal_id` を `PROPOSAL_ID` に設定する。任意の `--check` は読み取り鍵で対象バケット・R2の版・一時Appスナップショット中で指定IDがその市場の最新提案かを確認し、PUTもActions起動もしない。実反映は版を改めて照合し、R2書き込み鍵と[実行前に読み込んだActions専用キー](#actions-write-boundary)を使う。

```bash
jobs/scripts/publish.sh --bucket baibai-stores --proposal-id "${PROPOSAL_ID:?}" --check
```

確認だけならここで終了する。確認に失敗した場合は原因を解消し、実反映には進まない。本番へ反映する場合だけ次を実行する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?GH_ACTIONS_TOKENを設定してください}" \
  jobs/scripts/publish.sh --bucket baibai-stores --proposal-id "$PROPOSAL_ID"
```

取引記録など、提案以外のApp反映は `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" jobs/scripts/publish.sh --bucket baibai-stores --app-only` と明示する。引数なしでは反映しない。 `--bucket` は実行時の対象との照合であり、設定を上書きする指定ではない。設定から導いた実際のバケットが違えば停止する。本番Webを起動するこの入口は `baibai-stores` 専用。書き込み鍵が `baibai-serving` を含んでいても、そこへ直接書かず、既存のGitHub Actionsが配信を更新する。

[`publish.sh`](scripts/publish.sh)は、取得ETagとR2の比較 → Appのスナップショット作成 → そのスナップショットの台帳と指定した提案IDの確認 → 取得ETagで条件付きPUT → PUT応答のETagを記録 → Web生成依頼の順。`--proposal-id` は訂正で外れた提案や旧提案を受け付けない。IDが新しく発行されたことや、他の行が変わっていないこと、反映後の配信までを証明するものではない。[配信の読戻し](#proposal-delivery-readback)は別に行う。DBとETagは、取得時と同じ作業領域・R2アカウント・バケットで使う。ETag自体はアカウントやバケットを照合しないため、別環境の取得物や版を持ち込まない。未確認世代を現HEADから補わない。通常のApp反映ではR2に日付別バックアップは作らない。

正本から対象Proposal等のIDで読戻す。競合時は未公開差分を保ち、最新の正本に正規serviceで再適用する。非0・応答不明でAppを再送せず、取得時の版と正本の対象IDを照合する。PUTだけが済んで表示runがなければ[表示生成だけを起動](#web-serving)する。旧schemaや未公開情報のあるDBは原copyを保ち、正本へ丸ごと戻さない。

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

現行の米国株対象は[Alpaca Assets](#米国株の日次入力)。楽天の全件調査やNasdaqの上場CSVとの照合は日次の条件ではない。既存の私有入力を明示的に照合する場合だけ [照合CLIの入力契約](src/baibai_jobs/acquisition/rakuten_universe_check.py)を参照する。照合結果を現行銘柄の採用・注文可否の根拠にしない。

<a id="economic-acquisition"></a>
### 経済原本

[workflow](../.github/workflows/cloud-economic-sources-current.yml)は休場日もgroup別に取得し、部分受領をprivate stageへ保存する。限定再実行は所属groupとsource IDを指定する。

経済L1の正本は `indicators.sqlite` 一件。日次統合は読んだ正本のETagを条件に更新し、実際の読戻しを確認してからhandoffを確定する。正本更新後にhandoff確定や次回入力の発行が止まった場合、古いDBには戻さず次回の通常統合を現行の正本と残っているhandoffから続ける。手動の `push-indicators` も固定 `.bak` を作らない。`pull-indicators` は受信サイズとSQLiteを検証し、取得したETagが置換直前も現行なら作業コピーを更新する。`push-indicators` はマージ前に正本のETagを指定して取得し、応答のETagと受信サイズを確認する。

取得summaryの`failed`はHTTP試行件数ではない。`blocked_by_source_id`は先行sourceが止めた未試行分であり、自身のHTTP statusを持たない。status・例外型だけで拒否原因を断定せず、旧summaryの欠落診断や受付時計を推測しない。

取得グループを調べるだけなら `uv run baibai-jobs acquire-economic groups`。本番で単一系列を取得し直す例：

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-economic-sources-current.yml --ref main -f group=fred_csv -f source_id=fred-payems
```

特定系列の全履歴を手元の作業用DBに取得する必要がある場合だけ、`uv run baibai-jobs acquire-economic refresh "${SOURCE_ID:?}" --all-history --end "${END_DATE:?}" --db "${LOCAL_INDICATORS_COPY:?}"` を使う。本番の限定取得には不要。

H.15はBoardの自動取得用パッケージを1回読み、必要な観測日だけ保存する。空・HTML・拒否を別経路で埋めない。現行パッケージの終了予定（2027-03-31）までに後継の出所・単位・観測日・受領時刻を確認する。

取得窓/空seed/確認はsource別[policy](../engine/src/baibai_engine/data_collection/acquisition/policy.py)に従う。空seedを欠落の自動初期化にせず、一律の短期窓へ狭めない。FRED全CSV・BOJ四半期APIは期間を狭めても通信が減らず、返却された窓外期間も保持する。未返却を撤回/全履歴確認とせず、history_recovery_requiredは別の有限期間/all-historyで回復する。同じ無期間応答を回復用に重ねて処理しない。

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

<a id="pmi-public-articles"></a>
PMIはS&P公式PDFの日本/米国製造業headline・サービスBusiness Activity Index。ISM/Output/Composite、旧値/snippet、拒否後fallbackで代用しない。原文/抽出・速報/確報・対象月・公表/配信時計を分け、完全PITとしない。

<a id="指標観測とregistryの修正"></a>
原本訂正は再取得/明示再構築、系列/式はL2定義、取得条件はData Collectionで変更する。式変更だけで再取得せず、local DELETEをcloud mergeへ流さない。

登録系列の一覧にはDBは不要。作業コピーを取得した場合、読取と検証も同じ `LOCAL_INDICATORS_COPY` を使う。未指定なら通常の経済DBを読む。

| 確認するもの | コマンド |
| --- | --- |
| 登録済みの経済系列 | `uv run baibai-jobs acquire-economic list` |
| 指定日までの市場環境 | `uv run baibai-engine market-context reading --asof "${ASOF:?}" ${LOCAL_INDICATORS_COPY:+"--db=$LOCAL_INDICATORS_COPY"}` |
| 保存済み経済原本の整合 | `uv run baibai-jobs validate-market-context-stores ${LOCAL_INDICATORS_COPY:+"--db=$LOCAL_INDICATORS_COPY"}` |

原本の整合確認はL2の算式やL3の判断の検証ではない。経済原本を更新したときだけ公開する。

**PMIの公表翌週。** `uv run python -m tools.pmi_manifest --dry-run` は公式の掲載状況を照会するが、リポジトリの登録表は書き換えない。確認だけならここで終える。更新する場合だけ `uv run python -m tools.pmi_manifest` を別に実行し、終了結果と差分を確認して対象月を取得し、公表値を照合してからcommitする。URL訂正/同URL差替えと抽出式変更を分け、式だけなら保存PDFを再読する。403で通知が省略されてもUNAVAILABLE/Actions失敗は残り、未公表と推定しない。

<a id="article-acquisition"></a>
### 記事

TSRデータインサイト・日銀新着の定期収集と、その他の媒体を含む手動一括取得は終了した。[必要時の企業調査](../docs/reference/stock-assessment.md#recent-news-research)で発表元の一覧から原文を読み、判断に使った出典を残す。[経済原本](#economic-acquisition)（日銀の経済数値を含む）と[数値の外部評価](#external-assessment-acquisition)は同じ入口で継続する。

日次は現行Marketから始め、旧releaseの記事本文・観測・抽出・投影を復元・再発行しない。旧記事workflowを動かさず、日次は記事の移行・削除に使わない。提案の表示はAppの保存済み本文と根拠から行い、旧Lakeを読まない。過去記事を含む旧releaseの全量再現は保証しない。

公表済み提案は保存した根拠で読み、Lakeに記録した出典は指定の固定releaseで同じID・hashを照合する。stageだけが分かる場合は、元のstage ID・manifest SHA・receipt ID・receipt SHAを指定し、原本を私有ディレクトリにコピーする。304の原本は同じ内容の別受領ではなく、その304が指定する元200。

```bash
uv run baibai-jobs article-evidence --source "${SOURCE:?}" --stage-id "${STAGE_ID:?}" --manifest-sha256 "${MANIFEST_SHA256:?}" \
  --receipt "${RECEIPT_ID:?}" "${RECEIPT_SHA256:?}" --directory "${PRIVATE_OUTPUT:?}"
```

固定stageの読取は、Lakeへの所属や抽出成功の証明ではない。原本が照合できない場合は出典を未確認とし、現在のWeb本文で置き換えない。

### JPX PDF

JPX決算予定/規制は `uv run python -m baibai_jobs.integration.source_handoff acquire --source <SOURCE> --asof <DATE> --directory <PRIVATE_DIRECTORY>` で原本だけ取得する。SOURCEは `jpx-earnings` または `jpx-regulations`。部分受領も同じモジュールの `stage --source <SOURCE> --stage-id <UNIQUE_ID> --directory <PRIVATE_DIRECTORY>` で保存し、L2は通常の統合で作る。

決算予定・規制の加工表は、提案が直接参照しなくても[現行Lakeの必須データ](src/baibai_jobs/publication/policy.py)である。表示だけの時価更新はJPXのParquetを取得しないが、現行releaseが参照するmanifestは照合する。JPX原本のLake表には、監理・整理の確認や企業財務・資本異動に使う本文も混在する。これらを退役するなら取得・公開・読戻しを先に切り替え、現行参照と未統合の受領に不要になった対象だけを整理する。

失敗seal済みのJPX stageを限定回復する場合は、原本とmarkerをread-onlyで照合してからexact source・stage ID・manifest hashを指定する。複数件はoptionを繰り返す。

```bash
uv run python -m baibai_jobs.integration.sources plan --directory "${PRIVATE_RECOVERY_DIRECTORY:?}" \
  --recover-jpx-stage "${SOURCE:?}" "${EXACT_STAGE_ID:?}" "${EXACT_MANIFEST_SHA256:?}"
```

他のpending stageや外部評価readyは混ぜず、元ID/hash/受領時計を保つ。fresh canonicalと同じpublication leaseでapply→model-integration→readback→sealへ進める。成功は同stageのrecovered-<hash>.jsonに記録し、元の失敗markerを削除/上書きしない。通常plan/resumeは失敗stageを自動で再選択しない。

明示PDFは既知URLで取得済みの原本だけを`financial-pdf-source --receipts <JSON> --directory <NEW_PRIVATE_DIRECTORY>`へ渡し、daily自動取得へ加えない。HTTPなしで実UTC/bytes/hash等を検査するため、mtime/公表日で時計を作らない。生成後はintegration.source_handoff stageへ--source jpx-financial-pdfs（完了転換は--collection capital_actions/--source jpx-capital-actions）を渡す。不対応も原本を保ち、株数/自己株を推定しない。選択/訂正basisは[観測reference](../docs/reference/model-observations.md#reported-comparisons)へ。

EDINETの取得・facts・再抽出は[独立L1の手順](#edinet-list-native-l1)へ。

<a id="external-assessment-acquisition"></a>
### 外部評価

[数値の取得枠](../.github/workflows/cloud-external-assessment.yml)はMonexと株マップ。個社TradingViewは[必要時のL3調査](#tradingview-expectations)だけに使う。楽天・みんかぶの数値は[廃止判断](https://github.com/koumatsumoto/baibai-loop/issues/1820#issuecomment-6856119813)により新規取得・新しい評価への旧値採用をしない。旧原本や保持済みの隔離copyは読めるが、旧planから未試行pairを取得し直さない。ニュースやトウシル[記事](#article-acquisition)の扱いとは別。

通常TLS/proxyで有限銘柄を直列取得し、試行別private captureをcurrent-schemaの隔離marketへimportする。`legacy_stage_unsupported` は原応答を含まない正規化済みstageの拒否で、原本captureを指定し直す。

手元で新たに2銘柄を取得する例。`PRIVATE_CAPTURE` は未使用の保存先を指定する。

```bash
uv run baibai-jobs external-assessment collect --source monex --tickers 7203 4436 --output "${PRIVATE_CAPTURE:?}"
```

`collect` が非0でも `status: captured` なら、全件成功ではないがcaptureは保存済みなので、再取得せず同じファイルを取り込む。`import` は受領した原本を残し、取得時に解析できた観測だけを一括で追加する（再現できなければ観測を追加せず失敗、取り込み済みなら追加0件で正常）。

```bash
uv run baibai-jobs external-assessment import --input "${PRIVATE_CAPTURE:?}" --db "${LOCAL_MARKET_COPY:?}"
```

本番で通常のMonex取得を起動する場合だけ、`GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-external-assessment.yml --ref main -f source=monex -f "batch_id=${BATCH_ID:?}"` を使う。上の2銘柄や手元のcaptureを指定する操作ではない。

新規取得はその時点で利用できる日本株の取扱銘柄一覧で照会先だけを決める。中断した取得は、同じ照会で未試行だった対象と使用する抽出方式だけを引き継ぐ。過去の一覧や取引暦の復元は行わない。依存不足を全market再取得で迂回しない。同sourceを重ねずqueue後cycleを確認し、plan再作成/hash手修正をせず期限内未試行pairだけを進める。保存失敗pairの再取得は別labelとする。HTTP 401/403はそのsourceの当該passを止め、次の通常slotでは未試行pairだけを進める。

[外部評価summary](src/baibai_jobs/acquisition/external_assessments/cohorts.py)のstate_counts/reason_countsと取得ログのfailed_http_status_countsは保存状態の集計。failed_http_status_countsは非200で失敗したpairだけの内訳で、正常欠測やHTTP 200の解析失敗を含まない。provider_requestsは今回の呼出し、http_requests/response_content_bytesは再開前を含む[cohortの記録](src/baibai_jobs/acquisition/external_assessments/daily.py)であり、本文の新規保存数とは分けて読む。

新原本はretainedにのみ保存する。旧参照でも同じretained原本が検証できれば再開できる。原本がなければ停止し、旧rawからの複写や現在の再取得で埋めない。

lease外でacquire→inspect→ready --cumulative、共通統合で固定集合を公開/readbackしてackする。通常の探索は、同じplanにreadyが一つだけでその本文SHAへ正式ackがあるとき、採用済みstageを再監査しない。別のreadyがあれば固定集合の包含を確認し、後着小集合で後退させない。確定分で明示終了するときだけworkflowの-f operation=stage_confirmed_partialを使う。401/403/429/未完を自動closeしない。pointer後terminal失敗は現状態を読み、未sealならfresh hydrateから再適用する。再開は確定済みstageだけを使い、stage確定前の試行を別の監査台帳に保存しない。中断時の未確定試行・期限切れ原本の復元は保証しない。history_digestsは保存後baselineで、更新前の全履歴保全を証明しない。

保存原本の再解析が必要なときは、対象の試行を `uv run baibai-engine external-assessment rebuild-raw --db "${LOCAL_MARKET_COPY:?}" --attempt-id "${ATTEMPT_ID:?}"` で再解析する。元の受領日、対象L2の差分、直前/直後cutoffの値を確かめて[共通公開](#machine-publication)へ進む。HTTPを再試行せず、未公開の旧copyは本番へ戻さない。

<a id="tradingview-expectations"></a>
### 個社TradingView

個社予想は、選定済み銘柄のL3判断を変え得る問いがある場合に限り、利用を認められた範囲で参照する。対象期・通貨・観測時点を比較できない値は、売買の方向や条件の根拠にしない。資料がなくても一次資料で調査を続ける。

個社の一括取得や旧巡回の再開、日次への取り込みは行わない。旧受領と他の取得元が混ざった計画は引き継がず、必要な他の受領だけを現行の計画で扱う。[多市場の補助観測](#判断直前の多市場補助観測)も定期取得しない。

保管済みの受領を個別に診断する場合だけ、元の `result.json` の `snapshot_date`・`receipt_ids` と、WALを反映済みの同じ `receipts.sqlite` を使う。次の読取は評価列の欠落と正常な欠測を区別する。再取得やL2への再取込は行わない。

```bash
uv run python -m baibai_jobs.integration.tradingview_receipts \
  --sqlite "${LOCAL_RECEIPTS_SQLITE:?}" --asof "${CYCLE_DATE:?}" --diagnose-receipt "${RECEIPT_ID:?}"
```

原本が既知の私有stageにだけある場合は、[固定取得](src/baibai_jobs/integration/source_handoff.py)の `download --source tradingview --stage-id <STAGE_ID> --directory <新しい私有ディレクトリ>` で読み出せる。

### 判断直前の多市場補助観測

[TradingView MCPの利用条件（第27条）](https://www.tradingview.com/policies/#mcp-server)に従い、個人が明示して依頼した調査への、人が読む非公開の補足に限って利用する。保管用の取得・定期収集は行わない。旧 [market-daily](../.github/workflows/cloud-tradingview-market-daily.yml) の収集は退役し、旧runも再実行しない。日本株日次と価格・経済の正規取得は別。受領・stage済みの手持ちは通常の経済統合が扱うが、元データの再取得はしない。

すでに保存された資料を利用条件内で照合する場合は、[market-evidence](src/baibai_jobs/acquisition/market_context.py) の `download` に `--stage-id`・`--manifest-sha256`、`read` に `--receipt-id`・`--sha256` を指定する。保存済みの原本・提案・配信物を書き換えず、欠測や遅延を前回値で補わない。受領時刻は取引時計や公式終値の証拠ではない。

<a id="jquants-native-operations"></a>
## J-Quants native L1

取得はnative L1へ保存し、L2生成/公開と分ける。入口は`jquants-<source>-native`のinitialize/plan/acquire/resume/commit-work。初期化は原本のない新しい空namespaceだけで一度行い、head消失/移行失敗を空initializeで迂回しない。新plan/acquireは新directory、結果不明はresume、保存attemptは同directoryのcommit-workを使う。各source optionはhelpを参照する。

| source | 明示取得範囲 |
| --- | --- |
| financial / price / master / calendar | --start / --end。master/calendarの--forceは明示訂正だけ。 |
| margin-alerts / short-sale-reports | --asof、任意--start。休場も公表確認。 |
| margin-interest | --asof、有限backfillは--start / --end。固定calendarが必要。 |

銘柄一覧は照会対象を選ぶための入力で、一覧自体をL2に再構成しない。[取引暦の再計算](#calendar-native-l1)には固定した入力と出力先を指定する。

日足・財務・信用取引・空売りの `rebuild-<source>-native` は `--work-directory`・`--start`・`--end`・`--output` を受け取り、投影と `input.json` を作る。Generationに保存した入力を使う場合は、元のdescriptor付きInputSnapshotを `--saved-input` に渡す。head/summaryに付け替えず、新outputを使う。欠損/改変/partialのL2や不適格な[投影cache](src/baibai_jobs/integration/native_projection_cache.py)は同じ固定L1から再生成し、原本を再GETしない。J-Quantsの受領はnative L1で完結する。旧定期SQL handoffの予約形式は[通常の探索](src/baibai_jobs/acquisition/receipts.py)で読まず、J-Quants SQLを含む旧planも再生しない。取得済み全原本を照合した意味でも、旧stageを削除する指示でもない。

日足・財務と、投影済みの信用・空売りでは、保存入力の投影版が未記録・不一致なら、その入力からの再計算を止める。取得範囲が同じでも投影結果が同じとは限らない。今の採用値を確認する場合は[公開中のMarket/Runs](#fixed-release-read)を読む。現行原本から新しく計算する場合は別の出力先を使い、保存済みの入力・Generation・Selectionに付け替えない。旧commitや旧releaseは復元しない。

<a id="price-native-l1"></a>
**日足。** 正常空L1と価格0行の公開拒否は別。native暦で休場を証明できる未試行日だけを公開coverageから除き、raw不足は残す。各日を固定L1から再投影する。同じ作業SQLiteは他のwriterと共有しない。

[J-Quantsの告知](https://jpx-jquants.com/ja/spec/release)により、2026-12-28に日足APIの `MktCap` キーがなくなる。欠測のまま取り込み、L2の確定価格・株数から求める時価総額は変えない。約定のない日に基準値を使い、算出株数の定義も異なるバリュエーションAPIで代用しない。切替後は最初の通常取得・日次を確認し、この確認のための再取得はしない。

日足の冷再構成は `input.json` のある新出力だけを完了として扱う。中断でマーカーのない出力が残った場合は別の新規出力先を使う。保存入力に固定暦がないときは未試行日を休場扱いしない。

`--saved-input` を渡さない日足CLIは、開始時に現在のL1 headを一度固定する。`--work-directory` に置いた旧 `head.json` や過去のattemptは入力にならない。元の失敗attemptに結び付く保存InputSnapshotがなければ、元attemptの再現としてはそこで止める。現行headを診断する場合は別の新しい出力先を使い、同じ日付でも過去の選択に付け替えない。

**日本株の日足を確認・更新する。** いま不足している工程だけを選ぶ。

| 状況 | 次にすること |
| --- | --- |
| 保存済み日足の有無を確かめたい | 下の読取専用 `jquants-price-probe` で、指定日とその前6暦日の投影行数・受領状態を確認する。提供元への照会もR2への書込みもしない。 |
| 引け後の対象立会の日足がまだ届いていない | 同じ取得が進行中でなければ、[市場取得](../.github/workflows/cloud-market-sources.yml)を `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-market -f "asof=${ASOF:?対象日を指定}"` で起動する。これは通常の市場取得枠で、日足1日だけを照会する診断ではない。 |
| 日足は受領済みだが選抜は更新前 | 取得を繰り返さず、到着後の[共通統合](#daily)で反映する。米国入力を取り直す必要がなければ `scope=saved-inputs` を選ぶ。 |

読取専用の確認例：

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-price-probe -f "asof=${ASOF:?確認日をYYYY-MM-DDで指定}"
```

probeは7日分を表示する。集計が合格するのは、指定日に採用済みの日足があり、投影が正常かつ非空で、失敗・保留・不完全な応答がない場合だけ。ほかの6日や全収録期間の充足は保証しない。通常取得の `received_raw_rows` は対象日の原本行数であり、全銘柄に有効な終値があるという意味ではない。選抜への反映は、[公開中のRuns](#fixed-release-read)で日本株の世代・選抜と対象立会の価格を確かめる。

<a id="financial-native-l1"></a>
**財務。** [`rebuild-financial-native --saved-input`](src/baibai_jobs/integration/financial_native.py)は、同じ投影版の固定native入力から財務の派生表を再構築する。日次が採用した財務は、そのGenerationの `inputs["financial"]` に固定したnative入力で確認する。旧Parquet `jquants.fin_summaries` は現行Lakeの必須データではない。`--saved-input` なしの診断は起動時の固定原本を現行版で投影し、公開値の読戻しとは区別する。

定期財務取得は平日18:13 JSTの `financial-edinet-facts` 枠。Standard等の[公式更新目安](https://jpx-jquants.com/ja/spec/data-update)は18:00速報・翌00:30確報で、取得・統合への到着は保証されない。下の手動取得も同じ[通常計画](src/baibai_jobs/integration/source_handoff.py)を使い、`asof` の7日前から当日までの8暦日と、取得範囲内の欠落・失敗・保留日を再照会する。特定の一日だけを指定するコマンドではない。早期更新が必要な場合だけ実行する。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-market-sources.yml --ref main -f source=jquants-financial -f "asof=${ASOF:?基準日をYYYY-MM-DDで指定}"
```

起動済みなら `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow cloud-market-sources.yml --branch main --event workflow_dispatch --limit 5` で対象を探し、[そのrunを確認する](#check-action-run)。日次や財務取得を重ねて起動しない。

[J-Quantsの財務訂正](https://jpx-jquants.com/ja/spec/fin-summary)には通常、新しい開示番号（`DiscNo`）が付くが、2026-11-16以降は同じ番号の値がフラグなしで上書きされる場合がある。過去日の訂正は差分cursorに現れず、通常計画も窓外の取得済み正常日までは再確認しない。調査対象の数値に影響する訂正を把握したときだけ、元の開示日（`DiscDate`）を開始・終了の両方に指定して取り直す。認可された環境で他のJ-Quants取得と重ねない。

```bash
uv run baibai-jobs jquants-financial-native acquire --directory "${NEW_WORK:?新しい作業先を指定}" \
  --start "${DISC_DATE:?元の開示日をYYYY-MM-DDで指定}" --end "$DISC_DATE"
```

新しい受領の日付・取得結果を確認し、必要な[日次統合](#daily)へ進む。再取得は今返る値の確認で、訂正前の値や訂正が反映された時刻は復元できない。日次の再実行だけでは財務を再取得しない。

財務summaryの[API枠](https://jpx-jquants.com/ja/spec/rate-limits)はプラン共通60要求/分で通常plan枠とは別。現行のJ-Quants共通queueはこれより保守的な実装上の直列化であり、時刻変更では外さない。`financial-edinet-facts`は枠名で、土日は従来どおりEDINET factsだけを取得する。

<a id="master-native-l1"></a>
<a id="calendar-native-l1"></a>
**取扱銘柄一覧と取引暦。** [外部評価](#external-assessment-acquisition)の照会対象と、価格・信用などが使う立会日は別に決める。取引暦が不明・一部受領なら、休場とはみなさない。

masterは明示した日付を取得し、過去L2を使わない。`jquants-master-native acquire --asof`は指定日の間を埋めず、未来日を拒否する。calendarの明示取得は他source/L2/release不要で、必要範囲を指定する。空/partialを成功へ変えない。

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
**日々公表銘柄/空売り報告。** 取得窓と保持範囲の不足はplanで確認する。固定selection/sealを公開lineageまで渡し、正常空の全履歴0行と観測行を要求する公開policyを分ける。架空行で公開条件を通さない。

<a id="margin-interest-native-l1"></a>
**週次/全銘柄日次信用残。** 日次取得はL1に残すが、通常のモデルや選抜は残高を使わないためMachineへの投影・公開はしない。個別の需給調査では必要な期間だけ下記のコマンドで読み出す。信用規制・空売り報告は別系列。取得・公表確認に必要なnative暦を先に保持する。planの暦不足を確認し、unknown_calendar_days/unknown_incomplete_requestsを休場にしない。週次は2026-09-18残高まで、日次は2026-09-25からを扱い、9月19〜24日の系列を作らない。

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

head欠落を空initializeで埋めない。原本のない隔離環境だけで新規取得を始める。一覧とZIPを同じ隔離bucketに初期構築するときだけ、次の順に実行する。一覧CLIのbucketは環境変数で指定する。失敗時はそこで止め、保存済みの原本から必要な工程だけ再開する。

```bash
R2_STORES_BUCKET="${ISOLATED_BUCKET:?}" uv run baibai-jobs edinet-list-native initialize --directory "${NEW_LIST_INIT_WORK:?}" &&
R2_STORES_BUCKET="${ISOLATED_BUCKET:?}" uv run baibai-jobs edinet-list-native acquire \
  --start "${START_DATE:?}" --asof "${ASOF:?}" --directory "${NEW_LIST_WORK:?}" &&
uv run baibai-jobs edinet-archives-native initialize --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_ARCHIVE_INIT_WORK:?}" &&
uv run baibai-jobs edinet-archives-native acquire --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_METRICS_WORK:?}" \
  --group edinet-metrics --asof "${ASOF:?}" --lookback-days 540 &&
uv run baibai-jobs edinet-archives-native acquire --bucket "${ISOLATED_BUCKET:?}" --directory "${NEW_FACTS_WORK:?}" \
  --group edinet-facts --asof "${ASOF:?}" --initialize-facts &&
uv run baibai-jobs edinet-archives-native freeze --bucket "${ISOLATED_BUCKET:?}" --directory "${READ_DIR:?}"
```

手動source=allは一覧/stage成功後にarchiveへ進む。一覧失敗時はall内archiveを止め、有効一覧を確認できる場合だけ同asofのarchiveを再実行する。metricsは取得窓の一覧に未受領日があっても、固定一覧で判明した許可CSVを先に保持する。未受領日はlist_unavailable_days、失敗受領日はlist_failed_daysへ残し、取得全体は失敗のままにする。明示refresh-edinet-metricsも既知CSVを先に保存する。要求窓内に未受領日または最新一覧の失敗日が残る場合は、先着の有効一覧があっても既存metrics/coverageを変えず失敗終了する。窓外の失敗は停止理由にしない。L2の完全window条件を緩めず、一覧回復後は保存済みZIPを再利用する。保持docID/typeを再GETせず、L2成否/revisionを取得条件にしない。年次訂正の未保存分は同じ年次取得で扱う。CSV/XBRLともHTTP 401/403と、HTTP 200本文のStatusCode 401で当該passを止め、保存済みの部分原本を保ち、次の通常取得は未保存docID/typeだけを進める。

大量保有報告（書類種別350/360）のZIPは通常のモデル・提案の入力ではないため、一括取得しない。保存済み原本は変更せず、必要な案件だけ原典を個別に確認する。

一覧/archive未到着はdeferred_inputsで適格保存値を使い、到着後に再抽出する。解析失敗/原本破損を延期で隠さず、不正dayは正常投影を保ちながらsource-check失敗を残す。延期だけの継続とpartial/日別成功を分ける。誤orphanは現年度CSVを確保して次統合で回復し、全期間GETを代行しない。

<a id="edinet-research-facts"></a>
### EDINET factsの取得と読取

固定releaseから[facts reader](../engine/src/baibai_engine/machine_analysis/observations/financials/edinet_facts/)を使い、文書/ticker/対象JST日とusable_documentを確認する。日末cutoffはintraday PITでなく、未選択は書類不存在を意味しない。segment/debtはdocID・期・連結・通貨を揃え、抽出行だけで全債務/資金余命を確定しない。

facts scopeはL1取得範囲。L2品質でglobal開始日/docID集合を狭めず、failed/未提供/交代のfamilyも出所と共に保つ。初回annual取得は明示initialize成功後だけ有効化する。途中失敗は同じrefreshで再開し、ticker限定で他社/globalを置換しない。offline extractのinitializeは将来GETを有効にしない。

```bash
uv run baibai-jobs maintain-market refresh-edinet-facts --asof "${ASOF:?}" --initialize --sqlite-path "${STAGED_MARKET_SQLITE:?}"
```

手動refreshのSQLには年次scopeの保存済みXBRLを残すので、再抽出だけなら同じSQLでextract-edinet-factsを使う。大量保有報告のXBRLや財務指標CSVを新規に複写しない。全原本が必要なら[明示cold再構築](#zipscopeの通常取得と固定consumer)を使う。stored_onは初回保存UTC日で公表時刻でない。未対応0行/failedと鮮度を分ける。

<a id="edinet-metrics-revision"></a>
metric revisionは抽出/選択の意味変更だけで更新し、配置/import/retryやfacts revisionと分ける。隔離copyで保存CSVを再抽出・比較後、同じleaseでfresh pull/hydrate→extract-edinet-metrics→共通公開→固定readback。期待外差/失敗は止め、変更後hydrateや旧copyの本番復元はしない。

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

手動TOB退出値の再計算には `maintain-market build-tender-offer-exits --saved-input <INPUT.json> --asof <DATE> --sqlite-path <MARKET.sqlite>` を使う。EDINETは保存pairの一覧と必要なtype=5だけを読み、別の一覧・SQL ZIP・最新headで補わない。JPX上場廃止一覧は指定のSQLiteから読むため、当時の結果を再計算するには同じJPX投影も用意する。EDINET原本の欠損・破損・decode失敗や、JPX一覧が未投影なら停止し、既存の退出値を保つ。投影済み一覧に対象が0件なら正常に0件へ置換する。`--asof`は提出日と上場廃止日のcutoffで、受領時点の再現ではない。`--saved-input`なしの旧SQL読取と明示refreshは別経路として残す。

手動TOB退出値と東証の資本政策一覧は任意の補助資料で、現行提案の入力ではない。[提案に使う監理・整理指定とEDINET書類参照](../docs/reference/trade-proposal.md#listing-and-price-basis)は別経路。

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

TSE資本政策/JPX廃止は翌月15日以降に既存refresh/buildと必要な公開を行う。全履歴監査を定例化しない。依頼された注文結果だけmeasure_limit_outcomesで測り、価格差を逸失利益や指値規律の因果効果としない。

通知webhookのrotationは新規/再生成→DISCORD_WEBHOOK_URL更新→通常通知確認。旧webhookはDiscord側で消すまで有効。実credential変更は別の依頼範囲に従い、過去Screeningを再実行しない。

<a id="web-serving"></a>
## 保有・運用Webの表示更新

[表示生成](../web/backend/src/baibai_web/materialize.py)の入口は二つ。[日次](#daily)はMachine公開成功後、その作業MarketとL2が使った同じ私有の取扱銘柄一覧を渡す。表示だけの更新は `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run cloud-materialize.yml --ref main`。lease内でApp、現行Marketの日足・立会暦、取扱銘柄一覧を取得する。Runsは読まない。Marketを確認できなければAppだけを使い、一覧だけが読めなければ確認済みの価格と銘柄コードを使う。失敗はrunに残し、旧入力で埋めない。

**生成中に `main` が更新された場合:** `Confirm the generated views are from current main` が `main changed` で失敗し、`Upload serving objects` がスキップされたら、生成済みの表示は公開されていない。[Re-run jobsや `gh run rerun` は元のSHAを使う](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)ため、上記の表示生成だけを現行の `main` で新規起動する。成功済みのApp PUT・提案の再発行・日次の再実行は不要。ガードやleaseを迂回せず、新しいrunの現在版確認・表示アップロード・lease返却がすべて成功したことを確認する。

日米の提案配信の受入も兼ねるときだけ、再起動前に現在のAppのETagと、保存時に得た日米の提案IDを手元に控える。控えがなくても復旧は止めない。新しいrunはその時点の正本Appを取り直す。途中で版が進んでも旧版は復元しない。新しいrunが読んだ版で[日米の正式ID・査読SHA・本文を認証済み配信と照合する](#proposal-delivery-readback)。アップロード成功だけでは表示確認済みとしない。

```bash
LOCAL_VIEWS="$(mktemp -d)" && uv run --offline python -m baibai_web.materialize \
  --root "${INPUT_WORKTREE:?確認するAppを置いた作業ツリーのルートを指定}" --output-dir "$LOCAL_VIEWS"
```

`--root` には、確認する `stores/application/baibai.sqlite` がある作業ツリーを指定する。`APP_COPY` を設定しただけでは入力は切り替わらず、省略すると現在のディレクトリを読む。出力は手元の表示だけで、Appの更新も本番配信もしない。[取扱銘柄一覧](#production-proposal-acceptance)を固定済みなら `--current-listing-master "$CURRENT_LISTING_MASTER"` で表示名を補える。[表示生成workflow](../.github/workflows/cloud-materialize.yml)は同じlease内でR2へ表示をアップロードし、取得し直した内容と生成物を照合する。認証Webが対象の提案を返したことは、次節で別に確認する。

<a id="proposal-delivery-readback"></a>
### 配信された提案を正本と照合する

日米とも、[同じ版のApp](#application-db-を反映する)を `APP_COPY` に固定し、各市場で保存が返した提案IDを使う。対象がlatestである間に、その市場の[本番API](../web/contracts/routes.json)の成功JSONを私有ファイルへ取得する。閲覧のBearerは [`VIEW_PASSWORD`](#web-authentication) で、GitHubやR2の鍵ではない。応答本文や秘密は画面や共有ログに出さない。

| 市場 | 認証済み応答 | 照合するもの |
| --- | --- | --- |
| JP | `/api/proposal/latest` → `AUTH_LATEST_JSON` | 訂正・本人報告を含む最新提案。新規受入の `--require-completed` は、V5選定・対象・結果・査読済み提案が同じ完了案件に属することも確認する。表示だけの照合では省く。 |
| US | `/api/us-proposal/latest` → `AUTH_US_JSON` | 最新のUSD提案と査読SHA・価格・立会日。JPの案件完了条件は使わない。 |

取得済みの私有ファイルがあればそのまま照合する。これから取得する場合は、[同じシェルに読み込んだ設定](#actions-write-boundary)を使い、必要な市場だけを読む。次の日米両方の例では、片方が未配信（404）でも他方の応答を保存する。両方揃わなければ終了は非0。認証・通信の失敗時は続けない。対話用の配備確認は本文を保存しないため、この取得の代わりにはならない。

```bash
READBACK_DIR="$(mktemp -d)"
AUTH_LATEST_JSON="$READBACK_DIR/proposal.json"; AUTH_US_JSON="$READBACK_DIR/us-proposal.json"
(
  set +x
  set -euo pipefail
  umask 077
  : "${READBACK_DIR:?}" "${VIEW_PASSWORD:?}"
  missing=0
  for route in proposal us-proposal; do
    status="$(printf 'Authorization: Bearer %s\n' "$VIEW_PASSWORD" |
      curl -q --silent --show-error --fail --connect-timeout 10 --max-time 30 --header @- \
        --output "$READBACK_DIR/response.part" \
        --write-out '%{http_code}' "https://baibai-loop.koumatsumoto.workers.dev/api/$route/latest")" || {
      [[ "$status" == 404 ]] || exit 1
      missing=1
      continue
    }
    [[ "$status" == 200 && -s "$READBACK_DIR/response.part" ]] || exit 1
    mv -- "$READBACK_DIR/response.part" "$READBACK_DIR/$route.json"
  done
  exit "$missing"
)
```

取得できた市場は、それぞれの保存IDで照合する。どちらかのID・応答がない場合も他方は確認し、両市場の結果は非0とする。

```bash
(
  : "${APP_COPY:?}"
  failed=0
  (
    uv run python -m tools.diagnostics.check_served_proposal \
      --db "$APP_COPY" --latest-json "${AUTH_LATEST_JSON:?}" --proposal-id "${JP_PROPOSAL_ID:?}" --require-completed
  ) || failed=1
  (
    uv run python -m tools.diagnostics.check_served_proposal --market US \
      --db "$APP_COPY" --latest-json "${AUTH_US_JSON:?}" --proposal-id "${US_PROPOSAL_ID:?}"
  ) || failed=1
  exit "$failed"
)
```

日米の表示は同じAppの読取から生成するが、配信objectは日本株、米国株の順に個別に書き込み、読み戻す。途中で失敗すると片方だけ更新されることがある。`empty`（正式提案なし）と `unavailable`（読取不能）もHTTP 200で返るため、取得成功と本文の `ready` は別に確認する。

Appと対象の配信objectは、採取前後でETagが同じか確認する。WorkerはETagを返さないので、対象のbucket・routeを照合する。診断成功は、その市場の指定ID・本文の一致を示す。**日米を同一生成の組として確認する場合**は、両市場の診断が成功し、応答の `generated_at` が一致し、同じ表示生成run/attemptがその版のAppを取得して両objectを公開・読戻したことを確かめる。片方だけ一致した場合は、その市場の結果だけを記録する。隔離生成、過去ID、配備の成功を実配信や新規発行、売買の証拠にしない。

米国株を**通常選抜からの提案**として受け入れるには、[私有ファイルへの読戻し手順](../docs/reference/us-research-mvp.md#隔離appを用意する)で、同じAppから対象の提案IDを取り出す。`analysis.draft.screening_basis` の世代ID・選抜ID・SHA、候補の市場・ティッカーを、[選定時に固定した `selection-context --market US` の出力](../docs/reference/us-research-mvp.md#usdの調査比較を査読して保存する正式提案は発行しない)と照合する。選抜の価格日と提案の評価立会は異なり得るので、それぞれ選抜と評価価格の原本に戻って確認する。選抜根拠がない銘柄指定の調査は、配信内容が正しくても通常選抜の受入には数えない。

[Web workflow](../.github/workflows/web.yml)は `main` push後、UI・Worker・共有契約・Node版・workflowのWeb入力を比較し、変更があれば検証後にWorkerとUIを自動配備する。PRと `main` 以外での手動起動は検証だけ。配信データの公開とは独立しており、新しいデータ形式への切替中に一時的に表示が崩れることは許容する。これを理由に旧形式の互換実装を残さない。

ただし、読める最新提案を「読めない」で上書きしない。保存形式を変えるときは、公開中のAppの作業コピーで日米それぞれの最新提案を新版で投影し、実際のIDと本文を確認する。現行の判断が読めなくなる市場だけ、最新の実価格・原典に基づく新しい判断を独立査読して用意する。古い判断の再現・履歴全件の変換・査読の付け替えはしない。旧コードの発行処理が残っていないことを確かめ、Appを条件付きで更新し、同じ版から配信された最新提案を読み戻す。

```bash
GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh run list --workflow web.yml --branch main --event push --commit "${TARGET_SHA:?}" --limit 5
```

自動配備の復旧や現行mainの再配備には `GH_TOKEN="${GH_ACTIONS_TOKEN:?}" gh workflow run web.yml --ref main` を使う。自動・手動の本番配備は同じキューで直列実行する。

対象のrun IDを選び、[同じrunとattemptの結果](#check-action-run)を読む。WebのJobs APIでは `--jq` に `.jobs[].steps[] | select(.name == "Deploy Worker and UI assets") | {status, conclusion}` を指定し、対象ステップの完了・成功を確認する。待機中にmainのWeb入力が変わると配備はskipされるため、run成功だけで配備済みとしない。認証APIは対話terminalで`bash web/edge/scripts/verify-deployment.sh`を実行し、閲覧パスワードはpromptへ入力する。`WORKER_BASE_URL`で確認先を変える場合はHTTPS originだけを指定し、userinfo・path（末尾slashを含む）・query・fragment・空白を含めない。画面のDashboard・提案emptyまたは保存ID/基準日/発行時刻付き本文の表示受入は別に確認する。旧object/secretは削除しない。

<a id="web-authentication"></a>
VIEW_PASSWORDをBearerとして使う。閲覧画面は空白なしの半角英数字・記号（印字可能ASCII）だけを受け付け、入力の前後空白を除くため、secretもこの範囲で用意する。実Workerのsecret更新は別途認可された操作として行い、秘密を本文・shell引数・logへ残さず、R2 credentialと混ぜない。
