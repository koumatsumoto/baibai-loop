# 6. 設計・開発・運用文書

[全体索引](README.md)。対象コミット `d95ba82baf3963f864a9d3b1f6ed64605904b8ed`。1行1ファイル。行内の `O/P/A/R/W:行` は機械検索の最初の結果であり、対応完了の根拠ではない。本文と関係を確認した行だけにチェックを付ける。

## いま先に確認する：利用者入口・データ正本・切替対象（1）

- [ ] `web/README.md` | `4d28d0aa32b9186f4dfe648c7fdc2d28954ccdea` | O:9,P:12,W:9 | 変更済み・統合待ち：ホームがJP評価→US切替、資産は/portfolio、過去の提案は別。実ルートとの対応を確認。 根拠：Git blob内容と参照関係を確認。Web作業 3d11d069 のblob 98edeb72d9ae。最終HEADで再照合。

## 関連実装・運用・参照箇所（0）

該当なし。

## 回帰・周辺資材（0）

該当なし。

## 確認済み：個別の根拠は各行（33）

- [x] `.agents/skills/investment-judgment/agents/openai.yaml` | `cd12e0d8910280b25c904e7c983599b87293042c` | — | 維持：企業調査・銘柄評価・独立検証・売買提案の表示説明。どれを起動するかはSKILL本文で区別。
- [x] `.agents/skills/investment-judgment/SKILL.md` | `1cf154ebc597182f80d17119d1b0986bdbdf27d4` | O:10,P:8,A:10,R:8 | 変更：通常評価用 opportunity と、旧App・正式提案の違いを明記。 #3631をmainへ統合、変更先本文と14リンクを照合。公式CI 48329303568。
- [x] `.agents/skills/ledger-record/agents/openai.yaml` | `f1b3472e58341a71d52f600153b277f16c24b2f8` | — | 維持：人間が報告した実取引の入力であると明記。企業評価を起動しない。
- [x] `.agents/skills/ledger-record/SKILL.md` | `113cb43dc386a79deab1c90570e9b2304497d2c2` | — | 維持：本人が報告した取引をdraft→確認→台帳に記録する。銘柄評価で取引を生成しない。『確認と反映』の手順を確認。
- [x] `.agents/skills/market-context-assessment/agents/openai.yaml` | `1daafad0b855186d4a5bf309f1e451b4302288db` | — | 維持：市場観測の明示依頼用 skill。implicit invocation は false。個社の評価を起動しない。
- [x] `.agents/skills/market-context-assessment/SKILL.md` | `c1fdfce8e8a44e47c0ab81e3a5065f5057672076` | — | 維持：GIは観測期間・反対の見方・個社への含意を記録する別の作業。保存済み市場判断を汎用の取引ゲートにしない。
- [x] `.env.sample` | `d3021b312bbec7c17facfa5671e2fd8de20ec598` | — | 維持：接続情報の変数名のみのサンプル。現行R2/閲覧用認証の範囲で運用し、この変更で新規credential種別は増やさない（cloud-opportunities.ymlの契約）。秘密値は台帳へ記録しない。
- [x] `.gitattributes` | `6313b56c57848efce05faa7aa7e901ccfc2886ea` | — | 維持：全テキストをLFに正規化するGit規則のみ。評価・公開の振る舞いとは無関係。
- [x] `.github/dependabot.yml` | `3c894a7398b8898f87d770b274b2ef2f76d4faf9` | — | 維持：依存更新のスケジュールのみを所管する。opportunitiesに新しい依存を導入しない。参照先：uv.lock/Web package lock。
- [x] `.gitignore` | `0e16ff31132046a69c6268680aa9fde13ceedad5` | — | 維持：実.env、R2 staging、一時転送、ローカルキャッシュが追跡対象外。公開済み銘柄評価の正本ではない。
- [x] `.node-version` | `ce62013c39aed63f656bb7ae41bdd45d81163ffe` | — | 維持：Node 24.22.1のピン。今回のWeb機能にバージョン変更は不要。
- [x] `.pre-commit-config.yaml` | `1215a63828b2b92a0eb840d17a17208f34edb334` | — | 維持：コード品質のローカルフック。評価の入力・生成・表示を切替えない。
- [x] `.python-version` | `0104088a93f37ef69b3acfee50577590324a0769` | — | 維持：既存ランタイム3.14.4のピン。根拠・保存契約に変更なし。
- [x] `.worktreeinclude` | `4c49bd78f1d08f2bc09fa0bd8191ed38b7dce5e3` | — | 維持：開発用worktreeへのローカル .env 指定のみ。評価データや公開先を指定しない。
- [x] `AGENTS.md` | `53ed5d9a96d3241f9fc5b50c9300102299096906` | A:5,R:17 | 変更：通常評価→読戻しと人間報告→台帳を分離。 #3631をmainへ統合、変更先本文と14リンクを照合。公式CI 48329303568。
- [x] `docs/architecture.md` | `0edab702f71dbf47f20e9c1ae493d86ada143b5d` | O:14 | 変更：通常評価のローカルSQLiteは作業用、市場別の非公開currentが本番正本。指定版から配信し、旧正式提案・台帳とは独立。#3633 CI 48330790215、18 Markdown 487リンク照合。
- [x] `docs/development.md` | `e3f126088aa04bdcffcbd9ebf4ecf44455dd3b8a` | P:60 | 維持：本番鍵なしの開発セットアップ、CI・実接続の区別、データを取り直さないCLI確認。評価の運用はjobs/OPERATIONSへ。
- [x] `docs/doctrine.md` | `3f55fbb7272be6924e53decef27dc9b7c4143942` | P:30 | 維持：割引、条件付き損益、重み付き期待値、勝率・ポートフォリオを分離。『根拠と見積り』『投資と人間の役割』を照合。
- [x] `docs/reference/model-observations.md` | `6cff26d44f8447c234616f7e900cc468dd76aec6` | — | 維持：日米の日足（分析用調整価格と取得できる株式の無調整価格）、時点、欠測を区別。評価価格の代用を認めない。
- [x] `docs/reference/screening-runtime.md` | `dfeaadd57b88248bead94b8c2cecddb67793ea4c` | — | 維持：固定Generationの探索索引、未発行と0候補、指定銘柄と観測・調査の区別。評価に含むべき銘柄を絞り込まない。
- [x] `docs/reference/stock-assessment.md` | `0db1fb8592d7d25f461311f8232340ebf6ccc615` | O:3,P:3,A:133,R:33 | 変更：企業調査のどの部分を共通評価に用いるかを明記。 #3631をmainへ統合、変更先本文と14リンクを照合。公式CI 48329303568。
- [x] `docs/reference/trade-proposal.md` | `c6207156d9e9c0ee6ffc6f9a488e37c2f58cd5e9` | P:3,A:90,R:61 | 維持：同じ元手をどう使うかを問う日本株の明示依頼向け機能。標準の銘柄評価とは別で発注・約定しない。
- [x] `docs/reference/us-research-mvp.md` | `b6fa67f4e0c180cda419849853db21ed5c85bf2d` | O:3,P:1,A:102,R:7 | 変更：USD建て通常評価と旧Appの調査・正式提案を区別。 #3631をmainへ統合、変更先本文と14リンクを照合。公式CI 48329303568。
- [x] `jobs/OPERATIONS.md` | `74a273ea036092eccdf94a264b181e0568807821` | O:11,P:289,A:184,R:9,W:216 | 変更：市場別非公開正本→公開→認証済み両市場全ID／明細照合、途中失敗の再実行と入口のみの切戻し（217–228行）、個人台帳は書き換えない。#3630の対応するworkflow/CLIを照合、本番受入とは別。
- [x] `pyproject.toml` | `8508bb022bb30cb14a0adc5305c79a9d6b67f634` | O:260,P:298,R:335 | 維持：import-linterの opportunity assessments do not depend on trade proposals or personal accounts が旧投資判断・portfolioへの依存を禁止。#3628公式CI。
- [x] `README.md` | `1f37c636b7a571fc2d1b82ad15dbcba31055f0dd` | O:10,A:13,R:10 | 変更：通常の評価導線を正式提案とは別に案内。 #3631をmainへ統合、変更先本文と14リンクを照合。公式CI 48329303568。
- [x] `SECURITY.md` | `40b3ed78737f6e423cdb3c87717ba28017de63e7` | — | 維持：値を載せずに秘密漏洩を報告し、Web認証・運用手順に委譲。変更不要。
- [x] `tests/fixtures/edinet/README.md` | `4e11dad4e0ef27796e024aac7fd8105d6f7bb08e` | — | 維持：EDINET原本の例・取得出典とハッシュを記録。fixtureの検証は本番受入と異なると明記。
- [x] `tools/__init__.py` | `d1fa5bcf004ed7c3a7c05242879e7649608dd236` | — | 維持：開発ツールのpackage宣言。production packages must not import itの明示あり。
- [x] `tools/pmi_manifest.py` | `03e0ddebc08726413787d993c35e969d7d83b9a4` | — | 維持：PMIリリースの同定・抽出と任意のmanifest更新を行うオペレータ用。L2の本番読取経路ではなく個別銘柄は書かない。
- [x] `tools/setup-dev.sh` | `c0d53835f1a42673ddeb4d9c37aff2b0161e22f4` | — | 維持：既存ツールのバージョンをpinして環境を準備する開発セットアップ。実運用データ・認証は不要。
- [x] `uv.lock` | `82af97e8da2cfd8a1bb7266035ead2ebbe265c73` | — | 維持：uv環境と既存パッケージの解決結果。#3628でruntime依存追加・バージョン変更なし。開発セットアップが使用。
- [x] `web/frontend/brand/README.md` | `50abdc1d76ec10469471227e8434f68ff00c58fb` | — | 維持：ブランドアセットの作成・用途。市場/資産導線やAPI契約を規定しない。 根拠：Git blob内容と参照関係を確認（Web独立作業 3d11d069、対象blob一致）。
