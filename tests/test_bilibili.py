from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from bili_summary.bilibili import Bilibili, BilibiliError, SubtitlePending


DAY = date(2026, 11, 30)
UID = 317
COOKIE = "SESSDATA=synthetic-cookie"
BVID = "BV0000000001"
START = int(datetime(2026, 11, 30, tzinfo=ZoneInfo("Asia/Taipei")).timestamp())


def ok(data):
    return httpx.Response(200, json={"code": 0, "data": data})


def logged_in():
    return ok({"isLogin": True, "mid": UID})


def client(handler):
    def checked(req):
        assert req.method == "GET"
        if req.url.host in {"member.bilibili.com", "api.bilibili.com"}:
            assert req.headers["cookie"] == COOKIE
        else:
            assert req.url.scheme == "https"
            assert "cookie" not in req.headers
        return handler(req)

    return Bilibili(COOKIE, str(UID), transport=httpx.MockTransport(checked))


def archive(n=1, timestamp=START, **fields):
    return {"bvid": f"BV{n:010}", "ctime": timestamp, "title": f"复盘 {n}", **fields}


def page(rows, *, pn=1, size=10, total=None):
    return ok({"page": {"pn": pn, "ps": size, "count": len(rows) if total is None else total},
               "arc_audits": [{"Archive": row} for row in rows]})


def test_full_pagination_filters_by_first_submission_owner_visibility_and_cutoff():
    cutoff = START + 23 * 3600
    records = [
        archive(1, START - 1, is_only_self=1, mtime=START),
        archive(2, START, is_only_self=1),
        archive(3, cutoff, state_desc="仅自己可见"),
        archive(4, cutoff + 1, is_only_self=1),
        archive(5, START + 10, is_only_self=0),
        archive(6, START + 30, state_desc="审核中", aid=6),
    ]
    pages = []

    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            assert req.url.params["bvid"] == records[-1]["bvid"]
            return ok({"archive": {"bvid": records[-1]["bvid"], "aid": 6, "is_only_self": "1"}})
        assert req.url.path == "/x/web/archives"
        pn = int(req.url.params["pn"])
        pages.append(pn)
        return page(records[2 * pn - 2:2 * pn], pn=pn, size=2, total=len(records))

    assert client(handle).discover(DAY) == [
        {"bvid": records[i]["bvid"], "title": records[i]["title"]} for i in (1, 5, 2)
    ]
    assert pages == [1, 2, 3]


def test_authenticated_empty_page_is_no_posts():
    source = client(lambda req: logged_in() if req.url.path.endswith("/nav")
                    else ok({"page": {"ps": 10, "count": 0}, "arc_audits": None}))
    assert source.discover(DAY) == []


@pytest.mark.parametrize("response", [
    ok({"isLogin": False, "mid": UID}),
    ok({"isLogin": True, "mid": UID + 1}),
    httpx.Response(200, json={"code": -101, "message": COOKIE}),
    httpx.Response(412, text=COOKIE),
    httpx.Response(200, content=b"not JSON"),
])
def test_login_or_http_error_never_becomes_no_posts(response):
    def handle(req):
        assert req.url.path.endswith("/nav")
        return response

    with pytest.raises(BilibiliError) as caught:
        client(handle).discover(DAY)
    assert COOKIE not in str(caught.value)


@pytest.mark.parametrize("second_page", [
    page([], pn=2, size=1, total=2),
    page([archive(2)], pn=2, size=1, total=3),
    page([archive(1)], pn=2, size=1, total=2),
    ok({"page": {"count": 2, "ps": 1}, "unrecognized": []}),
])
def test_drift_or_incomplete_pages_fail_the_whole_discovery(second_page):
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.params["pn"] == "1":
            return page([archive(1, is_only_self=1)], size=1, total=2)
        return second_page

    with pytest.raises(BilibiliError):
        client(handle).discover(DAY)


def test_unknown_visibility_never_counted_as_no_posts():
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        row = archive(state=-30, state_desc="审核中")
        if req.url.path.endswith("/archives"):
            return page([row])
        return ok({"archive": row})

    with pytest.raises(BilibiliError, match="可见性"):
        client(handle).discover(DAY)


def detail(videos=None, **fields):
    return ok({"archive": {"aid": 123, "bvid": BVID, "is_only_self": 1, **fields},
               "videos": [{"cid": 51}] if videos is None else videos})


def player(cid, tracks, **fields):
    return ok({"cid": cid, "aid": 123, "bvid": BVID, "login_mid": UID,
               "subtitle": {"subtitles": tracks}, **fields})


def subtitle_source(player_response, cdn_response=None, detail_response=None):
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            return detail() if detail_response is None else detail_response
        if req.url.path.endswith("/wbi/v2"):
            return player_response
        assert req.url.host in {"aisubtitle.hdslb.com", "i0.hdslb.com"}
        assert cdn_response is not None
        return cdn_response

    return client(handle)


def test_reads_all_parts_in_order_with_no_cookie_on_signed_cdn():
    parts = []
    method = "https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/"

    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            return detail([{"cid": 51, "index": 0}, {"id": 52}])
        if req.url.path.endswith("/wbi/v2"):
            assert req.url.params["aid"] == "123"
            cid = int(req.url.params["cid"])
            parts.append(cid)
            url = f"{method}123{cid}{'a' * 32}?token=synthetic"
            return player(cid, [
                {"lan": "zh-CN", "subtitle_url": "//i0.hdslb.com/manual"},
                {"lan": "ai-en", "subtitle_url": "//i0.hdslb.com/english"},
                {"lan": "ai-zh", "ai_type": 0, "subtitle_url": url.removeprefix("https:")},
            ])
        assert req.url.host == "aisubtitle.hdslb.com"
        assert req.url.params["token"] == "synthetic"
        return httpx.Response(200, json={"body": [
            {"from": 2, "to": 3.5, "content": "后一句"},
            {"from": 0, "to": 1, "content": "前一句"},
        ]})

    segments = client(handle).subtitles(BVID)
    assert parts == [51, 52]
    assert segments == [
        {"part": part, "start": start, "end": end, "text": text}
        for part in (1, 2)
        for start, end, text in ((0.0, 1.0, "前一句"), (2.0, 3.5, "后一句"))
    ]


def test_one_missing_part_holds_the_entire_video():
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            return detail([{"cid": 51}, {"cid": 52}])
        if req.url.path.endswith("/wbi/v2"):
            cid = int(req.url.params["cid"])
            if cid == 51:
                return player(cid, [{"lan": "ai-zh", "subtitle_url": "//i0.hdslb.com/part-1"}])
            return player(cid, [{"lan": "zh-Hans", "subtitle_url": "//i0.hdslb.com/manual"}])
        return httpx.Response(200, json={"body": [{"from": 0, "to": 2, "content": "第一段"}]})

    with pytest.raises(SubtitlePending, match="P2"):
        client(handle).subtitles(BVID)


@pytest.mark.parametrize("response", [
    player(51, [], need_login_subtitle=True), player(51, [], login_mid=0),
    player(52, []), player(51, [], bvid="BV1234567890"),
    player(51, [], aid=456), ok({"cid": 51, "aid": 123}),
    player(51, [{"unknown": True}]),
    player(51, [{"lan": "ai-zh", "subtitle_url": "//example.test/not-bilibili"}]),
])
def test_untrusted_or_mismatching_subtitles_report_errors(response):
    with pytest.raises(BilibiliError) as caught:
        subtitle_source(response).subtitles(BVID)
    assert not isinstance(caught.value, SubtitlePending)


def test_cdn_redirect_is_never_followed_and_diagnostics_omit_credentials():
    signed = "//i0.hdslb.com/captions?access_key=sensitive-test"
    source = subtitle_source(player(51, [{"lan": "ai-zh", "subtitle_url": signed}]),
                             httpx.Response(302, headers={"location": "https://example.test/"}))
    with pytest.raises(BilibiliError) as caught:
        source.subtitles(BVID)
    assert COOKIE not in str(caught.value)
    assert "sensitive-test" not in str(caught.value)


@pytest.mark.parametrize("fields", [{"is_only_self": 0}, {"mid": UID + 1}, {"bvid": "BV1234567890"}])
def test_rejects_wrong_detail_before_fetching_subtitles(fields):
    with pytest.raises(BilibiliError) as caught:
        subtitle_source(None, detail_response=detail(**fields)).subtitles(BVID)
    assert not isinstance(caught.value, SubtitlePending)


def test_optional_ids_and_creator_part_array_order():
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            return ok({"archive": {"is_only_self": 1}, "videos": [{"id": 51}]})
        if req.url.path.endswith("/wbi/v2"):
            assert dict(req.url.params) == {"bvid": BVID, "cid": "51"}
            # This account's player doesn't echo IDs. Use the trusted track URL
            # verbatim even when the CDN uses a different filename format.
            return ok({"subtitle": {"subtitles": [{
                "lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/prod/999" + "a"*32,
            }]}})
        return httpx.Response(200, json={"body": [{"from": 0, "to": 1.2, "content": "复盘"}]})

    assert client(handle).subtitles(BVID) == [{"part": 1, "start": 0.0, "end": 1.2, "text": "复盘"}]


def test_gets_missing_parts_from_author_archive_videos_and_visibility_from_list():
    def handle(req):
        if req.url.path.endswith("/nav"):
            return logged_in()
        if req.url.path.endswith("/archive/view"):
            return ok({"archive": {"aid": 123}})
        if req.url.path.endswith("/archives"):
            return page([archive(is_only_self=1)])
        if req.url.path.endswith("/archive/videos"):
            assert req.url.params["aid"] == "123"
            return ok({"archive": {"bvid": BVID, "aid": 123}, "videos": [{"cid": 51}]})
        if req.url.path.endswith("/wbi/v2"):
            return player(51, [])
        pytest.fail("Unexpected request")

    with pytest.raises(SubtitlePending, match="P1"):
        client(handle).subtitles(BVID)


@pytest.mark.parametrize(("body", "pending"), [
    ([], True),
    ([{"from": 3, "to": 1, "content": "倒序"}], False),
    ([{"from": 0, "to": 1, "content": ""}], False),
    (None, False),
])
def test_empty_captions_are_pending_but_malformed_captions_fail(body, pending):
    tracks = [{"lan": "ai-zh", "subtitle_url": "//i0.hdslb.com/captions"}]
    with pytest.raises(BilibiliError) as caught:
        subtitle_source(player(51, tracks), httpx.Response(200, json={"body": body})).subtitles(BVID)
    assert isinstance(caught.value, SubtitlePending) == pending
