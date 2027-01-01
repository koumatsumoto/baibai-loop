# EDINET原本抜粋の出典

[EDINET](https://disclosure2.edinet-fsa.go.jp/)の同じdocIDでも、財務CSVとXBRLは**別の原本**。下のSHA256は抜粋やテスト用ZIPではなく、取得した原ZIPの値。原本を再取得する場合は認証付きEDINET API v2の `/api/v2/documents/<docID>?type=5`（CSV）または `type=1`（XBRL）を使う。テストには認証も通信も要らない。

## 財務指標：直下のTSV（type=5）

concept、context、連単、単位、値を変えずに抜粋した。表の「取得」「保存」「受領」は別の時計で、日付しか残らないものに時刻を補わない。

| docID | 銘柄 | 由来・照合対象 | 原CSV ZIP SHA256 |
| --- | --- | --- | --- |
| S100YU8C | 5946 | 2026-09-17取得、中間CF | `cbaed23e6b6b4dea610ca8773065af9b178b8d6db063d52e791a07aad6fbdc46` |
| S100YI50 | 7122 | 2026-09-17取得 | `e0b9518a3d8dfdd597e6b46f3881bb0bf1ff61e7002f71af90bbae9ce07db9a6` |
| S100YIDK | 2415 | 同上 | `7a66793cc903cd427d1a24201a8de4ced4a8fdf317f4323836fb69ee725c30f7` |
| S100YK4M | 4231 | 同上 | `e6c957454c1a549149bd686e584b2b5203b19ba47a404b229b46927235b2d92e` |
| S100YK21 | 1814 | 同上 | `13bae46d1ebeacbbdd7b51ad355da2042ead8f970d5e4dfbf89601011d7069f9` |
| S100YPE4 | 7991 | 同上 | `7e51fecfd1a5b2c7193c0f93e1f6b5071810a90d22b4e3850c5788a0646c0798` |
| S100XXXU | 8127 | 同上 | `be3c8bcf178bc6974beea1bd968a749786dc312dd981d24048e3a6dad24f87cb` |
| S100YV6Y | 1605 | 2026-10-18保存、INPEX半期 | `5ee8099cf5109a7ca9972fe97956c4c4182943a2c8fc7c312a5805179576b6f0` |
| S100YTCC | 2914 | 2026-10-18保存、JT半期 | `35e43cfbdf31e855d6f7ecdf4435e9745540acbe42bbd3518bdd190029d7ea43` |
| S100XU9L | 1605 | 2026-10-20 23:33 UTC取得、INPEX年次 | `886881db589ca476a39bdbe300b00c7e38ff4e9c2e934562a0d94bd2f632eac0` |
| [S100ZEXP](S100ZEXP.tsv) | 3773 | 2026-11-13提出の[半期報告書](https://disclosure2.edinet-fsa.go.jp/WZEK0040.aspx?S100ZEXP)、公開ミラーのtype=5から8行。IFRS連結の当期営業CF・契約負債増減・取得支出を[会社短信](https://www2.jpx.co.jp/disc/37730/140120261111573007.pdf)とも照合。本番受領の証拠ではない | `8ed3cd7de97d662dc3efbc18d65ea03b2656b795883ebac2146515eba3ab264c` |
| [S100ZLS0](S100ZLS0.tsv) | 436A | 2026-12-04提出の[半期報告書](https://disclosure2.edinet-fsa.go.jp/WZEK0040.aspx?S100ZLS0)、公開ミラーのtype=5から10行。IFRS単体の当期・前年のリースと契約負債増減、基準別営業CFを[会社短信p.8](https://fs2.magicalir.net/tdnet/2026/436A/20261204591905.pdf#page=10)とも照合。本番受領の証拠ではない | `c1609240644380eb2afbbe4af5bdacb2188134fbdc9d76a3330b53ef0e15d5bc` |
| S100YRSR | 436A | 固定L1、IFRS・日本基準併記 | `8236f27fc5a7d178598f00ffda09fecb0b207f5ff90d94bb757dd7f281888cc0` |
| S100Y6VZ | 4494 | 固定L1、同上 | `ed8351c1dbbdb15c3498614b328563d09a53e8d28ac1aa93349f2133f5ebbd47` |
| S100YG7Z | 6803 | 2026-10-29保存、合算取得支出・IFRS債務 | `a53ce3f3f8c357b27325782c3ad7748fa4e97858363b5ccaba656973bee2ed4f` |
| [S100YRX1](S100YRX1.tsv) | 9268 | 訂正報告書の2行。[照合記録](https://github.com/koumatsumoto/baibai-loop/pull/2137) | 未記載 |
| S100Z3FV | 6030 | 2026-10-18保存、IFRS債務 | `0f9b136a15cbb2d64cea8c685edc0f26495864ef497291482e81cefd917dfe82` |
| S100ZCHE | 285A | 2026-11-07T03:26:11.704271Z受領、IFRS中間BS | `3cf12593feb46f41c74ab33a277036db07303d0ffd20afdfcfe37d91fe8c9b69` |
| S100Z12G | 2776 | 2026-11-12固定入力から抜粋、連結中間CF | `edba85264cddc1acac45f0d38ec495bc89b6d0d32c6eb7e0fb5e10d1596a8524` |
| S100ZC1D | 9063 | 同上、連結中間CF | `3d65922c10fdd59ea93e1a87723b07ebbdb3b1d96e46d2497c0d7874bd6b1734` |
| S100Y2OX | 3494 | 同上、単体中間CF | `cc8f70eb368fefa725e14c6caaf649bd8d644480a18cb0f5c77bc9783a6ffb61` |
| S100ZEFD | 5803 | 2026-11-11T16:49:48.568870Z受領、11-12 UTCに固定L1から抜粋 | `d9a7acc64e55fbc46b4eab75c49e6a465aca3743d8b6f59d3d3015aac046ff97` |
| [S100ZEPE](S100ZEPE.tsv) | 7366 | 2026-11-12T17:41:33.325757Z受領、固定L1中間BS・借入金とリース | `fba321dd52306b2fd6d13a397a602b613779426e00ebada0f6e7a9f487adeb9a` |
| [S100ZP2E](S100ZP2E.tsv) | 7372 | 2026-12-18T15:20:19.823003Z受領、年次BS・借入金とリース | `c6128c49f865869da81add9531e7727ca374f141e325bbb9ba1cf910affe47e7` |
| [S100ZFMI](S100ZFMI.tsv) | 5989 | 2026-11-13T17:30:15.915940Z受領、借入金・リース別表示なし | `2d4ef28d7e9c5adf64484227c84786a7faa898fe4674936b7cf16834c665f1aa` |
| [S100ZEJF](S100ZEJF.tsv) | 6632 | 2026-11-11T16:53:54.105923Z受領、流動借入金・非流動社債及び借入金 | `4e6a55b384f87a60624614ccdda707275af3a7f3da52ea9e4dcfeefea7d87f53` |
| [S100ZHFW](S100ZHFW.tsv) | 4183 | 2026-11-13T17:11:39.905145Z受領、社債及び借入金・リース別表示なし | `a48bf633eb57fdb4c1a579c72358acdc9de014208ba94cdbaf6fba3bc595d7b1` |
| [S100YUKF](S100YUKF.tsv) | 2193 | 2026-10-18保存、リースのみで借入金の両満期が未表示 | `679d18d558a9164c62f6762ffdab4f30a4594996e03330212248460bc17875df` |
| [S100Z3JA](S100Z3JA.tsv) | 3439 | 2026-10-18保存、2026-06-30年次BSの流動社債全角バーと銀行・リースの既知下限 | `0a9cef2327b5ff27d3fa7ceff637af24189930f63a5a03c8b6faf406214cdd69` |
| [S100ZEYP](S100ZEYP.tsv) | 9534 | 12/25固定L1、連結中間BS・１年内固定負債と個別債務 | `aca0ea1402f4f8a597863b88a32919fe6e4e047b940d055da6ee9c426042cb09` |
| [S100ZCO5](S100ZCO5.tsv) | 9535 | 同上 | `0c7ed0608bb44f0edb6b205f9bceb662f0dd576bb9355debb2779b40edf1a73f` |
| [S100ZEJJ](S100ZEJJ.tsv) | 9537 | 同上 | `f65220d7eb6a4b0a6fba65be9866472e85d896b7e902b2314842ff59341ca920` |
| [S100ZF9F](S100ZF9F.tsv) | 6301 | 2026-11-12T17:31:13.946673Z受領、固定Type5から4円建て経営指標等と11 DEIの15行。2026-04-01〜09-30の米国会計基準・連結。主財務表やFCFの代用ではない | `b3cbc1af5702c9857b6c9b7f852404d579098ff938236b6bcd552957c9616e0e` |
| [S100YUQZ](S100YUQZ-cash-currency.tsv) | 6269 | 2026-08-07 12:44 JST提出、2026-10-18保存（原受領時刻不明）。連結IFRS主表のUSD、経営指標等のUSD/JPY、年度・期間・発行体のDEIを26行。固定Type5（非新規取得） | `068e4e023dde06cc3b322a69f92a0550678b12aaad2e79368127e39ace0e86a1` |

**抜粋の外で何を確認したか（金額は百万円）：**

- **報告通貨の混在**：6269の同一固定J-Quants選択 `a6d96eb7f5e3623d781dd42f50abb6a6927a9af644d5a722acbd6b0a6c63ee8f` の4原本行を[抜粋](../research/jp-cash-currency-6269.json)に保存した。20260807513804と20260213558977のCF・現金同等物は上記法定原本のUSD・JPYとそれぞれ厳密一致。3Q 20261110570735と20251111596069の通貨はこの資料から確定しない。原本行の取得・通貨を推定しない。4行のsource-receipt付き元抜粋SHA256 `35908ac6ff3174b0c0c596464bcf9b8203162ecf0b51cd41eb63624709a3dfbd`；JSONはそのsource rowのみを形式化。

- **流動社債の未記載と既知債務下限**：3439の[2026-06-30年次報告書](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z3JA.pdf)において、前年50の１年内償還予定社債は当期全角バー、財務CFで50償還済み。銀行借入1,300 + 330.774 + 925.353 とリース27.249 + 67.706 = 2,651.082、返済予定表でも一致。社債の数値は補わず、既知の下限を示す。前年・個別を足さない。

- **ガス業の１年内固定負債**：2026-09-30の連結中間BSで、9534は個別債務41,951（社債31,120＋長借8,463＋リース2,368）と１年内固定負債9,340、9535は35,452（社債16,000＋長借14,436＋短借1,016＋CP4,000）と4,800、9537は45.062（長借のみ）と0.779。`jppfs_cor:CurrentPortionOfNoncurrentLiabilitiesCLGAS` は [ガス事業会計規則](https://laws.e-gov.go.jp/document?lawid=329M50000400015) の期限による分類で、全額が金利債務とは限らない。各個別債務は下限とし、総債務・純現金・EVは未確定。期限の異なる年度額やCPのCF増減から現在残高を補わない。

- **期間と設備取得**：5946は[半期報告書](https://www.chofu.co.jp/detail_news.php?id=500)・[短信](https://www.chofu.co.jp/detail_news.php?id=499)で2026-01-01〜06-30の連結CFO 4,857、合算取得支出−1,136と一致。INPEX・JTはtype=1でも2026年上期（instantは06-30）、INPEX年次は2025年通期（12-31）を確認した。CSVには前期・個別・セグメントも含む。年度末を中間CFの終点にしない。JTは有形・無形の両取得があるが、INPEXは探鉱評価・開発生産資産に独自科目を使うため、有形だけで全CapEx/FCFを作れない。
- **基準の混在**：436Aと4494は同じ単体contextに両基準を載せるが、DEIはIFRS・非連結。IFRSの営業CFは順に1,718.237、615.028で、日本基準の1,644.775、517.760とは別。436Aの当期売上は標準 `NetSalesIFRS` で照合した。未対応の負債を別基準から補わない。
- **合算額・債務**：run `43119209378` の固定入力を使用。6803は11-12抜粋。下表のtype=1でも2025-04-01〜2026-03-31の連結JPY合算取得支出−151を確認し、営業CF 1,610との差は1,459。内訳は不明。6803と6030の当年連結instantは保持XBRLで各2026-03-31、06-30を確認したが、285AはCSVの `InterimInstant` のみ。2027-03-31の年度末を測定日としない。流動・非流動の `BondsAndBorrowings` と `LeaseLiabilities` の合計は順に3,575、10,424.656、802,729。この4科目を全債務とはせず、他項目内のリースを推計しない。
- **訂正報告書**：9268の当期JPYの2行は棚卸による営業CF増減−10,059と営業CF 689。固定runの照合記録が示す期間は2025-04-01〜2026-03-31だが、TSVだけでは実日付・連結DEI・原ZIP全体を検証できない。
- **IFRS連結中間の棚卸資産増減**：上記と同じSHA256のtype=5で、[1605](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100YV6Y.pdf#page=24)は前中間+3,592・当中間−20,740、[285A](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZCHE.pdf#page=19)は前中間−7,595・当中間−33,941。営業CFに含まれる資金寄与で、在庫残高の差や追加控除ではない。
- **中間の部分支出**：2776（2026-02-01〜07-31）、9063（2026-04-01〜09-30）、3494（2025-10-01〜2026-03-31）の期間は中間CF本表で照合した。CFO／有形取得支出の額は順に605.834／715.528、966.008／976.034、−32.809／1,233.089。2776の無形欄はtype=1でnil、3494も全角ダッシュを0とせず、9063の無形取得支出も不明。これらから全CapEx・FCF・年率を作らない。
- **中間の運転資金**：日本基準・連結の2776、9063、5803は、同じ期間の営業CF本表とtype=1/5で売上債権、棚卸資産、仕入債務の資金寄与を独立照合した。5803は順に−93,860、−42,197、+23,897で、営業CF102,286と合算設備支出21,137は変更しない。原type=1 SHA256は2776 `16a4d2237ca2a17834d0a7d7da22154bb7d3224930a4276e8606dee5d3e63918`、9063 `803f577e0f0945d00086dd85de8e051ef0d4a0c5d12ee64c055f9968f65ce9d0`、5803 `ad7b47a38da2ccb53a76b2eee22820a3588f50234e583c94dff9fb488798795a`。前年・別基準は使わず、中間値を年率化しない。
- **IFRSの借入金下限**：固定12/25世代のEDINET入力（selection `f66162223b46254937a743257bc2bdabb310f547dac1a873b5b49e47f83d9df8`、archive `4745cab645ef27a5030544c31d249ece1b2bbc37525231f85729c387f9a623ed`）から原ZIP6件をSHA照合して抜粋。7366は借入金5,557+13,868とリース1,790+2,789で24,004、7372は借入816.376+1,688.575とリース659.950+2,729.803で5,894.704。5989は借入40,383+37,439、6632は借入15,184+社債及び借入金48,398、4183は社債及び借入金476,554+427,965。後3社のリースは独立科目で未確認、2193は両満期の借入金が未確認。いずれも不足分を推定せず、確認済みの債務の下限を示すだけ。

- **CPは期末残高**：5803は日本基準・連結。2026-09-30中間BS（年度末2027-03-31）は[会社短信の印刷p.3](https://tdnet-pdf.kabutan.jp/20261110/140120261109569418.pdf)でも照合した。現金244,826、短期借入40,534、CP 20,000、1年内償還社債10,000・社債10,000、長期借入26,950。CP込み107,484、現金との差137,342。同額のCF純増減は別のフロー。公開type=1でもXBRL context日を照合したが、全金融債務、分配可能余剰、IFRS債務への加算を証明しない。

<a id="statement-comparisons"></a>
## 同一文書の当期・比較期：[comparisons/](comparisons/)（type=1）

本表の売上・営業利益・親会社帰属利益を、同じ提出書のDEI・context・JPY単位・presentation roleで読む。値・日付・精度・memberは原本のまま。テスト用ZIPのentry名はdocIDへ短縮し、locatorはそのZIP内のentryとinstance直下の0始まりのchild位置を指す。

| docID / 銘柄 | 提出日時（JST） | 原XBRL ZIP SHA256 | 確認した範囲 |
| --- | --- | --- | --- |
| S100YRSR / 436A | 2026-07-24 15:31 | `6c610c6d9ee2eb440470f3794b94aa673afd623089eb97dc86b0ea2d7017b7d0` | IFRS単体年次の売上・営業利益。親利益は対象外 |
| S100YV6Y / 1605 | 2026-08-10 13:34 | `7c2911799a7e0f152e82e1ccc68c79671b7fe47f5f1f9f91c6bfa70effd0e988` | IFRS連結半期。2026・2025各01-01〜06-30の3項目 |
| S100XU9L / 1605 | 2026-03-26 15:17 | `e21ee069a6bedc845df4ef6fd37288e736d43e199f95fb5731200e62e06af114` | 2025連結年次の3項目 |
| S100YG7Z / 6803 | 2026-06-25 13:08 | `b0c8ba935536d64dd82037d63581938e58dd6e9bbe85baefa9e164ddc969094d` | 2026年3月期の3項目。同値の重複factあり |
| S100Z3FV / 6030 | 2026-09-24 15:56 | `875a32fb76289d7f9988852489fa7a34aac9af1458a6447e1ed37a9d3f2f4ee9` | 2026年6月期の3項目。[連結損益計算書](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100Z3FV.pdf#page=50)の先頭行「収益」（`Revenue2IFRS`）を確認した。他の収益・金融収益は含めない |

最初の2件は2026-10-31のAPI取得。JSONは同じdocIDの一覧原本行で、売上・営業利益を上記CSVとも照合した。後の3件は11-12に固定原本（1605は既存bundle、他は固定入力のZIP）を再読してhash照合。JSONは一覧の必要項目のみ。連結年次の3件には標準 `rol_ConsolidatedStatementOfProfitOrLossIFRS` のlocを残し、単体・包括利益のroleに替えない。欠測を別科目で補わず、比較元が赤字なら成長率を作らない。Q1/Q3の可用性、9268 Q1の組替、J-Quants文書対応・現在TTM・候補順位は検証範囲外。認証付きJ-Quants応答は含まない。

## 企業調査の数値と注記：[research/](research/)（type=1）

2026-09-19取得。PublicDoc instance、issuer XSD、和名labelから数値・context・unit・member定義とラベル、借入金・社債TextBlockを抜粋した。数値・期間・HTML表は不変。無関係な要素を除き、XSD参照のbasenameだけをfixture名へ換えてテスト時にZIPにする。

| docID / 銘柄 | 読む根拠 |
| --- | --- |
| S100YJ24 / 1811 錢高組 | 営業利益、比較年度、長期満期表はリースのみ、社債該当なし |
| S100YR5P / 1873 日本ハウスホールディングス | 外部売上と内部込み売上、負の利益、借入金・社債、括弧内額の二重計上 |
| S100YCUF / 5410 合同製鐵 | 経常利益基準、報告セグメント合計と「その他」 |
| S100XTM0 / 2501 サッポロホールディングス | IFRS売上・営業利益、nilと調整行 |

提出時刻を示す一覧行は含まないので、[試験入力](../../helpers/edinet_research_sources.py)は固定の試験時計を使う。表が原典のdocIDと銘柄の対応であり、同一銘柄の別書類を仮定する保存・統合テストだけが銘柄を明示的に置き換える。

追加例 `S100ZITA` / 589A ネイスは2026-11-27 15:30 JST提出、2026-12-30に保持済みtype=1原本を照合して抜粋（原ZIP SHA256 `eb3d60d95c49d879cc9c05d82c824ae3670f758c1106ed3844ac9ff348545eba`）。PublicDocのinstanceから元namespace、`CurrentYearDuration`、非連結の借入金・社債TextBlockだけを保持し、HTML表・期間・金額は不変。[原典p83](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/pdf/S100ZITA.pdf#page=83)の2026-08-31期末の返済期限別元本と照合。明示連単member・instantのテストは合成対照で、原本の内容ではない。

## 報告減価償却費と任意のれん表示（12/25固定CSV原本）

固定EDINET選抜 `f66162223b46254937a743257bc2bdabb310f547dac1a873b5b49e47f83d9df8` のtype=5 archive ZIPから、開示標準・連結DEI、減価償却、のれん、営業利益、営業CFを原値・context・ユニットのまま抜粋。原本再取得は行っていない。当期報告減価償却費を欠落させない目的であり、配当・設備投資・現金や借入額の変更ではない。半期報告の値を年額にしない。

| docID / 銘柄 | 提出日時（JST） | 原CSV ZIP SHA256 | 確認 |
| --- | --- | --- | --- |
| S100Z5EY / 1414 | 2026-09-30 15:16 | `b3cc9c5c31b7d9ab846f975dec2db613edcb565587246dcd84405c5a16cc56cd` | FY連結 D&A 728,000,000円・任意のれん－ |
| S100ZAUK / 2411 | 2026-10-30 14:22 | `9383723cab9745fb4bf6e2ab796c308ce5175cd36bb013366b2317ed182186e2` | H1連結 D&A 90,000,000円・任意のれん－ |
| S100YUEA / 4372 | 2026-08-14 11:30 | `96883b4263ddc0524bf8005e3846dd3fab8b20a3f7b67e88d96a23f9d3315c8a` | H1連結 D&A 52,009,000円・任意のれん－ |
| S100ZF3H / 6286 | 2026-11-13 13:13 | `7ebba7c1d4ab63530e591c11cc0d7f076dffd3e94a626c8191f81e29296b56c6` | H1連結 D&A 551,212,000円・任意のれん－ |
| S100Z40G / 151A | 2026-09-28 15:30 | `56310212c90b41821aa729fe41b77f8a6e0b6c8f1c71708714e96d3791dff78c` | FY個別 `DepreciationAndOtherAmortizationOpeCF` 134,888,000円 |

## 法定書類に基づく同一期末普通株の自己株式ゼロ（12/25固定CSV）

EDINET固定選抜 `f66162223b46254937a743257bc2bdabb310f547dac1a873b5b49e47f83d9df8` のtype=5原本からDEIと標準普通株総数・当期自己株会計注記・議決権等を原値のまま抜粋。JQ rawは認証付き取得物なので試験fixtureには含めない（当該構造の合成入力と、原本8件によるscope/値を検証）。提出日欄の株数は最近の未報告新株予約権行使を含まないことがあるため、同一期末での補完に限る。

| docID / 銘柄 | 原CSV ZIP SHA256 | 原本確認 |
| --- | --- | --- |
| S100ZJGN / 373A | `531d5734cd827b13fb8304fc38e0ccdd5a3d8dbbfaae9496291c2e79c2a5d519` | 8/31 2,587,500株・当期注記で自己株なし・提出欄同数 |
| S100ZOJP / 621A | `53148504a829ed54bf0b02e853d5ca40b172dc212e4f5909d7c3394fdb271976` | 9/30 4,159,000株・同注記・提出欄同数 |
| S100ZQHS / 622A | `780d659047e1ed5de667cd2c4d130287ad15eca1f24ed55288e63d8abb29f106` | 9/30 4,686,000株・同注記・提出欄同数 |
| S100ZITA / 589A | `0ef6730768b5f73abe67c6c1cfd76760b35bde98af1e350cb8b092d1f66d4b59` | 8/31 4,481,300→提出欄4,496,300 |
| S100ZOJY / 625A | `8a8cba48caeebd748ff57c888545a80752bc8469e0bb13286cd11bf6d6c45da8` | 9/30 7,350,450→提出欄7,396,001 |
| S100ZK98 / 414A | `08a28d706d0959247c817b1884f2b133c4294a9254044f5e1bcbcc00bb129720` | IFRS、提出欄増、議決権表のみ |
| S100ZHOQ / 5870 | `305227e999ffb6b20185c030bc27adc66a4d37bd47669b2bc169b9fab57dd284` | 半期議決権表のみ、単元未満を排除不能 |
| S100YWD3 / 149A | `5f78fd0afcbc41dc046ab4cf203e9281c11b17253606411472dc58d2de9fada7` | 半期、最新短信Q3とは異期 |

## 売上債権及び契約資産の報告CF（12/25固定CSV原本）

新規取得なし。固定EDINET原本一覧 `655ba106c070b1716c9209cb743485dca299b796f4d44d2a67ed73e818923851` と archive `8cf34c6644ef4d3d8a88c6d818ad5ead6596f807014e3dd9cd0f6f0f06e9c5e2` から、日本基準の同一当期・連単における `jppfs_cor:DecreaseIncreaseInAccountsReceivableTradeAndContractAssetsOpeCF` と他の報告CF・DEIの行を、原値・context・unitのまま抜粋。狭義の売上債権CFが当期に存在しない実例で、営業CF/FCFの総額・年次品質は変えない。S100ZHOQは上記株数fixtureに同一原本のCF行を追加。

| docID / 銘柄 | 提出日時（JST） | 原CSV ZIP SHA256 | 原本確認 |
| --- | --- | --- | --- |
| S100ZPXW / 6466 | 2026-12-22 16:13 | `32790cc6975d45ecbf8f9e3e6dd9a02d625ceb78979a01269a9ddc93ad3c989f` | FY連結 +704,748,000円、前年 +74,664,000円 |
| S100ZHOQ / 5870 | 2026-11-13 15:35 | `305227e999ffb6b20185c030bc27adc66a4d37bd47669b2bc169b9fab57dd284` | H1個別 +81,105,000円、前年 +50,956,000円 |

### Reported unearned revenue

- `S100ZHCM.tsv` (8769、2026-11-13半期報告書) および `S100YKPM.tsv` (2026-06-25有価証券報告書): type=5の原本から同期間の会計基準・連単・CF標準科目・前受収益残高を抜粋。原ZIP SHA256は順に `b3565917cb6ed894146c5438efb1dfb2a68e9d3e5af5f9d1deeb5d92071bc132` と `e0a9e47ec7c7b2ac86bd542d07d78c3147f6af042e8ed9f33328809482134541`。
- 半期 +832.034百万円、比較半期 +826.523百万円、通期 +28.458百万円。法定有報p81では契約負債を貸借対照表「前受収益」に計上。標準CF科目を別々の報告値として保持し、別々の経済義務とは認定しない。

### 建設業の報告済み未成工事受入金CF（12/25固定CSV原本）

保存済みtype=5 CSV ZIPから標準DEI・当期/前期のOCFと設備取得・建設業特有の未成工事受入金等の行を原値のまま抜粋。原本の再取得はなし。一般前受金、前受収益、契約負債とは別の報告科目であり、同義・別の経済義務とは断定しない（[#3926 調査](https://github.com/koumatsumoto/baibai-loop/issues/3926#issuecomment-8069857131)）。

| docID / 銘柄 | 原CSV ZIP SHA256 | 原本確認 |
| --- | --- | --- |
| S100ZE2Y / 1826 | `a9de275fa982e45ad1c794c4f0be74d78dff3f2f517a7380ca0c5e259b900b7a` | H1連結 +2,101,000,000、前年H1 −2,111,000,000円 |
| S100YILD / 1826 | `488aa7fa7c26db631e47d772f4001b7742007583532640851fcf3e0bcea059cc` | FY連結 +88,000,000円 |
| S100ZD33 / 1866 | `3cfb9e976a67a57f0a64d9a72a720896fdd3dc74053962f437b0878cf1cbc207` | H1連結 +7,291,000,000円 |
| S100ZHY7 / 1853 | `2b1ef0f103e0454962e6393e4f38e8a24a3d68f62946bc2f7acefe63d4334218` | H1個別 +1,381,000,000円 |

### Cash taxes and interest/dividend receipt/payment source evidence

Saved type=5 original archives only (no new retrieval). `cash_evidence/` contains exact standard DEI, reported cash and related CFO/capex/P&L lines in the current and comparable contexts, with CSV values, signs, unit and source concept preserved. Neither JGAAP shared-role interest cash lines nor separate paid/refund concepts assert automatic deductions or additive totals. The current CFO and FCF stay unmodified.

| docID / ticker | Original type=5 ZIP SHA256 | Source example |
| --- | --- | --- |
| S100ZPXW / 6466 | `32790cc6975d45ecbf8f9e3e6dd9a02d625ceb78979a01269a9ddc93ad3c989f` | FY consolidated tax paid −256,649,000; separate refund +6,000; shared-role receipts and interest |
| S100ZOJY / 625A | `8a8cba48caeebd748ff57c888545a80752bc8469e0bb13286cd11bf6d6c45da8` | FY standalone positive net tax refund +123,210,000 |
| S100YUKF / 2193 | `679d18d558a9164c62f6762ffdab4f30a4594996e03330212248460bc17875df` | IFRS H1 consolidated net tax refund +10,617,000, operating interest receipt/payment |
| S100ZK98 / 414A | `08a28d706d0959247c817b1884f2b133c4294a9254044f5e1bcbcc00bb129720` | IFRS FY consolidated investing receipt +8m and financing interest payment −109m, not OCF |
| S100ZAUK / 2411 | `9383723cab9745fb4bf6e2ab796c308ce5175cd36bb013366b2317ed182186e2` | H1 consolidated paid −197m, reported refund nil; accrued expense not the cash payment |
| S100ZOFZ / 2122 | `e0b1e4e5f40c79d1f718dac642fe87750b669478c8ccc8dcd833be20941a148f` | FY separate paid −198,571,000, refund +67,536,000 and equity-method dividends +29,351,000 |
| S100ZOAI / 4769 | `6fb97b2543a929fbb5c7b29f7bdf4012e09ed7811686ec66cc0ad8175b7947b5` | FY consolidated tax paid −218,025,000, JGAAP shared receipts +83,422,000 |
| S100Z38M / 3426 | `e455736fc12206ac1f881a6131a5098e9f4b6caf247350ab0cff4ce7fbc74a77` | FY standalone net tax −188,447,000, JGAAP shared receipts +56,480,000 |

### On-demand comparable cash periods

`cash_bridge/` contains relevant, unaltered native DEI and standard cash-flow rows from four saved type=5 pairs (no new retrieval). Each company reports Japan GAAP consolidated FY2025-04-01 to 2026-03-31 and H1 2026-04-01 to 2026-09-30 with comparative H1 2025. The original ZIP identity is shown below; reduced fixture ZIPs have their own digest and use the cover-page filing date with a test clock, not a claim of the true filing timestamp.

| Ticker | FY doc / original ZIP SHA256 | H1 doc / original ZIP SHA256 | Exact-source comparison |
| --- | --- | --- | --- |
| 1826 | S100YILD / `488aa7fa7c26db631e47d772f4001b7742007583532640851fcf3e0bcea059cc` | S100ZE2Y / `a9de275fa982e45ad1c794c4f0be74d78dff3f2f517a7380ca0c5e259b900b7a` | Tax net −524m, shared receipts +14m and paid interest −31m TTM |
| 8769 | S100YKPM / `e0a9e47ec7c7b2ac86bd542d07d78c3147f6af042e8ed9f33328809482134541` | S100ZHCM / `b3565917cb6ed894146c5438efb1dfb2a68e9d3e5af5f9d1deeb5d92071bc132` | Tax net −156.618m, shared receipts +24.547m, paid interest −20.019m |
| 9534 | S100YGOL / `77879d1ac9a5b222fc125e175e669603f543f222f4ed7c49c69d1c79e70c6dfe` | S100ZEYP / `aca0ea1402f4f8a597863b88a32919fe6e4e047b940d055da6ee9c426042cb09` | FY split tax paid/refund versus H1 tax net; no same-concept tax TTM |
| 9537 | S100YIW6 / `2961417df383c49199697d8223336d2410bd22c86e2697dba197df728d67381d` | S100ZEJJ / `f65220d7eb6a4b0a6fba65be9866472e85d896b7e902b2314842ff59341ca920` | Tax paid −898.469m, shared receipts +195.549m; current interest nil, not zero |

Amounts are signed JPY millions (m). Exact qualified concept, reported pay/receive sign, period and role are retained. JGAAP shared interest/payment concepts do not assert one statement section or an additive cash adjustment.

### Completed post-period ordinary issue

S100ZI5K / 5252 (HY consolidated, submitted 2026-11-16 15:53 JST) retains 35 relevant exact source rows of the fixed type=5 native archive (354 decoded rows, original ZIP SHA256 `81e150a99a484f4e21cc59d10922092e1a29c04fab9a1e9264e0166bf0c75b67`, 21,698 bytes, received 2026-11-16T18:57:22.833294Z). The source itself reports 2026-09-30 ordinary 4,164,500, own shares 200+4 odd lots; 2026-11-16 reported ordinary 5,185,500; and completed third-party payment 2026-11-02 for 1,021,000 ordinary shares at 917 JPY, gross 936,257,000 JPY. The separate 35,000 shares sold by an existing shareholder are not newly issued shares. Fixture ZIPs are synthetic wrappers of the selected rows and have their own hashes; financial marker rows used in integration tests are synthetic. Neither the original ZIP digest nor the fixture states that 204 treasury shares were observed at the later date.

### ソフトウエア取得の別掲報告（8150の固定CSV原本）

2026-12-27固定世代の保存済みtype=5原本2件から、標準DEI・連結OCF・ソフトウエア取得支出の原値を抜粋。既存原本の読戻しのみで、provider再取得なし。

| docID / 対象 | 原CSV ZIP SHA256 | 原本の取得支出 (JPY) |
| --- | --- | --- |
| S100ZBKS / H1 (2026-09-30) | `f6099936fb42006b2b308056c0114ae74c22184a3b8b668a5c7eba6914d89838` | 当中間 −63,000,000 / 前中間 −105,000,000 |
| S100YCKF / FY (2026-03-31) | `24ecf297b40506bc2db946ac113a62e35cae13d2682085a61c6853b4738020ca` | 当期 −247,000,000 / 前期 −65,000,000 |

H1の原本受領は2026-11-07T03:39:38.041376Z。FYは旧archiveで受領時計なし（保管日2026-10-18）、時刻を補わない。試験用ZIPは抜粋の再packであり原本の受領そのものではない。識別DEIはfixtureで与え、原本hash・受領時計を試験ZIPに転用しない。一般無形の取得全額、FCF、選抜への追加算式は変更しない。

### 株式報酬費用の非現金調整（2903の固定CSV原本）

2026-12-27選択の固定原本（2026-12-27T18:47:34.146996Z）からtype=5原本2件の連結・期間・JPYを照合。標準科目は [金融庁2026年版タクソノミ勘定科目一覧](https://www.fsa.go.jp/search/20251111/1f_AccountList.xlsx) の `jppfs_cor:ShareBasedCompensationExpensesOpeCF`（項目名「株式報酬費用、営業活動によるキャッシュ・フロー」）。新規取得なし。

| docID / 提出日時（JST） | 原CSV ZIP SHA256 | 原本の当期 / 比較期 (JPY) |
| --- | --- | --- |
| S100YE21 / 2026-06-18 14:58 | `f66553271e64c6da5f4e86874e4e4eac78b717bca2553cde87a208db37e94e55` | `CurrentYearDuration` 78,000,000 / `Prior1YearDuration` 48,000,000 |
| S100ZCH2 / 2026-11-06 14:15 | `af5390729a64bd1770f4046f7332a7f4f51ada02d8bdd18023d04bef06061fff` | `InterimDuration` 43,000,000 / `Prior1InterimDuration` 34,000,000 |

FYの当期は2025-04-01～2026-03-31、比較期は2024-04-01～2025-03-31。H1は2026-04-01～2026-09-30、比較期は2025-04-01～2025-09-30。原本受領はH1が2026-11-07T03:26:18.075185Z、FYは旧archiveで受領時計なし（保管日2026-10-18）。正確な報告行をテストへ直接引用し、識別・期間は原本照合値、CFO・設備支出と試験用ZIPの受領時計は合成。非現金調整行を追加の実支出や希薄化と見なさず、算術TTM・FCFの値は変更しない。

### S100ZOUH（6877・OBARA GROUP）の完了自己株式処分

2026-12-21 09:00 JST提出の日本基準連結年次報告。固定Type5原ZIP SHA256 `eab1246a3b23b0648904ec16b3456b3d3ac3b13a96580cc7c066f4814650bef7`（91,101B、受領2026-12-21T18:16:16.402311Z）。`S100ZOUH.tsv`は19行の原本抜粋（CB noteの完成株式交付段落だけ）で、fixture ZIPは別ハッシュ。2026-12-09全額取得・消却、現金7,500百万円と普通株861,148株（自己株）の実交付、期末/提出日報告gross20,869,380、旧自己株6,455,393・当期間報告5,594,245、12/1～提出日の取得株数は未収録。現時点の自己株数は証明しない。`S100ZOUH-jq.json` は固定2026-11-13のJQ raw DiscNo20261113579560の68770一行（pack `978ed1c04dbf2b119a4bcbbb551546d2bf6d46bd3c01dc9288fdc5719a303897`、提出9/30報告期末の実数を保持）。別時点の後続自己株数は試験用合成対照。

- `research/S100ZQIG.xbrl`: 9658の2026-12-24臨時報告書（Type 180）原本から、同一のFilingDateInstant、必要なDEI、提出理由・主要株主異動のTextBlockを選んだ抜粋。原本Type 1 ZIPのSHA-256は `6b635ea4372117a39624bd7a2d006c1cee5b0041af183ecefad842357baad3b7`。表の議決権割合は旧名簿からの計算値であり、払込完了時の普通株式総数38,715,600株だけを観測する。テストでは一覧とZIPに合成envelopeを与え、原本のハッシュ・受領時刻を代用しない。
