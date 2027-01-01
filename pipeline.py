"""Pipeline orchestration for the News Summarizer.

Exposes `run_pipeline(config, options)` as the single entrypoint.
Internal steps are broken into small functions for clarity.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Literal

import httpx
import numpy as np
from tqdm import tqdm
from openai import ContentFilterFinishReasonError, LengthFinishReasonError
from pydantic import ValidationError

from config import AppConfig
from logger import get_logger
from models import Article, ArticleSummary, DigestResult, SaveResult
from urls import url_key

from fetchers.base import FetchError
from fetchers.rss_fetcher import MinifluxFetcher
from fetchers.email_fetcher import EmailFetcher
from outputs.database import create_database
from outputs.discord_output import DiscordOutput
from outputs.delivery import (
    MAX_PENDING, DeliveryTooLarge, describe_delivery_error, describe_failure, drain_deliveries, new_delivery,
)
from summarizer.grouper import group_articles, group_summaries
from summarizer import llm_client
from summarizer.summarizer import summarize_article
from summarizer.digest import generate_digest

logger = get_logger(__name__)


class RunFailedError(RuntimeError):
    """取得・要約・保存の全件失敗、または処理段階の異常終了。

    APIキー失効やDB障害のような全件に効く障害でも、記事ごと・チャンクごとの
    エラー分離によってパイプライン自体は正常終了してしまい、Cloud Run Job が
    「成功」扱いになる。障害に気付けるよう、呼び出し側（main.py）で異常終了させる
    ために送出する。
    """

    def __init__(self, message: str, *, saved_result: SaveResult | None = None):
        super().__init__(message)
        # Preserve confirmed writes even if a later output step raises.
        self.saved_result = saved_result


# ---------------------------------------------------------------------------
# RunOptions — frozen options object threaded through the pipeline
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RunOptions:
    dry_run: bool = False
    forced_outputs: frozenset[Literal["discord", "db", "all"]] = field(
        default_factory=frozenset
    )
    sources: frozenset[Literal["rss", "email", "all"]] = field(
        default_factory=lambda: frozenset({"all"})
    )
    stream: bool = False
    debug: bool = False

    @property
    def run_db(self) -> bool:
        return not self.dry_run or "db" in self.forced_outputs or "all" in self.forced_outputs

    @property
    def run_discord(self) -> bool:
        return not self.dry_run or "discord" in self.forced_outputs or "all" in self.forced_outputs

    @property
    def run_rss(self) -> bool:
        return "all" in self.sources or "rss" in self.sources

    @property
    def run_email(self) -> bool:
        return "all" in self.sources or "email" in self.sources


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FetchResult:
    """`fetch_articles()` の結果。

    フェッチャ本体も返すのは、既読化（RSS）とサーバからの削除（Email）を
    保存が終わるまで遅らせるため。無効なソースのフェッチャはNone。
    """

    articles: list[Article]
    rss_fetcher: MinifluxFetcher | None
    email_fetcher: EmailFetcher | None
    succeeded_sources: frozenset[str] = frozenset()
    failed_sources: frozenset[str] = frozenset()

    @property
    def total_failure(self) -> bool:
        return bool(self.failed_sources) and not self.succeeded_sources and not self.articles


def fetch_articles(options: RunOptions, db, *, email_configured: bool) -> FetchResult:
    """Fetch articles from enabled sources with per-source error isolation."""
    articles: list[Article] = []
    rss_fetcher: MinifluxFetcher | None = None
    email_fetcher: EmailFetcher | None = None

    succeeded_sources: set[str] = set()
    failed_sources: set[str] = set()

    if options.run_rss:
        try:
            logger.info("RSS（Miniflux）から記事を取得中...")
            rss_fetcher = MinifluxFetcher(dry_run=options.dry_run)
            articles.extend(rss_fetcher.fetch())
            succeeded_sources.add("rss")
        except Exception as e:
            failed_sources.add("rss")
            if isinstance(e, FetchError):
                articles.extend(e.articles)
            logger.error("RSSの取得中にエラーが発生しました: %s", e, exc_info=True)

    if options.run_email and not email_configured and "email" not in options.sources:
        # `all` はメールを任意扱いにする。未設定のたびに ERROR とスタックトレースを
        # 出すと、RSS だけで使う構成（docker compose の既定）のログが毎回荒れる。
        # `--source email` と明示したのに未設定なら、従来どおりエラーにする。
        logger.warning("Email（POP3）は未設定のためスキップします。")
    elif options.run_email:
        try:
            logger.info("Email（POP3）から記事を取得中...")
            email_fetcher = EmailFetcher(db, dry_run=options.dry_run)
            articles.extend(email_fetcher.fetch())
            succeeded_sources.add("email")
        except Exception as e:
            failed_sources.add("email")
            if isinstance(e, FetchError):
                articles.extend(e.articles)
            logger.error("Emailの取得中にエラーが発生しました: %s", e, exc_info=True)

    return FetchResult(
        articles=articles, rss_fetcher=rss_fetcher, email_fetcher=email_fetcher,
        succeeded_sources=frozenset(succeeded_sources),
        failed_sources=frozenset(failed_sources),
    )


def select_articles(articles: list[Article], limit: int) -> list[Article]:
    """1回の処理上限までを、ソース間で公平に配分して選ぶ。

    先頭から単純に切ると、`fetch_articles()` が RSS → Email の順に並べる以上、
    RSS だけで枠が埋まったとき Email が永久に処理されない。ソースごとに
    元の順序を保ったままラウンドロビンで配分し、記事数の少ないソースが
    使わなかった枠は他のソースへ回す。
    """
    if len(articles) <= limit:
        return articles

    queues: dict[str, list[Article]] = {}
    for article in articles:
        queues.setdefault(article.source_type, []).append(article)

    selected: list[Article] = []
    while len(selected) < limit:
        # 1周しても1件も取れなければ全ソースが空。
        progressed = False
        for queue in queues.values():
            if not queue:
                continue
            selected.append(queue.pop(0))
            progressed = True
            if len(selected) == limit:
                break
        if not progressed:
            break

    return selected


@dataclass(frozen=True)
class DedupResult:
    """`filter_new_articles()` の結果。"""

    remaining: list[Article]
    # 今回処理しないと確定したRSSエントリ。Minifluxで既読にしないと毎回降ってくる。
    rss_ids_to_mark_read: list[int]
    already_processed: int
    duplicate_urls: int


def filter_new_articles(articles: list[Article], db) -> DedupResult:
    """未処理の記事だけを残す。

    重複判定は2段階ある。

    1. `(source_type, source_id)` — Miniflux の entry ID。同じ entry を
       二度処理しないための既存の判定
    2. 正規化URLのハッシュ — 同じ記事が複数フィードから**別々の entry ID**で
       配信されるケース。1だけでは素通りしてしまい、実際に同一URLの記事が
       同一バッチにも別バッチにも保存されていた

    2はバッチを跨いで効く点が重要で、grouper のクラスタリングは1回の実行内でしか
    働かないため、ここで落とさないと Viewer に同じ記事が並び続ける。
    """
    remaining: list[Article] = []
    rss_ids_to_mark_read: list[int] = []
    already_processed = 0
    duplicate_urls = 0
    # 同一実行内で取得した記事どうしの重複。DBにはまだ無いのでDB照会では拾えない。
    seen_url_keys: set[str] = set()

    for article in articles:
        key = url_key(article.url)

        if db.is_article_processed(article.source_type, article.source_id):
            already_processed += 1
        elif key and (key in seen_url_keys or db.is_url_processed(key)):
            duplicate_urls += 1
            logger.debug(
                "同一URLの記事を除外します (source_id: %s, url: %s)",
                article.source_id,
                article.url,
            )
        else:
            if key:
                seen_url_keys.add(key)
            remaining.append(article)
            continue

        if article.source_type == "rss":
            rss_ids_to_mark_read.append(int(article.source_id))

    return DedupResult(
        remaining=remaining,
        rss_ids_to_mark_read=rss_ids_to_mark_read,
        already_processed=already_processed,
        duplicate_urls=duplicate_urls,
    )


def unify_group_categories(
    pairs: list[tuple[Article, ArticleSummary]], article_group_map: dict[int, tuple]
) -> int:
    """同一クラスタ内のカテゴリを多数決で揃え、変更した記事数を返す。

    ダイジェスト（`summarizer/digest.py`）も Viewer も「カテゴリ → グループ」の順で
    階層化するため、要約LLMが同じニュースに違うカテゴリを付けるとクラスタが割れる。
    実データでも「北日本東日本の大雨警戒」が 社会 と 環境 に分断されていた。

    同数のときは公開が最も古い記事のカテゴリを採る（実行ごとに結果が変わらないよう
    決定的にするためで、どのカテゴリが正しいかという判断ではない）。
    """
    members: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(pairs)):
        group_id = article_group_map.get(idx, (None, None))[0]
        if group_id is not None:
            members[group_id].append(idx)

    changed = 0
    for indices in members.values():
        if len(indices) < 2:
            continue

        counts = Counter(pairs[i][1].category for i in indices)
        top = max(counts.values())
        candidates = {category for category, n in counts.items() if n == top}
        if len(candidates) == 1:
            winner = candidates.pop()
        else:
            # 最古の記事は同票のカテゴリの中から選ぶ。全記事から選ぶと、票の少ない
            # カテゴリの記事が最古だったときにそのカテゴリが勝ってしまう。
            tied = [i for i in indices if pairs[i][1].category in candidates]
            oldest = min(tied, key=lambda i: (pairs[i][0].published_at, i))
            winner = pairs[oldest][1].category

        for i in indices:
            if pairs[i][1].category != winner:
                pairs[i][1].category = winner
                changed += 1

    return changed


def _ack_exhausted(db, fetcher: MinifluxFetcher, ids: list[int]) -> None:
    """Confirm read status before forgetting the cap, even across restarts."""
    if ids:
        logger.warning("要約失敗の上限に達したRSS記事を既読化します (ID: %s)。", ids)
        if fetcher.mark_as_read(ids):
            for entry_id in ids:
                db.set_rss_failures(entry_id, 0)


def summarize_all(
    articles: list[Article], options: RunOptions, *, invalid_rss: set[int] | None = None,
) -> list[tuple[Article, ArticleSummary]]:
    """Summarize each article; skip failures with per-article error isolation."""
    pairs: list[tuple[Article, ArticleSummary]] = []

    if options.stream:
        logger.info("個別記事の要約を行っています...")
        articles_iter = articles
    else:
        articles_iter = tqdm(articles, desc="記事を要約中", unit="件")

    for article in articles_iter:
        try:
            summary = summarize_article(article, stream=options.stream)
            pairs.append((article, summary))
        except Exception as e:
            # 通信・認証・レート制限などを記事の失敗として数えない。
            bad_output = isinstance(
                e, (llm_client.InvalidModelOutput, ContentFilterFinishReasonError, LengthFinishReasonError)
            ) or (isinstance(e, ValidationError) and e.title == ArticleSummary.__name__)
            if bad_output and invalid_rss is not None and article.source_type == "rss":
                invalid_rss.add(int(article.source_id))
            logger.error(
                "記事要約中にエラーが発生しました (ID: %s): %s",
                article.source_id,
                e,
                exc_info=True,
            )

    return pairs


def group_pairs(
    pairs: list[tuple[Article, ArticleSummary]],
    options: RunOptions,
    config: AppConfig,
) -> tuple[dict[int, tuple], np.ndarray | None]:
    """Group articles by topic using embeddings or LLM.

    Returns:
        article_group_map: index → (group_id, topic)
        embeddings: numpy array if embedding-based grouping was used, else None
    """
    article_group_map: dict[int, tuple] = {}
    embeddings: np.ndarray | None = None

    # Read the run's own config, not the import-time singleton: run_pipeline()
    # callers (tests, --config) may pass a different AppConfig.
    grouper_cfg = config.summarizer.steps.get("grouper")
    use_embeddings = grouper_cfg.use_embeddings if grouper_cfg else False
    embedding_model = config.llm.embedding_model

    if use_embeddings and embedding_model:
        logger.info("Embedding を取得中...")
        try:
            from summarizer.embedder import get_embeddings
            texts = [f"{s.title} {s.summary}" for _, s in pairs]
            embeddings = get_embeddings(texts, debug=options.debug)

        except Exception as e:
            logger.error("Embedding取得中にエラーが発生しました: %s", e, exc_info=True)
            embeddings = None

        try:
            if embeddings is None:
                return {}, None
            logger.info("類似記事の統合を行っています（embedding）...")
            only_summaries = [s for _, s in pairs]
            grouping_result = group_summaries(
                only_summaries, embeddings, stream=options.stream, debug=options.debug
            )
            for group in grouping_result.groups:
                for idx in group.article_indices:
                    article_group_map[idx] = (group.group_id, group.topic)
        except Exception as e:
            logger.error(
                "Embedding グルーピング中にエラーが発生しました: %s", e, exc_info=True
            )
            article_group_map = {}
    else:
        logger.info("類似記事の統合を行っています...")
        try:
            articles = [a for a, _ in pairs]
            grouping_result = group_articles(articles, stream=options.stream)
            for group in grouping_result.groups:
                for idx in group.article_indices:
                    article_group_map[idx] = (group.group_id, group.topic)
        except Exception as e:
            logger.error(
                "類似記事統合中にエラーが発生しました: %s", e, exc_info=True
            )
            article_group_map = {}

    return article_group_map, embeddings


def build_digest(
    pairs: list[tuple[Article, ArticleSummary]],
    article_group_map: dict[int, tuple],
    options: RunOptions,
):
    """Attach group info to summaries and generate the digest.

    Returns:
        summaries: list of (Article, ArticleSummary, group_id, group_topic)
        digest: DigestResult
    """
    summaries = []
    for i, (article, summary) in enumerate(pairs):
        group_info = article_group_map.get(i, (None, None))
        summaries.append((article, summary, group_info[0], group_info[1]))

    logger.info("ダイジェストを生成しています...")
    grouped_summaries = [(s[1], s[2], s[3]) for s in summaries]
    digest = generate_digest(grouped_summaries, stream=options.stream)
    return summaries, digest


def reconcile_email_attempts(
    db, attempted_uidls: set[str], saved_uidls: set[str], options: RunOptions,
    max_attempts: int,
) -> set[str]:
    """保存に至らなかったメールの試行回数を記録し、上限に達したら打ち切る。

    削除しない設定では、保存されないメールは毎回フルRETRされる。恒久的に失敗する
    メール（poison message）が毎回ダウンロードされ続けるのを防ぐ。

    打ち切った（＝以後二度と取得しない）UIDLを返す。呼び出し側はこれを削除対象に含める。
    """
    given_up: set[str] = set()
    if not options.run_db:
        return given_up

    for uidl in sorted(attempted_uidls - saved_uidls):
        try:
            # 保存後の工程（Discord投稿など）で例外離脱した場合、保存済みのメールが
            # ここに紛れ込みうる。処理済みなら試行回数を数える必要はない。
            if db.is_email_processed(uidl):
                continue
            attempts = db.record_email_attempt(uidl)
            # 打ち切りの書き込みも同じ try に入れる。ここで例外が漏れると、取得直後に
            # 呼ぶ経路では RSS を含む実行全体が要約前に止まる。失敗しても次回また数える。
            if attempts >= max_attempts:
                db.mark_email_processed(uidl)
                given_up.add(uidl)
                logger.warning(
                    "メールの取得試行が%d回に達したため、処理済みとして打ち切ります "
                    "(uidl: %s)",
                    attempts,
                    uidl,
                )
        except Exception as e:
            logger.error(
                "メールの試行回数の記録に失敗しました (uidl: %s): %s", uidl, e, exc_info=True
            )

    return given_up


def delete_processed_emails(email_fetcher: EmailFetcher | None, uidls: set[str]) -> None:
    """処理が終わったメールをサーバから削除する。

    ここに来る時点でDB保存もDiscord投稿も済んでおり、削除は後片付けにすぎない。
    POP3側の失敗で実行全体を落とさないよう、例外はログに留める。
    """
    if email_fetcher is None or not uidls:
        return

    try:
        email_fetcher.delete_messages(uidls)
    except Exception as e:
        logger.error("メールの削除処理に失敗しました: %s", e, exc_info=True)


def persist_and_publish(
    summaries, digest, embeddings, db, options: RunOptions,
    rss_fetcher: MinifluxFetcher | None = None,
) -> SaveResult:
    """Save to DB and/or post to Discord based on RunOptions.

    Returns what was actually persisted, so the caller can limit mark-as-read
    and processed-marking to those articles.
    """
    logger.info("結果を保存・出力しています...")
    only_summaries = [s[1] for s in summaries]
    result = SaveResult(batch_id=None, saved=[])
    mark_read_error: Exception | None = None

    discord_out = DiscordOutput() if options.run_discord else None
    delivery = None
    if options.run_db and discord_out is not None and discord_out.webhook_url:
        try:
            delivery = new_delivery(discord_out.payloads(digest, only_summaries))
        except Exception as e:
            # 通知の都合（512 KiB 超、embed の組み立て失敗など）で記事の保存まで止めない。
            # LLM の結果を捨てると、次回も同じ記事を要約し直して同じ理由で失敗し続ける。
            # outbox を使わず直接投稿する（組み立て自体が壊れていれば投稿も失敗し、保存後に異常終了する）。
            # payload の組み立ては HTTP を使わないので、例外本文に webhook URL は入らない。
            logger.error(
                "Discord配信データを準備できませんでした (%s)。outboxを使わず直接投稿を試みます。",
                describe_failure(e),
                exc_info=not isinstance(e, DeliveryTooLarge),
            )
            delivery = None

    if options.run_db:
        try:
            if delivery is None:
                result = db.save_batch(summaries, digest, embeddings)
            else:
                result = db.save_batch(summaries, digest, embeddings, delivery=delivery)
        except Exception as e:
            logger.error("データベースへの保存に失敗しました: %s", describe_failure(e))
            raise RunFailedError("データベースへの保存中にエラーが発生しました。") from e
        if result.is_partial:
            logger.warning(
                "%d件の記事を保存できませんでした。未保存分は既読化せず次回に回します。",
                result.failed,
            )
        # DB保存に成功したRSS記事だけを既読化する（要約・保存に失敗した記事は次回再取得）
        rss_entry_ids = [
            int(source_id) for source_type, source_id in result.saved if source_type == "rss"
        ]
        logger.info("データベースへの保存が完了しました。")
        if rss_fetcher is not None and rss_entry_ids:
            try:
                rss_fetcher.mark_as_read(rss_entry_ids)
            except Exception as e:
                # Discord の手順より先に落とすと、outbox を使わない直接投稿が二度と送られない。
                # 保存済みの記事は次回の重複排除で既読化されるので、報告は投稿の後に回す。
                # httpx の HTTPError は MinifluxFetcher 側で記録済み。それ以外（実装の不具合など）は
                # ここでしか記録されないので traceback を残す。
                logger.error("保存後のRSS既読化に失敗しました (%s)。", describe_failure(e),
                             exc_info=not isinstance(e, httpx.HTTPError))
                mark_read_error = e
    else:
        logger.info("[Dry-Run] データベースへの保存をスキップしました。")

    try:
        if options.run_discord and options.run_db and discord_out.webhook_url and not result.saved:
            # 1件も保存できていなければ outbox も無い。後段で実行全体が失敗扱いになる。
            logger.warning("保存できた記事が無いため、Discordへの送信はスキップしました。")
        elif options.run_discord:
            if options.run_db and delivery is not None:
                completed = drain_deliveries(db, discord_out)
                if completed:
                    logger.info("Discord配信完了: %d件。", completed)
                else:
                    logger.warning(
                        "Discordへの配信を保留しました（再試行待ちの配信があるため）。outboxに保持し次回送ります。"
                    )
            else:
                sent = discord_out.post(digest, only_summaries)
            # webhook 未設定なら post() は何も送らずに戻る（警告は post() 側で出力済み）。
            # 送っていないのに「完了」とは記録しない。
            if discord_out.webhook_url and delivery is None:
                logger.info("Discordへの送信が完了しました（%sメッセージ）。", sent)
            elif not discord_out.webhook_url:
                logger.info("Discordへの送信はスキップしました（webhook URL 未設定）。")
        else:
            logger.info("[Dry-Run] Discordへの送信をスキップしました。")
            print("\n=== ダイジェスト結果 ===")
            print(digest.overview)
            for c in digest.categories:
                print(f"\n[{c.category}] ({c.article_count}件)\n{c.summary}")
                for highlight in c.highlights:
                    print(f"  • {highlight}")
    except Exception as e:
        logger.error("保存後の出力に失敗しました (%s)。", describe_delivery_error(e))
        raise RunFailedError("保存後の出力に失敗しました。", saved_result=result) from e

    if mark_read_error is not None:
        raise RunFailedError("保存後のRSS既読化に失敗しました。", saved_result=result) from mark_read_error

    return result


# ---------------------------------------------------------------------------
# Top-level entrypoint
# ---------------------------------------------------------------------------

def run_pipeline(config: AppConfig, options: RunOptions) -> None:
    """Run the full fetch → summarize → group → digest → output pipeline."""
    logger.info("プロセス開始")

    db = create_database(read_only=not options.run_db)

    # The Firestore lock is a real write (and a 2h lease if the run is killed),
    # so a --dry-run must not take it — --dry-run is documented as skipping DB writes.
    lock = db.execution_lock() if options.run_db else nullcontext()

    with lock:
        # Recovery precedes fetch/LLM and all no-new-articles returns. Dry-run
        # with only --output db must not send or mutate pending deliveries.
        recovery_error = None
        if options.run_db and options.run_discord:
            try:
                drain_deliveries(db, DiscordOutput())
            except Exception as e:
                # A poison webhook payload must not prevent fresh persistence
                # or POP3 cleanup. Report degraded delivery after useful work.
                recovery_error = e
                logger.error("保留中のDiscord配信に失敗しました (%s)。記事処理は継続します。",
                             describe_delivery_error(e))
        fetched = fetch_articles(options, db, email_configured=config.email is not None)
        articles = fetched.articles
        rss_fetcher = fetched.rss_fetcher

        # 解析に失敗したメールは Article にならず、後段の試行回数管理に乗らない。
        # 早期returnより前に数えておかないと、毎回フルRETRされ続ける。
        # 打ち切った分の削除は、POP3セッションを増やさないよう後段の削除にまとめる
        # （早期returnする場合だけその場で削除する）。
        previously_processed = (
            set(fetched.email_fetcher.processed_uidls)
            if fetched.email_fetcher is not None else set()
        )
        unparsable_given_up: set[str] = set()
        if fetched.email_fetcher is not None and fetched.email_fetcher.failed_uidls:
            unparsable_given_up = reconcile_email_attempts(
                db,
                fetched.email_fetcher.failed_uidls,
                set(),
                options,
                config.email.max_fetch_attempts if config.email else 3,
            )

        if fetched.total_failure:
            delete_processed_emails(fetched.email_fetcher, unparsable_given_up | previously_processed)
            raise RunFailedError("要求されたすべてのソースからの記事取得に失敗しました。")

        if not articles:
            logger.info("新規記事はありませんでした。処理を終了します。")
            delete_processed_emails(fetched.email_fetcher, unparsable_given_up | previously_processed)
            if recovery_error is not None:
                raise RunFailedError("保留中のDiscord配信に失敗しました。") from recovery_error
            return

        dedup = filter_new_articles(articles, db)
        articles = dedup.remaining

        # 処理対象外と確定したRSS記事はMinifluxでも既読にする。ここで既読化しないと
        # 「DB保存済み（または重複）だがMiniflux上は未読」の記事が毎回取得され続ける。
        # 今回の実行の成否とは無関係なので、早期returnより前に済ませておく。
        if rss_fetcher is not None and dedup.rss_ids_to_mark_read:
            rss_fetcher.mark_as_read(dedup.rss_ids_to_mark_read)

        limit = config.miniflux.max_summary_failures if config.miniflux and not options.dry_run else 0
        counts: dict[int, int] = {}
        if limit and rss_fetcher is not None:
            # 既読化に失敗した記事は、要約も処理枠の消費もせずに既読化だけ再試行する。
            counts = db.rss_failure_counts(
                [int(a.source_id) for a in articles if a.source_type == "rss"]
            )
            exhausted = {key for key, count in counts.items() if count >= limit}
            if exhausted:
                _ack_exhausted(db, rss_fetcher, sorted(exhausted))
                articles = [
                    a for a in articles if a.source_type != "rss" or int(a.source_id) not in exhausted
                ]

        if dedup.already_processed:
            logger.info("処理済み記事を%d件除外しました。", dedup.already_processed)
        if dedup.duplicate_urls:
            logger.info("同一URLの重複記事を%d件除外しました。", dedup.duplicate_urls)
        if not articles:
            logger.info("未処理の記事はありませんでした。処理を終了します。")
            delete_processed_emails(fetched.email_fetcher, unparsable_given_up | previously_processed)
            if recovery_error is not None:
                raise RunFailedError("保留中のDiscord配信に失敗しました。") from recovery_error
            return

        # outbox が満杯なら save_batch() は保存を拒む。LLM を呼んでから失敗すると毎回
        # 費用だけかかるので、要約の前に止める（保留中の配信の復旧が先）。
        if options.run_db and options.run_discord and DiscordOutput().webhook_url:
            if len(db.pending_deliveries(MAX_PENDING)) >= MAX_PENDING:
                delete_processed_emails(fetched.email_fetcher, unparsable_given_up | previously_processed)
                raise RunFailedError(
                    f"Discordの未配信outboxが上限({MAX_PENDING}件)に達しています。"
                    "docs/operations.md の手順で保留中の配信を復旧してください。"
                ) from recovery_error

        max_articles = config.summarizer.max_articles_per_run
        if len(articles) > max_articles:
            logger.warning(
                "1回の処理上限%d件を超えたため、%d件を次回へ繰り越します。",
                max_articles,
                len(articles) - max_articles,
            )
            articles = select_articles(articles, max_articles)

        logger.info("%d件の新規記事を取得しました。", len(articles))

        # 繰り越された（＝要約すら試みていない）メールは対象外。試行していないもので
        # リトライ枠を消費させない。
        attempted_email_uidls = {
            article.source_id for article in articles if article.source_type == "email"
        }
        save_result = SaveResult(batch_id=None, saved=[])
        # Only a completed processing stage can establish message-local failures.
        # Keep retries untouched if the stage aborts, including cancellation.
        total_failure = True
        try:
            save_result = _process(articles, db, options, rss_fetcher, config, counts, limit)
            total_failure = options.run_db and not save_result.saved
        except RunFailedError as e:
            total_failure = True
            if e.saved_result is not None:
                save_result = e.saved_result
            raise
        finally:
            saved_uidls = {
                source_id
                for source_type, source_id in save_result.saved
                if source_type == "email"
            }
            # 全件失敗はメールの試行回数に数えない。数えると障害が続くだけで
            # メールが上限に達して打ち切られ（設定次第ではサーバからも削除され）、
            # 障害復旧後も二度と処理されなくなる。
            given_up_uidls = reconcile_email_attempts(
                db,
                set() if total_failure else attempted_email_uidls,
                saved_uidls,
                options,
                config.email.max_fetch_attempts if config.email else 3,
            )
            # 保存できたメールと、試行上限で打ち切ったメール（＝二度と取得しない）だけを
            # 削除する。失敗して次回に回すメールはサーバに残す。
            delete_processed_emails(
                fetched.email_fetcher, saved_uidls | given_up_uidls | unparsable_given_up | previously_processed
            )

        # 要約できなかった場合は _process() 内で送出済み。ここに来るのは保存の全件失敗。
        if total_failure:
            raise RunFailedError(
                "要約した記事を1件も保存できませんでした。"
            )

        if recovery_error is not None:
            raise RunFailedError("保留中のDiscord配信に失敗しました。", saved_result=save_result) from recovery_error

    logger.info("プロセス完了")


def _process(
    articles: list[Article], db, options: RunOptions,
    rss_fetcher: MinifluxFetcher | None,
    config: AppConfig,
    counts: dict[int, int],
    limit: int,
) -> SaveResult:
    """Summarize → group → digest → output. Returns what was persisted."""
    invalid_rss: set[int] = set()
    pairs = summarize_all(articles, options, invalid_rss=invalid_rss if limit else None)
    counter_error = None
    try:
        if limit and rss_fetcher is not None:
            # 要約の成功で連続失敗は切れる。保存・配信の失敗は別扱い。
            for article, _ in pairs:
                if article.source_type == "rss" and int(article.source_id) in counts:
                    db.set_rss_failures(int(article.source_id), 0)
            exhausted = []
            for entry_id in sorted(invalid_rss):
                failures = counts.get(entry_id, 0) + 1
                db.set_rss_failures(entry_id, failures)
                if failures >= limit:
                    exhausted.append(entry_id)
            _ack_exhausted(db, rss_fetcher, exhausted)
    except Exception as e:
        # カウンターだけの障害で、すでに要約した他の記事を失わない。
        logger.error("RSS失敗回数の更新に失敗しました (%s)。", describe_failure(e))
        counter_error = e
    if not pairs:
        raise RunFailedError(
            f"{len(articles)}件の記事を要約しようとしましたが、1件も成功しませんでした。"
        )

    article_group_map, embeddings = group_pairs(pairs, options, config)

    # ダイジェストも Viewer も「カテゴリ → グループ」で階層化するため、
    # クラスタ内のカテゴリを先に揃えておかないと同じニュースが2箇所に分かれる。
    changed = unify_group_categories(pairs, article_group_map)
    if changed:
        logger.info("同一グループ内のカテゴリを%d件統一しました。", changed)

    try:
        summaries, digest = build_digest(pairs, article_group_map, options)
    except Exception as e:
        # ダイジェスト生成の想定外失敗で個別要約まで失わないよう、空ダイジェストで続行する
        logger.error(
            "ダイジェスト生成中にエラーが発生しました。空のダイジェストで出力を続行します: %s",
            e,
            exc_info=True,
        )
        summaries = [
            (article, summary, article_group_map.get(i, (None, None))[0], article_group_map.get(i, (None, None))[1])
            for i, (article, summary) in enumerate(pairs)
        ]
        digest = DigestResult(overview="", categories=[], total_articles=len(pairs))

    result = persist_and_publish(summaries, digest, embeddings, db, options, rss_fetcher)
    if counter_error is not None:
        raise RunFailedError("RSS失敗回数の更新に失敗しました。", saved_result=result) from counter_error
    return result
