"""Send an ordered set of report pages in a single Feishu group message."""

import json
from pathlib import Path
from typing import Any

import httpx


class FeishuError(RuntimeError):
    """The workflow can safely retry because this attempt did not send a message."""


class DeliveryUnknown(RuntimeError):
    """Delivery may already have occurred; keep the durable sending record."""


def _post(client: httpx.Client, path: str, operation: str, *, sending: bool = False,
          **kwargs: Any) -> dict:
    uncertain = DeliveryUnknown if sending else FeishuError
    try:
        response = client.post(path, **kwargs)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise FeishuError(f"{operation}: could not connect to Feishu") from None
    except httpx.RequestError:
        raise uncertain(f"{operation}: no complete response from Feishu") from None

    status = response.status_code
    if status >= 500 or status in (408, 409):
        raise uncertain(f"{operation}: HTTP {status}")
    try:
        payload = response.json()
    except (ValueError, UnicodeError):
        payload = None
    code = payload.get("code") if isinstance(payload, dict) else None
    if not response.is_success:
        # 4xx validation/auth responses explicitly reject the request. Redirects and
        # unexpected responses cannot confirm whether a final POST was accepted.
        error = FeishuError if 400 <= status < 500 else uncertain
        suffix = f", Feishu code {code}" if type(code) is int else ""
        raise error(f"{operation}: HTTP {status}{suffix}")
    if type(code) is not int:
        raise uncertain(f"{operation}: malformed Feishu response")
    if code != 0:
        raise FeishuError(f"{operation}: Feishu code {code}")
    return payload


def _required_string(obj: object, field: str, error: type[RuntimeError]) -> str:
    value = obj.get(field) if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise error(f"Feishu response missing {field}")
    return value


class Feishu:
    def __init__(self, app_id: str, app_secret: str, chat_id: str, *,
                 transport: httpx.BaseTransport | None = None):
        if not all(value and value.strip() for value in (app_id, app_secret, chat_id)):
            raise FeishuError("Feishu app ID, app secret and target chat ID are required")
        self._app_id = app_id
        self._app_secret = app_secret
        self._chat_id = chat_id
        self._transport = transport

    def send(self, title: str, images: list[Path], request_id: str) -> str:
        if not images or not title.strip():
            raise FeishuError("A report title and at least one image are required")
        if not request_id.strip() or len(request_id) > 50:
            raise FeishuError("Feishu request ID must be 1 to 50 characters")

        with httpx.Client(base_url="https://open.feishu.cn/open-apis/",
                          transport=self._transport, follow_redirects=False,
                          timeout=httpx.Timeout(45, connect=10)) as client:
            token = _post(client, "auth/v3/tenant_access_token/internal", "Get bot token",
                          json={"app_id": self._app_id, "app_secret": self._app_secret})
            client.headers["Authorization"] = "Bearer " + _required_string(
                token, "tenant_access_token", FeishuError)
            rows = []
            for i, path in enumerate(images, start=1):
                try:
                    with path.open("rb") as stream:
                        upload = _post(client, "im/v1/images", f"Upload page {i}",
                                       data={"image_type": "message"},
                                       files={"image": (f"report-{i}.png", stream, "image/png")})
                except OSError:
                    raise FeishuError(f"Cannot read report image for page {i}") from None
                key = _required_string(upload.get("data"), "image_key", FeishuError)
                rows.append([{"tag": "img", "image_key": key}])

            body = {"receive_id": self._chat_id, "msg_type": "post", "uuid": request_id,
                    "content": json.dumps({"zh_cn": {"title": title, "content": rows}},
                                          ensure_ascii=False)}
            receipt = _post(client, "im/v1/messages", "Send report", sending=True,
                            params={"receive_id_type": "chat_id"}, json=body)
            return _required_string(receipt.get("data"), "message_id", DeliveryUnknown)
