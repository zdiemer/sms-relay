"""SMS Gateway for Android (capcom6) transport.

The app speaks the same message API in two places, chosen by
SMS_RELAY_GATEWAY_API:

- ``local`` — the phone's own HTTP listener on :8080 (the app's "Local server"
  mode). SMS_RELAY_GATEWAY_URL is the phone, e.g. ``http://10.0.0.50:8080``,
  and paths are ``/message``. Only works while the handset keeps a socket open,
  which Android's Doze is built to stop.
- ``server`` — an SMSGate server the phone registered with in "Cloud server"
  mode: selfhosted/infra/sms-gate, or the public api.sms-gate.app. The server
  queues the message and wakes the phone with a push, so a sleeping handset
  delays a text rather than failing it. SMS_RELAY_GATEWAY_URL is the
  third-party API root, e.g.
  ``http://sms-gate.infra.svc.cluster.local:3000/api/3rdparty/v1``, and paths
  are ``/messages``. Credentials are the ones the app generated at sign-up.

The value this wrapper adds over a bare POST is that a failure lands in a retry
queue instead of a log line, and that it distinguishes "never going to work"
from "try again in a minute".
"""

from __future__ import annotations

import logging

import httpx

from sms_relay.models import MessageStatus
from sms_relay.providers.base import Provider, ProviderError, SendResult

logger = logging.getLogger(__name__)

API_LOCAL = "local"
API_SERVER = "server"

# The gateway's own vocabulary, mapped onto ours. On a server, Pending means
# "queued, phone not yet awake" — still `sent` from the caller's point of view:
# it has left the relay and is on its way.
_STATE_MAP = {
    "Pending": MessageStatus.SENT,
    "Processed": MessageStatus.SENT,
    "Sent": MessageStatus.SENT,
    "Delivered": MessageStatus.DELIVERED,
    "Failed": MessageStatus.FAILED,
}


class AndroidGatewayProvider(Provider):
    name = "android_gateway"

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: float = 15.0,
        api: str = API_LOCAL,
    ):
        if not base_url:
            raise ValueError("SMS_RELAY_GATEWAY_URL is required for the android_gateway provider")
        if api not in (API_LOCAL, API_SERVER):
            raise ValueError(f"SMS_RELAY_GATEWAY_API must be {API_LOCAL!r} or {API_SERVER!r}, not {api!r}")
        self.api = api
        self._path = "/message" if api == API_LOCAL else "/messages"
        self._base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            auth=(username, password),
            timeout=timeout,
        )

    async def send(self, to_number: str, body: str, message_id: str | None = None) -> SendResult:
        payload: dict = {"textMessage": {"text": body}, "phoneNumbers": [to_number]}
        if self.api == API_SERVER and message_id:
            # The server takes a caller-chosen id (<= 36 chars; ours are UUIDs)
            # and refuses a duplicate with 409. That makes a retry after a lost
            # response safe: the server already holds the message, and texting
            # twice is the failure this prevents.
            payload["id"] = message_id
        try:
            response = await self._client.post(self._path, json=payload)
        except httpx.HTTPError as exc:
            # Network-level: the phone is asleep, off wifi, the IP moved, or the
            # server is restarting. Always worth retrying.
            raise ProviderError(f"gateway unreachable: {exc}") from exc

        if self.api == API_SERVER and message_id and response.status_code == 409:
            logger.info("gateway already holds message %s; treating the retry as sent", message_id)
            return SendResult(provider_message_id=message_id)

        if response.status_code >= 400:
            # 4xx means the gateway understood and refused — retrying sends the
            # identical payload to the identical rejection. 429 is the one
            # exception: it is explicitly a "later" signal. (A server answers
            # 503 when its per-device queue limit is hit; 5xx already retries.)
            permanent = 400 <= response.status_code < 500 and response.status_code != 429
            raise ProviderError(
                f"gateway returned {response.status_code}: {response.text[:200]}",
                permanent=permanent,
            )

        provider_id = None
        try:
            provider_id = (response.json() or {}).get("id")
        except ValueError:
            logger.warning("gateway accepted the message but returned a non-JSON body")

        return SendResult(provider_message_id=provider_id)

    async def fetch_status(self, provider_message_id: str) -> str | None:
        try:
            response = await self._client.get(f"{self._path}/{provider_message_id}")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            state = (response.json() or {}).get("state")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("could not fetch status for %s: %s", provider_message_id, exc)
            return None
        return _STATE_MAP.get(state)

    async def aclose(self) -> None:
        await self._client.aclose()
