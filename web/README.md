# 資産・戦略・調査

ホームでは「資産状況」を表示する。「調査」を開くと割安評価（日本株）が表示され、市場タブで米国株に切り替えられる。評価の閲覧に口座残高や保有情報は不要。「戦略」では現行の判断方法とAIの改善案を分けて確認する。どの画面からも発注・記帳は行わない。

スマートフォンでは「資産」「戦略」「調査」の順に3つのタブだけを画面下部に固定する。システム情報はページ先頭の右上に置く。広い画面では、タブとシステム情報の入口を上部に固定する。

<a id="表示の意味"></a>

| 画面 | 表示するもの |
| --- | --- |
| 資産状況 `/portfolio` | [本人の報告を記録した台帳](../.agents/skills/ledger-record/SKILL.md)から保有・現金・未約定注文と約定履歴の件数・最新約定日を表示する。明細は `/portfolio/executions` で開く。資産と明細を行き来する間は同じ公開スナップショットを読み、別のタブへ移動して戻ると再取得する。各画面の更新アイコンは同じ読取範囲を一度だけ更新する。読取中は前回の表示を保持し、正常な新しいスナップショットとその日時を同時に反映する。失敗時は前回の表示であることを示す。自動取得や未確認約定の補完は行わない。約定履歴は約定した事実だけを示し、売却には台帳の先入先出で対応する買付を示す。証券口座別の取得単価や税務上の損益とは別。約定履歴は公開済みデータの必須項目で、欠測・破損は履歴の読取不能とし、正常な資産・予約の表示は保つ。時価は株式単位が揃う最新の未調整終値を使う。無約定日は新価格がないため直前の終値を保持するが、7日の鮮度と株式単位の条件は変えず、他の不正な価格や未確認の約定は補わない。 |
| 割安評価 `/opportunities/jp`・`/opportunities/us` | 一覧は評価日が新しい順。同じ評価日は配信順を保ち、割安順には並べ替えない。銘柄コード・社名で既存の公開レポートを絞り込む。資産の銘柄コード・社名からは日本株の同一コードだけを調査でき、未掲載なら該当なしと示す。検索状態はURLに残し、一覧に戻る際に維持する。絞り込みは全件の共通目盛りを変えない。社名（収録時）とコード、判定、基準価格・評価日を示し、割安度と期間累計の期待収益率を分ける。期間末は詳細で確認できる。確率を置いた評価では、期待収益率と利益確率を並べ、確率が観測か主観推定かを示す。一覧に載るのは[推定一株価値の算出済み評価](../jobs/OPERATIONS.md#reviewed-opportunities)だけ。推定値がゼロの場合も掲載し、その金額を示す（割安度は定義できない）。比較基準が未確認の既刊も推定値を詳細に示し、配当抜きとは断定せず、割安度や比較価格を補完しない。一覧の条件別価格収益率は、基準価格と期末価値から算出した配当抜き・費用前の累計収益率を中央0.0%の共通目盛りで比べる。詳細の棒も同じ配当抜き・費用前の1株価格損益と累計収益率を銘柄内で比べる。分配を含む条件の期末価値・分配・分配込みの1株損益と収益率は内訳で確認できる。出典は公開リンクを先に示し、リンクのない原文の参照資料は開閉欄から読める。[損益と七モデルの読み方](../docs/reference/stock-assessment.md#opportunity-report)を参照。未公開・公開済み0件・読取不能も区別する。 |
| 戦略 `/strategy`・`/strategy?view=lab` | 戦略マップは現行の判断を発掘・価値と買値・保有と売却の3つの流れにまとめ、各段階の事業・財務・市場の判断観点を示す。国内景気の観測では、消費活動と世帯平均の実質消費（原指数の基準を区別し、共通観測月=100の推移・同じ連続3か月の前3か月比）・住宅着工（直近の連続3か月と前年同期の合計）・既存住宅取引量（同じ季調指数の3か月平均の前年同期比。全国と地域を区別）・短長期市場金利に加え、実際の住宅価格の前年同期比と新規長期貸出平均金利の前年差を各観測期・原本の定義と区別する。公表の遅れる観測を現在の価格や個社の借入金利とみなさない。戦略ラボは、それぞれの比較について著者が判断・理由・次に確認することを明示する。固定した同じ母集団で実際に変更した発掘方法の件数と、個社の研究例（報告年次CFと分析上の調整感応）を示す。投資成績や買付件数とは別である。過去の公開済み分類については、固定した当時の銘柄群の分類日と公開後の初日・最終日の価格の変化を別の図で示す。各調査経路の同じ目盛りの中央値・中央50%の範囲、元の件数と観測件数、未観測の理由を区別する。中間の取引なしを理由に確認できる両端の価格を捨てず、原表の欠落や株式単位・権利の変化・未確認は埋めない。図は配当・費用を含まない値動き、費用感応を示す場合は著者の比較判断として扱い、約定・運用成績や分類の因果効果とは区別する。引き続き同一の固定評価資料で一つの条件を変更したAIの試案を比較する。基準案・変更案の適合数、通常と景気悪化の費用後価格収益率の散布図（共通の0中心軸、変更案の条件線、未確認値は描画しない）、代表的な差と個別評価への入口を示す。リンク先は比較時の評価を指定し、公開が終了しても別の評価を自動で開かず、同じ銘柄コードの公開一覧を示す。正式評価の参照と試案の動機は補足に置く。将来の運用実績や真のリスク耐性の検証、注文・方針の変更ではない。入力・実行・採用ボタンは設けない。内部タブの切替は同じ認証済み配信物を読み、他の主タブに移動して戻ると再取得する。 |

[業種アイコン](frontend/src/components/SectorIcon.tsx)を押すと、保有欄と注文状況では台帳の分類名、割安評価の一覧と詳細では各レポートの分類名が分かる。保有欄と注文状況の銘柄名は同じ固定銘柄一覧から読み、名称未確認ならコードのみを表示する。米国株は日本株と同じ図柄でも元の分類名を示す。

右上のシステム情報で、資産表示データの生成時刻、台帳の最終記録、株価基準日、市場別の一覧公開時刻を確認できる。公開時刻は、個々の評価に使った価格の日付とは異なる。

## 文字と数値

既存の Geist（欧文・数字）と Noto Sans JP（和文）を使用する。狭幅は資産画面の密度を基準とし、情報の重要度に応じて親の大きさと太さを決める。寸法は既定文字サイズでの目安。

| 優先度と意味 | 共通ロール | 主な適用面 |
| --- | --- | --- |
| 主：ページ名 | `type-page`、20px／広幅24px、行間1.375、太字 | [ページ共通](frontend/src/components/PageShell.tsx)、[空・未公開の画面](frontend/src/components/PageState.tsx) |
| 主：セクション見出し・銘柄名 | `type-heading`、16px、行間1.375、太字 | [セクション](frontend/src/components/SectionCard.tsx)、[評価一覧](frontend/src/pages/OpportunityPage.tsx)、[約定](frontend/src/components/ExecutionHistoryCard.tsx)、[認証ラベル](frontend/src/components/PasswordGate.tsx) |
| 主：金額・割安度などの判断値 | `NumericText`、画面で決めたサイズ・太さを継承 | [資産の全体額と損益](frontend/src/pages/DashboardPage.tsx)、[評価一覧](frontend/src/pages/OpportunityPage.tsx)と[詳細](frontend/src/components/OpportunityDetail.tsx) |
| 次：本文・比較の補助となる値 | `type-body`、14px、行間1.5。長文は `report-prose` の行間1.75と行幅 | [保有](frontend/src/pages/DashboardPage.tsx)の終値、[約定](frontend/src/components/ExecutionHistoryCard.tsx)の主行の単価、[評価詳細](frontend/src/components/OpportunityDetail.tsx)の条件別損益、[ナビゲーション](frontend/src/components/AppShell.tsx)と[認証案内](frontend/src/components/PasswordGate.tsx)。実値は既存の精度、試算は既存の丸めと注記を保持 |
| 従：補助ラベル、状態・日付・識別子 | `type-meta`、12px、行間1.5。必要な強調は個別に保持 | [システム情報](frontend/src/components/AppShell.tsx)、[配当控除後価格](frontend/src/components/OpportunityDetail.tsx)、[保有](frontend/src/pages/DashboardPage.tsx)の平均取得と[保有銘柄の社名](frontend/src/components/PortfolioSecurityIdentity.tsx)、[買付明細](frontend/src/components/ExecutionHistoryCard.tsx)の単価と日付。日付や銘柄コードは全桁のまま |

複数の値を並べる場面では、`type-numeric` の等幅数字・通常の字間と、各列の既存の整列を使う。金額や率は既存フォーマッタで整形してから単一の値を `NumericText` に渡す。SVGでも同じ `formattedDecimalParts` と `numeric-fraction` を使う。小数点の後の数字だけを90%で表示し、符号・点・通貨・単位・「未満」などはそのまま読む。%は既存の小数第一位、実価格の精度や試算・欠測の意味は変えない。日付、銘柄コード、分数、原典やレポート本文の引用に小数の装飾はかけない。

アイコンは文字と別の役割で使う。[業種表示](frontend/src/components/SectorIcon.tsx)や配分図の色は整理の目印、[情報](frontend/src/components/InfoHint.tsx)や[チャート](frontend/src/components/TradingViewButton.tsx)は操作、判定やエラーの記号は状態。既存の主文字・補助文字のコントラスト、操作名、押せる範囲を保つ。状態は色だけで伝えず、文字や符号も維持する。[7モデル](frontend/src/components/OpportunityModelChart.tsx)は見出し・本文・補助の文字ロールを使う。強さの整数と収録数（例：3/7）は小数表示にしない。[割安評価の棒](frontend/src/components/OpportunityBar.tsx)・目盛り・読み上げ用の範囲は維持。[戦略の散布図](frontend/src/components/StrategyScatter.tsx)の軸と凡例は補助文字と共通の数値書式、色・形は条件適合の比較（損益色ではない）を使う。[過去の値動きの範囲図](frontend/src/components/StrategyPriceObservationCard.tsx)は各分類を中央0%の共通目盛りで描き、中央値と中央50%の範囲を線と点及び文字で示す。未観測値を0%に置かない。戦略マップは外側のカードと判断段階の輪郭だけにし、各フェーズを重ねて囲わない。戦略ラボの比較表・明細の開閉は資産・評価と同じ部品で表示する。資産の[配分リング](frontend/src/components/AllocationChart.tsx)の厚さは26px（半径100pxと74pxの差）、[情報アイコン](frontend/src/components/InfoHint.tsx)は16pxでタップ範囲は44pxのまま。

## データの流れ

- **銘柄評価**：Jobs が市場別の査読済み正本から[公開投影型](../engine/src/baibai_engine/opportunities/public_view.py)で日米それぞれの配信物を作る。一覧と詳細は同じ版を読む。公開中の評価へのリンクは、末尾に `#countercase` があれば反証から開く。評価の生成・保存・再公開は[運用手順](../jobs/OPERATIONS.md#reviewed-opportunities)を参照。
- **戦略**：[戦略評価の型と比較](../engine/src/baibai_engine/strategy_lab/)から作る固定入力の比較結果を、認証済みの現在の配信物として読む。実資料・レポートID・試案・比較結果を公開のソースコードや静的アセットに含めない。画面は条件判定や収益計算を行わず、UIの比較図と根拠リンクだけを描く。
- **資産状況**：[表示生成](backend/src/baibai_web/materialize.py)が台帳・市場観測から資産と約定履歴の表示データを作る。銘柄評価の配信物には書き込まない。
- **配信**：[Worker](edge/src/index.ts) は[経路表](contracts/routes.json)のAPIを認証済みのGETで提供する。画面用schema・型と、銘柄評価の出典リンク用公開資料経路（[正本](../engine/src/baibai_engine/opportunities/public_evidence.py)）は[生成ツール](backend/src/baibai_web/contracts_export.py)から生成し、手編集しない。Web変更の配備とデータ更新は別。配備と復旧は[運用手順](../jobs/OPERATIONS.md#web-serving)、ローカル検証は[開発手順](../docs/development.md#webの確認)を参照。
