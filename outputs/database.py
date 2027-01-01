import sqlite3
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from config import config
from models import Article, ArticleSummary, SaveResult
from urls import url_key
from outputs.delivery import MAX_PENDING
from logger import get_logger

logger = get_logger(__name__)

if TYPE_CHECKING:
    from models import DigestResult

class Database:
    def __init__(self, db_path: str | None = None, *, read_only: bool = False):
        if db_path is None:
            db_path = config.database.path
            
        self.db_path = Path(db_path)
        self._snapshot = None
        if read_only:
            # Migrate only a private in-memory snapshot. This also supports old
            # schemas without changing the source database during a dry run.
            self._snapshot = sqlite3.connect(":memory:")
            self._snapshot.row_factory = sqlite3.Row
            if self.db_path.exists():
                source = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)
                try:
                    source.backup(self._snapshot)
                finally:
                    source.close()
            self.init_db()
            self._snapshot.execute("PRAGMA query_only = ON")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.init_db()

    def get_connection(self):
        if self._snapshot is not None:
            return self._snapshot
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self):
        schema = """
        CREATE TABLE IF NOT EXISTS rss_summary_failures (
            entry_id INTEGER PRIMARY KEY,
            failures INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS discord_outbox (
            id TEXT PRIMARY KEY, batch_id INTEGER NOT NULL,
            payloads TEXT NOT NULL, next_payload INTEGER NOT NULL,
            created_at REAL NOT NULL, next_attempt_at REAL NOT NULL,
            attempts INTEGER NOT NULL
        );
        -- 実行バッチの管理
        CREATE TABLE IF NOT EXISTS batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            executed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            total_articles INTEGER NOT NULL,
            digest_text TEXT
        );

        -- 個別記事の要約
        CREATE TABLE IF NOT EXISTS article_summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL REFERENCES batches(id),
            source_type TEXT NOT NULL,
            source_id TEXT NOT NULL,
            original_title TEXT NOT NULL,
            original_url TEXT,
            summary_title TEXT NOT NULL,
            summary_text TEXT NOT NULL,
            keywords TEXT NOT NULL,
            category TEXT NOT NULL,
            group_id INTEGER,
            group_topic TEXT,
            published_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            url_key TEXT,
            feed_title TEXT
        );

        -- 処理済みメールIDの管理
        CREATE TABLE IF NOT EXISTS processed_emails (
            uidl TEXT PRIMARY KEY,
            processed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        -- 取得したが保存に至らなかったメールの試行回数。processed_emails とは
        -- 別に持つ（同じテーブルに混ぜると is_email_processed() が試行中の
        -- メールを処理済みと誤判定する）。
        CREATE TABLE IF NOT EXISTS email_attempts (
            uidl TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_summaries_batch ON article_summaries(batch_id);
        CREATE INDEX IF NOT EXISTS idx_summaries_category ON article_summaries(category);
        CREATE INDEX IF NOT EXISTS idx_summaries_created ON article_summaries(created_at);
        -- is_article_processed() is called once per fetched article on every run.
        CREATE INDEX IF NOT EXISTS idx_summaries_source
            ON article_summaries(source_type, source_id);
        """
        # 後方互換の列追加。UNIQUE は張らない（url_key 導入前のデータに
        # 同一URLの重複が既に存在するため、制約を付けると既存DBで失敗する）。
        migrations = {
            "embedding": "ALTER TABLE article_summaries ADD COLUMN embedding TEXT",
            "url_key": "ALTER TABLE article_summaries ADD COLUMN url_key TEXT",
            "feed_title": "ALTER TABLE article_summaries ADD COLUMN feed_title TEXT",
        }
        with self.get_connection() as conn:
            conn.executescript(schema)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(article_summaries)")}
            for column, statement in migrations.items():
                if column not in cols:
                    conn.execute(statement)
            # is_url_processed() は取得記事1件ごとに呼ばれる。列追加より後に張る。
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_summaries_url_key "
                "ON article_summaries(url_key)"
            )
            conn.commit()
        logger.debug("データベースを初期化しました: %s", self.db_path)

    def create_batch(self, total_articles: int, digest_text: Optional[str] = None) -> int:
        """
        実行バッチを生成し、そのIDを返す。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO batches (total_articles, digest_text) VALUES (?, ?)",
                (total_articles, digest_text)
            )
            conn.commit()
            batch_id = cursor.lastrowid
            logger.debug("バッチを作成しました (ID: %d, 記事数: %d)", batch_id, total_articles)
            return batch_id

    def update_batch_digest(self, batch_id: int, digest_text: str):
        """
        バッチにダイジェスト結果を更新する。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE batches SET digest_text = ? WHERE id = ?",
                (digest_text, batch_id)
            )
            conn.commit()

    def save_summary(
        self,
        batch_id: int,
        article: Article,
        summary: ArticleSummary,
        group_id: Optional[int] = None,
        group_topic: Optional[str] = None,
        embedding: Optional[list] = None,
    ):
        """
        個別記事の要約結果をDBに保存する。
        embedding は float のリストを JSON 文字列にシリアライズして保存する。
        """
        # SQLite側で確実に解釈できるようにisoformatの文字列に変換
        published_val = article.published_at.isoformat() if hasattr(article.published_at, "isoformat") else article.published_at
        embedding_val = json.dumps(embedding) if embedding is not None else None

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                '''
                INSERT INTO article_summaries (
                    batch_id, source_type, source_id, original_title, original_url,
                    summary_title, summary_text, keywords, category,
                    group_id, group_topic, published_at, embedding,
                    url_key, feed_title
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (
                    batch_id,
                    article.source_type,
                    article.source_id,
                    article.title,
                    article.url,
                    summary.title,
                    summary.summary,
                    json.dumps(summary.keywords, ensure_ascii=False),
                    summary.category,
                    group_id,
                    group_topic,
                    published_val,
                    embedding_val,
                    url_key(article.url),
                    article.feed_title,
                )
            )
            conn.commit()
            logger.debug("記事要約を保存しました (batch_id: %d, source_id: %s)", batch_id, article.source_id)

    def is_email_processed(self, uidl: str) -> bool:
        """
        指定したメールUIDLがすでに処理済みかどうかを判定する。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM processed_emails WHERE uidl = ?", (uidl,))
            return cursor.fetchone() is not None

    def is_article_processed(self, source_type: str, source_id: str) -> bool:
        """Return whether an article has already been persisted."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM article_summaries WHERE source_type = ? AND source_id = ? LIMIT 1",
                (source_type, source_id),
            )
            return cursor.fetchone() is not None

    def is_url_processed(self, key: str) -> bool:
        """Return whether an article with this normalized-URL key is already stored.

        同じ記事が複数フィードから別 entry として降ってくるため、
        `is_article_processed()`（entry ID ベース）だけでは重複を止められない。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM article_summaries WHERE url_key = ? LIMIT 1",
                (key,),
            )
            return cursor.fetchone() is not None

    def mark_email_processed(self, uidl: str):
        """
        指定したメールUIDLを処理済みとしてマークする。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR IGNORE INTO processed_emails (uidl) VALUES (?)",
                (uidl,)
            )
            conn.commit()
            logger.debug("メールを処理済みとしてマークしました (uidl: %s)", uidl)

    def rss_failure_counts(self, entry_ids: list[int]) -> dict[int, int]:
        if not entry_ids:
            return {}
        placeholders = ",".join("?" for _ in entry_ids)
        with self.get_connection() as conn:
            return dict(conn.execute(
                f"SELECT entry_id, failures FROM rss_summary_failures WHERE entry_id IN ({placeholders})",
                entry_ids,
            ))

    def set_rss_failures(self, entry_id: int, failures: int) -> None:
        with self.get_connection() as conn:
            if failures:
                conn.execute(
                    "INSERT INTO rss_summary_failures VALUES (?, ?) "
                    "ON CONFLICT(entry_id) DO UPDATE SET failures = excluded.failures",
                    (entry_id, failures),
                )
            else:
                conn.execute("DELETE FROM rss_summary_failures WHERE entry_id = ?", (entry_id,))

    def record_email_attempt(self, uidl: str) -> int:
        """
        指定したメールUIDLの試行回数を1つ増やし、増加後の回数を返す。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO email_attempts (uidl, attempts) VALUES (?, 1)
                ON CONFLICT(uidl) DO UPDATE SET
                    attempts = attempts + 1,
                    last_attempt_at = CURRENT_TIMESTAMP
                """,
                (uidl,),
            )
            conn.commit()
            cursor.execute("SELECT attempts FROM email_attempts WHERE uidl = ?", (uidl,))
            row = cursor.fetchone()
            return int(row[0]) if row else 1

    def save_batch(
        self,
        summaries: list[tuple[Article, ArticleSummary, int | None, str | None]],
        digest: "DigestResult",
        embeddings=None,
        *, delivery: dict | None = None,
    ) -> SaveResult:
        """Persist a completed pipeline result in a single SQLite transaction.

        SQLite にはトランザクションサイズの制限が無いため、Firestore と違って
        分割はしない（`SaveResult` の形だけ合わせる）。
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO batches (total_articles, digest_text) VALUES (?, ?)",
                (len(summaries), digest.overview),
            )
            batch_id = cursor.lastrowid

            for i, (article, summary, group_id, group_topic) in enumerate(summaries):
                published_val = (
                    article.published_at.isoformat()
                    if hasattr(article.published_at, "isoformat")
                    else article.published_at
                )
                embedding = embeddings[i].tolist() if embeddings is not None else None
                cursor.execute(
                    """
                    INSERT INTO article_summaries (
                        batch_id, source_type, source_id, original_title, original_url,
                        summary_title, summary_text, keywords, category,
                        group_id, group_topic, published_at, embedding,
                        url_key, feed_title
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        article.source_type,
                        article.source_id,
                        article.title,
                        article.url,
                        summary.title,
                        summary.summary,
                        json.dumps(summary.keywords, ensure_ascii=False),
                        summary.category,
                        group_id,
                        group_topic,
                        published_val,
                        json.dumps(embedding) if embedding is not None else None,
                        url_key(article.url),
                        article.feed_title,
                    ),
                )
                if article.source_type == "email":
                    cursor.execute(
                        "INSERT OR IGNORE INTO processed_emails (uidl) VALUES (?)",
                        (article.source_id,),
                    )
                    # 保存できた以上、poison message 判定用の試行回数はもう不要。
                    cursor.execute(
                        "DELETE FROM email_attempts WHERE uidl = ?",
                        (article.source_id,),
                    )

            if delivery is not None:
                if conn.execute("SELECT COUNT(*) FROM discord_outbox").fetchone()[0] >= MAX_PENDING:
                    raise RuntimeError("Discord outbox is full; restore delivery before saving more articles")
                conn.execute(
                    "INSERT INTO discord_outbox VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (delivery['id'], batch_id, delivery['payloads'], delivery['next_payload'],
                     delivery['created_at'], delivery['next_attempt_at'], delivery['attempts']),
                )
            conn.commit()
            logger.debug("バッチを一括保存しました (batch_id: %d)", batch_id)
            return SaveResult(
                batch_id=int(batch_id),
                saved=[(article.source_type, article.source_id) for article, *_ in summaries],
            )

    def pending_deliveries(self, limit=MAX_PENDING):
        with self.get_connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM discord_outbox ORDER BY created_at, id LIMIT ?", (limit,)
            )]

    def update_delivery(self, delivery_id, next_payload, next_attempt_at, attempts):
        with self.get_connection() as conn:
            conn.execute(
                "UPDATE discord_outbox SET next_payload=?, next_attempt_at=?, attempts=? WHERE id=?",
                (next_payload, next_attempt_at, attempts, delivery_id),
            )

    def delete_delivery(self, delivery_id):
        with self.get_connection() as conn:
            conn.execute("DELETE FROM discord_outbox WHERE id=?", (delivery_id,))

    @contextmanager
    def execution_lock(self):
        """SQLite runs remain single-process; keep a common backend interface."""
        yield


def create_database(*, read_only: bool = False):
    """Create the configured persistence backend."""
    if config.database.backend == "firestore":
        from outputs.firestore_database import FirestoreDatabase

        return FirestoreDatabase(
            project_id=config.database.project_id,
            database=config.database.firestore_database,
        )
    return Database(read_only=read_only)
