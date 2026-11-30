"""Read an author's own Creator Center submissions and Bilibili AI captions."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from datetime import date, datetime, time
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx


TAIPEI = ZoneInfo("Asia/Taipei")
NAV = "https://api.bilibili.com/x/web-interface/nav"
ARCHIVES = "https://member.bilibili.com/x/web/archives"
DETAIL = "https://member.bilibili.com/x/vupre/web/archive/view"
ARCHIVE_VIDEOS = "https://member.bilibili.com/x/web/archive/videos"
PLAYER = "https://api.bilibili.com/x/player/wbi/v2"
CREATOR_PAGE = "https://member.bilibili.com/platform/upload-manager/article"
SUBTITLE_HOSTS = {"aisubtitle.hdslb.com", "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}
BVID_PATTERN = re.compile(r"BV[0-9A-Za-z]{10}\Z")


class BilibiliError(RuntimeError):
    """A request, account, or response could not be verified."""


class SubtitlePending(BilibiliError):
    """A recognized response does not yet contain usable Chinese AI captions."""


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise BilibiliError(f"B 站返回的 {field} 结构异常")
    return value


def _integer(value: object, field: str, minimum: int = 1) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < minimum:
        raise BilibiliError(f"B 站返回的 {field} 无效")
    return value


def _bvid(value: object) -> str:
    if not isinstance(value, str) or not BVID_PATTERN.fullmatch(value):
        raise BilibiliError("B 站稿件 BV 号无效")
    return value


def _visibility(archive: dict) -> bool | None:
    """Audit states (pending, rejected, etc.) do not identify visibility."""
    marker = archive.get("is_only_self")
    if marker is not None:
        if marker in (1, "1"):
            return True
        if marker in (0, "0"):
            return False
        raise BilibiliError("B 站返回了未知的稿件可见性标记")
    if archive.get("state_desc") in ("仅自己可见", "私密", "私密稿件"):
        return True
    if archive.get("state_desc") == "公开可见":
        return False
    return None


def _detail_visibility(archive: dict, detail: dict) -> bool | None:
    flag = _visibility(archive)
    return _visibility(detail) if flag is None else flag


def _check_video_ids(data: dict, bvid: str, aid: int | None = None, cid: int | None = None) -> None:
    # Some creator/player responses omit an identifier already supplied in the request.
    if data.get("bvid") not in (None, "", bvid):
        raise BilibiliError("B 站响应的 BV 号与请求的稿件不符")
    for field, expected in (("aid", aid), ("cid", cid)):
        value = data.get(field)
        if expected is not None and value not in (None, "", 0, "0") and _integer(value, field) != expected:
            raise BilibiliError(f"B 站响应的 {field} 与请求的稿件或分 P 不符")


def _cdn_url(value: str) -> str:
    # Bilibili also returns protocol-relative or HTTP links for HTTPS-capable CDNs.
    try:
        url = urlsplit("https:" + value if value.startswith("//") else value)
        allowed = (
            url.scheme in ("http", "https")
            and url.hostname in SUBTITLE_HOSTS
            and url.port in (443, None)
            and url.username is None
            and url.password is None
        )
    except ValueError:
        allowed = False
    if not allowed:
        raise BilibiliError("AI 字幕地址不是受支持的 B 站字幕 CDN 地址")
    return urlunsplit(("https", url.hostname, url.path, url.query, ""))


def _get_json(client: httpx.Client, url: str, stage: str, headers: dict, params=None) -> dict:
    try:
        # Build the request explicitly: authentication headers only come from the caller.
        # In particular no session cookie jar can carry a creator cookie to a CDN.
        request = httpx.Request("GET", url, headers=headers, params=params)
        response = client.send(request, follow_redirects=False)
        if not response.is_success:
            raise BilibiliError(f"B 站{stage}返回 HTTP {response.status_code}")
        return _object(response.json(), stage)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # Transport exceptions can contain the complete signed CDN URL.
        raise BilibiliError(f"B 站{stage}读取失败（{type(exc).__name__}）") from None


class Bilibili:
    def __init__(self, cookie: str, expected_uid: str, *, transport: httpx.BaseTransport | None = None):
        if not isinstance(cookie, str) or not cookie.strip() or not cookie.isascii() or not cookie.isprintable():
            raise BilibiliError("需要有效的 BILI_COOKIE")
        self._cookie = cookie.strip()
        self._uid = _integer(expected_uid, "作者 UID")
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=20, transport=self._transport)

    def _api(self, client: httpx.Client, url: str, stage: str, params=None, referer=CREATOR_PAGE) -> dict:
        if url not in (NAV, ARCHIVES, DETAIL, ARCHIVE_VIDEOS, PLAYER):
            raise BilibiliError("不支持的 B 站认证端点")
        headers = {"Cookie": self._cookie, "Referer": referer, "User-Agent": "bili-summary/1.0"}
        data = _get_json(client, url, stage, headers, params)
        code = data.get("code")
        if type(code) is not int:
            raise BilibiliError(f"B 站{stage}缺少响应状态码")
        if code != 0:
            raise BilibiliError(f"B 站{stage}失败（业务码 {code}）")
        return _object(data.get("data"), stage)

    def _verify_login(self, client: httpx.Client) -> None:
        user = self._api(client, NAV, "账号验证")
        if user.get("isLogin") is not True or _integer(user.get("mid"), "登录 UID") != self._uid:
            raise BilibiliError("B 站登录已失效或当前账号与作者 UID 不符")

    def _check_owner(self, archive: dict) -> None:
        # These endpoints are author-scoped; reject an explicit conflicting owner as well.
        if "mid" in archive and _integer(archive["mid"], "稿件作者 UID") != self._uid:
            raise BilibiliError("稿件作者与已验证的账号不符")

    def _archives(self, client: httpx.Client) -> Iterator[dict]:
        seen: set[str] = set()
        expected = None
        number = 1
        while True:
            data = self._api(client, ARCHIVES, "稿件列表", {
                "status": "is_pubing,pubed,not_pubed", "pn": number, "ps": 10,
            })
            page = _object(data.get("page"), "稿件列表分页")
            count = _integer(page.get("count"), "稿件总数", minimum=0)
            size = _integer(page.get("ps"), "分页大小")
            if "pn" in page and _integer(page["pn"], "当前页码") != number:
                raise BilibiliError("B 站稿件列表返回了错误的页码")
            if expected is None:
                expected = (count, size)
            if (count, size) != expected:
                raise BilibiliError("B 站稿件分页在读取期间发生变化，请重新查询")
            rows = data.get("arc_audits")
            if count == 0 and rows is None:
                return
            if not isinstance(rows, list) or len(rows) != min(size, count - len(seen)):
                raise BilibiliError("B 站稿件分页不完整")
            for row in rows:
                archive = _object(_object(row, "稿件记录").get("Archive"), "稿件")
                bvid = _bvid(archive.get("bvid"))
                if bvid in seen:
                    raise BilibiliError("B 站稿件分页有重复，请重新查询")
                seen.add(bvid)
                yield archive
            if len(seen) == count:
                return
            number += 1

    def _detail(self, client: httpx.Client, bvid: str, aid: int | None = None) -> tuple[dict, dict]:
        data = self._api(client, DETAIL, "作者稿件详情", {"bvid": bvid, "topic_grey": 1})
        archive = _object(data.get("archive", data.get("Archive", {})), "作者稿件详情")
        _check_video_ids(archive, bvid, aid)
        _check_video_ids(data, bvid, aid)
        self._check_owner(archive)
        self._check_owner(data)
        return archive, data

    def discover(self, day: date) -> list[dict]:
        """Select private submissions first created by 23:00:00 Taipei on day."""
        start = datetime.combine(day, time.min, TAIPEI)
        cutoff = datetime.combine(day, time(23), TAIPEI)
        found = []
        with self._client() as client:
            self._verify_login(client)
            for archive in self._archives(client):
                created = _integer(archive.get("ctime"), "首次投稿时间")
                try:
                    created_at = datetime.fromtimestamp(created, TAIPEI)
                except (OverflowError, OSError, ValueError):
                    raise BilibiliError("B 站首次投稿时间不是有效的 Unix 秒数") from None
                if not start <= created_at <= cutoff:
                    continue
                self._check_owner(archive)
                bvid = archive["bvid"]
                private = _visibility(archive)
                if private is None:
                    raw_aid = archive.get("aid")
                    aid = _integer(raw_aid, "稿件 AV 号") if raw_aid else None
                    detail_archive, detail = self._detail(client, bvid, aid)
                    private = _detail_visibility(detail_archive, detail)
                if private is None:
                    raise BilibiliError(f"无法确认稿件 {bvid} 的可见性")
                if private:
                    title = archive.get("title")
                    if not isinstance(title, str) or not title.strip():
                        raise BilibiliError(f"稿件 {bvid} 缺少标题")
                    found.append((created, {"bvid": bvid, "title": title.strip()}))
        return [item for _, item in sorted(found, key=lambda entry: (entry[0], entry[1]["bvid"]))]

    def subtitles(self, bvid: str) -> list[dict]:
        """Read every part's Chinese AI track or return no partial result."""
        _bvid(bvid)
        with self._client() as client:
            self._verify_login(client)
            archive, detail = self._detail(client, bvid)
            private = _detail_visibility(archive, detail)
            if private is None:
                for row in self._archives(client):
                    if row["bvid"] == bvid:
                        self._check_owner(row)
                        private = _visibility(row)
                        break
            if private is not True:
                raise BilibiliError(f"稿件 {bvid} 未确认是作者的私密稿件")
            raw_aid = archive.get("aid") or detail.get("aid")
            aid = _integer(raw_aid, "稿件 AV 号") if raw_aid else None
            videos = detail.get("videos")
            if (videos is None or videos == []) and aid:
                part_data = self._api(client, ARCHIVE_VIDEOS, "作者分 P 列表", {"aid": aid})
                part_archive = _object(part_data.get("archive"), "分 P 所属稿件")
                _check_video_ids(part_archive, bvid, aid)
                self._check_owner(part_archive)
                videos = part_data.get("videos")
            if not isinstance(videos, list) or not videos:
                raise BilibiliError("作者稿件详情缺少分 P 列表")
            # Creator Center returns videos in the author's order.
            cids = []
            for value in videos:
                video = _object(value, "分 P 信息")
                cids.append(_integer(video.get("cid") or video.get("id"), "分 P 视频 ID"))
            if len(set(cids)) != len(cids):
                raise BilibiliError("稿件的分 P 视频 ID 重复")
            result = []
            for part, cid in enumerate(cids, start=1):
                result.extend(self._part_subtitles(client, bvid, aid, part, cid))
            return result

    def _part_subtitles(self, client: httpx.Client, bvid: str, aid: int | None, part: int, cid: int) -> list[dict]:
        referer = f"https://www.bilibili.com/video/{bvid}/"
        params = {"aid": aid, "cid": cid} if aid else {"bvid": bvid, "cid": cid}
        player = self._api(client, PLAYER, "播放器字幕轨道", params, referer)
        wrong_account = "login_mid" in player and player["login_mid"] not in (self._uid, str(self._uid))
        if player.get("need_login_subtitle") or wrong_account:
            raise BilibiliError("B 站播放器要求作者登录或其登录身份不符")
        _check_video_ids(player, bvid, aid, cid)
        tracks = _object(player.get("subtitle"), "字幕轨道").get("subtitles")
        if not isinstance(tracks, list):
            raise BilibiliError("B 站未返回可识别的字幕轨道列表")
        for entry in tracks:
            track = _object(entry, "字幕轨道记录")
            lang = track.get("lan")
            if not isinstance(lang, str) or not lang.strip():
                raise BilibiliError("B 站字幕轨道缺少语言标识")
            lang = lang.lower()
            ai_chinese = lang == "ai-zh" or lang.startswith("ai-zh-")
            if not ai_chinese:
                continue
            url = track.get("subtitle_url")
            if not isinstance(url, str):
                raise BilibiliError("B 站 AI 字幕轨道缺少可识别的地址字段")
            if url:
                body = _get_json(client, _cdn_url(url), "字幕正文", {"Referer": referer})
                return _segments(body, part)
        raise SubtitlePending(f"P{part} 的 B 站中文 AI 字幕尚未就绪")


def _segments(payload: dict, part: int) -> list[dict]:
    body = payload.get("body")
    if not isinstance(body, list):
        raise BilibiliError("B 站字幕正文结构异常")
    if not body:
        raise SubtitlePending(f"P{part} 的 B 站 AI 字幕正文为空")
    result = []
    for item in body:
        line = _object(item, "字幕条目")
        start, end, text = line.get("from"), line.get("to"), line.get("content")
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end)) or not 0 <= start < end:
            raise BilibiliError("B 站字幕时间戳无效")
        if not isinstance(text, str) or not text.strip():
            raise BilibiliError("B 站字幕条目缺少文字")
        result.append({"part": part, "start": float(start), "end": float(end), "text": text.strip()})
    return sorted(result, key=lambda line: (line["start"], line["end"]))
