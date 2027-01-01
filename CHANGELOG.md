# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Optional `miniflux.max_summary_failures` cap for RSS entries that repeatedly produce invalid summaries. Disabled by default.

## [2.9.1] - 2026-11-15

### Changed
- Docker Compose の `web` を News-Viewer v1.8.2 に更新した（ホーム画面に追加した iOS の Web アプリで、
  上端のぼかし対策が効いていなかった問題の修正）

## [2.9.0] - 2026-11-13

### Added
- Google Cloud 構成に、AI エージェント専用の Cloud Run サービス `news-agent` を追加した。Viewer と同じイメージを
  IAP なしで動かし、`/mcp` と `/api/v1` だけを固定キー（Secret Manager の `news-api-key`）で守って公開する。
  Meta Muse などのリモート MCP クライアントから `Authorization: Bearer <キー>` で記事を検索できる（意味検索は
  検索語ごとに embedding の従量課金が発生する）。`agent_domain` で独自ドメインも付けられる。
  既定では作らず、`agent_enabled = true` で有効にする。**`viewer_image` を News-Viewer v1.8.1 以降にし、
  `news-api-key` に値を入れてから有効にする**（古いイメージでは画面ごと認証なしで公開される）
  （手順は `infra/DEPLOYMENT.md` の「エージェント専用サービス（news-agent）」）
- Docker Compose の `web` に `NEWS_API_KEY` を渡すようにした。`.env` に32文字以上のキーを設定すると
  Viewer の読み取り API（`/api/v1`）が有効になる（未設定なら従来どおり無効）

### Changed
- Docker Compose の `web` を News-Viewer v1.8.1 に更新した（v1.6.0: 同じタイムスタンプのバッチがページ送りで抜ける問題の修正、iOS PWA の上端のぼかし対策、Next.js などの脆弱性の修正。v1.7.0: 読み取り API `/api/v1`。v1.8.x: MCP エンドポイント `/mcp` とエージェント専用モード `NEWS_AGENT_ONLY`）

## [2.8.0] - 2026-11-08

### Security
- POP3 SSL の証明書・ホスト名を検証するようにした（以前は検証していなかった）。**自己署名証明書や
  IP アドレス指定などで証明書が合わないメールサーバーは、この版から取得に失敗する**。信頼ストアに
  CA を入れるか、証明書と一致するホスト名を `EMAIL_HOST` に指定する。あわせて SSL / 非SSL とも
  接続・ソケット操作に30秒のタイムアウトを設定し、認証失敗時のソケットも閉じる

### Fixed
- POP3 の削除失敗で残った処理済みメールを、本文を再取得せず次回以降に削除再試行する（新着0件でも実行、dry-run は削除しない）。
  **`email.delete_after_processing: true` のときは、処理済みとして記録済みでサーバーに残っているメールがすべて削除対象になる**（あとからこの設定を有効にした場合、それ以前の処理済みメールも消える）
- Discord の HTTP エラーを成功扱いせず異常終了し、SQLite / Firestore の永続 outbox から次回配信を再開する。投稿済みの進捗と生成時の内容を保持して再要約を避ける（応答喪失時の重複はあり得る）
- SQLite などの保存例外でメールの再試行回数が消費され、未保存のまま処理済み・削除になる問題を修正。保存後の出力例外でも保存済みの結果を保持する
- 記事を1件も保存できなかった実行では Discord に投稿しない（次回、保存とあわせて投稿する）
- Discord の投稿データを outbox 用に準備できないとき（512 KiB 超や embed の組み立て失敗）も記事は保存し、再送なしの直接投稿を試みる
- 異常終了のログに原因を添える（HTTP クライアント由来の例外は種類と HTTP ステータスだけ）
- 全取得ソースの失敗を「新着なし」の正常終了と区別し、異常終了する。正常な0件取得と部分成功は維持し、POP3 の途中切断までに取得した記事も処理する
- Keep SQLite dry runs read-only: do not create the source database or apply schema migrations unless DB output is explicitly requested.

## [2.7.1] - 2026-11-08

### Changed
- `docker compose up` は GHCR の公開イメージ（`news-summarizer:2.7.1` / `news-viewer:1.5.3`）を pull
  するようになり、初回のビルドが不要になった。手元のコードで動かすときは `--build` を付ける。
  `NEWS_SUMMARIZER_IMAGE` / `NEWS_VIEWER_IMAGE` で版を差し替えられる
- GHCR 公開ワークフローは再ビルドせず、検査したイメージそのものをステージングパッケージ経由で公開する
- PR の CI がステージングパッケージに push した版は、照合が終わったら自動で削除する

### Security
- Discord の webhook の URL（それだけで投稿できる）がログに出ないようにした。httpx / httpcore の
  リクエストのログは、`logging.level` に関係なく WARNING 以上しか出さない。そのため、LLM や
  Miniflux への `HTTP Request: ...` の行も出なくなる。Discord への投稿に失敗したときは、
  HTTP のステータスか例外の種類だけを出す。以前の版で出したログには URL が残っているので、
  ログを人に渡したことがあれば webhook を作り直す

## [2.7.0] - 2026-11-01

### Added

- 試しやすさの改善（clone → `.env` を数行直す → `docker compose up -d`）:
  - README 冒頭に「クイックスタート」を追加。Google Cloud 構成の説明は「本格運用」に移した
  - Viewer は Compose が URL（`News-Viewer` の `v1.5.3` タグ）から直接ビルドする。兄弟 clone は不要
    （`NEWS_VIEWER_CONTEXT` で手元のディレクトリに差し替え可）
  - 同梱 Miniflux を `docker-compose.override.yml` に分離（`COMPOSE_FILE` 未設定なら Compose が
    自動で読むので、既定は同梱構成）。既存の Miniflux に接続するときは `.env` に
    `COMPOSE_FILE=docker-compose.yml` と `MINIFLUX_BASE_URL` / `MINIFLUX_API_KEY` を書く。
    Miniflux イメージは `2.3.4` に固定
  - 同梱 Miniflux の初回起動時に `docker/feeds.opml` のスターターフィード5件を取り込む
    （フィードが 0 件のときだけ。`MINIFLUX_IMPORT_STARTER_FEEDS` で制御。既存 Miniflux では既定オフ）
  - `.env.example` に LLM のプリセット（ホストの Ollama / OpenRouter / OpenAI 互換）と
    `LLM_STRUCTURED_OUTPUT=false` の使いどころを追記
  - お試し向けの既定値: `MAX_ARTICLES_PER_RUN=20`、`MINIFLUX_FETCH_LIMIT=25`、実行間隔 3 時間
  - 実行をスキップした周回は通常の間隔（3 時間）を待たずに再試行する（ロック競合は最大 60 秒、API キー未取得は
    最大 5 分、スターターフィードの最初の記事待ちは最大 2 分）。`--dry-run` / `--help` ではスターターフィードを取り込まない。既存 Miniflux 接続で
    `MINIFLUX_BASE_URL` が未設定なら異常終了する
- Docker Compose によるセルフホスト構成（`docker-compose.yml` / `.env.example`）。
  PostgreSQL + Miniflux + `summarizer`（定期実行）+ `summarizer-once`（手動, `manual` プロファイル）
  + `web`（News-Viewer、SQLite を共有 volume 経由で参照）を `docker compose up` で起動できる
- `docker/entrypoint.sh`（`run-once` / `run-loop`、SIGTERM/SIGINT の転送）と
  `docker/provision_miniflux_key.py`（管理者アカウントから Miniflux API キーを自動発行）。
  Dockerfile の `ENTRYPOINT` / `CMD`（既定 `run-once`）を変更した。Cloud Run Job は
  `config.yaml` が無い従来どおり環境変数で動作する
- 安定版タグ（`vX.Y.Z`）の push で GitHub Actions が `ghcr.io/shinkolab/news-summarizer` へ
  multi-arch イメージを公開する。gitleaks（全履歴）・Trivy・禁止ファイル検査を通過した場合のみ。
  Cloud Build の流れとは別の配布経路

### Changed

- **アップグレード時の注意（PR #48 のスタックを使っていた場合）**: リポジトリを更新して
  `docker compose up -d` するだけで、同梱 Miniflux のまま動く（`.env` の変更は不要）。
  既存の volume はそのまま使われる。Miniflux は `latest` から `2.3.4` 固定になったので、
  新しい版で作った volume を使い回すときは `.env` の `MINIFLUX_IMAGE` に同じ版を指定すること。
  `NEWS_SUMMARIZER_SOURCE` の既定が `rss` から `all` に、取り込み量の既定が 20/25 件、
  実行間隔が 3 時間になった（`.env` に明示していればそちらが優先）
- Compose の `NEWS_SUMMARIZER_SOURCE` の既定を `rss` から `all` に変更した（`EMAIL_*` を渡しても
  メールが黙って無視されていた）。`all` でメール未設定の場合、`pipeline.fetch_articles()` は
  スタックトレースつきの ERROR ではなく WARNING でスキップする（`--source email` で未設定なら従来どおりエラー）
- `llm.structured_output: false`（プレーンテキスト JSON フォールバック）のプロンプトで、
  生の JSON Schema ではなく具体的な JSON の例を示す。小型ローカルモデルがスキーマ断片を
  そのまま返す問題への対処

### Fixed

- SQLite 構成で `summarizer`（run-loop）と `summarizer-once` が同時に走ると二重に要約・投稿して
  いた。`docker/with_lock.py` で `main.py` をロックファイル経由で直列化する（`summarizer-once` は
  待機、定期実行は周回をスキップ）
- コンテナ起動時に SQLite のスキーマを作成する。最初の実行が終わる前の Viewer がエラー／空表示になる問題
- Discord の webhook が未設定でも「Discordへの送信が完了しました。」とログに出ていた

## [2.6.1] - 2026-10-19

### Fixed

- 処理対象の記事があるのに要約が1件も成功しなかった実行、または DB に1件も保存できなかった
  実行を終了コード 1 で異常終了させる。従来は記事ごとのエラー分離により正常終了し、
  API キー失効のような全件障害でも Cloud Run Job が「成功」扱いになっていた
- 上記の全件失敗をメールの試行回数（`email.max_fetch_attempts`）に数えない。
  障害が続くだけでメールが打ち切られるのを防ぐ

## [2.6.0] - 2026-10-19

### Added

- `miniflux.strip_html`（既定 `true`、環境変数 `MINIFLUX_STRIP_HTML` /
  Terraform 変数 `miniflux_strip_html`）で Miniflux 記事本文の HTML をテキスト化してから
  LLM に渡す。実測で記事あたり入力トークンが約 5,200 → 約 980（約 81% 減）。
  `false` で従来どおり HTML のまま渡す

## [2.5.0] - 2026-09-20

### Added

- `scripts/backfill_embedding_vectors.py` — 保存済み `articleSummaries.embedding` を
  素の配列から Firestore の `Vector` 型へ変換する一度きりのスクリプト。再 embedding は
  行わないので embedding API のコストは発生しない。冪等（変換済みはスキップ）で、
  `--dry-run` / `--limit` / `--start-after` を持つ
- Firestore のベクトル（KNN）インデックス3本を Terraform に追加
  （`embedding` 単体、`category` + `embedding`、`keywords` + `batch_id`）。
  Viewer のセマンティック検索が使う。既存の
  `google_firestore_field.article_summary_embedding`（自動の単一フィールド索引の除外）は
  別物なので**そのまま残す**
- Terraform 変数 `embedding_dimension`（既定 `1536`、1〜2048 の validation 付き）
- Viewer の Cloud Run サービスに `EMBEDDING_BASE_URL` / `LLM_EMBEDDING_MODEL` /
  `EMBEDDING_DIMENSION` / `EMBEDDING_API_KEY` を注入し、`news-embedding-api-key` への
  `secretAccessor` を付与。Job と同じ Terraform 変数から注入するので、
  モデル名の定義元は1か所のまま

### Changed

- **Firestore の `embedding` を `Vector` 型で保存するようになった。** Firestore の
  ベクトル検索（`findNearest`）は `VectorValue` 型のフィールドしか対象にせず、
  素の `array<double>` は**エラーも警告も出さずに結果から除外される**。
  既存データは `scripts/backfill_embedding_vectors.py` で変換すること。
  SQLite バックエンドは従来どおり JSON 文字列で影響なし
- `estimate_document_size()` に `Vector` の分岐を追加。`Vector` は `list` ではなく
  `collections.abc.Sequence` のサブクラスなので、分岐が無いと `str(value)` 経路へ落ち、
  1536要素ぶんの repr を毎回組み立てたうえコミットの分割サイズが浮動小数点の
  桁数次第でぶれる

### Fixed

- ベクトルインデックスが `terraform apply` のたびに destroy → create されていた問題。
  Firestore はベクトルフィールドの**直前**に `__name__ ASCENDING` を自動挿入して返すため、
  設定に書いていないと state と食い違い、差分が収束しない。適用のたびに索引が作り直され、
  その間 `findNearest` が失敗して Viewer の検索がキーワード一致へ縮退する
- バックフィルの進捗が出力されなかった問題。`print()` はパイプやファイルへ向けると
  ブロックバッファリングされるため、本番規模（8451件・20分以上）では終わるまで1行も
  出ず、動いているのか固まっているのか判別できなかった

### Migration

**このバージョンへ上げたら `scripts/backfill_embedding_vectors.py` を一度流すこと。**
既存の `articleSummaries.embedding` は素の `array<double>` のままで、Firestore の
ベクトル検索から**エラーも警告も出さずに除外される**。再 embedding はしないので
embedding API のコストは発生しない。手順は `infra/DEPLOYMENT.md` を参照。

## [2.4.0] - 2026-08-13

### Added

- Miniflux から1回に取得する未読件数の設定 `miniflux.fetch_limit`（既定 `100`、
  上限 `1000` = Miniflux 側の `MaxEntryLimit`。環境変数 `MINIFLUX_FETCH_LIMIT` /
  Terraform 変数 `miniflux_fetch_limit`）。`MinifluxFetcher.fetch()` はこれを
  `/v1/entries` の `limit` として送る
- `MinifluxFetcher.fetch()` が Miniflux レスポンスの `total`（未読の全件数）を
  INFO ログに出すようになった。取得件数が `limit` に張り付いているとき、
  残りが何件あるのかを実行ログから追えるようにするため

### Changed

- `MAX_ARTICLES_PER_RUN` が `infra/main.tf` にハードコードされていたのをやめ、
  Terraform 変数 `max_articles_per_run`（既定 `100`）にした。`config.py` 側の
  `Field(ge=1, le=200)` と Miniflux の `MaxEntryLimit` に対応する validation を
  両変数に付けてあるので、範囲外の値は `terraform apply` の時点で弾かれる
- `MinifluxFetcher.fetch()` が取得順に `order=published_at` / `direction=asc` を
  明示するようになった。値は Miniflux の既定と同じだが、サーバ既定に委ねたままだと
  バージョン差で新しい順に変わりうる。未読が `fetch_limit` を超えて滞留したとき、
  古い順でないと古い記事が永久に取り残される
- Miniflux 取得のタイムアウトを 10秒 → 60秒 にした。レスポンスに本文フルHTMLが
  含まれるため件数に比例して重くなり、100件で実測3秒。`fetch_limit` を
  引き上げると10秒では頭打ちする

### Fixed

- `summarizer.max_articles_per_run` を引き上げても処理件数が増えなかった問題。
  Miniflux の `/v1/entries` は `limit` を指定しないとサーバ既定の100件で
  打ち切るため、フェッチャーが `limit` を送っていない状態では入力が常に100件を
  下回り、`max_articles_per_run` の上限判定が一度も発動していなかった
  （＝天井が2枚重なり、下の1枚だけが効いていた）。実際に未読が492件滞留していても
  1回の処理は87〜100件で頭打ちになっていた

> このリリースにはサマライザのコード変更が含まれるため、イメージの再ビルドと
> `summarizer_image` の更新が必要。件数を増やす場合は `terraform.tfvars` の
> `max_articles_per_run` と `miniflux_fetch_limit` を**セットで**設定すること
> （詳細は `infra/DEPLOYMENT.md`「1回に処理する記事数を変更する」）。

## [2.3.0] - 2026-08-11

### Added

- Viewer のカテゴリ表示順の定義元を `categories.yaml` に一本化した。`infra/main.tf` が
  同ファイルを `yamldecode` して `local.category_order` を作り、Viewer の Cloud Run
  サービスへ `CATEGORY_ORDER`（カンマ区切り）として注入する。Viewer 側はこれを
  順位表として使うだけでカテゴリ名を持たず、未設定時は名前順へ縮退する。
  Viewer はこれまで `categories.yaml` を参照しておらず、表示順が
  `localeCompare(ja)` の副産物（カタカナ始まりのカテゴリが先頭付近に来る）に
  なっていて、定義順で生成されるダイジェスト本文と食い違っていた。
  `categories.yaml` の並べ替えを Viewer に反映するには `terraform apply` が必要になるが、
  分類定義の変更は元々サマライザのイメージ再ビルドを伴うため運用サイクルは変わらない
- 処理が終わったメールをPOP3サーバから削除するオプション `email.delete_after_processing`
  （既定 `false`、環境変数 `EMAIL_DELETE_AFTER_PROCESSING` / Terraform 変数
  `email_delete_after_processing`）。削除するのは「DB保存に成功したメール」と
  「`max_fetch_attempts` に達して打ち切ったメール」の2種類だけで、今回失敗しただけの
  メールはサーバに残す（既存のリトライ機構をそのまま働かせるため）。
  POP3のメッセージ番号はセッションごとに振り直されるため、`EmailFetcher.delete_messages()`
  は保存後に別セッションを張って `UIDL` を取り直してから `DELE` する。`DELE` は
  `QUIT` で初めて確定するので、途中で失敗した場合は `QUIT` せずソケットを閉じ、
  1通も消さずに次回の実行へ委ねる。`--dry-run` では `--output db` を付けた場合でも
  常にスキップする。既定のままなら従来どおりメールは削除されない

### Fixed

- `EmailFetcher.fetch()` が例外で抜けたときにPOP3セッションを `QUIT` せず
  ソケットを放置していた問題。終了処理を `finally` に移した

> このリリースにはサマライザのコード変更が含まれるため、イメージの再ビルドと
> `summarizer_image` の更新が必要。

## [2.2.0] - 2026-08-11

### Added

- 同一URLの重複記事の排除。`urls.py` の `normalize_url()` / `url_key()` で記事URLを
  正規化し、`db.is_url_processed()`（SQLite は `article_summaries.url_key` 列、
  Firestore は `articleUrls` コレクションのドキュメントID）で照合する。
  正規化は scheme/host の小文字化・`www.` 除去・fragment/末尾スラッシュ除去に加え、
  既知のトラッキングパラメータ（`utm_*`, `at_*`, `fbclid` 等）のみを落とす。
  クエリを丸ごと捨てると `?id=123` 型の別記事が同一キーに潰れるため。
  `articleUrls` の書き込みは記事サマリと同一チャンクでコミットするので、
  保存に失敗した記事のURLだけが処理済みとして残ることはない
- `pipeline.unify_group_categories()`。同一クラスタ内のカテゴリを多数決で揃える
  （同数時は最も古い記事のカテゴリを採用し、実行ごとに結果が揺れないようにする）
- `feed_title` の永続化。Viewer が類似記事を束ねたカードのソース名として使う

### Fixed

- 取得ソースの違う同じ記事が別レコードとして保存されていた問題。重複排除キーが
  `(source_type, source_id)` = Miniflux の entry ID のみだったため、複数フィードを
  購読していると同じ記事が別 entry ID で降ってきて素通りしていた。本番 Firestore の
  直近6バッチ250件で同一URLが12組、うち9組はバッチ跨ぎ。グルーピングは1回の実行内でしか
  クラスタリングしないため検出できなかった。`filter_new_articles()` が entry ID とURLの
  2段階で判定し、除外した RSS エントリは既存の `mark_as_read` 経路に乗せて既読化する
  （既読化しないと重複エントリが毎回 Miniflux から降ってくる）
- 同じニュースがカテゴリ違いで2箇所に分かれる問題。ダイジェストも Viewer も
  「カテゴリ → グループ」で階層化するため、要約LLMが同じニュースに違うカテゴリを付けると
  クラスタが割れていた（実データで「北日本東日本の大雨警戒」が 社会 と 環境 に分断）

### Changed

- `scripts/migrate_sqlite_to_firestore.py` の1バッチあたりの移行上限を 400 → 200 件に変更。
  1記事あたりの書き込みが `articleSummaries` + `articleUrls` の2件になったため、
  Firestore の 500 writes/commit に収める

## [2.1.0] - 2026-08-09

### Added

- `email.max_fetch_attempts`（環境変数 `EMAIL_MAX_FETCH_ATTEMPTS`、既定 `3`）。
  取得できるが保存に至らないメールを、この回数に達した時点で処理済みとして打ち切る

### Fixed

- Firestore の `save_batch()` が全件を1トランザクションでコミットしており、
  失敗すると要約・グルーピング・ダイジェストの LLM 呼び出しが丸ごと無駄になっていた問題。
  書き込み件数（`_MAX_BATCH_WRITES` = 450）と推定サイズ（`_MAX_CHUNK_BYTES` = 1 MiB）の
  両方で複数コミットに分割し、途中のチャンクが失敗しても例外を投げずに続行する。
  バッチドキュメントは最後にコミットし、`status` は部分保存なら `"partial"`、
  `total_articles` は実際に保存できた件数になる。
  両バックエンドの `save_batch()` は保存できた記事を示す `SaveResult` を返すようになり、
  既読化・メールの処理済みマークは実際に永続化された記事だけを対象とする
- 取得したが保存しなかった記事を取得元から外す経路が無く、取得コストが単調増加していた問題。
  RSS は `is_article_processed()` で除外した記事を（早期 return より前に）Miniflux で
  既読化するようになり、「DB保存済みだが未読」の滞留が解消する。
  メールは `email_attempts` / `emailAttempts` で試行回数を数え、
  `email.max_fetch_attempts` に達したものを処理済みとして打ち切る
- `summarizer.max_articles_per_run` の枠を RSS が使い切り、メールが永久に処理されない
  ことがあった問題。`select_articles()` がソース種別ごとにラウンドロビンで枠を配分する
- 記事数が増えると Firestore への一括保存が
  `400 Transaction too big` で失敗していた問題（80記事で発生）。
  `embedding`（1536要素の配列）の各要素が Firestore に自動インデックスされ、
  1ドキュメントあたり約1536のインデックスエントリがトランザクションサイズに
  算入されていた。ドキュメント本体は80件でも 1.37 MiB しかなく、超過分はすべて
  インデックス書き込み。`infra/main.tf` の `google_firestore_field` で
  `embedding` をインデックス対象から除外して解消。
  類似記事の統合はアプリ側でコサイン類似度を計算しており Firestore の
  インデックスは使わないため機能影響はなく、ベクトルデータも保持される。
  **インフラのみの変更で、コード変更・イメージ再ビルドは不要**（`terraform apply` で反映）

## [2.0.1] - 2026-08-09

### Fixed

- `summarizer.individual_max_length` と
  `summarizer.steps.grouper.similarity_threshold` に環境変数マッピングが無く、
  Cloud Run だけがコード既定値（それぞれ 200 / 0.85）で動作していた問題。
  ローカルで調整した値（500 / 0.7）が本番に届かず、個別要約が短いまま
  カテゴリ別ダイジェストの入力になっていた。
  `SUMMARIZER_INDIVIDUAL_MAX_LENGTH` / `GROUPER_SIMILARITY_THRESHOLD` を追加し、
  Terraform 変数 `summarizer_individual_max_length` /
  `grouper_similarity_threshold` から設定できるようにする

## [2.0.0] - 2026-08-09

Google Cloud（Cloud Run Job + Firestore）での実行に対応し、カテゴリ分類を
`categories.yaml` に一本化、ダイジェストを散文形式へ刷新したメジャーリリース。

### Breaking

既存の設定はそのままでは動作しない。アップグレード時に以下の対応が必要。

| 対象 | 変更 | 必要な対応 |
|---|---|---|
| `config.yaml` | `summarizer.categories` を削除 | 手元の `config.yaml` から削除する。残っていると `extra="forbid"` により**起動時に `ValidationError` で失敗する** |
| `config.yaml` | `summarizer.fallback_category` を削除 | 同上。フォールバック値は `categories.yaml` の `fallback` へ移設 |
| 環境変数 | `SUMMARIZER_CATEGORIES` を廃止 | Cloud Run Job の env から削除する |
| Terraform | 変数 `summarizer_categories` を削除 | `terraform.tfvars` から削除する。残っていると `apply` が "Value for undeclared variable" で失敗する |
| 設定の優先順位 | YAML が存在する場合、環境変数による上書きを行わなくなった | 環境変数で値を注入していた場合は `config.yaml` 側に書く。環境変数のみでの構成は YAML 不在時（＝Cloud Run）でのみ有効 |
| 既定値 | `discord.post_individual_articles` が `true` → `false` | 個別記事の投稿を続けたい場合は明示的に `true` を設定する |
| 既定値 | `summarizer.digest_max_length` が `1500` → `3000` | 従来の長さに戻す場合は明示的に `1500` を設定する |

カテゴリ定義の変更手順も変わった。`terraform apply` ではなく、`categories.yaml` を
編集して**イメージを再ビルド・デプロイ**する。初回移行時は「イメージを push →
`summarizer_image` を更新して apply」の順で行うこと（順序を誤ると旧イメージが
カテゴリ一覧を空のまま起動し、全記事が未分類になる）。詳細は `infra/DEPLOYMENT.md`。

### Added

- Firestore バックエンド（`outputs/firestore_database.py`）と `database.backend` による切り替え
- `create_database()` によるバックエンド選択と、SQLite / Firestore 共通のインターフェース
- Firestore の分散実行ロック `execution_lock()`（TTL 付きリース、実行の重複起動を防止）
- 記事レベルの重複排除 `is_article_processed()` と、1実行あたりの処理件数上限
  `summarizer.max_articles_per_run`（超過分は次回実行へ繰り越し）
- 既存 SQLite 履歴の移行スクリプト `scripts/migrate_sqlite_to_firestore.py`（`--dry-run` 対応）
- Cloud Run Job 用の `Dockerfile` / `.dockerignore` / `cloudbuild.yaml`
- Google Cloud のインフラ定義一式（`infra/` の Terraform）と、
  `infra/README.md` / `infra/DEPLOYMENT.md` の手順・作業記録
- Vertex AI プロバイダ対応（`llm.provider: vertex`、`llm.project_id` / `llm.location`）
- 環境変数による設定上書き機構（`_apply_environment_overrides()`）と、
  YAML 不在時に環境変数のみで構成する `load_runtime_config()` / `CONFIG_PATH`
- Embedding 専用エンドポイントの分離（`llm.embedding_base_url` / `llm.embedding_api_key`）
- LLM ステップ別パラメータ（temperature / reasoning_effort）の環境変数対応
- コーディングエージェント向けガイド `AGENTS.md`
- `article_summaries(source_type, source_id)` の複合インデックス
- カテゴリ定義ファイル `categories.yaml` を追加。カテゴリ名に加えて各カテゴリの
  定義文・判定の原則・タイブレーク規則・フォールバック値を構造化して保持し、
  そのまま要約プロンプトに注入する。分類精度の調整はこのファイルの文言変更のみで
  完結し、コード変更を伴わない。読み込みパスは `CATEGORIES_PATH` で差し替え可能
- カテゴリが空、または名前が重複している場合の起動時バリデーション

### Changed

- カテゴリ別ダイジェストを箇条書きの羅列から**散文＋特筆トピック最大3件**に変更。
  従来はグループごとに1行ずつ箇条書きを出していたため行数が多く通読しづらかった。
  カテゴリ本文を1〜2段落の散文でまとめ、その下に重要なトピックだけを短く添える。
  トピックの件数は記事数に応じて決まり、5件未満のカテゴリは散文のみとする
  （記事が少ないと散文が全記事を言い切ってしまい、箇条書きが本文の言い換えになるため）
- `discord.post_individual_articles` の既定を `true` → `false` に変更。
  有効時は全記事がカテゴリ別ダイジェストと個別 Embed で二重に配信されていた
- `AGENTS.md` をエージェント向けガイドの正とし、`CLAUDE.md` は参照のみに変更
- Discord のダイジェスト本文を 4096 文字で切り詰め、投稿全体の失敗を回避
- 設定ファイルが見つからない場合に警告ログを出力（環境変数のみでの起動が
  意図しない設定ミスと区別できなかったため）
- カテゴリを16分類から8分類に再編（政治・社会 / 事件・事故・災害 / 経済・ビジネス /
  テクノロジー / AI・機械学習 / 科学・環境 / 健康・ライフ / カルチャー）。境界の曖昧さによる
  分類のブレを抑えるのが目的
- ダイジェストのカテゴリ表示順を、記事の出現順から `categories.yaml` の定義順に固定
  （未定義カテゴリは末尾）
- カテゴリ定義を `categories.yaml` に一本化し、ローカルの `config.yaml` と Cloud Run の
  環境変数に分かれていた二重管理を解消。`categories.yaml` は git 管理下にあり Docker
  イメージに同梱されるため、ローカルと Cloud Run が同じ定義を読む
- カテゴリ変更の反映手順が `terraform apply` からイメージ再ビルド＋デプロイに変わった

### Removed

- `summarizer.categories` / `summarizer.fallback_category` 設定キー（`categories.yaml` へ移設）
- 環境変数 `SUMMARIZER_CATEGORIES` と Terraform 変数 `summarizer_categories`

### Fixed

- ダイジェストの文字数配分がカテゴリ数の均等割りだったため、記事が集中した
  カテゴリで1件あたり数文字まで潰れ、収まらない記事が黙って欠落していた問題。
  全カテゴリぶんの下限120字を先に確保したうえで、残りを記事数に比例配分する
  （合計が `digest_max_length` を超えない）
- `digest_max_length` のコード既定値が 1500 で、環境変数マッピングもないため
  Cloud Run だけがローカル（3000）より短いダイジェストになっていた問題。
  既定値を 3000 に揃えた
- Discord の embed description 上限(4096字)を超えると投稿全体が失敗する
  可能性があった問題。超過分を切り詰めて投稿を通し、footer に注記する
- 文字数超過による切り詰めを Discord の footer が「※一部の生成に失敗」と
  表示していた問題。生成が全件成功していても失敗表示になるため、注記を分離する
- `categories.yaml` をプロセスの CWD 相対で解決していたため、リポジトリ外から
  実行すると import 時点で `FileNotFoundError` になっていた問題
- `AppConfig.taxonomy` が未設定のままだと digest 生成が `AttributeError` で
  実行ごと停止しうる問題
- YAML の折りたたみスカラー由来の改行が要約プロンプトのカテゴリ定義に
  そのまま入り、各行の間に空行が生じていた問題
- `--dry-run` が Firestore の実行ロックを取得・書き込みしていた問題
- ロックドキュメントに `expires_at` が欠けている場合に `KeyError` で
  以降の全実行が停止する問題
- `reload_config` のテストが gitignore 対象の `config.yaml` に依存しており、
  クリーンチェックアウトで必ず失敗していた問題
- Firestore 移行スクリプトが途中失敗すると再実行できなかった問題、および
  移行データと実行時データで `id` フィールドの意味が食い違っていた問題
- `infra/README.md` のシークレット作成手順に `llm_api_key` /
  `embedding_api_key` が含まれておらず、手順どおりでは `terraform apply` が
  失敗していた問題
- 環境変数が `config.yaml` や `--config` で指定した YAML を上書きしていた問題。
  YAML が存在する場合は YAML を唯一の正とし、環境変数による構成は YAML 不在時
  （＝Cloud Run）のみに限定する。`GOOGLE_CLOUD_PROJECT` など gcloud/ADC 系ツールが
  設定する変数が、明示した設定を黙って上書きしていた

### Notes

- カテゴリ定義ブロックの注入により、記事1件あたりの入力トークンが約600〜800増える。
  `max_articles_per_run: 100` で1実行あたり最大 +60〜80k トークン

## [1.0.0] - 2026-05-01

### Added

- フルパイプライン実装: Fetch → Summarize → Group → Digest → Output
- Miniflux RSS フェッチャー（REST API、既読マーク対応）
- POP3 メールフェッチャー（UIDL による重複排除）
- LLM による記事要約（構造化出力 / Pydantic モデル）
- LLM によるトピックグルーピング
- Embedding ベースのグルーピングモード（Ollama 対応、コサイン類似度クラスタリング）
- カテゴリ検証リトライ（マルチターン会話形式）とフォールバック処理
- LLM 呼び出しの共通リトライ機構（`call_with_retry`）
- カテゴリ別ダイジェスト生成（LLM）
- Discord Webhook 出力（Embed 形式）
- SQLite データベース出力（バッチベーススキーマ）
- CLI オプション: `--dry-run` / `--source` / `--output` / `--stream` / `--debug` / `--config`
- LLM トークン使用量の DEBUG ログ出力
- Pydantic による型安全な設定レイヤー
- `main.py` を薄い CLI エントリポイントと `pipeline.py` に分割
- pytest テストスイート

### Fixed

- 要約タイトルが英語になる問題（プロンプトに日本語生成指示を追加）
- ストリーミング時の `_log_usage` 二重呼び出し
- `--debug` 時のログ昇格をアプリ固有名前空間に限定
- Embedding グルーピング結果がダイジェスト出力に反映されない問題
- LLM 出力の箇条書き記号混入による表示崩れ
- ダイジェストの【】括弧および不要なトピックプレフィックスを除去

## [0.1.0] - 2026-04-12

### Added

- プロジェクト初期セットアップ

[Unreleased]: https://github.com/ShinkoLab/News-Summarizer/compare/v2.2.0...HEAD
[2.2.0]: https://github.com/ShinkoLab/News-Summarizer/compare/v2.1.0...v2.2.0
[2.1.0]: https://github.com/ShinkoLab/News-Summarizer/compare/v2.0.1...v2.1.0
[2.0.1]: https://github.com/ShinkoLab/News-Summarizer/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/ShinkoLab/News-Summarizer/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/ShinkoLab/News-Summarizer/compare/v0.1.0...v1.0.0
[0.1.0]: https://github.com/ShinkoLab/News-Summarizer/releases/tag/v0.1.0
