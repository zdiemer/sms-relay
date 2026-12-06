"""The Android gateway provider in both API flavours: the phone's own listener
(local) and an SMSGate server the phone registered with (server)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from sms_relay.models import MessageStatus
from sms_relay.providers.android_gateway import AndroidGatewayProvider
from sms_relay.providers.base import ProviderError

MSG_ID = "0b6f3f9e-6a43-4c55-9a51-2f1f4b7d8e10"


def make(api: str, handler, base="http://gw/api/3rdparty/v1"):
    provider = AndroidGatewayProvider(base, "user", "secret", api=api)
    provider._client = httpx.AsyncClient(
        base_url=base, auth=("user", "secret"), transport=httpx.MockTransport(handler)
    )
    return provider


def recorder(response: httpx.Response):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return seen, handler


async def test_local_mode_keeps_the_phone_listener_contract():
    seen, handler = recorder(httpx.Response(202, json={"id": "phone-1"}))
    provider = make("local", handler, base="http://phone:8080")
    result = await provider.send("+15555550101", "hi", message_id=MSG_ID)
    assert result.provider_message_id == "phone-1"
    assert seen[0].url.path == "/message"
    # The phone's listener has no idempotency contract; don't send it an id.
    assert b'"id"' not in seen[0].content


async def test_server_mode_posts_to_messages_with_our_id():
    seen, handler = recorder(httpx.Response(202, json={"id": MSG_ID, "state": "Pending"}))
    provider = make("server", handler)
    result = await provider.send("+15555550101", "hi", message_id=MSG_ID)
    assert result.provider_message_id == MSG_ID
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/api/3rdparty/v1/messages"
    body = httpx.Response(200, content=seen[0].content).json()
    assert body == {
        "id": MSG_ID,
        "textMessage": {"text": "hi"},
        "phoneNumbers": ["+15555550101"],
    }
    assert seen[0].headers["authorization"].startswith("Basic ")


async def test_server_duplicate_is_a_successful_retry_not_a_failure():
    """A retry after a lost 202 must not become a permanent failure (or a second
    text): the server already holds the message under our id."""
    _, handler = recorder(httpx.Response(409, text="message already exists"))
    provider = make("server", handler)
    result = await provider.send("+15555550101", "hi", message_id=MSG_ID)
    assert result.provider_message_id == MSG_ID


@pytest.mark.parametrize("code, permanent", [(400, True), (401, True), (429, False), (503, False)])
async def test_server_error_classification(code, permanent):
    _, handler = recorder(httpx.Response(code, text="nope"))
    provider = make("server", handler)
    with pytest.raises(ProviderError) as exc:
        await provider.send("+15555550101", "hi", message_id=MSG_ID)
    assert exc.value.permanent is permanent


async def test_unreachable_server_is_retryable():
    def handler(request):
        raise httpx.ConnectError("refused")

    provider = make("server", handler)
    with pytest.raises(ProviderError) as exc:
        await provider.send("+15555550101", "hi", message_id=MSG_ID)
    assert not exc.value.permanent


@pytest.mark.parametrize("state, expected", [
    ("Pending", MessageStatus.SENT),
    ("Delivered", MessageStatus.DELIVERED),
    ("Failed", MessageStatus.FAILED),
])
async def test_server_status_path_and_mapping(state, expected):
    seen, handler = recorder(httpx.Response(200, json={"id": MSG_ID, "state": state}))
    provider = make("server", handler)
    assert await provider.fetch_status(MSG_ID) == expected
    assert seen[0].url.path == f"/api/3rdparty/v1/messages/{MSG_ID}"


def test_unknown_api_is_rejected_at_startup():
    with pytest.raises(ValueError):
        AndroidGatewayProvider("http://gw", "u", "p", api="cloud")


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(200, json=[{"id": "dev1", "lastSeen": "2026-01-01T00:00:00Z"}]), 200),
    (httpx.Response(200, json=[]), 503),
    (httpx.Response(200, json=[{"id": "dev1", "deletedAt": "2026-01-01T00:00:00Z"}]), 503),
    (httpx.Response(401), 503),
    (httpx.Response(200, text="not json"), 503),
])
def test_server_mode_health_needs_a_registered_device(client, response, expected):
    settings = SimpleNamespace(
        provider="android_gateway", gateway_api="server",
        gateway_url="http://gw/api/3rdparty/v1",
        gateway_user="user", gateway_password="secret",
    )
    request = AsyncMock(return_value=response)
    with patch("sms_relay.routes.health.settings", settings), patch("httpx.AsyncClient") as factory:
        factory.return_value.__aenter__.return_value.get = request
        r = client.get("/api/health/gateway")
    assert r.status_code == expected
    request.assert_awaited_once_with("http://gw/api/3rdparty/v1/devices")
