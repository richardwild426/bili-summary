from datetime import date
import json
from pathlib import Path
import struct
from unittest.mock import patch

import httpx
import pytest

from bili_summary.report import _report_blocks, render_report, summarize, validate_report


def sample():
    return json.loads((Path(__file__).parents[1] / "bili_summary/demo.json").read_text())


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
        captions = json.loads(payload["messages"][1]["content"])["captions"]
        assert len(captions) == len(data["segments"])
        assert captions[-1]["id"] == len(captions)
        assert captions[-1]["text"] == data["segments"][-1]["text"]
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(data["report"])}
        }]})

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
    response = httpx.Response(200, json={"choices": [{"finish_reason": "length",
                                                       "message": {"content": "{}"}}]})
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
    with patch("bili_summary.report.httpx.Client", return_value=client), pytest.raises(RuntimeError):
        summarize(*args, base_url="https://remote.invalid/v1", api_key="key", model_id="m")


def test_long_report_is_paginated_at_mobile_font_size(tmp_path):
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
    assert len(images) >= 2
    for image in images:
        with image.open("rb") as file:
            header = file.read(24)
        assert header[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", header[16:])
        assert width == 1080 and 100 < height <= 4000
