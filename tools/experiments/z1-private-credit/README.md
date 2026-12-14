# FRB Z.1 私募融資の原本照合

市場の信用供給がどの貸し手で増減したかを、FRB自身の公表版から調べる。残高と取引フローを分け、同じ2026年4–6月期でも9月版と12月版で異なる値を再現する。12月版の総フローは同版内で91.1→104.5（10億ドル・季調年率）だが、9月版の105.7を接続すると増減の向きが逆になる。このデータは借り手ごとの満期表・借換成功率・実現損失ではない。12月の推計値には原資料が対象期より古いものもあるため、貸し手の交替を個社まで立証できない。

## ローカルで照合する

公式のHTMLを、取得時刻（UTC）とともに公表版ごとに保存してから実行する。CLIは原本を変更せず、2表が指定した同じ公表日のものと確認できたときだけ、照合用のJSONを標準出力に出す。SHA-256は入力のバイト列から計算する。出力の `referenceUrl` は資料の参照先であり、このファイルを実際に取得したURLではない。CLIは渡されたファイルの構造と日付の照合だけを行い、出所、取得時刻、または公表版全体の網羅を証明できない。取得者が実際の取得URLとUTC時刻を別に記録し、公表日やファイルの更新日時で補わない。

```sh
node tools/experiments/z1-private-credit/replay.mjs 2026-09-11 september-stock.htm september-flow.htm
node tools/experiments/z1-private-credit/replay.mjs 2026-12-10 december-stock.htm december-flow.htm
node --test tools/experiments/z1-private-credit/replay.test.mjs
```

- 9月11日版：[残高](https://www.federalreserve.gov/releases/z1/20260911/html/F4_4_s.htm)／[フロー](https://www.federalreserve.gov/releases/z1/20260911/html/F4_4_t.htm)。HTMLに単位がない場合の根拠は、同日の[FRB公表PDF](https://www.federalreserve.gov/releases/z1/20260911/z1.pdf)の表F4.4.s / F4.4.t。
- 12月10日版：[残高](https://www.federalreserve.gov/releases/z1/current/html/f4_4_s.htm)／[フロー](https://www.federalreserve.gov/releases/z1/current/html/f4_4_t.htm)。このURLは次版に切り替わるため、版の記載を必ず確かめる。切り替わったら当該版の公式アーカイブを確認する。
- 初回の取り込み対象は総計・BDC・プライベートデットファンドのみ。年次欄を四半期と混ぜず、欠測はゼロにしない。残高・フローはいずれも10億ドルだが、前者は期末残高、後者は季節調整済み年率。

このローカル照合は本番ストアに書き込まない。本番では、[運用手順](../../../jobs/OPERATIONS.md#frb-z1-private-credit)に従って公表版ごとの原本を既存の私有L1に手動取得・保存し、保存した原本を読み戻す。日次バッチ・スクリーニング・割安評価には接続しない。
