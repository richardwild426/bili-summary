import json

import httpx
import pytest

from bili_summary.feishu import DeliveryUnknown, Feishu, FeishuError


def success(**fields):
    return httpx.Response(200, json={"code": 0, **fields})


def bot(handler):
    return Feishu("demo-app", "demo-secret", "oc_demo", transport=httpx.MockTransport(handler))


def test_sends_exactly_one_bare_image_message_with_first_image_only(tmp_path):
    images = []
    for name in ("first.png", "second.png"):
        path = tmp_path / name
        path.write_bytes(f"synthetic-{name}".encode())
        images.append(path)
    calls = []
    sent = []
    uploads = []

    def handle(req):
        path = req.url.path
        calls.append(path)
        assert req.method == "POST"
        assert req.url.host == "open.feishu.cn"
        if path.endswith("/tenant_access_token/internal"):
            assert req.headers.get("Authorization") is None
            assert json.loads(req.content) == {"app_id": "demo-app", "app_secret": "demo-secret"}
            return success(tenant_access_token="demo-token")
        assert req.headers["Authorization"] == "Bearer demo-token"
        if path.endswith("/images"):
            assert b'name="image_type"' in req.content and b"message" in req.content
            assert f"synthetic-{images[0].name}".encode() in req.content
            assert f"synthetic-{images[1].name}".encode() not in req.content
            uploads.append(path)
            return success(data={"image_key": "img_first"})
        body = json.loads(req.content)
        assert req.url.params["receive_id_type"] == "chat_id"
        assert body["receive_id"] == "oc_demo" and body["msg_type"] == "image"
        assert "title" not in body and "post" != body["msg_type"]
        content = json.loads(body["content"])
        assert set(content) == {"image_key"}
        assert content["image_key"] == "img_first"
        sent.append((body.get("uuid"), content["image_key"]))
        return success(data={"message_id": "om_1"})

    assert bot(handle).send("当期复盘", images, "fixed-uuid") == "om_1"
    assert sent == [("fixed-uuid", "img_first")]
    assert uploads == ["/open-apis/im/v1/images"]
    assert calls == [
        "/open-apis/auth/v3/tenant_access_token/internal", "/open-apis/im/v1/images",
        "/open-apis/im/v1/messages",
    ]


@pytest.mark.parametrize(("response", "expected"), [
    (httpx.ReadTimeout("test-secret-echo"), DeliveryUnknown),
    (httpx.ConnectTimeout("test-secret-echo"), FeishuError),
    (httpx.Response(502, text="test-secret-echo"), DeliveryUnknown),
    (httpx.Response(200, text="test-secret-echo"), DeliveryUnknown),
    (httpx.Response(200, json={"code": False, "msg": "test-secret-echo"}), DeliveryUnknown),
    (success(data={}), DeliveryUnknown),
    (httpx.Response(403, json={"code": 230013, "msg": "test-secret-echo"}), FeishuError),
    (httpx.Response(200, json={"code": 230034, "msg": "test-secret-echo"}), FeishuError),
])
def test_message_errors_preserve_delivery_certainty_without_data_leakage(tmp_path, response, expected):
    path = tmp_path / "page.png"
    path.write_bytes(b"mock")
    def handle(req):
        if req.url.path.endswith("/internal"):
            return success(tenant_access_token="demo-token")
        if req.url.path.endswith("/images"):
            return success(data={"image_key": "img_mock"})
        if isinstance(response, Exception):
            raise response
        return response

    with pytest.raises(expected) as caught:
        bot(handle).send("title", [path], "fixed-uuid")
    assert "test-secret-echo" not in str(caught.value)


def test_upload_failure_does_not_send_message(tmp_path):
    path = tmp_path / "page.png"
    path.write_bytes(b"mock")
    def handle(req):
        if req.url.path.endswith("/internal"):
            return success(tenant_access_token="demo-token")
        assert req.url.path.endswith("/images")
        raise httpx.ReadTimeout("simulated")

    with pytest.raises(FeishuError):
        bot(handle).send("title", [path], "fixed-uuid")


def test_missing_token_does_not_upload(tmp_path):
    def handle(req):
        assert req.url.path.endswith("/internal")
        return success(tenant_access_token="")

    with pytest.raises(FeishuError, match="tenant_access_token"):
        bot(handle).send("title", [tmp_path / "page.png"], "fixed-uuid")
