"""Public POST-only Grafana webhook; its key cannot select recipients/topics."""
import hashlib
import json
import time
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from sms_relay.auth import require_api_key
from sms_relay.config import settings
from sms_relay.db import get_session
from sms_relay.routes.messages import send_message
from sms_relay.schemas import SendRequest

router = APIRouter()

# Grafana raises these in place of a rule when its query returns nothing or
# fails, carrying the rule's title in `rulename` and the rule's annotations.
# Passing the summary through says the rule's condition is true ("Talaria
# PostgreSQL SSD has less than 20% free space") when all anyone knows is that
# its metric went missing: the node behind it was down and the disk was 41%
# full. These say what is actually known.
NO_DATA = {
    "DatasourceNoData": ("Stopped reporting: the check returned no data, so it cannot tell whether "
                         "this is happening. Whatever exports the metric (a node, an exporter, a "
                         "probe) is likely down; check that first.", "Reporting again."),
    "DatasourceError": ("Check failing: its query errored, so it cannot tell whether this is "
                        "happening.", "Check working again."),
}


@router.post("/api/v1/grafana", status_code=202)
async def grafana(request: Request, service: Annotated[str, Depends(require_api_key)],
                  session: Annotated[AsyncSession, Depends(get_session)]):
    if service != "grafana":
        raise HTTPException(403, "Grafana credential required")
    route = settings.notification_routes.get(service)
    if not route:
        raise HTTPException(503, "Grafana notifications not configured")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "payload too large")
    try:
        data = json.loads(body)
        alerts = data["alerts"]
        if not isinstance(alerts, list) or not 1 <= len(alerts) <= 100:
            raise ValueError()
        entries = []
        # Validate the entire webhook before queueing its single notification.
        for alert in alerts:
            if not isinstance(alert, dict) or not isinstance(alert.get("labels"), dict) or not isinstance(alert.get("annotations", {}), dict):
                raise ValueError()
            state = alert["status"]
            if state not in ("firing", "resolved"):
                raise ValueError()
            labels = alert["labels"]
            name = labels["alertname"]
            summary = alert.get("annotations", {}).get("summary", name)
            fingerprint, starts = alert["fingerprint"], alert["startsAt"]
            if not all(isinstance(x, str) and x for x in [name, summary, fingerprint, starts]):
                raise ValueError()
            unknown = NO_DATA.get(name)
            if unknown and isinstance(labels.get("rulename"), str) and labels["rulename"]:
                name = labels["rulename"]
            link = alert.get("generatorURL")
            link = link if isinstance(link, str) and link.startswith("https://") and len(link) <= 512 else None
            started = datetime.fromisoformat(starts.replace("Z", "+00:00"))
            if started.tzinfo is None:
                raise ValueError()
            # Anchor reminders to this incident, not UTC wall-clock buckets.
            reminder = max(0, int((time.time() - started.timestamp()) // 14400)) if state == "firing" else 0
            affected = ", ".join(f"{label}={labels[label]}" for label in
                ["app", "checks", "node", "namespace", "persistentvolumeclaim", "job_name", "cronjob", "service"]
                if labels.get(label))
            if not affected:
                affected = ", ".join(f"{label}={labels[label]}" for label in ["instance", "pod"] if labels.get(label))
            # Recovery summaries must not repeat the stale firing instructions.
            if unknown:
                description = unknown[0] if state == "firing" else unknown[1]
            else:
                description = summary if state == "firing" else "Alert condition cleared."
            headline = "STOPPED REPORTING" if unknown and state == "firing" else state.upper()
            text = f"[{headline}] {name}: {description}"
            if affected:
                text += "\n" + affected
            critical = labels.get("severity") == "critical"
            # Recoveries are silent (2: no sound or vibration; 1: min): the
            # owner chose on 2026-11-02 that a recovery never buzzes, so it
            # is there to read, not to interrupt.
            priority = (4 if state == "firing" else 2) if critical else (3 if state == "firing" else 1)
            if unknown and state == "firing":
                # Not knowing is not the outage itself; whatever went dark
                # pages on its own rule (node not Ready, telemetry missing).
                priority = 3
            title = f"{headline.capitalize()}: {name}"
            entries.append(([fingerprint, starts, state, reminder], text[:1800], priority, title, link))
        entries.sort(key=lambda x: (-x[2], x[0]))
        # The push's headline is its most urgent member; a group says how
        # many more it carries. Tapping opens that member's rule in Grafana.
        title = entries[0][3][:180] + (f" (+{len(entries)-1} more)" if len(entries) > 1 else "")
        # Order-independent, persistent dedup of the whole group. A newly firing
        # or resolved member changes the key; identical webhook retries do not.
        key = hashlib.sha256(json.dumps([x[0] for x in entries]).encode()).hexdigest()
        lines = []
        for _, text, *_ in entries:
            if sum(len(s) + 2 for s in lines) + len(text) > 3800:
                break
            lines.append(text)
        text = "\n\n".join(lines)
        if len(lines) < len(entries):
            text += f"\n\n{len(entries)-len(lines)} additional alerts; see Grafana."
        message = SendRequest(to=route["to"], body=text, notification_priority=max(x[2] for x in entries),
                              notification_title=title, notification_click=entries[0][4],
                              idempotency_key="grafana-group-"+key)
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "invalid Grafana webhook") from None
    await send_message(message, service, session)
    return {"accepted": len(entries), "notifications": 1}
