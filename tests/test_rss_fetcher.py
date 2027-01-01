"""MinifluxFetcher の既読化タイミングのテスト。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from fetchers.base import FetchError
from fetchers.rss_fetcher import MinifluxFetcher


def _fake_config(fetch_limit: int = 100, strip_html: bool = True):
    cfg = MagicMock()
    cfg.miniflux.base_url = "http://miniflux.local"
    cfg.miniflux.api_key = "test-key"
    cfg.miniflux.fetch_limit = fetch_limit
    cfg.miniflux.strip_html = strip_html
    return cfg


def _entries_response(entries: list[dict], total: int | None = None):
    resp = MagicMock()
    payload: dict = {"entries": entries}
    if total is not None:
        payload["total"] = total
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_fetch_defers_real_articles_and_marks_only_empty():
    """fetch() は本文ありの実記事を既読化せず、本文が空の記事のみ即既読化する。"""
    entries = [
        {
            "id": 1,
            "content": "本文あり",
            "title": "記事1",
            "published_at": "2024-01-01T00:00:00Z",
            "url": "https://example.com/1",
            "feed": {"title": "フィード"},
        },
        {"id": 2, "content": "   ", "title": "空記事"},
    ]

    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher(dry_run=False)
        with patch("fetchers.rss_fetcher.httpx.get", return_value=_entries_response(entries)), \
            patch.object(fetcher, "mark_as_read") as mock_mark:
            articles = fetcher.fetch()

    # 実記事のみ Article 化される
    assert [a.source_id for a in articles] == ["1"]
    # 既読化は空記事(id=2)に対してのみ即時実行される
    mock_mark.assert_called_once_with([2])


def test_fetch_sends_explicit_limit_and_oldest_first_order():
    """limit を明示しないと Miniflux 側の既定値 100 で打ち切られるため、必ず送る。

    order/direction も既定値と同じ値だが明示する。サーバ既定に任せると新しい順に
    変わりうるため、未読が limit を超えたときに古い記事が取り残される。
    """
    with patch("fetchers.rss_fetcher.config", _fake_config(fetch_limit=250)):
        fetcher = MinifluxFetcher(dry_run=False)
        with patch(
            "fetchers.rss_fetcher.httpx.get", return_value=_entries_response([])
        ) as mock_get:
            fetcher.fetch()

    _, kwargs = mock_get.call_args
    assert kwargs["params"] == {
        "status": "unread",
        "limit": 250,
        "order": "published_at",
        "direction": "asc",
    }
    # 本文フルHTMLを250件ぶん受け取るので、既定の10秒では足りない
    assert kwargs["timeout"] >= 60.0


def test_fetch_logs_unread_total(caplog):
    """未読の全件数(total)をログに残す。取得数が limit に張り付いたとき、
    残りが何件なのかはこれを見ないと分からない。"""
    entries = [
        {
            "id": 1,
            "content": "本文あり",
            "title": "記事1",
            "published_at": "2024-01-01T00:00:00Z",
            "url": "https://example.com/1",
            "feed": {"title": "フィード"},
        }
    ]

    with patch("fetchers.rss_fetcher.config", _fake_config(fetch_limit=250)):
        fetcher = MinifluxFetcher(dry_run=False)
        with caplog.at_level("INFO", logger="fetchers.rss_fetcher"):
            with patch(
                "fetchers.rss_fetcher.httpx.get",
                return_value=_entries_response(entries, total=412),
            ):
                fetcher.fetch()

    assert "412" in caplog.text


def test_mark_as_read_raises_logged_not_propagated():
    """mark_as_read は HTTP エラーを送出せず error ログ化して握りつぶす。"""
    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher(dry_run=False)
        failing = MagicMock()
        failing.raise_for_status.side_effect = httpx.HTTPStatusError(
            "401", request=MagicMock(), response=MagicMock()
        )
        with patch("fetchers.rss_fetcher.httpx.put", return_value=failing):
            # 例外が伝播しないこと
            assert fetcher.mark_as_read([1, 2]) is False


def test_mark_as_read_dry_run_skips_put():
    """dry_run では PUT を送らない。"""
    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher(dry_run=True)
        with patch("fetchers.rss_fetcher.httpx.put") as mock_put:
            assert fetcher.mark_as_read([1]) is False
        mock_put.assert_not_called()


_HTML_ENTRY = {
    "id": 1,
    "content": "<p>Hello <b>world</b></p><script>alert(1)</script>",
    "title": "記事1",
    "published_at": "2024-01-01T00:00:00Z",
    "url": "https://example.com/1",
    "feed": {"title": "フィード"},
}


def _fetch_with(strip_html: bool, entries: list[dict]):
    with patch("fetchers.rss_fetcher.config", _fake_config(strip_html=strip_html)):
        fetcher = MinifluxFetcher(dry_run=False)
        with patch(
            "fetchers.rss_fetcher.httpx.get", return_value=_entries_response(entries)
        ), patch.object(fetcher, "mark_as_read") as mock_mark:
            articles = fetcher.fetch()
    return articles, mock_mark


def test_fetch_strips_html_by_default():
    """strip_html=True では本文のタグと script の中身が取り除かれる。"""
    articles, _ = _fetch_with(True, [dict(_HTML_ENTRY)])

    content = articles[0].content
    assert "Hello" in content and "world" in content
    assert "<" not in content and ">" not in content
    assert "alert(1)" not in content


def test_fetch_keeps_raw_html_when_strip_disabled():
    """strip_html=False では本文は HTML のまま変更されない。"""
    articles, _ = _fetch_with(False, [dict(_HTML_ENTRY)])

    assert articles[0].content == _HTML_ENTRY["content"]


def test_fetch_falls_back_to_raw_html_when_text_is_empty():
    """テキスト化の結果が空なら元のHTMLを使い、スキップも既読化もしない。"""
    with patch("fetchers.rss_fetcher.html_to_text", return_value=""):
        articles, mock_mark = _fetch_with(True, [dict(_HTML_ENTRY)])

    assert [a.source_id for a in articles] == ["1"]
    assert articles[0].content == _HTML_ENTRY["content"]
    mock_mark.assert_not_called()


def test_fetch_logs_html_strip_savings_when_enabled(caplog):
    """strip_html=True のとき、テキスト化した件数と削減率をINFOログに出す。"""
    entries = [dict(_HTML_ENTRY), dict(_HTML_ENTRY, id=2)]
    with caplog.at_level("INFO", logger="fetchers.rss_fetcher"):
        _fetch_with(True, entries)

    assert "本文のHTMLをテキスト化しました: 2件" in caplog.text
    assert "削減" in caplog.text


def test_fetch_does_not_log_html_strip_savings_when_disabled(caplog):
    """strip_html=False のときはテキスト化のINFOログを出さない。"""
    with caplog.at_level("INFO", logger="fetchers.rss_fetcher"):
        _fetch_with(False, [dict(_HTML_ENTRY)])

    assert "テキスト化" not in caplog.text


def test_fetch_dates_are_always_timezone_aware():
    """代替日時が naive だと、正常な日時と比較した時点で TypeError になる。"""
    entries = [
        {"id": 1, "content": "a", "title": "ok", "published_at": "2024-01-01T09:00:00+09:00"},
        {"id": 2, "content": "b", "title": "broken", "published_at": "not a date"},
        {"id": 3, "content": "c", "title": "missing", "published_at": None},
    ]

    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher(dry_run=False)
        with patch("fetchers.rss_fetcher.httpx.get", return_value=_entries_response(entries)):
            articles = fetcher.fetch()

    assert [a.published_at.utcoffset().total_seconds() for a in articles] == [0, 0, 0]
    assert articles[0].published_at.hour == 0



def test_fetch_empty_is_success():
    articles, mark = _fetch_with(True, [])
    assert articles == []
    mark.assert_not_called()


@pytest.mark.parametrize("failure_stage", ["request", "status", "json"])
def test_fetch_source_failure_raises_explicit_error(failure_stage):
    response = _entries_response([])
    failure = {
        "request": httpx.ConnectError("offline"),
        "status": httpx.HTTPStatusError("unauthorized", request=MagicMock(), response=MagicMock()),
        "json": ValueError("invalid JSON"),
    }[failure_stage]
    if failure_stage == "status":
        response.raise_for_status.side_effect = failure
    if failure_stage == "json":
        response.json.side_effect = failure
    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher()
    with patch("fetchers.rss_fetcher.httpx.get", return_value=response) as get:
        if failure_stage == "request":
            get.side_effect = failure
        with pytest.raises(FetchError) as caught:
            fetcher.fetch()

    assert caught.value.articles == []
    assert caught.value.__cause__ is failure


def test_fetch_preserves_articles_before_invalid_entry():
    entries = [dict(_HTML_ENTRY), {"content": "no id"}]
    with patch("fetchers.rss_fetcher.config", _fake_config()):
        fetcher = MinifluxFetcher()
    with patch("fetchers.rss_fetcher.httpx.get", return_value=_entries_response(entries)):
        with pytest.raises(FetchError) as caught:
            fetcher.fetch()

    assert [a.source_id for a in caught.value.articles] == ["1"]
    assert isinstance(caught.value.__cause__, KeyError)
