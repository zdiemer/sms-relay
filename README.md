<div align="center">

<img src="docs/banner.png" alt="sms-relay" width="100%">

[![build](https://img.shields.io/github/actions/workflow/status/zdiemer/sms-relay/build.yml?style=flat-square&label=build)](https://github.com/zdiemer/sms-relay/actions/workflows/build.yml)
![License](https://img.shields.io/github/license/zdiemer/sms-relay?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?style=flat-square&logo=fastapi&logoColor=white)
![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.0-D71F00?style=flat-square&logo=sqlalchemy&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-durable_queue-003B57?style=flat-square&logo=sqlite&logoColor=white)
![k3s](https://img.shields.io/badge/k3s-self--hosted-FFC61C?style=flat-square&logo=k3s&logoColor=black)

</div>

# sms-relay

A self-hosted SMS gateway for the cluster — the thing every other service calls
instead of holding phone credentials of its own. Sends and receives real text
messages through an Android handset running
[SMS Gateway for Android](https://github.com/capcom6/android-sms-gateway),
with the durability layer a bare handset doesn't have.

Runs at `sms-relay.zachd.duckdns.org` in the `infra` namespace.

## Screenshots

Invented traffic on a demo instance
([`docs/capture/serve_demo.py`](docs/capture/serve_demo.py)) running the
built-in `dev` provider, which writes to a directory instead of a handset. No
real number, message body or gateway credential is involved.

<table>
<tr>
<td width="58%"><img src="docs/shots/log.png" alt="The message log viewer"><br>
<sub><b>Log</b> — every message, its status and how many attempts it took. A
caller sees its own outbound plus every inbound, which is the scoping the API
enforces.</sub></td>
<td width="42%"><img src="docs/shots/api.png" alt="The OpenAPI docs"><br>
<sub><b>API</b> — send, fetch, list, and the handset's inbound webhook.</sub></td>
</tr>
</table>

## Why this exists

A handset running an HTTP gateway is a fine SMS transport and a poor SMS API.
It is asleep, off wifi, or between IP addresses more often than you'd like, and
when it is, a naive `POST` just fails. Services that call it directly end up
either dropping messages or each growing their own half of a retry queue.

This puts one durable layer in front of it:

- **Sends survive the handset.** Messages are persisted on arrival and retried
  with exponential backoff (5 attempts by default). A phone that is unreachable
  delays delivery; it doesn't lose it.
- **Every message is on the record**, with status, attempt count and last error.
- **Delivery status** is tracked through to `delivered` using gateway receipts.
- **Idempotency keys** make a caller's own retry safe — replaying a send returns
  the original message instead of texting twice.
- **Rate limiting** (default 30/min) keeps a burst from being silently dropped
  by the handset.
- **Inbound SMS** is received, stored, and fanned out to subscriber services
  over signed webhooks.
- **E.164 normalization** via libphonenumber, so callers can pass whatever
  format they have.
- **Credentials live here only.** Consumers hold an API key, not your phone.

## API

All endpoints except `/api/health`, `/api/health/gateway`, and the inbound webhook need an API key,
either `Authorization: Bearer <key>` or `X-API-Key: <key>`. Keys map to a
service name, and that name is recorded on every message.

### Send

```bash
curl -X POST https://sms-relay.zachd.duckdns.org/api/v1/messages \
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"to": "2025550101", "body": "hello", "idempotency_key": "optional"}'
```

Returns `202` with the queued message(s). `to` accepts a single number or a
list, in any format libphonenumber understands. A repeat POST with the same
`idempotency_key` returns the original message rather than sending twice.

The response is *acceptance*, not delivery — poll `GET /api/v1/messages/{id}`
if you need the outcome. Callers should never block on the handset.

### Read

- `GET /api/v1/messages/{id}` — one message
- `GET /api/v1/messages?direction=&status=&limit=&offset=` — the log

Outbound messages are visible only to the service that sent them; inbound is
visible to every authenticated caller, since it has no single owner.

### Receive

The handset POSTs to `/api/v1/inbound/android-gateway`, signing the raw body
with `SMS_RELAY_WEBHOOK_SECRET` (HMAC-SHA256, `X-Signature`). Each inbound
message is stored, then pushed to every configured subscriber:

```json
{
  "event": "message.received",
  "message": {"id": "...", "from": "+1...", "to": null,
              "body": "...", "received_at": "..."}
}
```

Subscribers are configured in `values.local.yaml`. Each gets its own retry
schedule (6 attempts, backoff to an hour) so one dead consumer doesn't hold up
the others. If a subscriber has a `secret`, its payload is signed the same way
— verify it before trusting the body.

### Status

`GET /api/health` — DB reachability, provider, queue depth. Deliberately open
(the kubelet has no API key) and deliberately *not* a probe of the handset: the
phone being briefly unreachable is what the queue is for, and failing readiness
would restart the pod that owns the queue.

`GET /api/health/gateway` — monitoring-only handset connectivity check. Makes a
bounded authenticated GET to the Android gateway's `/` endpoint (some versions
return 500 on `/health`). Returns 200 when it answers 200, otherwise 503. In
server mode it instead lists the server's devices and returns 200 only when the
server answers and at least one device is registered — a dozing phone is normal
there and is not reported as an outage. Exposes
only `status`, never phone credentials or upstream responses; does not send SMS.
The cluster status page and Alloy use this endpoint. Kubernetes probes continue
using `/api/health`, so a phone outage does not restart or remove the relay.
Connectivity is not proof of carrier delivery; validate receipt separately.

A read-only log viewer is served at `/`, behind Authelia.

## Deploying

Same shape as everything else in the selfhosted repo:

```bash
cp values.local.yaml.example values.local.yaml   # fill in, gitignored
kubectl create namespace infra                   # if it doesn't exist
./build.sh                                       # → registry.zachd.duckdns.org/zdiemer/sms-relay:vN
./upgrade.sh
```

Bump `image.tag` in `values.yaml` and `appVersion` in `Chart.yaml` together
with the code, in one commit. `upgrade.sh` refuses to roll onto a tag that
isn't in the registry — `strategy: Recreate` means a typo would be an outage
rather than a failed rollout.

Bring the pod up with `ingress.enabled: false` first, confirm it's healthy,
then flip the ingress on.

### The handset

The app has two modes, and the provider speaks to either (`provider.gatewayApi`).

**Server mode (preferred).** The phone registers with a private SMSGate server
([`selfhosted/infra/sms-gate`](https://github.com/zdiemer/selfhosted/tree/main/infra/sms-gate))
in the app's "Cloud server" mode. Sends are queued on that server, which wakes
the phone with a push, so a dozing handset delays a text instead of failing it.
Setup lives in that chart's README; on this side:

```yaml
provider:
  gatewayApi: server
  gatewayUrl: http://sms-gate.infra.svc.cluster.local:3000/api/3rdparty/v1
secrets:
  gatewayUser: <username the app generated at sign-up>
  gatewayPassword: <password the app generated at sign-up>
```

Each send carries the relay's message id, which the server deduplicates on, so
a retry after a lost response can't text twice.

**Local mode.** The phone's own HTTP listener, which Android's Doze kills on
cheap handsets — 23 of 32 sends failed `gateway unreachable` in the 30 days
before server mode existed.

1. Install SMS Gateway for Android, enable local server mode, note the IP,
   username and password → `provider.gatewayUrl` / `secrets.gatewayUser` /
   `secrets.gatewayPassword`.
2. Give the phone a DHCP reservation. `gatewayUrl` is an IP; if it moves, sends
   queue and retry rather than fail, but nothing will get through until it's
   corrected.
3. For inbound, register a webhook in the gateway app pointing at
   `https://sms-relay.zachd.duckdns.org/api/v1/inbound/android-gateway` with
   the same secret as `secrets.webhookSecret`.

### Why there are two Ingress objects

The phone can't complete an Authelia login, so the inbound path can't sit
behind forward-auth. Traefik attaches middleware per *router* and has no
per-path exclusion — but separate Ingress objects are separate routers. So
`ingress.yaml` carries the forward-auth middleware and `ingress-webhook.yaml`
serves `/api/v1/inbound` without it. That path is not unauthenticated, it's
*differently* authenticated: the HMAC signature is checked before the handler
runs, and the service refuses inbound entirely if no secret is configured.

This is the only place in the cluster that does this. Don't "simplify" it back
into one Ingress.

## Development

```bash
uv venv .venv && uv pip install --python .venv/bin/python -e './app[dev]'
.venv/bin/python -m pytest app/tests -q
```

Set `SMS_RELAY_PROVIDER=dev` to write messages to files under
`SMS_RELAY_DEV_OUTPUT_DIR` instead of touching a handset — the full
queue/retry/fan-out path still runs. That's how the tests work, including
`test_fanout.py`, which stands up a real HTTP subscriber and asserts the
signature and retry behaviour.

## Notes

- SQLite on a ReadWriteOnce PVC. `replicas: 1` and `strategy: Recreate` are
  load-bearing — never run two writers.
- Numbers are redacted to the last four digits in logs. This service holds
  every message for every consumer, so its logs are a bigger target than any
  one caller's.
- Terminal messages are pruned after `SMS_RELAY_RETENTION_DAYS` (default 90) so
  the database doesn't grow forever on a 1Gi volume.
- There's no STOP/HELP keyword handling or consent tracking. Everything here
  goes to numbers that opted in elsewhere; if this ever sends to strangers,
  that needs to exist first.

## ntfy-first notification routing

`secrets.notificationRoutes` is a JSON map of API caller names to fixed `topic`
and `to` values, optionally constrained by `bodyPattern`. Matching newly queued
messages use ntfy first; other messages retain SMS behavior. Routes are scoped
to the normalized recipient, so one owner's subscription cannot capture other
users' private texts. Talaria has no ntfy route: listing notifications,
verification codes, and administrative messages retain SMS delivery.

The queue records `transport` (`ntfy`, `sms`, or `sms-fallback`) and
`notification_topic`. `published` means ntfy acknowledged a message, not that a
phone displayed it. A failed publish commits the fallback decision before SMS
is attempted; later retries do not go back to ntfy. Existing per-caller
idempotency works across both channels. Existing failed SMS rows are not replayed.

Delivery remains at-least-once: a lost HTTP response or a crash after upstream
acceptance but before the database commit can cause a duplicate. ntfy accepting
a message cannot establish push delivery to a phone. Both channels still depend
on this relay and the home cluster, and SMS requires the Android gateway.

The additive migration retains existing rows and defaults them to SMS. Published
ntfy rows use the normal 90-day terminal-message retention policy.

### Grafana webhook

`POST /api/v1/grafana` accepts only the dedicated `grafana` caller credential,
a bounded Grafana payload, and the configured recipient/topic. Its public
Ingress exposes only that exact path on `notifications.grafanaHost`, with
64 KiB buffering and rate limiting. Other API routes and the UI remain private.
The receiver persists deduplication by alert fingerprint, start time, state,
and a four-hour reminder bucket. Firing and resolved events are distinct.
`secrets.ntfyPassword` and the Grafana API key are held in 1Password.

Cloudflare routing is configured separately; see the selfhosted
`docs/notification-routing.md` handoff.

### Grouped alert notifications

Grafana webhooks queue one message per group, with a stable key independent of
alert order. Changed incident membership or state generates a new notification;
identical retries do not. Reminders use four-hour windows anchored to each
incident. Arr app/check identifiers are included when present. Oversized groups
show an explicit omitted-alert count and direct the reader to Grafana.

`notification_priority` (1–5, default 3) is persisted on messages and forwarded to
ntfy. Warning recoveries use 1, firing warnings 3, critical firing 4, and critical
recovery 3. Mixed groups use the maximum. Existing SQLite databases receive an
additive column with default 3; SMS delivery and fallback selection are unchanged.
