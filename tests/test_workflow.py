from datetime import date, datetime
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from bili_summary import cli
from bili_summary.bilibili import SubtitlePending
from bili_summary.feishu import DeliveryUnknown, FeishuError
from bili_summary.store import open_store
from bili_summary.workflow import TZ, Workflow, in_schedule, tag_for


def test_tag_for_matches_title_or_uploader():
    assert tag_for("复盘｜指数新低还有机会吗？") == "#投资/每日复盘"
    assert tag_for("随便什么标题", "作手海峡") == "#投资/每日复盘/作手海峡"
    assert tag_for("【鳄鱼派】今天聊流动性") == "#投资/每日复盘/鳄鱼派"
    assert tag_for("作手海峡：11月30日复盘") == "#投资/每日复盘/作手海峡"
    assert tag_for("随机标题", "路人甲") == "#投资/每日复盘"

DAY = date(2026, 11, 30)
BV = "BV1ab411c7XY"
SAMPLE = json.loads((Path(cli.__file__).parent / "demo.json").read_text())


def source(*videos):
    result = Mock()
    result.discover.return_value = [{"bvid": bvid, "title": SAMPLE["title"]} for bvid in videos]
    result.subtitles.return_value = SAMPLE["segments"]
    return result


def draw(title, day, report, dest, tag="#投资/每日复盘"):
    assert isinstance(tag, str) and tag.startswith("#投资/每日复盘")
    image = dest / "page.png"
    image.write_bytes(b"image-stub")
    return [image]


def test_empty_vs_discovery_failure(tmp_path):
    reader = source()
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, reader)
        assert flow.run_day(DAY, "send") == {}
        reader.discover.side_effect = RuntimeError("access failed")
        with pytest.raises(RuntimeError):
            flow.run_day(DAY, "send")
        assert not db.execute("SELECT 1 FROM jobs").fetchall()
        reader.subtitles.assert_not_called()


def test_resume_without_model_then_send_once(tmp_path):
    reader = source(BV)
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, reader, render=Mock(side_effect=draw))
        assert flow.run_day(DAY, "send")[BV] == "awaiting_model"
        reader.subtitles.assert_called_once()
    with open_store(tmp_path, "123") as db:
        sender = Mock()
        sender.send.return_value = "om_msg"
        model = Mock(return_value=SAMPLE["report"])
        flow = Workflow(db, tmp_path, reader, model, sender, "oc_test", draw)
        assert flow.run_day(DAY, "render")[BV] == "images_ready"
        sender.send.assert_not_called()
        assert flow.run_day(DAY, "send")[BV] == "sent"
        assert flow.run_day(DAY, "send")[BV] == "already_sent"
        model.assert_called_once()
        reader.subtitles.assert_called_once()
        sender.send.assert_called_once()


@pytest.mark.parametrize("ambiguous", [True, False])
def test_retries_keep_key_and_uncertain_send_needs_reconciliation(tmp_path, ambiguous):
    reader, sender = source(BV), Mock()
    sender.send.side_effect = [DeliveryUnknown("missing receipt") if ambiguous else FeishuError("upload rejected"), "om_done"]
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, reader, Mock(return_value=SAMPLE["report"]), sender, "oc_test", draw)
        assert flow.run_day(DAY, "send")[BV] == ("delivery_unknown" if ambiguous else "failed")
        original_key = sender.send.call_args.args[-1]
        if ambiguous:
            assert flow.run_day(DAY, "send")[BV] == "delivery_unknown"
            assert sender.send.call_count == 1
        else:
            assert flow.run_day(DAY, "send")[BV] == "sent"
            assert original_key == sender.send.call_args.args[-1]


def test_only_pending_subtitles_are_polled_until_cutoff(tmp_path):
    second = "BV1ab411c7XZ"
    reader = source(BV, second)
    reader.subtitles.side_effect = [SubtitlePending(), SAMPLE["segments"], SubtitlePending()]
    deadline = datetime(2026, 11, 30, 23, 45, tzinfo=TZ)
    clock = iter([datetime(2026, 11, 30, 23, 44, tzinfo=TZ), deadline, deadline])
    pause = Mock()
    with open_store(tmp_path, "123") as db:
        results = Workflow(db, tmp_path, reader).run_day(DAY, "subtitles", True, lambda: next(clock), pause)
    assert results == {BV: "awaiting_subtitles", second: "subtitles_ready"}
    assert [call.args[0] for call in reader.subtitles.call_args_list] == [BV, second, BV]
    pause.assert_called_once_with(60)


def test_owner_and_lock(tmp_path):
    with open_store(tmp_path, "123"):
        with pytest.raises(RuntimeError, match="另一个任务"):
            with open_store(tmp_path, "123"):
                pass
    with pytest.raises(RuntimeError, match="另一 B 站账号"):
        with open_store(tmp_path, "999"):
            pass


def test_schedule_boundary():
    for instant, eligible in [
        ("2026-11-30T14:59:59+00:00", False), ("2026-11-30T15:00:00+00:00", True),
        ("2026-11-30T15:44:59+00:00", True), ("2026-11-30T15:45:01+00:00", False),
        ("2026-11-28T23:00:00+08:00", False)
    ]:
        assert in_schedule(datetime.fromisoformat(instant)) is eligible


def test_export_and_reconcile_through_cli(tmp_path, monkeypatch):
    uid, chat = "42", "oc_mock"
    monkeypatch.setenv("BILI_UID", uid)
    monkeypatch.setenv("FEISHU_CHAT_ID", chat)
    sender = Mock()
    sender.send.side_effect = DeliveryUnknown("ambiguous")
    with open_store(tmp_path, uid) as db:
        flow = Workflow(db, tmp_path, source(BV), Mock(return_value=SAMPLE["report"]), sender, chat, draw)
        assert flow.run_day(DAY, "send")[BV] == "delivery_unknown"
        # Operators must be able to inspect progress while the worker holds its lock.
        assert cli.main(["--data-dir", str(tmp_path), "status"]) == 0
    target = tmp_path / "exported.json"
    args = ["--data-dir", str(tmp_path)]
    assert cli.main([*args, "export", "--bvid", BV, "--output", str(target)]) == 0
    assert json.loads(target.read_text())["report"] == SAMPLE["report"]
    assert cli.main([*args, "resolve-delivery", "--bvid", BV, "--message-id", "om_confirmed"]) == 0
    with open_store(tmp_path, uid) as db:
        assert Workflow(db, tmp_path, source(BV), None, sender, chat, draw).run_day(DAY, "send")[BV] == "already_sent"
    sender.send.assert_called_once()


def test_unexpected_crash_after_dispatch_is_not_replayed(tmp_path):
    sender = Mock()
    sender.send.side_effect = KeyboardInterrupt()
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, source(BV), Mock(return_value=SAMPLE["report"]), sender, "chat", draw)
        with pytest.raises(KeyboardInterrupt):
            flow.run_day(DAY, "send")
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, source(BV), None, sender, "chat", draw)
        assert flow.run_day(DAY, "send")[BV] == "delivery_unknown"
    sender.send.assert_called_once()


def test_cached_resume_without_bili_session(tmp_path):
    with open_store(tmp_path, "123") as db:
        Workflow(db, tmp_path, source(BV)).run_day(DAY, "subtitles")
        flow = Workflow(db, tmp_path, None, Mock(return_value=SAMPLE["report"]), render=draw)
        assert flow.run_day(DAY, "render", cached_only=True)[BV] == "images_ready"
        with pytest.raises(ValueError, match="没有已缓存"):
            flow.run_day(date(2026, 11, 29), "render", cached_only=True)


def test_cli_cached_model_render_send_end_to_end(tmp_path, monkeypatch):
    """Exercise CLI wiring, real PNGs and HTTP payloads without external identities."""
    import httpx

    for key, val in {
        "BILI_UID": "124", "BILI_COOKIE": "synthetic-session",
        "MODEL_BASE_URL": "https://model.invalid/v1", "MODEL_API_KEY": "demo-key",
        "MODEL_ID": "demo-model", "FEISHU_APP_ID": "demo-app",
        "FEISHU_APP_SECRET": "demo-secret", "FEISHU_CHAT_ID": "oc_demo",
    }.items():
        monkeypatch.setenv(key, val)
    requests = []
    def respond(request):
        step = request.url.path
        archive = {"bvid": BV, "aid": 76, "title": SAMPLE["title"], "mid": 124,
                   "ctime": int(datetime(2026, 11, 30, 22, tzinfo=TZ).timestamp()), "is_only_self": 1}
        if step == "/x/web-interface/nav":
            assert request.headers["cookie"] == "synthetic-session"
            response = {"code": 0, "data": {"mid": 124, "isLogin": True}}
        elif step == "/x/web/archives":
            response = {"code": 0, "data": {"page": {"ps": 10, "pn": 1, "count": 1},
                                           "arc_audits": [{"Archive": archive}]}}
        elif step == "/x/vupre/web/archive/view":
            response = {"code": 0, "data": {"archive": archive, "videos": [{"cid": 67}]}}
        elif step == "/x/player/wbi/v2":
            response = {"code": 0, "data": {"cid": 67, "aid": 76, "subtitle": {"subtitles": [
                {"lan": "ai-zh", "subtitle_url": "//aisubtitle.hdslb.com/demo-caption"}]}}}
        elif step == "/demo-caption":
            assert "cookie" not in request.headers
            response = {"body": [{"from": seg["start"], "to": seg["end"], "content": seg["text"]}
                                 for seg in SAMPLE["segments"]]}
        elif step == "/v1/chat/completions":
            body = json.loads(request.content)
            assert body["model"] == "demo-model"
            assert request.headers["Authorization"] == "Bearer demo-key"
            assert len(json.loads(body["messages"][1]["content"])["captions"]) == len(SAMPLE["segments"])
            assert body["stream"] is True
            content = json.dumps(SAMPLE["report"], ensure_ascii=False)
            frames = ["data: " + json.dumps({"choices": [{"delta": {"content": content}}]},
                                            ensure_ascii=False),
                      "data: [DONE]"]
            response = httpx.Response(200, text="\n\n".join(frames) + "\n\n",
                                      headers={"content-type": "text/event-stream"})
            requests.append(step)
            return response
        elif step == "/open-apis/auth/v3/tenant_access_token/internal":
            response = {"code": 0, "tenant_access_token": "t_mock"}
        elif step == "/open-apis/im/v1/images":
            assert b"\x89PNG\r\n\x1a\n" in request.content
            assert "/open-apis/im/v1/images" not in requests  # only one upload
            response = {"code": 0, "data": {"image_key": "img_only"}}
        elif step == "/open-apis/im/v1/messages":
            payload = json.loads(request.content)
            assert payload["receive_id"] == "oc_demo"
            assert payload["msg_type"] == "image"
            assert "title" not in payload
            assert json.loads(payload["content"]) == {"image_key": "img_only"}
            response = {"code": 0, "data": {"message_id": "om_demo"}}
        else:
            raise AssertionError(step)
        requests.append(step)
        return httpx.Response(200, json=response)
    real_client = httpx.Client
    def create_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        return real_client(*args, **kwargs)
    monkeypatch.setattr(httpx, "Client", create_client)

    args = ["--data-dir", str(tmp_path), "run", "--date", str(DAY)]
    assert cli.main([*args, "--stage", "subtitles"]) == 0
    assert requests[-1] == "/demo-caption"
    assert "/v1/chat/completions" not in requests
    monkeypatch.delenv("BILI_COOKIE")
    assert cli.main([*args, "--from-cache"]) == 0
    assert cli.main([*args, "--from-cache"]) == 0
    assert requests.count("/v1/chat/completions") == 1
    assert requests.count("/open-apis/im/v1/messages") == 1
    assert len(list((tmp_path / "reports").rglob("*.png"))) >= 1
    assert requests.count("/x/web/archives") == 1


def test_scheduler_recovers_busy_lock_within_window(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    start = datetime(2026, 11, 30, 23, 0, tzinfo=TZ)
    elapsed = 0
    calls = []
    def execute(_args, _day, _wait):
        calls.append(elapsed)
        if len(calls) == 1:
            raise RuntimeError("busy")
        return 0
    def tick(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed >= 660:
            raise KeyboardInterrupt()
    monkeypatch.setattr(cli, "execute", execute)
    monkeypatch.setattr(cli, "sleep", tick)
    monkeypatch.setattr(cli, "local_now", lambda: start + timedelta(seconds=elapsed))
    with pytest.raises(KeyboardInterrupt):
        cli.schedule(SimpleNamespace())
    assert calls == [0, 300]


def test_cache_reports_pending_alongside_ready_jobs(tmp_path):
    second = "BV1ab411c7XZ"
    reader = source(BV, second)
    reader.subtitles.side_effect = [SubtitlePending(), SAMPLE["segments"]]
    with open_store(tmp_path, "123") as db:
        flow = Workflow(db, tmp_path, reader)
        flow.run_day(DAY, "subtitles")
        flow = Workflow(db, tmp_path, None)
        assert flow.run_day(DAY, "subtitles", cached_only=True) == {
            BV: "awaiting_subtitles", second: "subtitles_ready",
        }


def test_no_model_keeps_captions_and_distinguishes_incomplete_cli_run(tmp_path, monkeypatch):
    reader = source(BV)
    monkeypatch.setenv("BILI_UID", "124")
    monkeypatch.setenv("BILI_COOKIE", "dummy")
    monkeypatch.setattr(cli, "Bilibili", lambda *_: reader)
    for name in ("MODEL_ID", "MODEL_BASE_URL", "MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["--data-dir", str(tmp_path), "run", "--date", str(DAY), "--stage", "render"]) == 2
    with open_store(tmp_path, "124") as db:
        row = db.execute("SELECT status,segments FROM jobs WHERE bvid=?", (BV,)).fetchone()
        assert row["status"] == "awaiting_model"
        assert json.loads(row["segments"]) == SAMPLE["segments"]
