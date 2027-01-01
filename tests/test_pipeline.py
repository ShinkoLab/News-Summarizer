"""Integration-style tests for pipeline.run_pipeline() with heavy mocking."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch, call

import pytest

from config import MinifluxConfig, AppConfig, LLMConfig, SummarizerConfig, DiscordConfig, EmailConfig
from summarizer import llm_client
from models import (
    Article,
    ArticleSummary,
    CategoryDigest,
    DigestResult,
    GroupingResult,
    ArticleGroup,
    SaveResult,
)
from pipeline import (
    FetchResult,
    RunFailedError,
    RunOptions,
    reconcile_email_attempts,
    run_pipeline,
    select_articles,
    unify_group_categories,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_article(source_id: str = "1", source_type: str = "rss") -> Article:
    now = datetime.now()
    return Article(
        source_type=source_type,
        source_id=source_id,
        title="Test Article",
        content="Test content.",
        # URL は source_id ごとに変える。同一URLはパイプラインが重複として
        # 落とすようになったため、固定にすると複数記事のテストが1件に潰れる。
        url=f"https://example.com/{source_type}/{source_id}",
        published_at=now,
        fetched_at=now,
        feed_title="Test Feed",
    )


def _make_summary(title: str = "テスト要約") -> ArticleSummary:
    return ArticleSummary(
        title=title,
        summary="これはテスト要約です。",
        keywords=["テスト"],
        category="テクノロジー",
    )


def _make_digest(total: int = 1) -> DigestResult:
    return DigestResult(
        overview="テスト概要",
        categories=[
            CategoryDigest(category="テクノロジー", summary="本文", highlights=["記事1"], article_count=1)
        ],
        total_articles=total,
        generated_at=datetime.now(),
    )


def _make_grouping(n: int = 1) -> GroupingResult:
    return GroupingResult(
        groups=[ArticleGroup(group_id=0, topic="テストトピック", article_indices=list(range(n)))]
    )


def _discord_mock():
    # Most orchestration tests do not exercise rendering/outbox internals.
    output = MagicMock()
    output.payloads.return_value = []
    return output


def _make_db(saved_source_ids: list[str] | None = None) -> MagicMock:
    """A DB mock whose save_batch() reports back what it was handed.

    save_batch() now returns a SaveResult and the pipeline drives mark-as-read /
    email bookkeeping off it, so a bare MagicMock (which yields an empty
    SaveResult.saved) would silently disable both.
    `saved_source_ids` narrows the result to simulate a partial save.
    """
    db = MagicMock()
    db.is_article_processed.return_value = False
    db.is_url_processed.return_value = False
    db.is_email_processed.return_value = False
    db.record_email_attempt.return_value = 1

    def save_batch(summaries, digest, embeddings=None):
        keys = [(article.source_type, article.source_id) for article, *_ in summaries]
        if saved_source_ids is None:
            return SaveResult(batch_id=1, saved=keys)
        kept = [key for key in keys if key[1] in saved_source_ids]
        return SaveResult(batch_id=1, saved=kept, failed=len(keys) - len(kept))

    db.save_batch.side_effect = save_batch
    return db


@pytest.fixture
def minimal_config() -> AppConfig:
    return AppConfig(
        llm=LLMConfig(model="test-model"),
        summarizer=SummarizerConfig(),
        discord=DiscordConfig(webhook_url=None),
    )


# ---------------------------------------------------------------------------
# Helpers to build a fully-patched run_pipeline call
# ---------------------------------------------------------------------------

def _run_with_patches(
    config,
    options: RunOptions,
    articles: list[Article],
    summaries: list[ArticleSummary] | None = None,
    *,
    db_mock=None,
    discord_mock=None,
    failed_email_uidls: set[str] | None = None,
):
    """Run run_pipeline with all external I/O patched out."""
    if summaries is None:
        summaries = [_make_summary() for _ in articles]

    digest = _make_digest(len(articles))
    grouping = _make_grouping(len(articles))

    db_instance = db_mock or _make_db()
    discord_instance = discord_mock or _discord_mock()

    with (
        patch("pipeline.MinifluxFetcher") as MockRss,
        patch("pipeline.EmailFetcher") as MockEmail,
        patch("pipeline.summarize_article", side_effect=summaries),
        patch("pipeline.group_articles", return_value=grouping),
        patch("pipeline.group_summaries", return_value=grouping),
        patch("pipeline.generate_digest", return_value=digest),
        patch("pipeline.create_database", return_value=db_instance),
        patch("pipeline.DiscordOutput", return_value=discord_instance),
    ):
        rss_instance = MagicMock()
        rss_instance.fetch.return_value = [a for a in articles if a.source_type == "rss"]
        MockRss.return_value = rss_instance

        email_instance = MagicMock()
        email_instance.fetch.return_value = [a for a in articles if a.source_type == "email"]
        email_instance.failed_uidls = failed_email_uidls or set()
        MockEmail.return_value = email_instance

        run_pipeline(config, options)

    return db_instance, discord_instance


# ---------------------------------------------------------------------------
# Optional email under `all`, and accurate Discord logging
# ---------------------------------------------------------------------------

class TestOptionalEmailAndDiscordLog:
    def test_all_skips_unconfigured_email_without_error(self, minimal_config, caplog):
        import logging

        with caplog.at_level(logging.INFO, logger="pipeline"):
            with (
                patch("pipeline.MinifluxFetcher") as MockRss,
                patch("pipeline.EmailFetcher") as MockEmail,
                patch("pipeline.create_database"),
                patch("pipeline.DiscordOutput", return_value=_discord_mock()),
            ):
                MockRss.return_value.fetch.return_value = []
                run_pipeline(minimal_config, RunOptions(dry_run=True))

        MockEmail.assert_not_called()
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_explicit_email_source_without_config_is_still_an_error(self, minimal_config, caplog):
        import logging

        with caplog.at_level(logging.ERROR, logger="pipeline"):
            with (
                patch("pipeline.MinifluxFetcher"),
                patch("pipeline.EmailFetcher", side_effect=ValueError("no email")) as MockEmail,
                patch("pipeline.create_database"),
                patch("pipeline.DiscordOutput", return_value=_discord_mock()),
            ):
                with pytest.raises(RunFailedError):
                    run_pipeline(minimal_config, RunOptions(dry_run=True, sources=frozenset({"email"})))

        MockEmail.assert_called_once()
        assert [r for r in caplog.records if r.levelno >= logging.ERROR]

    @pytest.mark.parametrize("webhook, expected, unexpected", [
        (None, "スキップ", "完了"),
        ("https://discord.example/hook", "完了", "スキップ"),
    ])
    def test_discord_completion_log_matches_what_happened(
        self, minimal_config, caplog, webhook, expected, unexpected
    ):
        import logging

        discord = _discord_mock()
        discord.webhook_url = webhook
        with caplog.at_level(logging.INFO, logger="pipeline"):
            _run_with_patches(
                minimal_config, RunOptions(dry_run=False), [_make_article("1")], discord_mock=discord
            )
        text = "\n".join(r.getMessage() for r in caplog.records if "Discord" in r.getMessage())
        assert expected in text
        assert unexpected not in text


# ---------------------------------------------------------------------------
# Empty article list returns early
# ---------------------------------------------------------------------------

class TestEmptyArticles:
    def test_empty_articles_returns_early_without_summarize(self, minimal_config):
        options = RunOptions(dry_run=True)

        with (
            patch("pipeline.MinifluxFetcher") as MockRss,
            patch("pipeline.EmailFetcher") as MockEmail,
            patch("pipeline.summarize_article") as mock_summarize,
            patch("pipeline.create_database"),
            patch("pipeline.DiscordOutput", return_value=_discord_mock()),
        ):
            MockRss.return_value.fetch.return_value = []
            MockEmail.return_value.fetch.return_value = []
            run_pipeline(minimal_config, options)

        mock_summarize.assert_not_called()


# ---------------------------------------------------------------------------
# A run that summarizes or saves nothing is an error, not a quiet success
# ---------------------------------------------------------------------------

class TestTotalFailure:
    """APIキー失効のような全件障害で、Job が「成功」扱いにならないようにする。"""

    def _run_all_failing(self, config, articles, db_instance):
        with (
            patch("pipeline.MinifluxFetcher") as MockRss,
            patch("pipeline.EmailFetcher") as MockEmail,
            patch("pipeline.summarize_article", side_effect=RuntimeError("401")),
            patch("pipeline.create_database", return_value=db_instance),
            patch("pipeline.DiscordOutput", return_value=_discord_mock()) as MockDiscord,
        ):
            MockRss.return_value.fetch.return_value = [
                a for a in articles if a.source_type == "rss"
            ]
            MockEmail.return_value.fetch.return_value = [
                a for a in articles if a.source_type == "email"
            ]
            with pytest.raises(RunFailedError):
                run_pipeline(config, RunOptions(dry_run=False))
        return MockDiscord

    def test_all_summaries_failing_raises(self, minimal_config):
        db_instance = _make_db(saved_source_ids=[])

        discord = self._run_all_failing(
            minimal_config, [_make_article("1"), _make_article("2")], db_instance
        )

        db_instance.save_batch.assert_not_called()
        discord.return_value.post.assert_not_called()

    def test_all_summaries_failing_records_no_email_attempt(self, minimal_config):
        """全件失敗は環境側の障害。メールの試行回数を消費させない。"""
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        db_instance = _make_db(saved_source_ids=[])

        self._run_all_failing(
            minimal_config,
            [_make_article(source_id="mail-1", source_type="email")],
            db_instance,
        )

        db_instance.record_email_attempt.assert_not_called()
        db_instance.mark_email_processed.assert_not_called()

    def test_all_saves_failing_raises(self, minimal_config):
        """要約できても1件も保存できなければ（DB障害など）異常終了する。"""
        db_instance = _make_db(saved_source_ids=[])

        with pytest.raises(RunFailedError):
            _run_with_db(
                minimal_config,
                RunOptions(dry_run=False),
                [_make_article("1"), _make_article(source_id="mail-1", source_type="email")],
                db_instance,
            )

        db_instance.record_email_attempt.assert_not_called()

    def test_dry_run_without_db_does_not_raise(self, minimal_config):
        """DBに書かない実行では、保存0件は失敗ではない。"""
        _run_with_db(
            minimal_config, RunOptions(dry_run=True), [_make_article("1")], _make_db()
        )

    def test_partial_failure_does_not_raise(self, minimal_config):
        """1件でも要約できれば従来どおり正常終了する。"""
        articles = [_make_article("1"), _make_article("2")]

        db_mock, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            summaries=[_make_summary(), RuntimeError("401")],
        )

        db_mock.save_batch.assert_called_once()


# ---------------------------------------------------------------------------
# dry_run skips DB and Discord
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_skips_db(self, minimal_config):
        articles = [_make_article()]
        db_mock = _make_db()

        db_mock, discord_mock = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=True),
            articles,
            db_mock=db_mock,
        )

        db_mock.save_batch.assert_not_called()

    def test_dry_run_skips_discord(self, minimal_config):
        articles = [_make_article()]
        discord_mock = _discord_mock()

        _, discord_mock = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=True),
            articles,
            discord_mock=discord_mock,
        )

        discord_mock.post.assert_not_called()


# ---------------------------------------------------------------------------
# forced_outputs={"discord"} under dry_run calls Discord but not DB
# ---------------------------------------------------------------------------

class TestForcedOutputs:
    def test_dry_run_forced_discord_calls_discord(self, minimal_config):
        articles = [_make_article()]
        discord_mock = _discord_mock()

        _, discord_mock = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=True, forced_outputs=frozenset({"discord"})),
            articles,
            discord_mock=discord_mock,
        )

        discord_mock.post.assert_called_once()

    def test_dry_run_forced_discord_skips_db(self, minimal_config):
        articles = [_make_article()]
        db_mock = _make_db()

        db_mock, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=True, forced_outputs=frozenset({"discord"})),
            articles,
            db_mock=db_mock,
        )

        db_mock.save_batch.assert_not_called()

    def test_forced_all_calls_both(self, minimal_config):
        articles = [_make_article()]
        db_mock = _make_db()
        discord_mock = _discord_mock()

        db_mock, discord_mock = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=True, forced_outputs=frozenset({"all"})),
            articles,
            db_mock=db_mock,
            discord_mock=discord_mock,
        )

        db_mock.save_batch.assert_called_once()
        discord_mock.post.assert_called_once()


# ---------------------------------------------------------------------------
# Non-dry-run — both DB and Discord are called
# ---------------------------------------------------------------------------

class TestNonDryRun:
    def test_non_dry_run_calls_db(self, minimal_config):
        articles = [_make_article()]
        db_mock = _make_db()

        db_mock, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            db_mock=db_mock,
        )

        db_mock.save_batch.assert_called_once()

    def test_non_dry_run_calls_discord(self, minimal_config):
        articles = [_make_article()]
        discord_mock = _discord_mock()

        _, discord_mock = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            discord_mock=discord_mock,
        )

        discord_mock.post.assert_called_once()

    def test_processed_articles_are_skipped(self, minimal_config):
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        db_mock = _make_db()
        db_mock.is_article_processed.side_effect = [True, False]

        db_mock, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            db_mock=db_mock,
        )

        saved = db_mock.save_batch.call_args.args[0]
        assert [article.source_id for article, *_ in saved] == ["2"]

    def test_article_count_is_limited_per_run(self, minimal_config):
        minimal_config.summarizer.max_articles_per_run = 1
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]

        db_mock, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
        )

        saved = db_mock.save_batch.call_args.args[0]
        assert len(saved) == 1
        assert saved[0][0].source_id == "1"


# ---------------------------------------------------------------------------
# Source filtering
# ---------------------------------------------------------------------------

class TestSourceFiltering:
    def test_rss_only_source_does_not_call_email_fetcher(self, minimal_config):
        options = RunOptions(dry_run=True, sources=frozenset({"rss"}))

        with (
            patch("pipeline.MinifluxFetcher") as MockRss,
            patch("pipeline.EmailFetcher") as MockEmail,
            patch("pipeline.summarize_article", return_value=_make_summary()),
            patch("pipeline.group_articles", return_value=_make_grouping()),
            patch("pipeline.generate_digest", return_value=_make_digest()),
            patch("pipeline.create_database"),
            patch("pipeline.DiscordOutput", return_value=_discord_mock()),
        ):
            MockRss.return_value.fetch.return_value = []
            run_pipeline(minimal_config, options)

        MockEmail.assert_not_called()

    def test_email_only_source_does_not_call_rss_fetcher(self, minimal_config):
        options = RunOptions(dry_run=True, sources=frozenset({"email"}))

        with (
            patch("pipeline.MinifluxFetcher") as MockRss,
            patch("pipeline.EmailFetcher") as MockEmail,
            patch("pipeline.summarize_article", return_value=_make_summary()),
            patch("pipeline.group_articles", return_value=_make_grouping()),
            patch("pipeline.generate_digest", return_value=_make_digest()),
            patch("pipeline.create_database") as MockDb,
            patch("pipeline.DiscordOutput", return_value=_discord_mock()),
        ):
            MockDb.return_value.is_article_processed.return_value = False
            MockEmail.return_value.fetch.return_value = []
            run_pipeline(minimal_config, options)

        MockRss.assert_not_called()


# ---------------------------------------------------------------------------
# Miniflux 既読化の後ろ倒し + ダイジェスト失敗時のグレースフルデグラデーション
# ---------------------------------------------------------------------------

class TestMinifluxMarkAsRead:
    def _run(self, config, options, articles, *, summarize_side_effect, generate_digest,
             db_instance=None):
        db_instance = db_instance or _make_db()
        discord_instance = _discord_mock()
        with (
            patch("pipeline.MinifluxFetcher") as MockRss,
            patch("pipeline.EmailFetcher") as MockEmail,
            patch("pipeline.summarize_article", side_effect=summarize_side_effect),
            patch("pipeline.group_articles", return_value=_make_grouping(len(articles))),
            patch("pipeline.generate_digest", **generate_digest),
            patch("pipeline.create_database", return_value=db_instance),
            patch("pipeline.DiscordOutput", return_value=discord_instance),
        ):
            rss_instance = MagicMock()
            rss_instance.fetch.return_value = [a for a in articles if a.source_type == "rss"]
            MockRss.return_value = rss_instance
            MockEmail.return_value.fetch.return_value = [a for a in articles if a.source_type == "email"]
            run_pipeline(config, options)
        return db_instance, discord_instance, rss_instance

    def test_digest_failure_still_persists_and_marks(self, minimal_config):
        """ダイジェスト失敗でも個別要約は保存され、成功記事は既読化され、Discordも呼ばれる。"""
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        db_instance, discord_instance, rss_instance = self._run(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            summarize_side_effect=[_make_summary(), _make_summary()],
            generate_digest={"side_effect": RuntimeError("digest boom")},
        )

        db_instance.save_batch.assert_called_once()
        assert len(db_instance.save_batch.call_args.args[0]) == 2
        rss_instance.mark_as_read.assert_called_once_with([1, 2])
        discord_instance.post.assert_called_once()

    def test_failed_summary_article_not_marked(self, minimal_config):
        """要約に失敗した記事は既読化対象に含まれない（記事単位）。"""
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        db_instance, _, rss_instance = self._run(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            summarize_side_effect=[_make_summary(), RuntimeError("summarize fail")],
            generate_digest={"return_value": _make_digest(1)},
        )

        db_instance.save_batch.assert_called_once()
        assert len(db_instance.save_batch.call_args.args[0]) == 1
        rss_instance.mark_as_read.assert_called_once_with([1])

    def test_dry_run_does_not_mark(self, minimal_config):
        """dry_run では既読化しない。"""
        articles = [_make_article(source_id="1")]
        _, _, rss_instance = self._run(
            minimal_config,
            RunOptions(dry_run=True),
            articles,
            summarize_side_effect=[_make_summary()],
            generate_digest={"return_value": _make_digest(1)},
        )

        rss_instance.mark_as_read.assert_not_called()

    def test_partially_saved_batch_only_marks_persisted_articles(self, minimal_config):
        """分割コミットで落ちた記事は既読化しない（次回の再取得に回す）。"""
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        _, _, rss_instance = self._run(
            minimal_config,
            RunOptions(dry_run=False),
            articles,
            summarize_side_effect=[_make_summary(), _make_summary()],
            generate_digest={"return_value": _make_digest(2)},
            db_instance=_make_db(saved_source_ids=["1"]),
        )

        rss_instance.mark_as_read.assert_called_once_with([1])


# ---------------------------------------------------------------------------
# 保存済みと判明した記事を取得元から外す（issue #27）
# ---------------------------------------------------------------------------

def _run_with_db(config, options, articles, db_instance):
    """run_pipeline を走らせ、MinifluxFetcher のモックを返す。"""
    with (
        patch("pipeline.MinifluxFetcher") as MockRss,
        patch("pipeline.EmailFetcher") as MockEmail,
        patch("pipeline.summarize_article", side_effect=lambda *a, **k: _make_summary()),
        patch("pipeline.group_articles", return_value=_make_grouping(len(articles))),
        patch("pipeline.generate_digest", return_value=_make_digest(len(articles))),
        patch("pipeline.create_database", return_value=db_instance),
        patch("pipeline.DiscordOutput", return_value=_discord_mock()),
    ):
        rss_instance = MagicMock()
        rss_instance.fetch.return_value = [a for a in articles if a.source_type == "rss"]
        MockRss.return_value = rss_instance
        MockEmail.return_value.fetch.return_value = [
            a for a in articles if a.source_type == "email"
        ]
        run_pipeline(config, options)
    return rss_instance


class TestProcessedArticlesAreMarkedRead:
    def test_already_processed_rss_is_marked_read_on_early_return(self, minimal_config):
        """全件が処理済みで早期returnする経路でも既読化する。

        定常状態はまさにこの経路（毎回取得→毎回フィルタで捨てる）なので、
        ここで既読化しないと未読の滞留は永久に解消されない。
        """
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        db_instance = _make_db()
        db_instance.is_article_processed.return_value = True

        rss_instance = _run_with_db(
            minimal_config, RunOptions(dry_run=False), articles, db_instance
        )

        rss_instance.mark_as_read.assert_called_once_with([1, 2])
        db_instance.save_batch.assert_not_called()

    def test_processed_and_new_articles_are_marked_separately(self, minimal_config):
        """処理済み分は除外直後に、新規分は保存後に既読化される。"""
        articles = [_make_article(source_id="1"), _make_article(source_id="2")]
        db_instance = _make_db()
        db_instance.is_article_processed.side_effect = [True, False]

        rss_instance = _run_with_db(
            minimal_config, RunOptions(dry_run=False), articles, db_instance
        )

        assert rss_instance.mark_as_read.call_args_list == [call([1]), call([2])]

    def test_processed_email_is_not_passed_to_mark_as_read(self, minimal_config):
        """MinifluxのIDは整数。email の source_id を混ぜてはいけない。"""
        articles = [_make_article(source_id="mail-1", source_type="email")]
        db_instance = _make_db()
        db_instance.is_article_processed.return_value = True

        rss_instance = _run_with_db(
            minimal_config, RunOptions(dry_run=False), articles, db_instance
        )

        rss_instance.mark_as_read.assert_not_called()


# ---------------------------------------------------------------------------
# 同一URLの重複排除
# ---------------------------------------------------------------------------

def _with_url(article: Article, url: str | None) -> Article:
    article.url = url
    return article


class TestUrlDeduplication:
    def test_same_url_from_two_feeds_is_processed_once(self, minimal_config):
        """同じ記事が別フィードから別 entry ID で降ってくるケース。

        entry ID ベースの `is_article_processed()` では素通りしてしまい、
        実際に同一URLの記事が保存されていた。
        """
        url = "https://www.bbc.co.uk/news/articles/cre40875r9vo"
        articles = [
            _with_url(_make_article(source_id="1"), url + "?at_medium=RSS&at_campaign=rss"),
            _with_url(_make_article(source_id="2"), url),
        ]
        db_instance = _make_db()

        db_instance, _ = _run_with_patches(
            minimal_config, RunOptions(dry_run=False), articles, db_mock=db_instance
        )

        saved = db_instance.save_batch.call_args.args[0]
        assert [article.source_id for article, *_ in saved] == ["1"]

    def test_duplicate_url_entry_is_marked_read_in_miniflux(self, minimal_config):
        """既読化しないと、重複エントリが毎回 Miniflux から降ってくる。"""
        url = "https://example.com/same"
        articles = [
            _with_url(_make_article(source_id="1"), url),
            _with_url(_make_article(source_id="2"), url),
        ]

        rss_instance = _run_with_db(
            minimal_config, RunOptions(dry_run=False), articles, _make_db()
        )

        # 重複分は除外直後に、保存された分は保存後に既読化される。
        assert rss_instance.mark_as_read.call_args_list == [call([2]), call([1])]

    def test_url_already_in_the_database_is_skipped(self, minimal_config):
        """バッチを跨いだ重複。grouper は1回の実行内でしか働かないのでここで落とす。"""
        articles = [_make_article(source_id="1")]
        db_instance = _make_db()
        db_instance.is_url_processed.return_value = True

        db_instance, _ = _run_with_patches(
            minimal_config, RunOptions(dry_run=False), articles, db_mock=db_instance
        )

        db_instance.save_batch.assert_not_called()

    def test_articles_without_a_url_are_never_deduplicated(self, minimal_config):
        """メール記事は URL を持たない。全部が重複扱いされては困る。"""
        articles = [
            _with_url(_make_article(source_id="mail-1", source_type="email"), None),
            _with_url(_make_article(source_id="mail-2", source_type="email"), None),
        ]
        db_instance = _make_db()

        db_instance, _ = _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"email"})),
            articles,
            db_mock=db_instance,
        )

        saved = db_instance.save_batch.call_args.args[0]
        assert [article.source_id for article, *_ in saved] == ["mail-1", "mail-2"]


# ---------------------------------------------------------------------------
# クラスタ内のカテゴリ統一
# ---------------------------------------------------------------------------

class TestUnifyGroupCategories:
    @staticmethod
    def _pairs(categories: list[str], published: list[int] | None = None):
        pairs = []
        for i, category in enumerate(categories):
            article = _make_article(source_id=str(i))
            if published is not None:
                article.published_at = datetime(2026, 1, 1 + published[i])
            summary = _make_summary()
            summary.category = category
            pairs.append((article, summary))
        return pairs

    def test_majority_category_wins(self):
        pairs = self._pairs(["政治・社会", "政治・社会", "事件・事故・災害"])
        group_map = {0: (0, "topic"), 1: (0, "topic"), 2: (0, "topic")}

        changed = unify_group_categories(pairs, group_map)

        assert changed == 1
        assert {s.category for _, s in pairs} == {"政治・社会"}

    def test_tie_is_broken_by_the_oldest_article(self):
        """同数のときは公開が最も古い記事に寄せる。実行ごとに揺れないようにするため。"""
        pairs = self._pairs(["環境", "社会"], published=[5, 1])
        group_map = {0: (0, "topic"), 1: (0, "topic")}

        unify_group_categories(pairs, group_map)

        assert [s.category for _, s in pairs] == ["社会", "社会"]

    def test_tie_ignores_the_oldest_article_of_a_losing_category(self):
        """A2・B2・C1 で C が最古でも、勝つのは同票の A か B。C に寄せてはいけない。"""
        pairs = self._pairs(
            ["環境", "環境", "社会", "社会", "科学"], published=[4, 5, 2, 3, 1]
        )
        group_map = {i: (0, "topic") for i in range(5)}

        unify_group_categories(pairs, group_map)

        assert {s.category for _, s in pairs} == {"社会"}

    def test_separate_groups_are_untouched(self):
        pairs = self._pairs(["環境", "社会"])
        group_map = {0: (0, "a"), 1: (1, "b")}

        assert unify_group_categories(pairs, group_map) == 0
        assert [s.category for _, s in pairs] == ["環境", "社会"]

    def test_ungrouped_articles_are_untouched(self):
        """group_id が None なのはグルーピング失敗時。None 同士は無関係。"""
        pairs = self._pairs(["環境", "社会"])

        assert unify_group_categories(pairs, {}) == 0
        assert [s.category for _, s in pairs] == ["環境", "社会"]

    def test_already_consistent_group_reports_no_change(self):
        pairs = self._pairs(["社会", "社会"])
        group_map = {0: (0, "topic"), 1: (0, "topic")}

        assert unify_group_categories(pairs, group_map) == 0


# ---------------------------------------------------------------------------
# メールの試行回数カウンタ（issue #27 / poison message 対策）
# ---------------------------------------------------------------------------

class TestEmailAttemptReconciliation:
    # 全件失敗は試行回数に数えない（TestTotalFailure）ため、ここでは別の記事を1件
    # 保存させて「そのメールだけが失敗した」部分失敗を作る。
    def test_unsaved_email_records_an_attempt(self, minimal_config):
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        articles = [
            _make_article(source_id="mail-ok", source_type="email"),
            _make_article(source_id="mail-1", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-ok"])  # 保存に失敗した

        _run_with_db(minimal_config, RunOptions(dry_run=False), articles, db_instance)

        db_instance.record_email_attempt.assert_called_once_with("mail-1")
        db_instance.mark_email_processed.assert_not_called()

    def test_unparsable_email_records_an_attempt_even_with_no_articles(self, minimal_config):
        """解析に失敗したメールは Article にならない。新着なしの早期returnでも数える。"""
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        db_instance = _make_db()

        _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            [],
            db_mock=db_instance,
            failed_email_uidls={"mail-broken"},
        )

        db_instance.record_email_attempt.assert_called_once_with("mail-broken")

    def test_unparsable_email_is_given_up_at_the_limit(self, minimal_config):
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=2
        )
        db_instance = _make_db()
        db_instance.record_email_attempt.return_value = 2

        _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            [],
            db_mock=db_instance,
            failed_email_uidls={"mail-broken"},
        )

        db_instance.mark_email_processed.assert_called_once_with("mail-broken")

    def test_unparsable_email_give_up_failure_does_not_abort_the_run(self, minimal_config):
        """打ち切りの書き込みが失敗しても、RSS を含む残りの処理は続ける。"""
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=1
        )
        db_instance = _make_db()
        db_instance.mark_email_processed.side_effect = RuntimeError("firestore down")

        _run_with_patches(
            minimal_config,
            RunOptions(dry_run=False),
            [_make_article(source_id="1")],
            db_mock=db_instance,
            failed_email_uidls={"mail-broken"},
        )

        db_instance.save_batch.assert_called_once()

    def test_unparsable_given_up_email_is_deleted_with_the_saved_ones(self, minimal_config):
        """打ち切った分の削除は保存後の削除と1回のPOP3セッションにまとめる。"""
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=1
        )
        db_instance = _make_db()

        with patch("pipeline.delete_processed_emails") as mock_delete:
            _run_with_patches(
                minimal_config,
                RunOptions(dry_run=False),
                [_make_article(source_id="mail-ok", source_type="email")],
                db_mock=db_instance,
                failed_email_uidls={"mail-broken"},
            )

        mock_delete.assert_called_once()
        assert mock_delete.call_args.args[1] == {"mail-ok", "mail-broken"}

    def test_saved_email_records_no_attempt(self, minimal_config):
        articles = [_make_article(source_id="mail-1", source_type="email")]
        db_instance = _make_db()

        _run_with_db(minimal_config, RunOptions(dry_run=False), articles, db_instance)

        db_instance.record_email_attempt.assert_not_called()

    def test_attempt_limit_marks_the_email_processed(self, minimal_config):
        """恒久的に失敗するメールを毎回フルRETRし続けないよう打ち切る。"""
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=2
        )
        articles = [
            _make_article(source_id="mail-ok", source_type="email"),
            _make_article(source_id="mail-1", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-ok"])
        db_instance.record_email_attempt.return_value = 2

        _run_with_db(minimal_config, RunOptions(dry_run=False), articles, db_instance)

        db_instance.mark_email_processed.assert_called_once_with("mail-1")

    def test_attempt_limit_comes_from_config(self, minimal_config):
        """上限は設定値。既定の3ではなく config の値で判定する。"""
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=10
        )
        articles = [
            _make_article(source_id="mail-ok", source_type="email"),
            _make_article(source_id="mail-1", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-ok"])
        db_instance.record_email_attempt.return_value = 4

        _run_with_db(minimal_config, RunOptions(dry_run=False), articles, db_instance)

        db_instance.mark_email_processed.assert_not_called()

    def test_carried_over_email_records_no_attempt(self, minimal_config):
        """繰り越された（要約すら試みていない）メールでリトライ枠を消費しない。"""
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        minimal_config.summarizer.max_articles_per_run = 2
        articles = [
            _make_article(source_id="mail-ok", source_type="email"),
            _make_article(source_id="mail-1", source_type="email"),
            _make_article(source_id="mail-2", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-ok"])

        _run_with_db(minimal_config, RunOptions(dry_run=False), articles, db_instance)

        db_instance.record_email_attempt.assert_called_once_with("mail-1")

    def test_summarize_failure_records_an_attempt(self, minimal_config):
        articles = [
            _make_article(source_id="mail-ok", source_type="email"),
            _make_article(source_id="mail-1", source_type="email"),
        ]
        db_instance = _make_db()

        with (
            patch("pipeline.MinifluxFetcher"),
            patch("pipeline.EmailFetcher") as MockEmail,
            patch(
                "pipeline.summarize_article",
                side_effect=[_make_summary(), RuntimeError("boom")],
            ),
            patch("pipeline.group_articles", return_value=_make_grouping(1)),
            patch("pipeline.generate_digest", return_value=_make_digest(1)),
            patch("pipeline.create_database", return_value=db_instance),
            patch("pipeline.DiscordOutput", return_value=_discord_mock()),
        ):
            MockEmail.return_value.fetch.return_value = articles
            run_pipeline(minimal_config, RunOptions(dry_run=False, sources=frozenset({"email"})))

        db_instance.record_email_attempt.assert_called_once_with("mail-1")

    def test_dry_run_records_no_attempt(self, minimal_config):
        articles = [_make_article(source_id="mail-1", source_type="email")]
        db_instance = _make_db()

        _run_with_db(minimal_config, RunOptions(dry_run=True), articles, db_instance)

        db_instance.record_email_attempt.assert_not_called()
        db_instance.mark_email_processed.assert_not_called()

    def test_returns_the_uidls_it_gave_up_on(self):
        """打ち切ったUIDLを返す。呼び出し側はこれを削除対象に含める。"""
        db_instance = _make_db(saved_source_ids=[])
        db_instance.record_email_attempt.side_effect = [3, 1]

        given_up = reconcile_email_attempts(
            db_instance,
            attempted_uidls={"mail-1", "mail-2"},
            saved_uidls=set(),
            options=RunOptions(dry_run=False),
            max_attempts=3,
        )

        assert given_up == {"mail-1"}

    def test_returns_empty_set_when_db_writes_are_skipped(self):
        given_up = reconcile_email_attempts(
            _make_db(),
            attempted_uidls={"mail-1"},
            saved_uidls=set(),
            options=RunOptions(dry_run=True),
            max_attempts=1,
        )

        assert given_up == set()


# ---------------------------------------------------------------------------
# 処理済みメールのサーバからの削除（email.delete_after_processing）
# ---------------------------------------------------------------------------

def _run_with_email_mock(config, options, articles, db_instance, email_instance=None):
    """run_pipeline を走らせ、EmailFetcher のモックを返す。"""
    email_instance = email_instance or MagicMock()
    with (
        patch("pipeline.MinifluxFetcher"),
        patch("pipeline.EmailFetcher") as MockEmail,
        patch("pipeline.summarize_article", side_effect=lambda *a, **k: _make_summary()),
        patch("pipeline.group_articles", return_value=_make_grouping(len(articles))),
        patch("pipeline.generate_digest", return_value=_make_digest(len(articles))),
        patch("pipeline.create_database", return_value=db_instance),
        patch("pipeline.DiscordOutput", return_value=_discord_mock()),
    ):
        email_instance.fetch.return_value = [
            a for a in articles if a.source_type == "email"
        ]
        MockEmail.return_value = email_instance
        run_pipeline(config, options)
    return email_instance


class TestEmailDeletion:
    """削除の可否は EmailFetcher 側の設定判断。pipeline は「何を渡すか」を決める。"""

    def test_saved_emails_are_handed_to_the_fetcher(self, minimal_config):
        articles = [
            _make_article(source_id="mail-1", source_type="email"),
            _make_article(source_id="mail-2", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-1", "mail-2"])

        email_instance = _run_with_email_mock(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"email"})),
            articles,
            db_instance,
        )

        email_instance.delete_messages.assert_called_once_with({"mail-1", "mail-2"})

    def test_failed_email_is_left_on_the_server(self, minimal_config):
        """保存できなかったメールは残す。次回の再試行に必要。"""
        articles = [
            _make_article(source_id="mail-1", source_type="email"),
            _make_article(source_id="mail-2", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-1"])

        email_instance = _run_with_email_mock(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"email"})),
            articles,
            db_instance,
        )

        email_instance.delete_messages.assert_called_once_with({"mail-1"})

    def test_given_up_email_is_deleted_too(self, minimal_config):
        """試行上限で打ち切ったメールは二度と取得しないので、残す意味がない。"""
        minimal_config.email = EmailConfig(
            host="pop.example.com", username="u", password="p", max_fetch_attempts=2
        )
        articles = [
            _make_article(source_id="mail-1", source_type="email"),
            _make_article(source_id="mail-2", source_type="email"),
        ]
        db_instance = _make_db(saved_source_ids=["mail-1"])
        db_instance.record_email_attempt.return_value = 2

        email_instance = _run_with_email_mock(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"email"})),
            articles,
            db_instance,
        )

        email_instance.delete_messages.assert_called_once_with({"mail-1", "mail-2"})

    def test_fetcher_failure_does_not_break_the_run(self, minimal_config):
        """削除は後片付け。失敗しても保存済みの実行を壊さない。"""
        articles = [_make_article(source_id="mail-1", source_type="email")]
        db_instance = _make_db(saved_source_ids=["mail-1"])

        failing_fetcher = MagicMock()
        failing_fetcher.delete_messages.side_effect = OSError("boom")

        # 例外が伝播しないこと（伝播すれば run_pipeline がここで落ちる）
        email_instance = _run_with_email_mock(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"email"})),
            articles,
            db_instance,
            email_instance=failing_fetcher,
        )

        email_instance.delete_messages.assert_called_once()
        db_instance.save_batch.assert_called_once()

    def test_rss_only_run_does_not_touch_email(self, minimal_config):
        articles = [_make_article(source_id="1")]
        db_instance = _make_db(saved_source_ids=["1"])

        email_instance = _run_with_email_mock(
            minimal_config,
            RunOptions(dry_run=False, sources=frozenset({"rss"})),
            articles,
            db_instance,
        )

        email_instance.delete_messages.assert_not_called()


# ---------------------------------------------------------------------------
# max_articles_per_run のソース間公平配分（issue #27）
# ---------------------------------------------------------------------------

class TestSelectArticles:
    def test_under_the_limit_returns_everything_unchanged(self):
        articles = [_make_article(source_id=str(i)) for i in range(3)]
        assert select_articles(articles, 10) == articles

    def test_single_source_keeps_the_original_order(self):
        articles = [_make_article(source_id=str(i)) for i in range(5)]
        selected = select_articles(articles, 3)
        assert [a.source_id for a in selected] == ["0", "1", "2"]

    def test_rss_cannot_starve_email(self):
        """RSSが枠を独占してEmailが永久に処理されない状態を作らない。"""
        articles = [_make_article(source_id=f"rss-{i}") for i in range(10)]
        articles += [
            _make_article(source_id=f"mail-{i}", source_type="email") for i in range(10)
        ]

        selected = select_articles(articles, 4)

        assert len(selected) == 4
        assert sum(1 for a in selected if a.source_type == "rss") == 2
        assert sum(1 for a in selected if a.source_type == "email") == 2

    def test_spare_capacity_spills_to_the_other_source(self):
        """記事数の少ないソースが使わなかった枠は他ソースへ回す。"""
        articles = [_make_article(source_id=f"rss-{i}") for i in range(10)]
        articles += [_make_article(source_id="mail-0", source_type="email")]

        selected = select_articles(articles, 5)

        assert len(selected) == 5
        assert sum(1 for a in selected if a.source_type == "email") == 1


class TestFetchFailureContract:
    @pytest.mark.parametrize("rss_error,email_error,raises", [
        (True, True, True),
        (True, False, False),  # successful empty mailbox is not a failed source
        (False, True, False),
        (False, False, False),
    ])
    def test_source_outcomes(self, minimal_config, rss_error, email_error, raises):
        from fetchers.base import FetchError
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        with (
            patch("pipeline.MinifluxFetcher") as rss,
            patch("pipeline.EmailFetcher") as email,
            patch("pipeline.create_database", return_value=_make_db()),
            patch("pipeline.summarize_article") as summarize,
        ):
            rss.return_value.fetch.side_effect = FetchError("RSS down") if rss_error else None
            rss.return_value.fetch.return_value = []
            email.return_value.fetch.side_effect = FetchError("POP3 down") if email_error else None
            email.return_value.fetch.return_value = []
            email.return_value.failed_uidls = set()
            if raises:
                with pytest.raises(RunFailedError):
                    run_pipeline(minimal_config, RunOptions())
            else:
                run_pipeline(minimal_config, RunOptions())
            summarize.assert_not_called()

    def test_failed_only_configured_source_is_not_empty_success(self, minimal_config):
        with (
            patch("pipeline.MinifluxFetcher", side_effect=ValueError("missing config")),
            patch("pipeline.create_database", return_value=_make_db()),
        ):
            with pytest.raises(RunFailedError):
                run_pipeline(minimal_config, RunOptions())

    def test_partial_email_fetch_preserves_articles_without_transport_retry(self, minimal_config):
        from fetchers.base import FetchError
        article = _make_article("mail-ok", "email")
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        db = _make_db()
        email = MagicMock()
        email.fetch.side_effect = FetchError("RETR disconnected", [article])
        email.failed_uidls = set()
        _run_with_email_mock(minimal_config, RunOptions(sources=frozenset({"email"})),
                             [article], db, email)
        assert db.save_batch.call_args.args[0][0][0] == article
        db.record_email_attempt.assert_not_called()
        email.delete_messages.assert_called_once_with({"mail-ok"})


class TestRaisedStorageFailure:
    def test_real_sqlite_insert_failure_never_exhausts_email_retries(self, minimal_config, tmp_path):
        from outputs.database import Database
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p",
                                          delete_after_processing=True)
        db = Database(db_path=str(tmp_path / "failure.db"))
        # Fail the article insert, while leaving retry/processed tables fully writable.
        with db.get_connection() as conn:
            conn.execute("""CREATE TRIGGER reject_article BEFORE INSERT ON article_summaries
                          BEGIN SELECT RAISE(FAIL, 'storage unavailable'); END""")
            conn.commit()
        email = MagicMock()
        email.failed_uidls = set()
        article = _make_article("mail-1", "email")
        for _ in range(4):
            with pytest.raises(RunFailedError, match="データベース"):
                _run_with_email_mock(minimal_config, RunOptions(sources=frozenset({"email"})),
                                     [article], db, email)
            assert not db.is_email_processed("mail-1")
            with db.get_connection() as conn:
                assert conn.execute("SELECT COUNT(*) FROM email_attempts").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM article_summaries").fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
        email.delete_messages.assert_not_called()
        # A later healthy run can still save the original message.
        with db.get_connection() as conn:
            conn.execute("DROP TRIGGER reject_article")
            conn.commit()
        _run_with_email_mock(minimal_config, RunOptions(sources=frozenset({"email"})),
                             [article], db, email)
        assert db.is_email_processed("mail-1")
        email.delete_messages.assert_called_once_with({"mail-1"})

    def test_post_save_exception_keeps_confirmed_saved_outcome(self, minimal_config):
        minimal_config.email = EmailConfig(host="pop.example.com", username="u", password="p")
        db = _make_db(saved_source_ids=["mail-ok"])
        discord = _discord_mock()
        discord.post.side_effect = RuntimeError("output aborted")
        with patch("pipeline.delete_processed_emails") as delete:
            with pytest.raises(RunFailedError, match="出力"):
                _run_with_patches(minimal_config, RunOptions(),
                                  [_make_article("mail-ok", "email"),
                                   _make_article("mail-pending", "email")],
                                  db_mock=db, discord_mock=discord)
        db.record_email_attempt.assert_not_called()
        db.mark_email_processed.assert_not_called()
        assert delete.call_args.args[1] == {"mail-ok"}

    @pytest.mark.parametrize("failure", [RuntimeError("stage aborted"), KeyboardInterrupt()])
    def test_unexpected_abort_does_not_charge_message_retries(self, minimal_config, failure):
        db = _make_db()
        with patch("pipeline._process", side_effect=failure):
            with pytest.raises(type(failure)):
                _run_with_patches(minimal_config, RunOptions(sources=frozenset({"email"})),
                                  [_make_article("mail-1", "email")], db_mock=db)
        db.record_email_attempt.assert_not_called()
        db.mark_email_processed.assert_not_called()


def test_fetch_contract_tracks_partial_source_success(minimal_config):
    from fetchers.base import FetchError
    from pipeline import fetch_articles
    article = _make_article("1")
    with (
        patch("pipeline.MinifluxFetcher") as rss,
        patch("pipeline.EmailFetcher") as email,
    ):
        rss.return_value.fetch.return_value = [article]
        email.return_value.fetch.side_effect = FetchError("POP3 down")
        fetched = fetch_articles(RunOptions(), _make_db(), email_configured=True)
    assert fetched.articles == [article]
    assert fetched.succeeded_sources == {"rss"}
    assert fetched.failed_sources == {"email"}
    assert not fetched.total_failure

class TestDurableDeliveryRecovery:
    def test_next_empty_run_sends_saved_payload_without_llm(self, minimal_config, tmp_path):
        from outputs.database import Database
        db = Database(str(tmp_path / 'outbox.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        payload = {'embeds': [{'description': 'immutable digest'}]}
        output.payloads.return_value = [payload]
        output.send_payload.side_effect = RuntimeError('temporary failure')
        with pytest.raises(RunFailedError, match='出力'):
            _run_with_patches(minimal_config, RunOptions(), [_make_article('1')],
                              db_mock=db, discord_mock=output)
        assert db.is_article_processed('rss', '1')
        pending = db.pending_deliveries()
        assert len(pending) == 1
        db.update_delivery(pending[0]['id'], 0, 0, 1)
        output.send_payload.side_effect = None
        output.send_payload.reset_mock()
        with (patch('pipeline.create_database', return_value=db),
              patch('pipeline.DiscordOutput', return_value=output),
              patch('pipeline.fetch_articles', return_value=FetchResult([], None, None)),
              patch('pipeline.summarize_article') as summarize):
            run_pipeline(minimal_config, RunOptions())
        summarize.assert_not_called()
        output.send_payload.assert_called_once_with(payload)
        assert db.pending_deliveries() == []

    @pytest.mark.parametrize('options', [RunOptions(dry_run=True),
        RunOptions(dry_run=True, forced_outputs=frozenset({'db'})),
        RunOptions(dry_run=True, forced_outputs=frozenset({'discord'}))])
    def test_dry_runs_do_not_drain_existing_outbox(self, minimal_config, tmp_path, options):
        from outputs.database import Database
        from outputs.delivery import new_delivery
        db = Database(str(tmp_path / 'dry-outbox.db'))
        db.save_batch([(_make_article('old'), _make_summary(), None, None)],
                      _make_digest(1), delivery=new_delivery([{'embeds': []}]))
        before = db.pending_deliveries()
        output = _discord_mock()
        with (patch('pipeline.create_database', return_value=db),
              patch('pipeline.DiscordOutput', return_value=output),
              patch('pipeline.fetch_articles', return_value=FetchResult([], None, None))):
            run_pipeline(minimal_config, options)
        output.send_payload.assert_not_called()
        assert db.pending_deliveries() == before

    def test_oversized_delivery_still_saves_and_posts_directly(self, minimal_config, tmp_path):
        from outputs.database import Database
        from outputs.delivery import DeliveryTooLarge
        db = Database(str(tmp_path / 'oversized.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.payloads.return_value = [{'content': 'x'}]
        output.post.return_value = 1
        with patch('pipeline.new_delivery', side_effect=DeliveryTooLarge('Discord delivery exceeds 512 KiB')):
            _run_with_patches(minimal_config, RunOptions(), [_make_article('1')],
                              db_mock=db, discord_mock=output)
        assert db.is_article_processed('rss', '1')
        assert db.pending_deliveries() == []
        output.post.assert_called_once()

    def test_mark_read_failure_is_reported_after_direct_post(self, minimal_config, tmp_path):
        from outputs.database import Database
        from outputs.delivery import DeliveryTooLarge
        db = Database(str(tmp_path / 'mark-read.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.post.return_value = 1
        rss = MagicMock()
        rss.mark_as_read.side_effect = RuntimeError('miniflux down')
        with (patch('pipeline.new_delivery', side_effect=DeliveryTooLarge('too big')),
              patch('pipeline.create_database', return_value=db),
              patch('pipeline.DiscordOutput', return_value=output),
              patch('pipeline.fetch_articles',
                    return_value=FetchResult([_make_article('1')], rss, None)),
              patch('pipeline.summarize_article', return_value=_make_summary()),
              patch('pipeline.group_articles', return_value=_make_grouping()),
              patch('pipeline.generate_digest', return_value=_make_digest(1))):
            with pytest.raises(RunFailedError, match='既読化'):
                run_pipeline(minimal_config, RunOptions())
        output.post.assert_called_once()
        assert db.is_article_processed('rss', '1')

    def test_payload_render_error_still_saves_articles(self, minimal_config, tmp_path):
        from outputs.database import Database
        db = Database(str(tmp_path / 'render.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.payloads.side_effect = KeyError('broken embed')
        output.post.side_effect = KeyError('broken embed')
        with pytest.raises(RunFailedError, match='出力'):
            _run_with_patches(minimal_config, RunOptions(), [_make_article('1')],
                              db_mock=db, discord_mock=output)
        assert db.is_article_processed('rss', '1')

    def test_nothing_saved_skips_discord(self, minimal_config):
        db = _make_db()
        db.save_batch = MagicMock(return_value=SaveResult(batch_id=None, saved=[], failed=1))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.payloads.return_value = [{'content': 'x'}]
        with patch('pipeline.drain_deliveries', return_value=0) as drain:
            with pytest.raises(RunFailedError, match='1件も保存できませんでした'):
                _run_with_patches(minimal_config, RunOptions(), [_make_article('1')],
                                  db_mock=db, discord_mock=output)
        db.save_batch.assert_called_once()
        output.post.assert_not_called()
        output.send_payload.assert_not_called()
        assert drain.call_count == 1  # startup recovery only, not after the failed save

    def test_mark_read_failure_after_outbox_drain(self, minimal_config, tmp_path):
        from outputs.database import Database
        db = Database(str(tmp_path / 'mark-read-outbox.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.payloads.return_value = [{'content': 'digest'}]
        rss = MagicMock()
        rss.mark_as_read.side_effect = RuntimeError('miniflux down')
        with (patch('pipeline.create_database', return_value=db),
              patch('pipeline.DiscordOutput', return_value=output),
              patch('pipeline.fetch_articles',
                    return_value=FetchResult([_make_article('1')], rss, None)),
              patch('pipeline.summarize_article', return_value=_make_summary()),
              patch('pipeline.group_articles', return_value=_make_grouping()),
              patch('pipeline.generate_digest', return_value=_make_digest(1))):
            with pytest.raises(RunFailedError, match='既読化') as caught:
                run_pipeline(minimal_config, RunOptions())
        output.send_payload.assert_called_once_with({'content': 'digest'})
        assert db.pending_deliveries() == []
        assert caught.value.saved_result is not None and caught.value.saved_result.saved

    def test_full_outbox_stops_before_llm_calls(self, minimal_config, tmp_path):
        from outputs.database import Database
        from outputs.delivery import MAX_PENDING
        db = Database(str(tmp_path / 'full.db'))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        with (patch('pipeline.create_database', return_value=db),
              patch('pipeline.DiscordOutput', return_value=output),
              patch('pipeline.drain_deliveries', return_value=0),
              patch.object(db, 'pending_deliveries', return_value=[{}] * MAX_PENDING),
              patch('pipeline.fetch_articles',
                    return_value=FetchResult([_make_article('1')], None, None)),
              patch('pipeline.summarize_article') as summarize):
            with pytest.raises(RunFailedError, match='上限'):
                run_pipeline(minimal_config, RunOptions())
        summarize.assert_not_called()
        assert not db.is_article_processed('rss', '1')

    def test_processed_uidls_cleaned_on_empty_run(self, minimal_config):
        email = MagicMock()
        email.failed_uidls = set()
        email.processed_uidls = {'previously-saved', 'previously-given-up'}
        with (patch('pipeline.create_database', return_value=_make_db()),
              patch('pipeline.DiscordOutput', return_value=_discord_mock()),
              patch('pipeline.fetch_articles', return_value=FetchResult([], None, email))):
            run_pipeline(minimal_config, RunOptions())
        email.delete_messages.assert_called_once_with(email.processed_uidls)

    def test_pending_400_does_not_prevent_fresh_persistence(self, minimal_config, tmp_path):
        import httpx
        from outputs.database import Database
        from outputs.delivery import new_delivery
        db = Database(str(tmp_path / 'invalid-outbox.db'))
        db.save_batch([(_make_article('old'), _make_summary(), None, None)],
                      _make_digest(1), delivery=new_delivery([{'invalid': 'old payload'}]))
        output = _discord_mock()
        output.webhook_url = 'https://discord.example/hook'
        output.payloads.return_value = [{'content': 'new digest'}]
        request = httpx.Request('POST', output.webhook_url)
        response = httpx.Response(400, request=request)
        output.send_payload.side_effect = httpx.HTTPStatusError('bad payload', request=request, response=response)
        with pytest.raises(RunFailedError, match='保留中'):
            _run_with_patches(minimal_config, RunOptions(), [_make_article('2')],
                              db_mock=db, discord_mock=output)
        assert db.is_article_processed('rss', '2')
        assert len(db.pending_deliveries()) == 2

    @pytest.mark.parametrize('failure, expected', [('status', 'HTTP 400'), ('rate_limit', 'HTTP 429'), ('network', 'ConnectError')])
    @pytest.mark.parametrize('fresh', [False, True])
    def test_recovery_logs_never_include_webhook_secret(self, minimal_config, tmp_path, caplog, monkeypatch, failure, expected, fresh):
        import httpx
        import logging
        import logger as logging_module
        from outputs.database import Database
        from outputs.delivery import new_delivery
        from outputs.discord_output import DiscordOutput
        secret = 'synthetic-secret-do-not-log-827364'
        url = f'https://discord.example/api/webhooks/123/{secret}?thread_id=456'
        db = Database(str(tmp_path / 'secret-outbox.db'))
        db.save_batch([(_make_article('1'), _make_summary(), None, None)],
                      _make_digest(1), delivery=new_delivery([{'content': 'test'}]))
        output = DiscordOutput()
        output.webhook_url = url

        def transport(request):
            if failure == 'network':
                raise httpx.ConnectError(f'cannot connect to {request.url}', request=request)
            return httpx.Response(429 if failure == 'rate_limit' else 400,
                                  json={'retry_after': 600}, request=request)

        def post(request_url, **kwargs):
            with httpx.Client(transport=httpx.MockTransport(transport)) as client:
                return client.post(request_url, **kwargs)

        root = logging.getLogger()
        handlers = list(root.handlers)
        monkeypatch.setattr(root, 'level', root.level)
        for name in ('httpx', 'httpcore'):
            log = logging.getLogger(name)
            monkeypatch.setattr(log, 'level', log.level)
        try:
            with (patch.object(logging_module.config.logging, 'level', 'INFO'),
                  patch('pipeline.create_database', return_value=db),
                  patch('pipeline.DiscordOutput', return_value=output),
                  patch('pipeline.fetch_articles', return_value=FetchResult([_make_article('2')] if fresh else [], None, None)),
                  patch('pipeline.summarize_article', return_value=_make_summary()),
                  patch('pipeline.group_articles', return_value=_make_grouping()),
                  patch('pipeline.generate_digest', return_value=_make_digest(1)),
                  patch('outputs.discord_output.httpx.post', side_effect=post)):
                logging_module.setup_logging()
                with pytest.raises(RunFailedError) as caught:
                    run_pipeline(minimal_config, RunOptions())
                # main.py reports the wrapper plus a redacted description of its cause.
                from outputs.delivery import describe_failure
                logging.getLogger('main').error('%s (原因: %s)', caught.value,
                                                describe_failure(caught.value.__cause__))
            assert expected in caplog.text
            assert secret not in caplog.text
            assert url not in caplog.text
            assert 'Traceback' not in caplog.text
            assert db.pending_deliveries()[0]['attempts'] == 1
            if fresh:
                assert db.is_article_processed('rss', '2')
        finally:
            for handler in list(root.handlers):
                if handler not in handlers:
                    root.removeHandler(handler)
                    handler.close()


def test_rss_retry_limit_survives_restarts_and_failed_ack(tmp_path, minimal_config):
    from outputs.database import Database

    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=2
    )
    path = tmp_path / "rss.db"
    rss = MagicMock()
    rss.fetch.return_value = [_make_article("47")]
    rss.mark_as_read.side_effect = [False, True]
    with (
        patch("pipeline.create_database", side_effect=lambda **_: Database(path)),
        patch("pipeline.MinifluxFetcher", return_value=rss),
        patch("pipeline.summarize_article", side_effect=llm_client.InvalidModelOutput("bad output")) as summarize,
    ):
        options = RunOptions(sources=frozenset({"rss"}))
        with pytest.raises(RunFailedError):
            run_pipeline(minimal_config, options)
        rss.mark_as_read.assert_not_called()
        assert Database(path).rss_failure_counts([47]) == {47: 1}
        with pytest.raises(RunFailedError):
            run_pipeline(minimal_config, options)
        assert Database(path).rss_failure_counts([47]) == {47: 2}
        run_pipeline(minimal_config, options)
        assert summarize.call_count == 2
        assert rss.mark_as_read.call_args_list == [call([47]), call([47])]
        assert Database(path).rss_failure_counts([47]) == {}
        assert not Database(path).is_article_processed("rss", "47")


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("invalid configuration")])
def test_rss_infrastructure_errors_do_not_consume_attempts(minimal_config, error):
    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=1
    )
    db = _make_db()
    db.rss_failure_counts.return_value = {}
    with pytest.raises(RunFailedError):
        _run_with_patches(minimal_config, RunOptions(), [_make_article()], [error], db_mock=db)
    db.set_rss_failures.assert_not_called()


def test_rss_failure_reset_and_email_isolation(minimal_config):
    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=3
    )
    db = _make_db()
    db.rss_failure_counts.return_value = {1: 1}
    broken = llm_client.InvalidModelOutput("bad output")
    _run_with_patches(
        minimal_config, RunOptions(), [_make_article(), _make_article("2"), _make_article("uid", "email")],
        [_make_summary(), broken, broken], db_mock=db,
    )
    db.rss_failure_counts.assert_called_once_with([1, 2])
    assert db.set_rss_failures.call_args_list == [call(1, 0), call(2, 1)]


@pytest.mark.parametrize("dry_run, limit", [(False, 0), (True, 1)])
def test_rss_limit_is_opt_in_and_never_applies_in_dry_run(minimal_config, dry_run, limit):
    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=limit
    )
    db = _make_db()
    with pytest.raises(RunFailedError):
        _run_with_patches(
            minimal_config, RunOptions(dry_run=dry_run, forced_outputs=frozenset({"db"})),
            [_make_article()], [llm_client.InvalidModelOutput("bad output")], db_mock=db,
        )
    db.rss_failure_counts.assert_not_called()
    db.set_rss_failures.assert_not_called()


def test_rss_counter_error_preserves_other_summaries(minimal_config):
    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=1
    )
    db = _make_db()
    db.rss_failure_counts.return_value = {}
    db.set_rss_failures.side_effect = OSError("counter unavailable")
    with pytest.raises(RunFailedError, match="RSS失敗回数") as exc:
        _run_with_patches(
            minimal_config, RunOptions(), [_make_article(), _make_article("2")],
            [_make_summary(), llm_client.InvalidModelOutput("bad output")], db_mock=db,
        )
    assert exc.value.saved_result.saved == [("rss", "1")]


def test_rss_malformed_responses_use_real_output_parser(minimal_config):
    from summarizer.llm_client import _extract_json

    minimal_config.miniflux = MinifluxConfig(
        base_url="https://example.org", api_key="demo", max_summary_failures=3
    )
    db = _make_db()
    db.rss_failure_counts.return_value = {}
    errors = []
    for text in ["not JSON", '{"title":"incomplete"}']:
        with pytest.raises(ValueError) as exc:
            _extract_json(text, ArticleSummary)
        errors.append(exc.value)
    with pytest.raises(RunFailedError):
        _run_with_patches(
            minimal_config, RunOptions(), [_make_article(), _make_article("2")],
            errors, db_mock=db,
        )
    assert db.set_rss_failures.call_args_list == [call(1, 1), call(2, 1)]
