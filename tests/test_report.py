from datetime import date
import json
from pathlib import Path
import struct
from unittest.mock import patch

import httpx
import pytest

from bili_summary.report import (_report_blocks, render_report, summarize,
                                 validate_report, ModelServiceError, ReportFormatError)


def sample():
    return json.loads((Path(__file__).parents[1] / "bili_summary/demo.json").read_text())


def sse(content: str, finish_reason: str | None = "stop", done: bool = True) -> httpx.Response:
    """Wrap model output as a chunked SSE body, as real gateways stream it."""
    pieces = [content[i:i + 7] for i in range(0, len(content), 7)]
    frames = []
    for piece in pieces:
        frames.append("data: " + json.dumps({"choices": [{"delta": {"content": piece}}]},
                                            ensure_ascii=False))
    if finish_reason is not None:
        frames.append("data: " + json.dumps({"choices": [{"delta": {},
                                                          "finish_reason": finish_reason}]}))
    if done:
        frames.append("data: [DONE]")
    return httpx.Response(200, text="\n\n".join(frames) + "\n\n",
                          headers={"content-type": "text/event-stream"})


def test_rejects_bad_references_and_invented_units():
    data = sample()
    report = data["report"]
    segments = data["segments"]
    segments[0]["text"] += "原话是成交5000亿元、涨幅3%。"
    report["core"] = {"text": "涨幅3%，成交5000亿元。", "sources": [1]}
    assert validate_report(report, segments) is report
    for text, sources in [
        ("成交5000万元", [1]), ("涨幅5%", [1]), ("涨幅−3%", [1]), ("涨幅3%", [2]),
        ("涨幅3%", [0]), ("涨幅3%", [True]), ("涨幅3%", []),
    ]:
        report["core"] = {"text": text, "sources": sources}
        with pytest.raises(ValueError):
            validate_report(report, segments)


def test_full_transcript_and_model_protocol():
    data = sample()
    # Long inputs are either fully submitted or fail visibly at the provider.
    data["segments"][-1]["text"] += "量能" * 30_000

    def mock_reply(request):
        assert request.url == "https://model.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-token"
        payload = json.loads(request.content)
        assert payload["model"] == "chosen-id"
        context = json.loads(payload["messages"][1]["content"])
        captions = context["captions"]
        assert len(captions) == len(data["segments"])
        assert captions[-1]["id"] == len(captions)
        assert captions[-1]["text"] == data["segments"][-1]["text"]
        assert context["date"] == date.today().isoformat()
        assert context["tag"] == "#投资/每日复盘"
        assert payload["stream"] is True
        return sse(json.dumps(data["report"], ensure_ascii=False))

    client = httpx.Client(transport=httpx.MockTransport(mock_reply))
    with patch("bili_summary.report.httpx.Client", return_value=client):
        result = summarize(data["title"], date.today(), data["segments"],
                           base_url="https://model.invalid/v1", api_key="test-token",
                           model_id="chosen-id")
    assert result == data["report"]


def test_rejects_partial_output_and_remote_plaintext():
    data = sample()
    args = (data["title"], date.today(), data["segments"])
    with pytest.raises(ValueError):
        summarize(*args, base_url="http://remote.invalid/v1", api_key="key", model_id="m")
    response = sse("{}", finish_reason="length")
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
    with patch("bili_summary.report.httpx.Client", return_value=client), pytest.raises(RuntimeError):
        summarize(*args, base_url="https://remote.invalid/v1", api_key="key", model_id="m")


def test_retries_once_after_validation_failure_then_succeeds(capsys, monkeypatch):
    data = sample()
    bad = json.loads(json.dumps(data["report"]))
    bad["core"] = {"text": data["report"]["core"]["text"] + "成交5000亿元。", "sources": [2]}
    exc_reason = "判断包含无法在所引字幕中匹配的数字或单位"
    calls = []
    messages = []

    def mock_reply(request):
        calls.append(1)
        payload = json.loads(request.content)
        messages.extend(payload["messages"][2:])
        if len(calls) == 1:
            content = json.dumps(bad)
        else:
            content = json.dumps(data["report"])
        return sse(content)

    client = httpx.Client(transport=httpx.MockTransport(mock_reply))
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)
    with patch("bili_summary.report.httpx.Client", return_value=client), \
            patch("bili_summary.report.time.sleep") as fake_sleep:
        result = summarize(data["title"], date.today(), data["segments"],
                           base_url="https://model.invalid/v1", api_key="test-token",
                           model_id="chosen-id")
    assert result == data["report"]
    assert len(calls) == 2
    fake_sleep.assert_called_once_with(1)
    # The retry request appends the validation failure as an extra user message.
    assert len(messages) == 1 and "校验失败" not in messages[0]["content"]
    assert "sources" in messages[0]["content"] and str(exc_reason) in messages[0]["content"]
    captured = capsys.readouterr()
    assert "[WARN] 校验失败，第 1 次重试" in captured.err


def test_validation_fails_three_times_reraises_last_error(monkeypatch):
    data = sample()
    bad = json.loads(json.dumps(data["report"]))
    bad["core"] = {"text": data["report"]["core"]["text"] + "成交5000亿元。", "sources": [2]}
    calls = []

    def mock_reply(request):
        calls.append(1)
        return sse(json.dumps(bad))

    client = httpx.Client(transport=httpx.MockTransport(mock_reply))
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)
    with patch("bili_summary.report.httpx.Client", return_value=client), \
            patch("bili_summary.report.time.sleep"):
        with pytest.raises(ValueError) as excinfo:
            summarize(data["title"], date.today(), data["segments"],
                      base_url="https://model.invalid/v1", api_key="test-token",
                      model_id="chosen-id")
    assert str(excinfo.value) == "判断包含无法在所引字幕中匹配的数字或单位"
    assert len(calls) == 3


def _summarize_with_responses(responses, monkeypatch):
    data = sample()
    seq = iter(responses)
    calls = []
    sleeps = []

    def mock_reply(request):
        calls.append(1)
        item = next(seq)
        if isinstance(item, Exception):
            raise item
        return item

    client = httpx.Client(transport=httpx.MockTransport(mock_reply))
    monkeypatch.delenv("MODEL_TIMEOUT", raising=False)
    with patch("bili_summary.report.httpx.Client", return_value=client), \
            patch("bili_summary.report.time.sleep", side_effect=sleeps.append):
        try:
            result = summarize(data["title"], date.today(), data["segments"],
                               base_url="https://model.invalid/v1",
                               api_key="test-token", model_id="chosen-id")
        except Exception as exc:
            result = exc
    return result, calls, sleeps


def test_transient_502_recovers_with_backoff(monkeypatch, capsys):
    data = sample()
    ok = sse(json.dumps(data["report"], ensure_ascii=False))
    result, calls, sleeps = _summarize_with_responses([httpx.Response(502), ok], monkeypatch)
    assert result == data["report"]
    assert len(calls) == 2
    assert sleeps == [5]
    assert "[WARN] 模型服务异常，第 1 次重试：HTTP 502" in capsys.readouterr().err


@pytest.mark.parametrize("status", [502, 503, 504, 429])
def test_persistent_transient_errors_raise_after_three_attempts(monkeypatch, status):
    result, calls, sleeps = _summarize_with_responses(
        [httpx.Response(status)] * 3, monkeypatch)
    assert isinstance(result, ModelServiceError)
    assert "模型请求失败" in str(result)
    assert len(calls) == 3
    assert sleeps == [5, 15]


def test_request_error_retries_then_raises(monkeypatch):
    result, calls, sleeps = _summarize_with_responses(
        [httpx.ConnectError("boom"), httpx.ConnectError("boom"), httpx.ConnectError("boom")],
        monkeypatch)
    assert isinstance(result, ModelServiceError)
    assert len(calls) == 3
    assert sleeps == [5, 15]


def test_client_error_400_fails_immediately_without_retry(monkeypatch):
    result, calls, sleeps = _summarize_with_responses([httpx.Response(400)], monkeypatch)
    assert isinstance(result, ModelServiceError)
    assert "HTTP 400" in str(result)
    assert len(calls) == 1
    assert sleeps == []


def test_sse_normal_stream_is_parsed(monkeypatch, capsys):
    """Content frames split mid-token plus heartbeat frames still reassemble."""
    data = sample()
    content = json.dumps(data["report"], ensure_ascii=False)
    body = ""
    for i in range(0, len(content), 5):
        body += "data: " + json.dumps({"choices": [{"delta": {"content": content[i:i + 5]}}]},
                                      ensure_ascii=False) + "\n\n"
        body += ": ping\n\n"  # SSE comment/heartbeat line
    body += 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    response = httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
    result, calls, sleeps = _summarize_with_responses([response], monkeypatch)
    assert result == data["report"]
    assert len(calls) == 1 and sleeps == []
    assert "模型服务异常" not in capsys.readouterr().err


def test_truncated_stream_retries_then_succeeds(monkeypatch, capsys):
    data = sample()
    truncated = sse(json.dumps(data["report"], ensure_ascii=False), finish_reason=None, done=False)
    # Cut the body mid-JSON: drop the last data frame entirely.
    body = truncated.text.rsplit("data: ", 2)[0]
    cut = httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
    ok = sse(json.dumps(data["report"], ensure_ascii=False))
    result, calls, sleeps = _summarize_with_responses([cut, ok], monkeypatch)
    assert result == data["report"]
    assert len(calls) == 2 and sleeps == [5]
    assert "[WARN] 模型服务异常，第 1 次重试：IncompleteStream" in capsys.readouterr().err


def test_always_truncated_stream_raises_after_three_attempts(monkeypatch):
    cut = httpx.Response(200, text='data: {"choices":[{"delta":{"content":"{"}}]}\n\n',
                         headers={"content-type": "text/event-stream"})
    result, calls, sleeps = _summarize_with_responses([cut] * 3, monkeypatch)
    assert isinstance(result, ReportFormatError)
    assert str(result) == "模型未返回符合约定的 JSON"
    assert len(calls) == 3 and sleeps == [5, 15]


def test_long_report_is_single_image_at_mobile_font_size(tmp_path):
    data = sample()
    parent = data["report"]["sections"][0]["items"][0]
    parent["details"] = [
        {"text": "**观察条件**　" + data["segments"][0]["text"], "sources": [1]}
        for _ in range(70)
    ]
    validate_report(data["report"], data["segments"])
    blocks = _report_blocks(data["title"], date.today(), data["report"])
    expected_detail = '<ul class="detail"><li><strong>观察条件</strong>　' + data["segments"][0]["text"]
    assert sum(b.startswith(expected_detail) for b in blocks) == 70
    parent["details"][0]["sources"] = [0]
    with pytest.raises(ValueError):
        validate_report(data["report"], data["segments"])
    parent["details"][0]["sources"] = [1]
    images = render_report("<无外部资源> " + data["title"], date.today(), data["report"], tmp_path)
    assert images == [tmp_path / "review.png"]
    assert [p.name for p in tmp_path.glob("*.png")] == ["review.png"]
    with images[0].open("rb") as file:
        header = file.read(24)
    assert header[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", header[16:])
    assert width == 1080 and 100 < height <= 16384


def test_sections_need_titles_not_whitelist(tmp_path):
    data = sample()
    report = data["report"]
    segments = data["segments"]
    assert validate_report(report, segments) is report
    report["sections"][0]["title"] = "一个自由拟定的具体章节标题"
    validate_report(report, segments)
    for section in ({"items": report["sections"][0]["items"]},
                    {"title": "   ", "items": report["sections"][0]["items"]},
                    {"title": "标题", "items": []}):
        report["sections"][0] = section
        with pytest.raises(ValueError):
            validate_report(report, segments)


def test_render_and_blocks_use_passed_tag(tmp_path):
    data = sample()
    image = render_report(data["title"], date(2026, 11, 30), data["report"],
                          tmp_path, tag="#投资/每日复盘/作手海峡")[0]
    assert image.name == "review.png"
    blocks = "".join(_report_blocks(data["title"], date(2026, 11, 30),
                                    data["report"], tag="#投资/每日复盘/作手海峡"))
    assert "#投资/每日复盘/作手海峡" in blocks
    assert '<h2>一、' in blocks and '2026/11/30' in blocks
    default_blocks = "".join(_report_blocks(data["title"], date(2026, 11, 30), data["report"]))
    assert "#投资/每日复盘</p>" in default_blocks
