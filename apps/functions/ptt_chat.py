"""
PTT Stock 板盤中/盤後閒聊爬蟲
每分鐘由 Cloud Scheduler 觸發，抓取當日「盤中閒聊」「盤後閒聊」文章的推文並寫入 Firestore
"""
import hashlib
import os
import re
from datetime import datetime, timedelta
from typing import Literal, Optional, TypedDict
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup
from google.cloud import firestore

from firestore_writer import FirestoreWriter
from timezone_utils import now_taipei

Session = Literal["intraday", "afterhours"]


class Push(TypedDict):
    push_tag: str
    userid: str
    content: str
    time: str


class PostsPart(TypedDict):
    posts: list[Push]
    is_full: bool


class ArticleSnapshot(TypedDict):
    """文章頁快照（PTT 會快取最長 10 分鐘，內容可能落後）"""
    pushes: list[Push]
    poll_url: Optional[str]  # 快照結尾位置對應的增量網址，頁面沒有自動更新元素時為 None


class PollResult(TypedDict):
    """增量 poll 結果：游標之後的新推文與下一個游標"""
    pushes: list[Push]
    poll_url: str


BOARD_INDEX_URL = "https://www.ptt.cc/bbs/Stock/index.html"
BOARD_BASE_URL = "https://www.ptt.cc"
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FuturesAnalysisBot/1.0)"}
REQUEST_TIMEOUT_SECONDS = 15
MAX_INDEX_PAGES_TO_SEARCH = 4  # 最新頁 + 找不到最多再往前翻 3 頁

SESSION_TITLE_KEYWORD: dict[Session, str] = {
    "intraday": "盤中閒聊",
    "afterhours": "盤後閒聊",
}

# 台股現股時段時間，用來判斷目前該對應盤中或盤後閒聊
CASH_MARKET_OPEN_MINUTES = 8 * 60 + 30  # 08:30，盤中閒聊開始
CASH_MARKET_CLOSE_MINUTES = 14 * 60  # 14:00，盤後閒聊開始

# Firestore 單一文件上限 1 MiB (1,048,576 bytes)，實測每則推文平均約 90 bytes，
# 單一分片寫滿 8000 則（約 720 KB，平均超過約 131 bytes 才會超限）再換下一片
MAX_POSTS_PER_PART = 8000


def build_posts_doc_id(base_doc_id: str, part: int) -> str:
    """第 1 片沿用 `{date}_{session}`，之後為 `{date}_{session}_p{n}`"""
    return base_doc_id if part <= 1 else f"{base_doc_id}_p{part}"


def _push_identity(push: Push) -> tuple[str, str, str, str]:
    """`ArrayUnion` 判定「相同元素」的依據：所有欄位完全相同"""
    return push["push_tag"], push["userid"], push["content"], push["time"]


def _last_trading_day(date: datetime) -> datetime:
    """若 date 落在週末，往前推到最近的週五（不含國定假日判斷）"""
    weekday = date.weekday()  # 0=Mon ... 5=Sat, 6=Sun
    if weekday == 5:
        return date - timedelta(days=1)
    if weekday == 6:
        return date - timedelta(days=2)
    return date


def parse_pushes(html: str) -> list[Push]:
    """從 HTML 解析推文（依原始順序），排除「檔案過大」提示區塊；文章頁與 poll 的 contentHtml 共用"""
    soup = BeautifulSoup(html, "html.parser")
    pushes: list[Push] = []

    for push_div in soup.select("div.push"):
        if "warning-box" in push_div.get("class", []):
            continue

        tag_el = push_div.select_one(".push-tag")
        userid_el = push_div.select_one(".push-userid")
        content_el = push_div.select_one(".push-content")
        time_el = push_div.select_one(".push-ipdatetime")

        if not (tag_el and userid_el and content_el and time_el):
            continue

        content = re.sub(r"^:\s*", "", content_el.get_text(strip=True))
        pushes.append({
            "push_tag": tag_el.get_text(strip=True),
            "userid": userid_el.get_text(strip=True),
            "content": content,
            "time": time_el.get_text(strip=True),
        })

    return pushes


def parse_poll_url(html: str) -> Optional[str]:
    """取出文章頁 `#article-polling` 的 `data-pollurl`（網頁版「推文自動更新」的增量網址）"""
    element = BeautifulSoup(html, "html.parser").select_one("#article-polling")
    value = element.get("data-pollurl") if element else None
    return value if isinstance(value, str) and value else None


class PttChatCrawler:
    """PTT Stock 板盤中/盤後閒聊爬蟲"""

    def __init__(self, firestore_writer: FirestoreWriter) -> None:
        self.firestore_writer = firestore_writer

    def resolve_current_session(self, now: datetime) -> Session:
        """
        依現在時間判斷目前預設屬於盤中還是盤後閒聊

        - 週六、週日：整天延續盤後閒聊（假日沒有盤中閒聊）
        - 平日 00:00-08:29（凌晨，延續前一天的盤後閒聊，因為當天盤中閒聊還沒發文）=> afterhours
        - 平日 08:30-13:59 => intraday
        - 平日 14:00-23:59 => afterhours
        """
        if now.weekday() >= 5:
            return "afterhours"

        total_minutes = now.hour * 60 + now.minute
        if total_minutes < CASH_MARKET_OPEN_MINUTES:
            return "afterhours"
        return "intraday" if total_minutes < CASH_MARKET_CLOSE_MINUTES else "afterhours"

    def resolve_session_date(self, session: Session, now: datetime) -> datetime:
        """
        依現在時間與指定 session，判斷該 session 對應的日期

        兩個 session 各自的「今天文章還沒發文」判斷時間點不同（盤中 08:30 / 盤後 14:00），
        未到發文時間前延續前一天的日期；算出來的日期若落在週末，再往前推到最近的交易日（週五），
        所以週五盤後閒聊會一路延續到週一 08:30
        """
        total_minutes = now.hour * 60 + now.minute
        cutoff_minutes = CASH_MARKET_OPEN_MINUTES if session == "intraday" else CASH_MARKET_CLOSE_MINUTES
        target_date = now - timedelta(days=1) if total_minutes < cutoff_minutes else now
        return _last_trading_day(target_date)

    def find_article_url(self, session: Session, date_title_str: str) -> Optional[str]:
        """
        在板面 index 尋找當天對應 session 的文章連結

        從最新一頁開始找，找不到就往前翻頁（較舊），最多翻到 MAX_INDEX_PAGES_TO_SEARCH 頁，
        避免文章發出後被大量後續文章洗出最新頁時找不到

        Args:
            session: intraday 或 afterhours
            date_title_str: 文章標題中的日期格式，例如 2026/08/06

        Returns:
            文章完整網址，找不到則回傳 None
        """
        keyword = SESSION_TITLE_KEYWORD[session]
        page_url = BOARD_INDEX_URL

        for _ in range(MAX_INDEX_PAGES_TO_SEARCH):
            try:
                response = requests.get(page_url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
                response.raise_for_status()
            except requests.RequestException as e:
                print(f"❌ 讀取板面列表失敗: {page_url} - {e}")
                return None

            soup = BeautifulSoup(response.text, "html.parser")

            for entry in soup.select("div.r-ent"):
                title_tag = entry.select_one("div.title a")
                if not title_tag:
                    continue
                title = title_tag.get_text(strip=True)
                if date_title_str in title and keyword in title:
                    return BOARD_BASE_URL + title_tag["href"]

            prev_page_href = self._find_prev_page_href(soup)
            if not prev_page_href:
                break
            page_url = BOARD_BASE_URL + prev_page_href

        return None

    @staticmethod
    def _find_prev_page_href(soup: BeautifulSoup) -> Optional[str]:
        """從板面頁面找「‹ 上頁」（較舊的一頁）連結，已在最舊頁時該連結不存在"""
        for link in soup.select("div.btn-group-paging a.btn"):
            if "上頁" in link.get_text():
                return link.get("href")
        return None

    def fetch_article_snapshot(self, article_url: str) -> Optional[ArticleSnapshot]:
        """
        抓取文章頁目前可見的推文與增量網址（排除「檔案過大」提示區塊）

        文章頁在 PTT 端快取最長 10 分鐘，所以只能當作「游標起點」，最新內容要靠 `poll_new_pushes`

        Returns:
            快照，讀取失敗則回傳 None
        """
        try:
            response = requests.get(article_url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
        except requests.RequestException as e:
            print(f"❌ 讀取文章失敗: {article_url} - {e}")
            return None

        return {"pushes": parse_pushes(response.text), "poll_url": parse_poll_url(response.text)}

    def fetch_pushes(self, article_url: str) -> list[Push]:
        """
        抓取文章頁目前可見的所有推文

        Returns:
            推文列表（依畫面上原始順序），失敗則回傳空列表
        """
        snapshot = self.fetch_article_snapshot(article_url)
        return snapshot["pushes"] if snapshot else []

    def poll_new_pushes(self, poll_url: str) -> Optional[PollResult]:
        """
        打一次 PTT「推文自動更新」的 poll 網址，取得游標之後的新推文（不經過 longpoll，不會等待）

        網頁版流程是 longpoll 通知有新推文後，才帶著通知裡的 `size`/`sig` 打 poll；
        PTT 伺服器只用 `size` 驗簽（`size-sig` 需為合法簽章），不影響回傳內容，
        所以這裡直接沿用網址內已簽章的 `offset`/`offset-sig`，一次請求就能取回該位置之後的所有推文

        Args:
            poll_url: `/poll/{board}/{file}.html?cacheKey=..&offset=..&offset-sig=..`

        Returns:
            新推文與下一個 poll 網址；讀取失敗或游標失效（文章被改寫，success 為 false）回傳 None
        """
        query = parse_qs(urlparse(poll_url).query)
        offset = query.get("offset", [""])[0]
        offset_sig = query.get("offset-sig", [""])[0]
        if not offset or not offset_sig:
            print(f"❌ poll 網址缺少 offset/offset-sig: {poll_url}")
            return None

        try:
            response = requests.get(
                BOARD_BASE_URL + poll_url,
                params={"size": offset, "size-sig": offset_sig},
                headers=REQUEST_HEADERS,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            body: object = response.json()
        except (requests.RequestException, ValueError) as e:
            print(f"❌ 讀取推文增量失敗: {poll_url} - {e}")
            return None

        if not isinstance(body, dict) or body.get("success") is not True:
            print(f"⚠️  poll 游標失效，需重新抓文章頁: {poll_url}")
            return None

        next_poll_url = body.get("pollUrl")
        content_html = body.get("contentHtml") or ""
        if not isinstance(next_poll_url, str) or not next_poll_url or not isinstance(content_html, str):
            print(f"❌ poll 回應格式不符: {poll_url}")
            return None

        return {"pushes": parse_pushes(content_html), "poll_url": next_poll_url}

    @staticmethod
    def compute_fingerprint(push: Push) -> str:
        """計算單則推文的指紋，用來當增量游標（推文沒有唯一 ID）"""
        raw = f"{push['userid']}|{push['time']}|{push['content']}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def find_new_pushes(pushes: list[Push], last_fingerprint: Optional[str]) -> list[Push]:
        """
        找出 last_fingerprint 之後新增的推文

        - last_fingerprint 為 None：第一次抓取，全部視為新推文
        - last_fingerprint 在目前列表中找不到：代表中段被 PTT 隱藏吃掉了，
          視為全部都是新的並記警告（可能造成重複，可接受）

        Args:
            pushes: 目前頁面上的推文列表（依原始順序）
            last_fingerprint: 上次已處理到的推文指紋

        Returns:
            新增的推文列表
        """
        if last_fingerprint is None:
            return pushes

        for index, push in enumerate(pushes):
            if PttChatCrawler.compute_fingerprint(push) == last_fingerprint:
                return pushes[index + 1:]

        print(f"⚠️  找不到上次記錄的推文指紋（可能已被 PTT 隱藏），視為全部新增: {last_fingerprint}")
        return pushes

    def _read_part(self, doc_id: str) -> PostsPart:
        """讀取指定 pttPosts 分片，文件不存在回傳空內容"""
        snapshot = self.firestore_writer.db.collection("pttPosts").document(doc_id).get()
        data = (snapshot.to_dict() or {}) if snapshot.exists else {}
        return {"posts": data.get("posts") or [], "is_full": data.get("is_full") is True}

    def drop_stored_pushes(self, base_doc_id: str, pushes: list[Push]) -> list[Push]:
        """
        濾掉已經存在於任一分片的推文，保留原本順序

        指紋游標失效（或尚未建立）時，會把畫面上可見的推文全部視為新推文，其中開頭那段
        （例如下午的推文）其實早就寫入前面的分片；`ArrayUnion` 只會在同一份文件內去重，
        不比對其他分片，直接寫入會讓舊訊息重複出現在新分片尾端（插在凌晨訊息前面），所以要先比對已存在的推文
        """
        stored_fingerprints: set[str] = set()
        part = 1
        while True:
            stored = self._read_part(build_posts_doc_id(base_doc_id, part))["posts"]
            if not stored:
                break
            stored_fingerprints.update(self.compute_fingerprint(push) for push in stored)
            part += 1

        return [push for push in pushes if self.compute_fingerprint(push) not in stored_fingerprints]

    @staticmethod
    def split_for_part(stored: list[Push], pushes: list[Push]) -> tuple[list[Push], list[Push]]:
        """
        從 pushes 切出目前分片裝得下的部分

        `ArrayUnion` 會忽略完全相同的元素，所以先排除分片已有的與本批次內重複的推文，
        只用真正會新增的推文計算容量，分片才能確實寫滿

        Args:
            stored: 目前分片已有的推文
            pushes: 待寫入的推文

        Returns:
            (要寫入此分片的推文, 因分片已滿而需寫到下一片的推文)
        """
        seen = {_push_identity(push) for push in stored}
        count = len(stored)
        chunk: list[Push] = []

        for index, push in enumerate(pushes):
            identity = _push_identity(push)
            if identity in seen:
                continue
            if count >= MAX_POSTS_PER_PART:
                return chunk, pushes[index:]
            seen.add(identity)
            chunk.append(push)
            count += 1

        return chunk, []

    def write_new_pushes(self, base_doc_id: str, start_part: int, new_pushes: list[Push]) -> int:
        """
        將新推文依序填入分片，每片最多 MAX_POSTS_PER_PART 則，寫滿才換下一片

        寫滿的分片會標記 `is_full: true`，前端看到標記才訂閱下一片

        Args:
            base_doc_id: `{date}_{session}`
            start_part: 從哪一片開始（來自 pttThreads.part，預設 1）
            new_pushes: 要寫入的新推文

        Returns:
            最後寫入（或目前可繼續寫入）的分片編號
        """
        part = start_part
        remaining = new_pushes
        while remaining:
            doc_id = build_posts_doc_id(base_doc_id, part)
            current = self._read_part(doc_id)
            if current["is_full"]:
                part += 1
                continue

            chunk, remaining = self.split_for_part(current["posts"], remaining)
            is_full = bool(remaining) or len(current["posts"]) + len(chunk) >= MAX_POSTS_PER_PART

            data: dict[str, object] = {}
            if chunk:
                data["posts"] = firestore.ArrayUnion(chunk)
            if is_full:
                data["is_full"] = True
            if data:
                self.firestore_writer.write_document(
                    collection="pttPosts", document_id=doc_id, data=data, merge=True
                )
            if remaining:
                part += 1
        return part

    def _save_new_pushes(
        self,
        session: Session,
        target_date_key: str,
        posts_doc_id: str,
        start_part: int,
        new_pushes: list[Push],
        latest_push: Push,
        poll_url: Optional[str],
    ) -> str:
        """寫入新推文到 pttPosts 分片，成功後才推進 pttThreads 的游標（指紋與 poll 網址）"""
        try:
            part = self.write_new_pushes(posts_doc_id, start_part, new_pushes)
        except Exception as e:
            print(f"❌ 寫入 pttPosts/{posts_doc_id} 失敗（起始分片 {start_part}，{len(new_pushes)} 則推文）: {e}")
            raise
        self.firestore_writer.write_document(
            collection="pttThreads",
            document_id=session,
            data={
                "date": target_date_key,
                "part": part,
                "last_fingerprint": self.compute_fingerprint(latest_push),
                "poll_url": poll_url,
            },
            merge=True,
        )

        message = f"新增 {len(new_pushes)} 則推文"
        print(f"✅ {message}")
        return message

    def run(self, now: Optional[datetime] = None) -> str:
        """
        執行一次爬取（由 Cloud Scheduler 每分鐘觸發）

        流程：先看有無已解析的文章網址，沒有再嘗試解析；找不到就沿用同盤別上一篇，連上一篇都沒有才結束本次更新

        `pttThreads` 只維護 intraday/afterhours 兩份文件（文件 ID 就是 session），
        不像 `pttPosts` 按日期各自累積歷史；文件內用 `date` 欄位記錄目前鎖定的文章屬於哪一天，
        跨天後一旦找到新文章就覆蓋舊的 article_url/last_fingerprint/poll_url

        推文取得方式：
        - 有 `poll_url` 游標：只打一次 poll 取回游標之後的新推文（即時，不受文章頁 10 分鐘快取影響）
        - 沒有游標或 poll 失效：抓文章頁（可能是快取的舊快照）重建游標，並立刻 poll 一次補到最新

        Returns:
            執行結果訊息
        """
        now = now or now_taipei()
        session = self.resolve_current_session(now)
        target_date = self.resolve_session_date(session, now)
        target_date_key = target_date.strftime("%Y%m%d")
        posts_doc_id = f"{target_date_key}_{session}"

        thread_snapshot = self.firestore_writer.db.collection("pttThreads").document(session).get()
        thread_data = thread_snapshot.to_dict() or {} if thread_snapshot.exists else {}
        is_same_day = thread_data.get("date") == target_date_key
        article_url = thread_data.get("article_url") if is_same_day else None
        last_fingerprint = thread_data.get("last_fingerprint") if is_same_day else None
        poll_url = thread_data.get("poll_url") if is_same_day else None
        start_part = int(thread_data.get("part") or 1) if is_same_day else 1

        if not article_url:
            date_title_str = target_date.strftime("%Y/%m/%d")
            article_url = self.find_article_url(session, date_title_str)

            if article_url:
                self.firestore_writer.write_document(
                    collection="pttThreads",
                    document_id=session,
                    data={
                        "date": target_date_key,
                        "article_url": article_url,
                        "last_fingerprint": None,
                        "poll_url": None,
                        "part": 1,
                    },
                    merge=True,
                )
                print(f"✅ 已鎖定文章: {article_url}")
            else:
                # 當天文章找不到（國定假日、晚發文）：沿用同盤別上一篇，推文寫回它原本日期的文件
                article_url = thread_data.get("article_url")
                previous_date_key = thread_data.get("date")
                if not article_url or not previous_date_key:
                    message = f"{date_title_str} {SESSION_TITLE_KEYWORD[session]} 文章尚未找到，本次跳過"
                    print(f"⏸️  {message}")
                    return message

                print(f"↩️  {date_title_str} 文章尚未找到，沿用 {previous_date_key} 的文章: {article_url}")
                target_date_key = previous_date_key
                posts_doc_id = f"{target_date_key}_{session}"
                last_fingerprint = thread_data.get("last_fingerprint")
                poll_url = thread_data.get("poll_url")
                start_part = int(thread_data.get("part") or 1)

        if poll_url:
            polled = self.poll_new_pushes(poll_url)
            if polled is not None:
                if not polled["pushes"]:
                    return "無新增推文"
                return self._save_new_pushes(
                    session, target_date_key, posts_doc_id, start_part,
                    polled["pushes"], polled["pushes"][-1], polled["poll_url"],
                )
            print("⚠️  poll 失敗或游標失效，改抓文章頁重建游標")

        snapshot = self.fetch_article_snapshot(article_url)
        if snapshot is None:
            return "本次未抓到任何推文"

        pushes = snapshot["pushes"]
        next_poll_url = snapshot["poll_url"]
        caught_up_pushes: list[Push] = []
        if next_poll_url:
            # 文章頁可能是 10 分鐘內的快取，立刻 poll 一次補到最新；失敗就不保留游標，下次再重建
            caught_up = self.poll_new_pushes(next_poll_url)
            if caught_up is None:
                next_poll_url = None
            else:
                caught_up_pushes = caught_up["pushes"]
                next_poll_url = caught_up["poll_url"]

        visible_pushes = pushes + caught_up_pushes
        if not visible_pushes:
            if next_poll_url:
                self.firestore_writer.write_document(
                    collection="pttThreads",
                    document_id=session,
                    data={"date": target_date_key, "poll_url": next_poll_url},
                    merge=True,
                )
            return "本次未抓到任何推文"

        snapshot_new_pushes = self.find_new_pushes(pushes, last_fingerprint)
        has_valid_cursor = last_fingerprint is not None and len(snapshot_new_pushes) < len(pushes)
        new_pushes = snapshot_new_pushes + caught_up_pushes
        if not has_valid_cursor:
            new_pushes = self.drop_stored_pushes(posts_doc_id, new_pushes)
        if not new_pushes:
            if not has_valid_cursor or next_poll_url != poll_url:
                # 畫面上的推文都已存在，只需把游標接回最新一則，避免之後每分鐘都重新比對
                self.firestore_writer.write_document(
                    collection="pttThreads",
                    document_id=session,
                    data={
                        "date": target_date_key,
                        "last_fingerprint": self.compute_fingerprint(visible_pushes[-1]),
                        "poll_url": next_poll_url,
                    },
                    merge=True,
                )
            return "無新增推文"

        return self._save_new_pushes(
            session, target_date_key, posts_doc_id, start_part,
            new_pushes, visible_pushes[-1], next_poll_url,
        )


def crawl_ptt_chat(request):
    """Cloud Functions HTTP entry point：由 Cloud Scheduler 每分鐘觸發"""
    now = now_taipei()

    try:
        firestore_writer = FirestoreWriter(project_id=os.getenv("GCP_PROJECT_ID", "demo-project"))
        try:
            crawler = PttChatCrawler(firestore_writer)
            message = crawler.run(now)
        finally:
            firestore_writer.close()

        return message, 200

    except Exception as e:
        print(f"❌ PTT 閒聊爬蟲發生錯誤: {e}")
        return f"PTT 閒聊爬蟲失敗: {e}", 500
