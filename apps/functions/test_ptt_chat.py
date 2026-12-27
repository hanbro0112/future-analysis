"""
測試 PTT 閒聊爬蟲的解析與增量游標邏輯
"""
from datetime import datetime

import pytest
import requests
from google.cloud import firestore

import ptt_chat
from ptt_chat import PttChatCrawler

BOARD_INDEX_HTML = """
<html><body>
<div class="r-ent">
  <div class="title"><a href="/bbs/Stock/M.1111111111.A.111.html">[新聞] 隨便一篇新聞</a></div>
</div>
<div class="r-ent">
  <div class="title"><a href="/bbs/Stock/M.1785976206.A.458.html">[閒聊] 2026/08/06 盤中閒聊</a></div>
</div>
<div class="r-ent">
  <div class="title">(本文已被刪除)</div>
</div>
</body></html>
"""

def _board_page_html(article_title: str | None, article_href: str | None, prev_href: str | None) -> str:
    """組出一頁板面 HTML，可選擇是否含有目標文章、以及「上頁」（較舊一頁）連結"""
    entry_html = ""
    if article_title:
        entry_html = f'<div class="r-ent"><div class="title"><a href="{article_href}">{article_title}</a></div></div>'

    prev_link_html = (
        f'<a class="btn wide" href="{prev_href}">‹ 上頁</a>'
        if prev_href
        else '<a class="btn wide disabled">‹ 上頁</a>'
    )

    return f"""
    <html><body>
    {entry_html}
    <div class="btn-group-paging">
      <a class="btn wide" href="/bbs/Stock/index1.html">最舊</a>
      {prev_link_html}
      <a class="btn wide disabled">下頁 ›</a>
      <a class="btn wide" href="/bbs/Stock/index.html">最新</a>
    </div>
    </body></html>
    """


ARTICLE_HTML = """
<html><body>
<div id="main-content">
  <div class="push"><span class="push-tag">推 </span><span class="push-userid">ruwjo12</span><span class="push-content">: 大家早安！</span><span class="push-ipdatetime"> 08/06 08:30</span></div>
  <div class="push"><span class="push-tag">推 </span><span class="push-userid">davie11333</span><span class="push-content">: 早安大爆崩</span><span class="push-ipdatetime"> 08/06 08:30</span></div>
  <div class="push center warning-box">檔案過大！部分文章無法顯示</div>
  <div class="push"><span class="f1 hl push-tag">→ </span><span class="push-userid">james5271</span><span class="push-content">: 被動要V了嗎</span><span class="push-ipdatetime"> 08/06 10:20</span></div>
</div>
</body></html>
"""


class FakeResponse:
    def __init__(self, text: str = "", status_code: int = 200, json_data: object = None):
        self.text = text
        self.status_code = status_code
        self._json_data = json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"status {self.status_code}")

    def json(self):
        if self._json_data is None:
            raise ValueError("no json")
        return self._json_data


class FakeDocSnapshot:
    def __init__(self, exists: bool, data: dict | None = None):
        self.exists = exists
        self._data = data or {}

    def to_dict(self):
        return self._data


class FakeFirestoreWriter:
    """duck-typed 假 FirestoreWriter，不連線真的 Firestore"""

    def __init__(self, thread_snapshot: FakeDocSnapshot, posts_snapshots: dict[str, FakeDocSnapshot] | None = None):
        self._thread_snapshot = thread_snapshot
        self._posts_snapshots = posts_snapshots or {}
        self.write_calls: list[dict] = []

    @property
    def db(self):
        writer = self

        class _DocRef:
            def __init__(self_inner, collection_name, doc_id):
                self_inner._collection_name = collection_name
                self_inner._doc_id = doc_id

            def get(self_inner):
                if self_inner._collection_name == "pttPosts":
                    return writer._posts_snapshots.get(self_inner._doc_id, FakeDocSnapshot(exists=False))
                return writer._thread_snapshot

        class _Collection:
            def __init__(self_inner, name):
                self_inner._name = name

            def document(self_inner, doc_id):
                return _DocRef(self_inner._name, doc_id)

        class _Db:
            def collection(self_inner, name):
                return _Collection(name)

        return _Db()

    def write_document(self, collection, document_id, data, merge=False):
        self.write_calls.append(
            {"collection": collection, "document_id": document_id, "data": data, "merge": merge}
        )


@pytest.fixture
def crawler() -> PttChatCrawler:
    return PttChatCrawler(FakeFirestoreWriter(FakeDocSnapshot(exists=False)))


def test_resolve_current_session_before_close_is_intraday(crawler: PttChatCrawler):
    # 2026-08-06 為週四
    assert crawler.resolve_current_session(datetime(2026, 8, 6, 10, 0)) == "intraday"
    assert crawler.resolve_current_session(datetime(2026, 8, 6, 13, 30)) == "intraday"


def test_resolve_current_session_after_close_is_afterhours(crawler: PttChatCrawler):
    assert crawler.resolve_current_session(datetime(2026, 8, 6, 14, 0)) == "afterhours"
    assert crawler.resolve_current_session(datetime(2026, 8, 6, 20, 0)) == "afterhours"


def test_resolve_current_session_early_morning_is_afterhours(crawler: PttChatCrawler):
    """凌晨（00:00-08:29）延續前一天的盤後閒聊，因為當天盤中閒聊還沒發文"""
    # 2026-08-07 為週五
    assert crawler.resolve_current_session(datetime(2026, 8, 7, 2, 0)) == "afterhours"
    assert crawler.resolve_current_session(datetime(2026, 8, 7, 8, 29)) == "afterhours"


def test_resolve_current_session_weekend_is_always_afterhours(crawler: PttChatCrawler):
    """假日沒有盤中閒聊，整天延續盤後閒聊"""
    # 2026-08-08 為週六，2026-08-09 為週日
    assert crawler.resolve_current_session(datetime(2026, 8, 8, 10, 0)) == "afterhours"
    assert crawler.resolve_current_session(datetime(2026, 8, 9, 20, 0)) == "afterhours"


def test_resolve_session_date_intraday_before_open_is_previous_day(crawler: PttChatCrawler):
    result = crawler.resolve_session_date("intraday", datetime(2026, 8, 7, 2, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-06"


def test_resolve_session_date_intraday_after_open_is_same_day(crawler: PttChatCrawler):
    result = crawler.resolve_session_date("intraday", datetime(2026, 8, 7, 9, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-07"


def test_resolve_session_date_afterhours_before_close_is_previous_day(crawler: PttChatCrawler):
    result = crawler.resolve_session_date("afterhours", datetime(2026, 8, 7, 2, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-06"


def test_resolve_session_date_afterhours_after_close_is_same_day(crawler: PttChatCrawler):
    result = crawler.resolve_session_date("afterhours", datetime(2026, 8, 7, 14, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-07"


def test_resolve_session_date_snaps_weekend_date_to_friday(crawler: PttChatCrawler):
    """週六白天手動查盤後閒聊，應該對應到最近的交易日（週五）"""
    result = crawler.resolve_session_date("afterhours", datetime(2026, 8, 8, 15, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-07"


def test_resolve_session_date_afterhours_continues_through_weekend_to_monday(crawler: PttChatCrawler):
    """週五盤後閒聊應該一路延續到週一 08:30，凌晨仍要能查到週五的日期"""
    # 2026-08-10 為週一
    result = crawler.resolve_session_date("afterhours", datetime(2026, 8, 10, 2, 0))
    assert result.strftime("%Y-%m-%d") == "2026-08-07"


def test_compute_fingerprint_is_deterministic():
    push = {"push_tag": "推 ", "userid": "abc", "content": "hello", "time": "08/06 08:30"}
    assert PttChatCrawler.compute_fingerprint(push) == PttChatCrawler.compute_fingerprint(push)


def test_compute_fingerprint_differs_on_content():
    push_a = {"push_tag": "推 ", "userid": "abc", "content": "hello", "time": "08/06 08:30"}
    push_b = {"push_tag": "推 ", "userid": "abc", "content": "world", "time": "08/06 08:30"}
    assert PttChatCrawler.compute_fingerprint(push_a) != PttChatCrawler.compute_fingerprint(push_b)


def test_find_new_pushes_returns_all_when_no_cursor():
    pushes = [{"push_tag": "推 ", "userid": "a", "content": "1", "time": "08/06 08:30"}]
    assert PttChatCrawler.find_new_pushes(pushes, None) == pushes


def test_find_new_pushes_returns_tail_after_cursor():
    pushes = [
        {"push_tag": "推 ", "userid": "a", "content": "1", "time": "08/06 08:30"},
        {"push_tag": "推 ", "userid": "b", "content": "2", "time": "08/06 08:31"},
        {"push_tag": "推 ", "userid": "c", "content": "3", "time": "08/06 08:32"},
    ]
    cursor = PttChatCrawler.compute_fingerprint(pushes[0])
    assert PttChatCrawler.find_new_pushes(pushes, cursor) == pushes[1:]


def test_find_new_pushes_returns_all_when_cursor_hidden(capsys):
    pushes = [{"push_tag": "推 ", "userid": "a", "content": "1", "time": "08/06 08:30"}]
    result = PttChatCrawler.find_new_pushes(pushes, "not-found-fingerprint")
    assert result == pushes
    assert "隱藏" in capsys.readouterr().out


def test_fetch_pushes_parses_and_skips_warning_box(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_HTML))

    pushes = crawler.fetch_pushes("https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html")

    assert len(pushes) == 3
    assert pushes[0] == {"push_tag": "推", "userid": "ruwjo12", "content": "大家早安！", "time": "08/06 08:30"}
    assert pushes[2]["userid"] == "james5271"


def test_find_article_url_matches_date_and_keyword(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(BOARD_INDEX_HTML))

    url = crawler.find_article_url("intraday", "2026/08/06")

    assert url == "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"


def test_find_article_url_returns_none_when_not_found(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(BOARD_INDEX_HTML))

    url = crawler.find_article_url("afterhours", "2026/08/06")

    assert url is None


def test_find_article_url_searches_older_pages_when_not_on_latest(crawler: PttChatCrawler, monkeypatch):
    """最新頁沒有目標文章時，應該往前翻到「上頁」繼續找"""
    page1_html = _board_page_html(None, None, prev_href="/bbs/Stock/index2.html")
    page2_html = _board_page_html(
        "[閒聊] 2026/08/06 盤中閒聊", "/bbs/Stock/M.MATCH.A.111.html", prev_href="/bbs/Stock/index1.html"
    )
    requested_urls: list[str] = []

    def fake_get(url, *a, **k):
        requested_urls.append(url)
        if url == ptt_chat.BOARD_INDEX_URL:
            return FakeResponse(page1_html)
        if url == "https://www.ptt.cc/bbs/Stock/index2.html":
            return FakeResponse(page2_html)
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    url = crawler.find_article_url("intraday", "2026/08/06")

    assert url == "https://www.ptt.cc/bbs/Stock/M.MATCH.A.111.html"
    assert requested_urls == [ptt_chat.BOARD_INDEX_URL, "https://www.ptt.cc/bbs/Stock/index2.html"]


def test_find_article_url_gives_up_after_max_pages(crawler: PttChatCrawler, monkeypatch):
    """翻到 MAX_INDEX_PAGES_TO_SEARCH 頁還是找不到就放棄，即使還有更舊的頁面可翻"""
    pages = {
        ptt_chat.BOARD_INDEX_URL: _board_page_html(None, None, prev_href="/bbs/Stock/index3.html"),
        "https://www.ptt.cc/bbs/Stock/index3.html": _board_page_html(None, None, prev_href="/bbs/Stock/index2.html"),
        "https://www.ptt.cc/bbs/Stock/index2.html": _board_page_html(None, None, prev_href="/bbs/Stock/index1.html"),
        "https://www.ptt.cc/bbs/Stock/index1.html": _board_page_html(None, None, prev_href="/bbs/Stock/index0.html"),
    }
    requested_urls: list[str] = []

    def fake_get(url, *a, **k):
        requested_urls.append(url)
        return FakeResponse(pages[url])

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    result = crawler.find_article_url("intraday", "2026/08/06")

    assert result is None
    assert requested_urls == [
        ptt_chat.BOARD_INDEX_URL,
        "https://www.ptt.cc/bbs/Stock/index3.html",
        "https://www.ptt.cc/bbs/Stock/index2.html",
        "https://www.ptt.cc/bbs/Stock/index1.html",
    ]


def test_run_skips_when_article_not_resolved_yet(monkeypatch):
    writer = FakeFirestoreWriter(FakeDocSnapshot(exists=False))
    crawler = PttChatCrawler(writer)
    board_html_without_match = "<html><body></body></html>"
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(board_html_without_match))

    message = crawler.run(now=datetime(2026, 8, 6, 8, 30))

    assert "尚未找到" in message
    assert writer.write_calls == []


def test_run_uses_previous_day_for_early_morning_afterhours_resolution(monkeypatch):
    """凌晨 2 點應該找「前一天」的盤後閒聊文章，而不是當天（當天盤後閒聊還沒發文）"""
    writer = FakeFirestoreWriter(FakeDocSnapshot(exists=False))
    crawler = PttChatCrawler(writer)
    board_html_without_match = "<html><body></body></html>"
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(board_html_without_match))

    message = crawler.run(now=datetime(2026, 8, 7, 2, 0))

    assert "2026/08/06 盤後閒聊 文章尚未找到" in message


def test_run_ignores_stale_thread_from_previous_day(monkeypatch):
    """pttThreads 只保留 intraday/afterhours 兩份文件，date 跟今天不同代表是舊資料，要重新解析而不是沿用"""
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(
            exists=True,
            data={
                "date": "20260805",
                "article_url": "https://www.ptt.cc/old-article.html",
                "last_fingerprint": "stale-fingerprint",
            },
        )
    )
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(BOARD_INDEX_HTML))

    crawler.run(now=datetime(2026, 8, 6, 10, 30))

    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads" and c["data"].get("article_url"))
    assert thread_write["document_id"] == "intraday"
    assert thread_write["data"]["article_url"] == "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    assert thread_write["data"]["date"] == "20260806"
    assert thread_write["data"]["last_fingerprint"] is None


@pytest.mark.parametrize(
    ("now", "session"),
    [(datetime(2026, 8, 6, 10, 30), "intraday"), (datetime(2026, 8, 6, 15, 0), "afterhours")],
)
def test_run_falls_back_to_previous_article_of_same_session(monkeypatch, now: datetime, session: str):
    """當天文章找不到時，沿用同盤別上一篇的游標與分片，推文寫回它原本日期的文件"""
    previous_url = "https://www.ptt.cc/bbs/Stock/M.PREV.A.111.html"
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(
            exists=True,
            data={"date": "20260805", "article_url": previous_url, "poll_url": "/poll/x", "part": 2},
        )
    )
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse("<html></html>"))
    push = {"push_tag": "推", "userid": "a", "content": "hi", "time": "08/06 10:30"}
    polled_urls: list[str] = []

    def fake_poll(poll_url: str) -> dict:
        polled_urls.append(poll_url)
        return {"pushes": [push], "poll_url": "/poll/next"}

    monkeypatch.setattr(crawler, "poll_new_pushes", fake_poll)

    crawler.run(now=now)

    assert polled_urls == ["/poll/x"]
    posts_write, thread_write = writer.write_calls
    assert posts_write["document_id"] == f"20260805_{session}_p2"
    assert thread_write["document_id"] == session
    assert thread_write["data"]["date"] == "20260805"
    assert thread_write["data"]["poll_url"] == "/poll/next"
    assert "article_url" not in thread_write["data"]


def test_run_writes_new_pushes_when_article_already_resolved(monkeypatch):
    article_url = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data={"date": "20260806", "article_url": article_url, "last_fingerprint": None})
    )
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_HTML))

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert "新增 3 則推文" in message
    posts_write = next(c for c in writer.write_calls if c["collection"] == "pttPosts")
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert posts_write["document_id"] == "20260806_intraday"
    assert thread_write["document_id"] == "intraday"
    assert posts_write["data"]["posts"] == firestore.ArrayUnion(crawler.fetch_pushes(article_url))
    assert thread_write["data"]["date"] == "20260806"
    assert thread_write["data"]["last_fingerprint"] == PttChatCrawler.compute_fingerprint(
        crawler.fetch_pushes(article_url)[-1]
    )


def _make_pushes(count: int, prefix: str = "u") -> list[dict]:
    return [
        {"push_tag": "推", "userid": f"{prefix}{i}", "content": f"msg{i}", "time": "08/06 10:00"}
        for i in range(count)
    ]


def _make_writer_with_posts(existing: dict[str, int]) -> FakeFirestoreWriter:
    """existing: {pttPosts 文件 ID: 已有推文數}"""
    return FakeFirestoreWriter(
        FakeDocSnapshot(exists=False),
        {doc_id: FakeDocSnapshot(exists=True, data={"posts": _make_pushes(n)}) for doc_id, n in existing.items()},
    )


def test_build_posts_doc_id_first_part_keeps_legacy_id():
    assert ptt_chat.build_posts_doc_id("20260806_intraday", 1) == "20260806_intraday"
    assert ptt_chat.build_posts_doc_id("20260806_intraday", 3) == "20260806_intraday_p3"


def test_write_new_pushes_writes_to_first_part_when_not_full():
    writer = _make_writer_with_posts({"20260806_intraday": 10})
    crawler = PttChatCrawler(writer)
    new_pushes = _make_pushes(5, prefix="n")

    part = crawler.write_new_pushes("20260806_intraday", 1, new_pushes)

    assert part == 1
    assert [c["document_id"] for c in writer.write_calls] == ["20260806_intraday"]
    assert writer.write_calls[0]["data"] == {"posts": firestore.ArrayUnion(new_pushes)}


def test_write_new_pushes_splits_and_marks_full_part():
    """第 1 片只剩 3 則空位時，前 3 則寫第 1 片並標記 is_full，其餘寫第 2 片"""
    writer = _make_writer_with_posts({"20260806_intraday": ptt_chat.MAX_POSTS_PER_PART - 3})
    crawler = PttChatCrawler(writer)
    new_pushes = _make_pushes(10, prefix="n")

    part = crawler.write_new_pushes("20260806_intraday", 1, new_pushes)

    assert part == 2
    assert [c["document_id"] for c in writer.write_calls] == ["20260806_intraday", "20260806_intraday_p2"]
    assert writer.write_calls[0]["data"] == {"posts": firestore.ArrayUnion(new_pushes[:3]), "is_full": True}
    assert writer.write_calls[1]["data"] == {"posts": firestore.ArrayUnion(new_pushes[3:])}


def test_write_new_pushes_marks_full_when_filled_exactly():
    writer = _make_writer_with_posts({"20260806_intraday": ptt_chat.MAX_POSTS_PER_PART - 2})
    crawler = PttChatCrawler(writer)

    part = crawler.write_new_pushes("20260806_intraday", 1, _make_pushes(2, prefix="n"))

    assert part == 1
    assert writer.write_calls[0]["data"]["is_full"] is True


def test_write_new_pushes_fills_part_exactly_despite_duplicates():
    """ArrayUnion 會忽略重複元素，重複的推文不能佔用容量，否則分片寫不滿就換片"""
    writer = _make_writer_with_posts({"20260806_intraday": ptt_chat.MAX_POSTS_PER_PART - 3})
    crawler = PttChatCrawler(writer)
    already_stored = _make_pushes(1)
    fresh = _make_pushes(4, prefix="n")
    new_pushes = already_stored + [fresh[0], fresh[0], fresh[1], fresh[2], fresh[3]]

    part = crawler.write_new_pushes("20260806_intraday", 1, new_pushes)

    assert part == 2
    assert writer.write_calls[0]["data"]["posts"] == firestore.ArrayUnion(fresh[:3])
    assert writer.write_calls[1]["data"]["posts"] == firestore.ArrayUnion(fresh[3:])


def test_write_new_pushes_skips_part_marked_full():
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=False),
        {"20260806_intraday": FakeDocSnapshot(exists=True, data={"posts": _make_pushes(3), "is_full": True})},
    )
    crawler = PttChatCrawler(writer)

    part = crawler.write_new_pushes("20260806_intraday", 1, _make_pushes(1, prefix="n"))

    assert part == 2
    assert [c["document_id"] for c in writer.write_calls] == ["20260806_intraday_p2"]


def test_write_new_pushes_marks_unflagged_full_doc_then_writes_next_part():
    """分片已達上限但沒有標記時，先補上 is_full 再寫下一片"""
    writer = _make_writer_with_posts({"20260806_intraday": ptt_chat.MAX_POSTS_PER_PART})
    crawler = PttChatCrawler(writer)

    part = crawler.write_new_pushes("20260806_intraday", 1, _make_pushes(1, prefix="n"))

    assert part == 2
    assert writer.write_calls[0]["document_id"] == "20260806_intraday"
    assert writer.write_calls[0]["data"] == {"is_full": True}
    assert writer.write_calls[1]["document_id"] == "20260806_intraday_p2"


def test_run_records_part_in_thread_and_resumes_from_it(monkeypatch):
    article_url = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(
            exists=True,
            data={"date": "20260806", "article_url": article_url, "last_fingerprint": None, "part": 2},
        ),
        {"20260806_intraday_p2": FakeDocSnapshot(exists=True, data={"posts": _make_pushes(10)})},
    )
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_HTML))

    crawler.run(now=datetime(2026, 8, 6, 10, 30))

    posts_write = next(c for c in writer.write_calls if c["collection"] == "pttPosts")
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert posts_write["document_id"] == "20260806_intraday_p2"
    assert thread_write["data"]["part"] == 2


def test_run_does_not_advance_fingerprint_when_posts_write_fails(monkeypatch):
    article_url = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data={"date": "20260806", "article_url": article_url, "last_fingerprint": None})
    )

    def failing_write(collection, document_id, data, merge=False):
        raise RuntimeError("400 exceeds the maximum size")

    writer.write_document = failing_write
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_HTML))

    with pytest.raises(RuntimeError):
        crawler.run(now=datetime(2026, 8, 6, 10, 30))


def _stored_posts_writer(thread_data: dict, stored: dict[str, list[dict]]) -> FakeFirestoreWriter:
    return FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data=thread_data),
        {doc_id: FakeDocSnapshot(exists=True, data={"posts": posts}) for doc_id, posts in stored.items()},
    )


def test_drop_stored_pushes_filters_across_all_parts_and_keeps_order():
    stored_p1 = _make_pushes(3, prefix="a")
    stored_p2 = _make_pushes(2, prefix="b")
    writer = _stored_posts_writer({}, {"20260806_intraday": stored_p1, "20260806_intraday_p2": stored_p2})
    crawler = PttChatCrawler(writer)
    fresh = _make_pushes(2, prefix="c")

    result = crawler.drop_stored_pushes("20260806_intraday", stored_p1 + stored_p2 + fresh)

    assert result == fresh


def test_run_does_not_duplicate_head_pushes_into_new_part_when_cursor_lost(monkeypatch):
    """
    指紋游標失效（被 PTT 隱藏）時，畫面開頭那段舊推文已寫在前一個分片，
    不能再被寫進新分片尾端，否則下午的訊息會出現在凌晨訊息前面
    """
    article_url = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    head = _make_pushes(3, prefix="afternoon")
    tail_new = _make_pushes(2, prefix="earlymorning")
    visible_html = "<html><body>" + "".join(
        f'<div class="push"><span class="push-tag">推</span><span class="push-userid">{p["userid"]}</span>'
        f'<span class="push-content">: {p["content"]}</span><span class="push-ipdatetime"> {p["time"]}</span></div>'
        for p in head + tail_new
    ) + "</body></html>"
    writer = _stored_posts_writer(
        {"date": "20260806", "article_url": article_url, "last_fingerprint": "hidden-fingerprint", "part": 1},
        {"20260806_intraday": head},
    )
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(visible_html))

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert "新增 2 則推文" in message
    posts_write = next(c for c in writer.write_calls if c["collection"] == "pttPosts")
    assert posts_write["data"]["posts"] == firestore.ArrayUnion(tail_new)


def test_run_advances_cursor_when_all_visible_pushes_already_stored(monkeypatch):
    article_url = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"
    writer_for_fetch = FakeFirestoreWriter(FakeDocSnapshot(exists=False))
    visible = PttChatCrawler(writer_for_fetch)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_HTML))
    stored = visible.fetch_pushes(article_url)

    writer = _stored_posts_writer(
        {"date": "20260806", "article_url": article_url, "last_fingerprint": "hidden-fingerprint", "part": 1},
        {"20260806_intraday": stored},
    )
    crawler = PttChatCrawler(writer)

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "無新增推文"
    assert not any(c["collection"] == "pttPosts" for c in writer.write_calls)
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert thread_write["data"]["last_fingerprint"] == PttChatCrawler.compute_fingerprint(stored[-1])


# ---------------------------------------------------------------------------
# 推文自動更新（poll）：不受文章頁 10 分鐘快取影響的增量更新
# ---------------------------------------------------------------------------

POLL_URL = "/poll/Stock/M.1785976206.A.458.html?cacheKey=2117-1&offset=100&offset-sig=sig100"
NEXT_POLL_URL = "/poll/Stock/M.1785976206.A.458.html?cacheKey=2117-1&offset=200&offset-sig=sig200"
ARTICLE_URL = "https://www.ptt.cc/bbs/Stock/M.1785976206.A.458.html"

ARTICLE_WITH_POLL_HTML = ARTICLE_HTML.replace(
    '<div id="main-content">',
    '<div id="article-polling" data-pollurl="/poll/Stock/M.1785976206.A.458.html?cacheKey=2117-1'
    '&amp;offset=100&amp;offset-sig=sig100" data-longpollurl="/v1/longpoll?id=abc" data-offset="100">'
    "推文自動更新已關閉</div>\n<div id=\"main-content\">",
)


def _push_html(userid: str, content: str, time: str = "08/06 10:30") -> str:
    """與 PTT poll 回傳的 contentHtml 相同結構"""
    return (
        f'<div class="push"><span class="hl push-tag">推 </span>'
        f'<span class="f3 hl push-userid">{userid}     </span>'
        f'<span class="f3 push-content">: {content}</span>'
        f'<span class="push-ipdatetime"> {time}\n</span></div>'
    )


def _poll_response(contents: list[tuple[str, str]], next_poll_url: str = NEXT_POLL_URL) -> FakeResponse:
    return FakeResponse(
        json_data={
            "contentHtml": "".join(_push_html(userid, content) for userid, content in contents),
            "pollUrl": next_poll_url,
            "success": True,
        }
    )


def test_parse_poll_url_reads_data_pollurl_and_unescapes_html():
    assert ptt_chat.parse_poll_url(ARTICLE_WITH_POLL_HTML) == POLL_URL


def test_parse_poll_url_returns_none_without_polling_element():
    assert ptt_chat.parse_poll_url(ARTICLE_HTML) is None


def test_fetch_article_snapshot_returns_pushes_and_poll_url(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(ARTICLE_WITH_POLL_HTML))

    snapshot = crawler.fetch_article_snapshot(ARTICLE_URL)

    assert snapshot is not None
    assert len(snapshot["pushes"]) == 3
    assert snapshot["poll_url"] == POLL_URL


def test_poll_new_pushes_sends_offset_signature_as_size_and_parses_content(crawler: PttChatCrawler, monkeypatch):
    requested: list[tuple[str, dict]] = []

    def fake_get(url, *a, **k):
        requested.append((url, k.get("params")))
        return _poll_response([("abc", "大家好"), ("def", "早安")])

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    result = crawler.poll_new_pushes(POLL_URL)

    assert requested == [("https://www.ptt.cc" + POLL_URL, {"size": "100", "size-sig": "sig100"})]
    assert result is not None
    assert result["poll_url"] == NEXT_POLL_URL
    assert [(p["userid"], p["content"], p["time"]) for p in result["pushes"]] == [
        ("abc", "大家好", "08/06 10:30"),
        ("def", "早安", "08/06 10:30"),
    ]


def test_poll_new_pushes_returns_empty_pushes_when_nothing_new(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: _poll_response([], next_poll_url=POLL_URL))

    result = crawler.poll_new_pushes(POLL_URL)

    assert result == {"pushes": [], "poll_url": POLL_URL}


def test_poll_new_pushes_returns_none_when_cursor_invalid(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(json_data={"success": False}))

    assert crawler.poll_new_pushes(POLL_URL) is None


def test_poll_new_pushes_returns_none_on_request_error_or_bad_json(crawler: PttChatCrawler, monkeypatch):
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(status_code=500))
    assert crawler.poll_new_pushes(POLL_URL) is None

    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: FakeResponse(text="<html></html>"))
    assert crawler.poll_new_pushes(POLL_URL) is None


def test_poll_new_pushes_returns_none_without_signed_offset(crawler: PttChatCrawler):
    assert crawler.poll_new_pushes("/poll/Stock/M.1.A.1.html?cacheKey=1") is None


def _poll_thread_data(**overrides: object) -> dict:
    return {
        "date": "20260806",
        "article_url": ARTICLE_URL,
        "last_fingerprint": "fp",
        "poll_url": POLL_URL,
        "part": 1,
        **overrides,
    }


def test_run_with_poll_url_uses_poll_only_and_advances_cursor(monkeypatch):
    """有游標時只打 poll，不抓文章頁，並把游標推進到回傳的下一個 poll 網址"""
    writer = FakeFirestoreWriter(FakeDocSnapshot(exists=True, data=_poll_thread_data()))
    crawler = PttChatCrawler(writer)
    requested_urls: list[str] = []

    def fake_get(url, *a, **k):
        requested_urls.append(url)
        return _poll_response([("abc", "大家好"), ("def", "早安")])

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "新增 2 則推文"
    assert requested_urls == ["https://www.ptt.cc" + POLL_URL]
    posts_write = next(c for c in writer.write_calls if c["collection"] == "pttPosts")
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert [p["userid"] for p in posts_write["data"]["posts"].values] == ["abc", "def"]
    assert thread_write["data"]["poll_url"] == NEXT_POLL_URL
    assert thread_write["data"]["last_fingerprint"] == PttChatCrawler.compute_fingerprint(
        {"push_tag": "推", "userid": "def", "content": "早安", "time": "08/06 10:30"}
    )


def test_run_with_poll_url_writes_nothing_when_no_new_pushes(monkeypatch):
    writer = FakeFirestoreWriter(FakeDocSnapshot(exists=True, data=_poll_thread_data()))
    crawler = PttChatCrawler(writer)
    monkeypatch.setattr(ptt_chat.requests, "get", lambda *a, **k: _poll_response([], next_poll_url=POLL_URL))

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "無新增推文"
    assert writer.write_calls == []


def test_run_ignores_poll_url_from_previous_day(monkeypatch):
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data=_poll_thread_data(date="20260805", article_url="https://old"))
    )
    crawler = PttChatCrawler(writer)
    requested_urls: list[str] = []

    def fake_get(url, *a, **k):
        requested_urls.append(url)
        return FakeResponse(BOARD_INDEX_HTML)

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert not any("/poll/" in url for url in requested_urls)
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert thread_write["data"]["poll_url"] is None


def test_run_falls_back_to_article_page_when_poll_cursor_invalid(monkeypatch):
    """poll 失效（例如文章被改寫）時退回抓文章頁，並用文章頁的 poll 網址重建游標"""
    writer = FakeFirestoreWriter(FakeDocSnapshot(exists=True, data=_poll_thread_data(last_fingerprint=None)))
    crawler = PttChatCrawler(writer)

    def fake_get(url, *a, **k):
        if url == "https://www.ptt.cc" + POLL_URL:
            # 第一次（thread 游標）失效，第二次（文章頁重建後補抓）成功且沒有更多推文
            if not getattr(fake_get, "failed_once", False):
                fake_get.failed_once = True
                return FakeResponse(json_data={"success": False})
            return _poll_response([], next_poll_url=NEXT_POLL_URL)
        return FakeResponse(ARTICLE_WITH_POLL_HTML)

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "新增 3 則推文"
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert thread_write["data"]["poll_url"] == NEXT_POLL_URL


def test_run_rebuild_catches_up_stale_snapshot_with_immediate_poll(monkeypatch):
    """第一次執行（沒有游標）時文章頁是快取的舊快照，要立刻 poll 補上快照之後的推文"""
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data={"date": "20260806", "article_url": ARTICLE_URL, "last_fingerprint": None})
    )
    crawler = PttChatCrawler(writer)

    def fake_get(url, *a, **k):
        if url == "https://www.ptt.cc" + POLL_URL:
            return _poll_response([("newer", "最新推文")])
        return FakeResponse(ARTICLE_WITH_POLL_HTML)

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "新增 4 則推文"
    posts_write = next(c for c in writer.write_calls if c["collection"] == "pttPosts")
    assert [p["userid"] for p in posts_write["data"]["posts"].values][-1] == "newer"
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert thread_write["data"]["poll_url"] == NEXT_POLL_URL


def test_run_rebuild_drops_poll_url_when_catch_up_fails(monkeypatch):
    """補抓失敗就不保留游標（快照位置可能落後已寫入的內容），下次重新抓文章頁"""
    writer = FakeFirestoreWriter(
        FakeDocSnapshot(exists=True, data={"date": "20260806", "article_url": ARTICLE_URL, "last_fingerprint": None})
    )
    crawler = PttChatCrawler(writer)

    def fake_get(url, *a, **k):
        if "/poll/" in url:
            return FakeResponse(status_code=500)
        return FakeResponse(ARTICLE_WITH_POLL_HTML)

    monkeypatch.setattr(ptt_chat.requests, "get", fake_get)

    message = crawler.run(now=datetime(2026, 8, 6, 10, 30))

    assert message == "新增 3 則推文"
    thread_write = next(c for c in writer.write_calls if c["collection"] == "pttThreads")
    assert thread_write["data"]["poll_url"] is None
