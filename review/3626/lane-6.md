# 6. 設計・開発・運用文書

[全体索引](README.md)。対象コミット `edf35912cc8fa49be819e0d6eaf1b1126514fb7c`。1行1ファイル。行内の `O/P/A/R/W:行` は機械検索の最初の結果であり、対応完了の根拠ではない。本文と関係を確認した行だけにチェックを付ける。

- [ ] `.agents/skills/investment-judgment/SKILL.md` | `d2e82981e4c04a89a6866aad63111be78fb43680` | P:8 | 要変更：標準の保存経路が opportunity であることを明記、旧Appを評価の前提から外す。
- [x] `.agents/skills/investment-judgment/agents/openai.yaml` | `cd12e0d8910280b25c904e7c983599b87293042c` | — | 維持：企業調査・銘柄評価・独立検証・売買提案の表示説明。どれを起動するかはSKILL本文で区別。
- [ ] `.agents/skills/ledger-record/SKILL.md` | `113cb43dc386a79deab1c90570e9b2304497d2c2` | — | 現行の入口・参照先・説明が一致するかを確認
- [x] `.agents/skills/ledger-record/agents/openai.yaml` | `f1b3472e58341a71d52f600153b277f16c24b2f8` | — | 維持：人間が報告した実取引の入力であると明記。企業評価を起動しない。
- [ ] `.agents/skills/market-context-assessment/SKILL.md` | `c1fdfce8e8a44e47c0ab81e3a5065f5057672076` | — | 現行の入口・参照先・説明が一致するかを確認
- [x] `.agents/skills/market-context-assessment/agents/openai.yaml` | `1daafad0b855186d4a5bf309f1e451b4302288db` | — | 維持：市場観測の明示依頼用 skill。implicit invocation は false。個社の評価を起動しない。
- [ ] `.env.sample` | `d3021b312bbec7c17facfa5671e2fd8de20ec598` | — | 現行の入口・参照先・説明が一致するかを確認
- [x] `.gitattributes` | `6313b56c57848efce05faa7aa7e901ccfc2886ea` | — | 維持：全テキストをLFに正規化するGit規則のみ。評価・公開の振る舞いとは無関係。
- [ ] `.github/dependabot.yml` | `3c894a7398b8898f87d770b274b2ef2f76d4faf9` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `.gitignore` | `0e16ff31132046a69c6268680aa9fde13ceedad5` | — | 現行の入口・参照先・説明が一致するかを確認
- [x] `.node-version` | `ce62013c39aed63f656bb7ae41bdd45d81163ffe` | — | 維持：Node 24.22.1のピン。今回のWeb機能にバージョン変更は不要。
- [ ] `.pre-commit-config.yaml` | `1215a63828b2b92a0eb840d17a17208f34edb334` | — | 現行の入口・参照先・説明が一致するかを確認
- [x] `.python-version` | `0104088a93f37ef69b3acfee50577590324a0769` | — | 維持：既存ランタイム3.14.4のピン。根拠・保存契約に変更なし。
- [x] `.worktreeinclude` | `4c49bd78f1d08f2bc09fa0bd8191ed38b7dce5e3` | — | 維持：開発用worktreeへのローカル .env 指定のみ。評価データや公開先を指定しない。
- [ ] `AGENTS.md` | `26cf541e78b98f09c745e2389f523f3eee97707e` | — | 全体点検の経路が『L3→人間報告→台帳→表示』の一本道。独立した銘柄評価と本人の報告を別に表す。
- [ ] `README.md` | `693819907d112be5e42d8ddb6cf3c366e1ba3f76` | O:12 | 要変更：共通評価の保存・表示より旧売買提案の入口が先に見える。開発入口を修正。
- [x] `SECURITY.md` | `40b3ed78737f6e423cdb3c87717ba28017de63e7` | — | 維持：値を載せずに秘密漏洩を報告し、Web認証・運用手順に委譲。変更不要。
- [ ] `docs/architecture.md` | `79c993fd6fe3f4baa9445809fdd1fa35d235c97e` | O:14,P:14,A:89,R:39 | 移行先の正本・市場別配信方法を実際のruntime決定後に更新。
- [ ] `docs/development.md` | `e3f126088aa04bdcffcbd9ebf4ecf44455dd3b8a` | P:60 | 現行の入口・参照先・説明が一致するかを確認
- [ ] `docs/doctrine.md` | `3f55fbb7272be6924e53decef27dc9b7c4143942` | P:30 | 現行の入口・参照先・説明が一致するかを確認
- [ ] `docs/reference/model-observations.md` | `6cff26d44f8447c234616f7e900cc468dd76aec6` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `docs/reference/screening-runtime.md` | `dfeaadd57b88248bead94b8c2cecddb67793ea4c` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `docs/reference/stock-assessment.md` | `bc0650110c861002b4d8178bc01023268836371b` | P:3,R:111 | 要変更：通常評価と旧App固有の記録を区別し、共通保存へ誘導する。
- [ ] `docs/reference/trade-proposal.md` | `c6207156d9e9c0ee6ffc6f9a488e37c2f58cd5e9` | P:3,A:90,R:61 | 現行の入口・参照先・説明が一致するかを確認
- [ ] `docs/reference/us-research-mvp.md` | `81c674310fdb7f2f55bcae8de00338fb1c31f8cb` | P:101 | 要変更：USD評価を全て旧Appの売買提案に結びつける冒頭を修正。
- [ ] `jobs/OPERATIONS.md` | `aeab92b1317fe39762325da8b3337b38699ef340` | O:196,P:220,A:235,W:211 | 変更提案63cdbbd7（移行・全ID照合・復旧）。release runtimeの最終実装と再照合。
- [ ] `pyproject.toml` | `8508bb022bb30cb14a0adc5305c79a9d6b67f634` | O:260,P:298,R:335 | 現行の入口・参照先・説明が一致するかを確認
- [ ] `tests/fixtures/edinet/README.md` | `4e11dad4e0ef27796e024aac7fd8105d6f7bb08e` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `tools/__init__.py` | `d1fa5bcf004ed7c3a7c05242879e7649608dd236` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `tools/pmi_manifest.py` | `03e0ddebc08726413787d993c35e969d7d83b9a4` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `tools/setup-dev.sh` | `c0d53835f1a42673ddeb4d9c37aff2b0161e22f4` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `uv.lock` | `82af97e8da2cfd8a1bb7266035ead2ebbe265c73` | — | 現行の入口・参照先・説明が一致するかを確認
- [ ] `web/README.md` | `4d28d0aa32b9186f4dfe648c7fdc2d28954ccdea` | O:9,P:12,W:9 | 評価優先の導線と未公開／0件の表示を実装・本番結果と突合。
- [x] `web/frontend/brand/README.md` | `50abdc1d76ec10469471227e8434f68ff00c58fb` | — | 維持：アイコン原本と配色の規約。配分色は独立した保有表示のためで、企業評価の入力ではない。
