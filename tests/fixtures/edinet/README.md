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

**抜粋の外で何を確認したか（金額は百万円）：**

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
