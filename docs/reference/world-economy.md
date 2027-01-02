# 世界経済の観測契約

世界経済は個別銘柄調査の上流であり、株式の採用・資産・査読済み割安評価を変更しない。現在の投資対象は日本・米国のまま。27 経済圏とユーロ圏集計を観測対象とし、まず JP / US / CN / IN / ID / DE の 6 圏を検証する。統計地域の区分は主権の判断ではない。ユーロ圏の構成国は画面内の対象加盟国だけを列挙し、実際の統計集計範囲は原資料の定義に従う。

## 原本と観測

- L1 は既存の canonical `indicators.sqlite` の `SourceDocument` と原系列のnative受領・確認。世界の文書source profile は明示した on-demand の資料だけを読み、市場観測・為替は必要な既存原系列を利用する。日次 JP/US の登録系列・acquisition group には追加しない。
- L2 は実際の原本 SHA-256、受領時計、出典・版、観測期間、値・単位・定義・欠測状態。`known_at` は原本受領締切で、当時入手可能だった全データの復元ではない。原本公開時刻は確認できた時のみ記録する。最新採録で欠測や不正を他資料から暗黙に埋めない。
- GDP は季節調整済実質前期比・非年率と前年同期比を別表示。同じ暦四半期で比較し、共通四半期は最低4 pilot 圏の観測がある最新の四半期を選ぶ。それ未満の試用は実際の欠測を残す。物価は headline 同比、政策金利は当局の原定義・レンジで表示する。単一の景況スコアは作らない。
- 生産はOECDの同一受領版の実質生産量指数（2015=100、暦・季節調整済）の前年同月比。建設を除く産業全体BTEと製造業Cを分け、同じ地域・活動・版のtとt−12から算出する。欠測月や前年の値を他資料で補わず、比較は同じ暦月の観測だけ。画面の比較期はBTE/Cの両方が実測できる地域が4圏以上ある最新月とし、横比較の最低範囲を示すためだけの表示条件（観測の妥当性・銘柄選抜・公開の成立条件ではない）。初回2026年10月のBTE/Cは12/13圏、11月は米国のみの実測なので個別観測として期間を別表示する。CN/ID等の未観測地域を過去の月で代替しない。EAはこの原表の20圏集計（GDPの21圏と別）。生産の変化は需要・価格・個社売上の直接観測ではない。
- 小売数量はOECDの同一受領版G47（自動車・二輪車除く小売業）の2015=100・暦/季節調整済の実質取引量指数。実測A/Pの両水準からのみt/t−12。推計Eや前年水準未返却は欠測として保持し、他版・他期間を補わない。同じ暦月の観測だけ比較し、4圏以上実測の最新月を表示の目安にする（銘柄選抜・公開の成立条件ではない）。初回2026年10月13圏（USは前年水準なし）、11月はGBのみ実測。EA20はGDPのEA21とは別。小売総売上、家計消費全体、個社の販売数量・利益とは異なる。
- 実質民間消費はOECD QNA G20の家計・対家計非営利団体（NPISH）のP3最終消費支出、連鎖実質・暦季調の前期比（非年率）／前年同期比。GDPと同四半期で比較し、名目売上や小売数量の代理にしない。初回2026Q3は15圏（CNは未返却、MXは当四半期未返却）、EA21。
- 実質輸出入はOECD QNA G20の財・サービスP6/P7、同じ受領版の季調・数量成長率（前期比は非年率・前年同期比）。GDPと同四半期で、有効な四つの原値を比較する。初回2026年Q3は15圏、CNは未返却、MXは当四半期未返却。EA21。日本税関の月次名目財貿易・相手国別や企業売上・利益とは別。
- 為替は既存ECBのEUR建て参照値を同じ受領native行（gzip JSON）のJPY/EURと各通貨/EURから円/外貨1単位として計算する。月内最新の実参照日を共通にし、直近の実月と過去12暦月だけを表示。休日・未返却通貨・無効参照値は補わず、同一月でも前日の別通貨値を混ぜない。EUR共用圏は同じ一件、JPYは基準。約定価格・将来為替・投資収益ではない。保持行のSHA、取得UTC、実確認時刻を区別し、HTTP原本ZIPのSHAや過去初回公表時刻を称さない。
- 日米の信用環境は既存の原本だけを読む。日銀の新規長期と既存短期・長期貸出約定平均金利は観測月を区別し、同月の新規−既存長期金利差だけを算出。短観中小企業の資金繰りDI（楽−苦）・貸出態度DI（緩い−厳しい）と米SLOOSの大・中堅企業C&I貸出基準厳格化純割合（正=引締め）は別の指標である。初回固定原本の例では2026年10月新規2.209%、既存長期1.512%、短期1.666%で差+0.697pt。11月は新規2.328%と既存短期1.755%が実測、既存長期は欠測。12月短観+8/+12、米10月SLOOS+1.7（7月0、完全応答再確認2027-01-01 16:06:17.784576 UTC）。ECBの2026-12-31行は2026-12-31 15:46:26.851745 UTC受領、2027-01-01 16:05:49.703444 UTC再確認。いずれも初回公表時刻・企業借換条件・将来値ではない。
- 資本取引は金融勘定の直接投資・証券投資・その他投資。原表の資産、負債、純額と符号を残し、純流入は負債増加−資産取得とする。A/Lが不明なら推計せず原報告純額だけを符号反転する。金額は原通貨の通貨単位、残高・評価替えや為替とは別。資本層の共通四半期はGDPと同じとは限らない。
- 米国TIC月次は、米国の長期証券の外国投資家による純取得、米国投資家による外国証券の純売却、その他調整、カストディ・銀行の負債変化、混合純流入総額を別の原表行・符号で保持する（非季調、原表10億USD）。同じ月でも行は重複するため合算しない。四半期BOP、直接投資、保有残高、究極投資家の国籍とは異なる。私的部門には国際・地域機関等が含まれ、部門分類には取引先の偏りがある。4か月の値は最新公表の同一受領版で、過去月の初回公表値とは断定しない。
- 政策は公示と施行・失効・実績報告を区別し、制度税率/上限/交付/実績/目標も別義。イベントは原公示が記述した状態であり、空欄の失効日から現時点の有効性を推定しない。
- 貿易は日本税関の月次主要品目別輸出・輸入。報告国JP、輸出先/輸入元、主要品目（HS分類ではない）、原表の数量・単位・名目百万円とそれぞれの前年同月比・公表日・版を区別する。輸出FOB、輸入CIF。EUはユーロ圏EAと別で、世界/アジア/ASEAN等は重複するため合算しない。原表の非数値比較を補間せず、丸め表示0は正確な取引量ゼロではない。同一XMLに公表された別表の貿易指数（2020=100）は、金額・数量・価格それぞれの実指数と原表前年比を直近12か月の同一受領版で保持し、過去の初回公表版、品目の単価や物価水準、為替寄与とは区別する。速報マークが空でも確定値とはみなさない。会社の売上・原価・注文ではなく、戦略の仮説と次の個社調査を選ぶ上流資料とする。

日本税関のASEAN集計は[2025年11月から東ティモールを含む11か国](https://www.customs.go.jp/toukei/sankou/sonotai/oj20251217.html)。2026年11月の同月比較は両時点11か国で、貿易指数のASIAとは別。税関の[XML提供形式変更のお知らせ](https://www.customs.go.jp/toukei/sankou/sonotai/20261106.html)ではHTML並行提供、XMLは2027年12月公表分での終了予定（条件付き）としており、正式変更前に推定で形式を切り替えない。

保存済み過去月の主要品目は `baibai-engine market-context indicators trade-history --db <固定SQLite> --month YYYY-MM-01 --edition Fixed --known-at <受領時刻の上限>` で該当月・版の実受領原本だけを読める。最新Worldは変更せず、過去月の初回公表値・別基準の貿易指数・不足月は再構成しない。 `--table country-totals` を明示すると同じ原本の別表「Value of Exports and Imports by Area (Country)」からID/MY/PH/SG/TH/VNの個別国総額（輸出FOB・輸入CIF、名目百万円・原表前年同月比、方向別の版）を読む。数量・実質需要・資本移動ではなく、ASEAN集計を按分しない。

年次の国内需要調査では [World Bank WDI GDP](https://databank.worldbank.org/metadataglossary/world-development-indicators/series/NY.GDP.MKTP.KD.ZG) と [家計・NPISH最終消費支出](https://databank.worldbank.org/metadataglossary/world-development-indicators/series/NE.CON.PRVT.KD.ZG) の実質前年比（2015年価格米ドル基準、%）を独立して読む。 `world_wdi_asean_annual` はTH/PH/VN・2017–2025年の54座標だけを[公式API v2](https://datahelpdesk.worldbank.org/knowledgebase/articles/898581)で明示取得するon-demand原本。 `baibai-jobs acquire-economic read world_wdi_asean_annual --db <固定SQLite> --latest-retained --cutoff <実受領時刻上限>` で最新受領版の年指標・原値/状態・注記・原本SHAを読む。2026年12月16日版は全54値が公表されているが状態欄は空であり、直接実測を保証しない。予測・不明状態・欠測は使用可能値にしない。版の日付は各年の公表日でなく、後年改訂を含む。Worldの四半期比較・日次group・自動取得には入れず、年次範囲の拡張は公式metadataを確認して明示する。保存済み原本は既存の[on-demand初回履歴統合](../../jobs/OPERATIONS.md)を使い、World groupのstageを経由しない。出典 The World Bank: World Development Indicators: country official statistics, OECD National Accounts and World Bank staff estimates、[CC BY 4.0追加条件](https://www.worldbank.org/ext/en/legal/terms-conditions/datasets)に従う。国別年次統計を企業売上・消費数量・四半期成長に直接変換しない。

別途実受領・SHA・URLを確認済みの同一WDI原本を再取得せず採用する場合だけ、`baibai-jobs acquire-economic accept-wdi-annual --raw <原本> --raw-sha256 <原本SHA> --source-url '<同一公式固定URL>' --received-at <実受領UTC> --output-dir <未作成私有directory>` を使う。受領時刻は実取得の記録を渡し、操作時刻を代入しない。新規私有 `receipts.sqlite` に原本1件のみを既存native ownerで格納して読戻し、閉じたDBのSHA・原本受領時計（元の精度とSQLiteの精度を区別）を確認した `result.json` がある場合だけsource-only packetとして既存の統合手順に渡す。既存DBの更新・stage・ネットワーク通信はしない。

[OECDの四半期就業率](https://www.oecd.org/en/data/indicators/employment-rate.html)（`world_oecd_employment_rate`）はDE/KR/CA、2021Q3–2026Q3の63座標、15–64歳人口に占める就業者の割合（男女計、暦・季調済、%）を[OECD LFS 1.0](https://data-explorer.oecd.org/vis?df%5Bag%5D=OECD.SDD.TPS&df%5Bid%5D=DSD_LFS%40DF_IALFS_EMP_WAP_Q&df%5Bvs%5D=1.0)から明示取得する研究用on-demand原本。初回受領2027-01-02 15:55:22.186802 UTCはKR/CAの42点が原表A、DEの21点は原表E（推計）のみ。Eの原数値は保持するが通常の観測値と比較しない。原表は公表日・CONF_STATUS・独立した系列切断属性を返さないため、初回公表・制限なし・切断なしを推定しない。同じ受領版の自国内前年同四半期差（pp）や5年差を家計実需の反証に使い、国間の絶対値順位・賃金や所得・債務負担・企業売上には換算しない。就業は労働時間や所得と別、LFSの標本・人口重み・季調は改訂される（[方法](https://www.oecd.org/en/data/insights/data-explainers/2026/01/OECD-infra-annual-labour-statistics-frequently-asked-questions-faqs.html)）。`baibai-jobs acquire-economic read world_oecd_employment_rate --db <固定SQLite> --latest-retained --cutoff <実受領時刻上限>` で原値・A/E・利用可能値・原本SHAを読む。同一実受領済み原本は上記と同じoffline intakeの `accept-oecd-employment-rate` に渡し、原本1件の閉じたpacketを既存on-demand統合手順に渡す。World group・日次取得・公開比較・選抜には追加しない。次の対象期間や返却schemaが変わる場合は明示的に再検討する。[OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)・[Eurostat](https://ec.europa.eu/eurostat/help/copyright-notice)・[Statistics Canada](https://www.statcan.gc.ca/en/terms-conditions/open-licence)・[KOSIS](https://kosis.kr/eng/aboutKosis/policyPublicData.do)を確認し、OECD LFSと国別統計・Eurostatの出典を明記する。

比較可能な実質固定投資は [OECD QNA G20 P51G](https://www.oecd.org/en/data/indicators/investment-gfcf.html) の総固定資本形成（S1全経済・全活動、連鎖数量・暦季調、G1前期比非年率／GY前年同期比）。`world_oecd_fixed_capital_formation` はDEU/EA/IDN/IND/JPN/USAの2017Q1–2026Q3（39四半期、468座標）を固定したon-demand原本。EAはQNAのEA21、CNやその他ASEANは補完しない。A/Pを利用しPは暫定、E・不明・欠測は原値と状態を保持するが比較に使わない。CONF_STATUS=Fのみ、[OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)に従い出典・受領版を明記する。住宅・建物・機械・知的財産等の固定資産取得から処分を引いた額の実質変化であり、名目設備受注、金融勘定、個社設備投資・売上・収益と同一ではない。保存済み版は `baibai-jobs acquire-economic read world_oecd_fixed_capital_formation --db <固定SQLite> --latest-retained --cutoff <実受領時刻上限>` で全期間の原値・単位・状態・実受領・SHAを読む。取得済み原本の受入は `baibai-jobs acquire-economic accept-oecd-fixed-capital-formation` の明示SHA/URL/受領時計と新規私有packet（共通offline受付）を用いる。過去初回公表値の復元ではなく、World配信・日次group・銘柄判定には追加しない。

固定範囲の研究用原本は、OECD就業率・P51Gは新四半期の実公表後、WDIは新年次値の実公表後に対象期間・公式metadata・利用条件を確認する。現行原本を読むだけでは新期間は増えないため、対象期の追加または判断を変え得る改訂が確認できた場合だけ明示更新し、日次の同一範囲取得は行わない。範囲変更時も、旧実受領の正確なURL・期間・定義・SHAと受領時計を保ち、旧受領締切での読取を維持する。新範囲の原本は明示検証・受入し、未公表値や旧公表初版を推定しない。

L1は再利用する構造化原本と必要な明示公式文書に限り、ニュース巡回・本文DBは作らない。外部事象の影響は[既存のカタリスト調査](stock-assessment.md#recent-news-research)で検証し、複数業種に実質的に波及する場合のみ既存の市場環境判断へ反映する。点数・銘柄採用・売買へ自動反映しない。

## 配信境界

独立した `WorldView` は実観測を限定履歴に投影する。市場観測は既存 JP/US `MarketObservation` と同じ型を使う。世代は共通期間・実際の値、定義、原本内容等による。受領時刻はwireに保持するが、同内容の再受領、公開時計、無関係な経済DBの全体SHAの変化だけでは世代を更新しない。正確な受領時刻は依然として締切検証の対象。新しい外部取得や本番配信はこのcoreの仕事ではない。

公開前には少なくとも4 pilot 圏の共通期実質GDP前期比、実CPIと当局政策金利、同一四半期に4優先圏の3種の実資本取引、2圏以上の公式政策イベント3件を満たす。部分的な試用は見える状態に保てるが、公開済み観測を欠損や不正で置き換えない。

### 指標別の原本期間・比較期間・表示期間

原本の保有範囲、統計上比較できる期間、Worldで配信する期間を分ける。既存の正式原本を同じ受領版のまま利用し、必要な比較期間の欠落が判明した場合だけ公式利用条件に従って追加取得する。過去の初回公表時点を現行受領版から復元したことにはしない。下表の調査期間は用途別の目安であり、全指標一律に取得・配信する期間や買付条件ではない。配信本文は8 MiBの範囲で実測し、長い原本全量を毎回複製しない。

| 指標・用途 | 原本の必要期間と比較・表示の優先範囲 |
| --- | --- |
| 為替 | 既存ECB参照日次（1999年以降）を保持。直近実参照月＋60か月をWorldで実月内最終観測だけ配信し、1/3/5年で同じ暦月を比較する。欠測月・通貨は補間しない。 |
| 実質民間消費 | OECD P3原本は2017Q1–2026Q3の約10年、公開は各系列の最新から13暦四半期。A/Pのみ実測、推計・未返却は補完しない。個別調査は同版原本の範囲を確認する。 |
| GDP・財サービス外需 | G20実質GDPとP6/P7は実際の2017Q1–2026Q3原本で約10年の循環調査、Worldは最大20暦四半期（5年）、追加国は実返却期間だけ。2020年等の長い反証は原本同版を明示して比較し、欠測・旧公表初版を推定しない。 |
| 生産・小売数量 | 公式STES水準の直近完了72か月を取得対象とし、最大60暦月の実際の前年同月比に必要な先行12か月をL1だけに残す。対象月・活動・季調・基準・推計状態を揃え、旧24か月受領版も別に検証できる。 |
| 物価・政策金利・資本 | CPI・金利の既存長期原本から定義/制度別の5–10年循環を調査する。公開の短期物価/金利は現行表示を保つ。BOPは2022Q1–2026Q3の原本、最大20暦四半期の実取引（A/L/N・符号・整合確認）で比較。不整合は原数値を保持、利用可能純流入を欠測とする。 |
| 日本内需・資金条件 | 保有済み消費は5年と2019年を比較、賃金は2024年の基準・標本変更後の実34月を3年目安（旧版は別）。住宅・新規/既存貸出・機械受注は10年循環、改修・返済負担・価格は5年。CICは延滞定義変更後の実20月のみ。原本は既存、長期調査で不要な再取得をしない。 |
| 米国内需・資金条件 | 実質PCE/DPI・物価・雇用・SLOOS・延滞・長短金利/CPは10年循環、設備受注5年、短期画面は用途により限定。SOFRは2018年開始、ICE OASは[公式FRED配信の3年上限](https://fred.stlouisfed.org/series/BAMLH0A3HYC/)と利用条件に従い、別経路で上限を迂回しない。 |
| 日本税関・米TIC・政策 | 現在実際に保存された月次品目・12か月貿易指数・TIC4か月・各公式イベントの原表範囲を明示。必要な追加資料だけ別途明示採録し、短い実履歴を長期推計で埋めない。 |

## 公式の取得元と再利用条件

各取得元は [Collection catalog](../../engine/src/baibai_engine/data_collection/catalog.yaml) に一度だけ登録する。公表表の版・対象期間・定義・実受領を残し、過去の初回公表時刻を現行版から推定しない。原文画像や第三者著作物を再配布しない。

| 取得元 | 観測・定義 | 利用条件と出典 |
| --- | --- | --- |
| OECD QNA G20 / OECD additional | SDMX 1.1、実質連鎖・季調済（米GDPの年率とは別）、G1 / GY。G20取得開始2017Q1（先行の2024Q1原本も読取り可）、additionalは従来の2024Q1。検証実返却2026Q3まで。EA統計版は原表の21圏集計 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html) と原表のconfidentiality=F。OECD出典・版を明記 |
| OECD STES industrial production | SDMX 4.3、PRVM/IX、2015=100の生産量、BTE/C、M/Y、EA20。直近完了72か月（従来の24か月原本も読取り可）の原表水準から同版のt/t−12、原表A/Pの状態を定義に保持 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html) と原表の提供範囲、OECD出典・版を明記 |
| OECD STES retail volume | 同じSDMX4.3の別取得座標TOVM/IX/G47、M/Y、2015=100、EA20。72か月（従来の24か月原本も読取り可）の同版水準t/t−12、A/PとEの違いを保持 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)、原表の提供範囲とOECD出典・版を明記 |
| OECD QNA real household consumption growth | G20 1.1、S1M/S1、P3、総支出（_T）、Q/Y、PC/L、G1/GY、T0102。2017Q1–2026Q3実返却1,246点、A1,174/P72。GDP・P6/P7と別原本 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)、原表のA/P状態・受領版を明記 |
| OECD QNA real export/import growth | G20 1.1、P6/P7、Q/Y、S1、PC/L、G1/GY、T0102。取得開始2017Q1（旧2024Q1原本も読取可）、検証実返却2026Q3まで2,492点、IN推計42点は非観測。同じGDPとは別原本・受領 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)、原表のA/P状態・受領版を明記 |
| Malaysia DOSM | [季調済実質GDP](https://open.dosm.gov.my/data-catalogue/gdp_qtr_real_sa) 2015年価格。原報告q/q、同版の実質水準からt/t−4 | DOSMデータ開放条件、CC BY 4.0、出典を明記 |
| Taiwan DGBAS / Hong Kong C&SD | DGBAS採録の連鎖実質2021年、saqr原報告と同表y/y。C&SD [310-31007](https://www.censtatd.gov.hk/api/get.php?id=310-31007&lang=en&full_series=1) 実質2024年連鎖・季調済水準とq/q、同版t/t−4 | [Taiwan Open Government Data License](https://data.gov.tw/license) / [Hong Kong DATA.GOV.HK conditions](https://data.gov.hk/en/terms-and-conditions)。出典を明記 |
| Singapore SingStat | [M015662](https://tablebuilder.singstat.gov.sg/api/table/tabledata/M015662) 実質2015年連鎖・季調済水準から同版q/qとy/yを算出。別の非季調前年比を混ぜない | [Singapore Open Data Licence](https://data.gov.sg/open-data-licence)、Department of Statistics出典 |
| BIS CPI / policy rates | BIS bulk原本（CPI全国headline同比、政策金利の日次原値）。各国の原定義・指標差と実報告日を残す | [BIS Data Portal legal terms](https://data.bis.org/help/legal)。BIS出典を明記し翻訳は非公式、BISの推奨を意味しない |
| ECB euro foreign exchange reference rates | 既存 `ecb-fx` 受領行。新規取得・DB・原本複写なし、同日JPYと通貨の実参照値 | [ECB公式参照レート](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html)。ECB出典、取引利用を前提にしない |
| US Treasury TIC monthly | [公式月次公表一覧](https://home.treasury.gov/data/treasury-international-capital-tic-system/tic-press-releases-by-topic/) のcross-border financial flows表、月次4か月の純額行・原表符号・公開時計、直接投資を含まない | [Treasury利用条件](https://home.treasury.gov/subfooter/site-policies-and-notices)、公式出典を明記、元資料の第三者著作物は収集しない |
| Japan Customs | [月次貿易概況・主要品目](https://www.customs.go.jp/toukei/shinbun/happyou_e.htm) の全文月次XML、対象月末と公表日の別管理、名目百万円・原報告数量/単位と前年比 | [税関利用条件](https://www.customs.go.jp/copyright_e.htm)、[統計利用上の注意](https://www.customs.go.jp/toukei/sankou/howto/riyou.htm)。公式出典を明記、集計区分を企業やHS別実需に置き換えない |
| OECD BOP | BPM6 1.1、対世界Q・USDの直接/証券/その他投資(A/L/N)。Nは原表A−Lで保存、純流入だけ反転。検証2022Q1–2026Q3・10圏、原表精度を超えるA/L/N不整合27組はraw保持・純流入欠測 | [OECD利用条件](https://www.oecd.org/en/about/terms-conditions.html)、公表dataflowと定義。dataflow annotationのNonProductionDataflow=trueは意味未確定で、初回はJP MOF/ID BI原表とも照合、取引値の裏付けと版限界を区別 |

初回の比較ではGDPの2026Q3とBOPの2026Q2は異なる。同一版のGDP加速度は隣接四半期のq/q差のみ、前年比は原表又は同じ実質季調水準のt/t−4で算出する。日次政策金利の差は前回実報告日を付記した変化で、発表日ではない。明示NaNを跨いだ変化や空日を生成しない。最新月の最終実報告が欠測なら最新の欠測をそのまま表示し、同じ原本の最後の実測があれば日付付きで別表示する。BOP初回は2026Q2に優先6圏が3取引区分で比較可能、2026Q3はJP/IDのみ。10圏の長期検証原本でもQ3は5圏（優先圏JP/IDのみ）、Q2の豪州証券投資は原表不整合で純流入を比較しない。異なる母集団・未観測を同一比較として扱わない。

### 国策・産業（限定採録）

`world_policy_official` は公示済みの指定公式文書だけを明示取得する。`SourceDocument` の公表日キー、実受領、本文SHA、版を保存。ニュース巡回や全HS収集はしない。後日の改定/失効が不明な旧イベントを現在の制度と保証しない。

| source ID / 一次原本 | 公示と観測対象 | 利用条件 |
| --- | --- | --- |
| `world-us-ustr-2026-15181` [91 FR 47318](https://www.govinfo.gov/content/pkg/FR-2026-07-28/html/2026-15181.htm) | 7/28公示、7/24施行。インド・インドネシア・カンボジア追加率10%、ベトナム・中国追加率12.5%、日本MFN＋301条合算閾値12.5%。附属書I・IIの例外（IN/JP/VN/CNはII A、IDはII A・L、KHはII A・F）。経過措置期限は制度失効でない。制度率は徴収済み率と別 | 米国政府法令公示 |
| `world-in-pli-auto-20261125` [PIB](https://www.pib.gov.in/Pressreleaseshare.aspx?PRID=2341207&lang=2&reg=48) | 11/25 15:56 IST。認可予算25,938、年度支払4,385.28、累積6,771.64、報告投資52,806、目標42,500、追加売上82,993（INR crore）。年度と累積を加算しない | [PIB規約](https://www.pib.gov.in/ContentPage.aspx?lang=2&menuid=19&reg=48) 出典表示/正確に利用、第三者資料除外 |
| `world-us-nist-chips-gf-20261209` [NIST](https://www.nist.gov/news-events/news/2026/12/department-commerce-announces-finalization-chips-rd-award-globalfoundries) | 12/9交付契約締結公表。R&D上限300 USD million、実支払・設備建設・量産ではない | [NIST規約](https://www.nist.gov/copyrights-disclaimers) 政府公表資料、第三者資料除外 |

波及研究例：NIKE FY2026靴生産のベトナム52%/ID27%と米国売上44%は異なる分母（[10-K](https://www.sec.gov/Archives/edgar/data/320187/000032018726000088/nke-20260531.htm)）。FY2027 2Qの関税軽減と供給網原価改善は合計+40bp、為替+40bp、値引き等−50bp、物流−10bp、粗利率+20bpでも売上減（[10-Q](https://www.sec.gov/Archives/edgar/data/320187/000032018726000235/nke-20261130.htm)）。実原産地・HS・通関/支払、値引き・在庫・普通株主現金を確認する。公表事実と次の研究質問を分離し、自動選抜・注文には使わない。

<a id="world-source-handoff"></a>
## 手動原本取得・統合

`cloud-economic-sources-current` の明示手動 `group=world` だけがこの資料群を取得する（`source_id` で単一資料も指定可）。通常の `group=all` / scheduleには含めない。`economic_handoff input --group world` は既存DBを置換せず明示作業先へ新しい経済原本schemaを用意するだけで、canonical読取り/取得済み原本/受領成功を主張しない。各公式完全documentの取得後だけ受領をstageする。要求日より後でも実受領までに完了していた期が完全bulk原本に含まれる場合、古い要求日で切り捨てた `current` 受領は採用・配信しない。過去期間の固定読取は実受領済みの原本を用いる（当時公表版の復元ではない）。要求期間を持つOECD QNA・STES原本は過去範囲の実受領も保持し、受領締切までの実受領順に、要求終了期が前の採用版の原表最終期（欠測行も含む）より前の原本では `current` を後退させない。要求済みでも未返却の期は後退判定に使わず、新しい採用版の未観測期を旧版で補わない。

既に検証済みの原本packetがある場合は再取得しない。閉じた `receipts.sqlite` と `result.json`（`group=world`、実stage準備時刻、実source ID一覧）を固定して、新しいstage識別子で既存ownerに渡す。原本の `fetched_at` は実受領時刻を保持し、未実行の取得runを作らない。

```bash
uv run --offline --no-sync python -m baibai_jobs.integration.economic_handoff stage \
  --group world --stage-id "${WORLD_STAGE:?}" --directory "${WORLD_PACKET:?}"
```

[経済単独公開](../../jobs/OPERATIONS.md#経済単独公開と失敗再開)の通常lease/ETag条件付きwriterだけがcanonical `indicators.sqlite` を更新する。公開後の同本文読戻し＋source receipt照合までをL1確定とする。次回の日次取得inputにworldを追加しない。WorldViewは固定canonicalの読取と個別の採用条件を通過する必要があり、原本stage成功と本番表示は別である。
