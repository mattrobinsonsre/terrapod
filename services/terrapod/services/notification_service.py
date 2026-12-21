"""Notification payload building, signing, and delivery providers.

Supports three destination types:
- generic: HTTP POST with optional HMAC-SHA512 signature
- slack: Slack webhook POST (Block Kit inside a colour attachment)
- email: SMTP via aiosmtplib
"""

import hashlib
import hmac
import json
from datetime import UTC
from email.message import EmailMessage

import httpx

from terrapod.api import serialization
from terrapod.config import settings
from terrapod.http_retry import arequest_with_retry
from terrapod.logging_config import get_logger
from terrapod.services.outbound_url_guard import validate_outbound_url

logger = get_logger(__name__)

VALID_TRIGGERS = frozenset(
    {
        "run:created",
        "run:planning",
        "run:needs_attention",
        "run:planned",
        "run:applying",
        "run:completed",
        "run:errored",
        "run:drift_detected",
        # Not a run STATUS: an artifact the run tried to pull was refused
        # admission -- a failed publisher signature, or an allowlist refusal
        # (#2589). It joins the triggers an operator already has wired rather
        # than growing a parallel delivery path, and it is workspace-scoped
        # because the refusal is: the package-cache routes authenticate with a
        # runner token carrying `run_id`.
        "artifact:refused",
    }
)

# Maps run status to trigger event string.
# "planned" requires context (auto_apply, plan_only) so is handled in code.
STATUS_TO_TRIGGER: dict[str, str] = {
    "pending": "run:created",
    "planning": "run:planning",
    "applying": "run:applying",
    "applied": "run:completed",
    "errored": "run:errored",
}


def _rfc3339(dt) -> str:
    # One producer for the FORMAT (#2715): `serialization.rfc3339_or_empty` is the
    # canonical RFC3339-with-Z serializer. This module keeps its own
    # absent-value convention, because that is its wire contract.
    return serialization.rfc3339_or_empty(dt)


def build_run_payload(
    nc_name: str,
    run_id: str,
    run_status: str,
    run_created_at: str,
    workspace_id: str,
    workspace_name: str,
    trigger: str,
    run_message: str = "",
    run_url: str = "",
    run_created_by: str = "",
    run_updated_at: str = "",
) -> dict:
    """Build a TFE V2-compatible notification payload.

    `run_updated_at` defaults to `run_created_at` so a caller that does not
    supply it behaves exactly as before. Supplying it is what makes a
    `run:completed` notification carry the time the run FINISHED rather than the
    time it was created, which on a run that sat queued are not the same (#2923).
    """
    return {
        "payload_version": 1,
        "notification_configuration_id": nc_name,
        "run_url": run_url,
        "run_id": run_id,
        "run_message": run_message,
        "run_created_at": run_created_at,
        "run_created_by": run_created_by,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "organization_name": "default",
        "notifications": [
            {
                "message": f"Run {run_status} in workspace {workspace_name}",
                "trigger": trigger,
                "run_status": run_status,
                # Not `run_created_at` any more (#2923). It was set to the
                # creation time, so `build_slack_payload`'s preference for this
                # key resolved to the creation time and LOOKED like a dead
                # lookup -- the field was populated, just with the wrong value.
                "run_updated_at": run_updated_at or run_created_at,
                # Who caused this status change isn't recorded -- a confirm or a
                # cancel may come from someone other than the creator -- so it
                # stays empty rather than naming the wrong person.
                "run_updated_by": "",
            }
        ],
    }


def run_ui_url(workspace_id: str, run_id: str) -> str:
    """The run's page in the web UI, or "" when no external URL is configured.

    Notifications are read outside Terrapod, so the link has to use the host
    people reach the UI on -- `external_url` -- and nothing else. Without it
    there is no honest link to give, and an empty `run_url` is what a receiver
    already handles (#1706).
    """
    from terrapod.services.run_links import run_url

    # Prefixed ids (`ws-…`, `run-…`) are what this caller has always passed and
    # what existing notifications link to; `run_links.run_url` passes them
    # through rather than normalising, for that reason.
    return run_url(workspace_id, run_id) or ""


def build_verification_payload(nc_name: str) -> dict:
    """Build a verification (test) payload with null fields."""
    return {
        "payload_version": 1,
        "notification_configuration_id": nc_name,
        "run_url": "",
        "run_id": None,
        "run_message": "Verification of notification configuration",
        "run_created_at": None,
        "run_created_by": None,
        "workspace_id": None,
        "workspace_name": None,
        "organization_name": "default",
        "notifications": [
            {
                "message": "Verification of " + nc_name,
                "trigger": "verification",
                "run_status": None,
                "run_updated_at": None,
                "run_updated_by": None,
            }
        ],
    }


def sign_payload(body_bytes: bytes, token: str) -> str:
    """Compute HMAC-SHA512 signature for generic webhooks."""
    return hmac.new(token.encode(), body_bytes, hashlib.sha512).hexdigest()


async def deliver_generic(
    url: str,
    payload: dict,
    token: str | None = None,
    timeout: int = 30,
) -> dict:
    """Deliver to a generic webhook endpoint.

    Returns a delivery response dict with status, body, and success flag.
    """
    body_bytes = json.dumps(payload).encode()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        sig = sign_payload(body_bytes, token)
        headers["X-TFE-Notification-Signature"] = sig

    try:
        # The URL comes from a user, and this server sits inside the cluster
        # (#1541). Checked here rather than at configuration time because this
        # is the moment that matters: a name's address can change after it was
        # saved, and only the request itself is the thing worth stopping. A
        # refusal raises, and the handler below records it as a failed delivery
        # whose reason the operator can read.
        await validate_outbound_url(url)
        async with httpx.AsyncClient(timeout=timeout) as client:
            # Non-idempotent webhook POST: the helper retries ONLY on
            # connection errors where the request never reached the
            # endpoint — never on a read-timeout or 5xx, since re-POSTing a
            # delivered webhook would double-deliver.
            resp = await arequest_with_retry(
                client, "POST", url, content=body_bytes, headers=headers
            )
        return {
            "status": resp.status_code,
            "body": resp.text[:500],
            "success": 200 <= resp.status_code < 300,
        }
    except Exception as e:
        return {"status": 0, "body": str(e)[:500], "success": False}


# Colours for the attachment, keyed by trigger. Anything not listed (created /
# planning / applying / planned) gets the neutral blue.
_SLACK_TRIGGER_COLORS = {
    "run:needs_attention": "#E8A317",
    "run:drift_detected": "#E8A317",
    "run:completed": "#2EB67D",
    "run:errored": "#E01E5A",
}
_SLACK_DEFAULT_COLOR = "#2563EB"


def _slack_escape(text: str) -> str:
    """Escape the three characters Slack reads as markup in mrkdwn text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_slack_payload(payload: dict) -> dict:
    """Render a notification payload as a Slack webhook body.

    One attachment, carrying `color` and nothing else -- it is the only
    attachment field Slack does not list as legacy, and the only one with no
    Block Kit equivalent. The content is Block Kit inside it, which is the
    hybrid Slack's own migration guide recommends for keeping the colour bar.

    The top-level `text` is not a duplicate of the card: screen readers default
    to it and do not read interior blocks.
    """
    notif = payload.get("notifications", [{}])[0]
    message = notif.get("message", "Notification from Terrapod")
    trigger = notif.get("trigger", "")
    run_status = notif.get("run_status") or ""
    workspace_name = payload.get("workspace_name") or ""
    run_id = payload.get("run_id") or ""
    run_url = payload.get("run_url") or ""
    run_message = (payload.get("run_message") or "").strip()
    created_by = payload.get("run_created_by") or ""

    head = f"Run notification for {workspace_name}" if workspace_name else message
    color = _SLACK_TRIGGER_COLORS.get(trigger, _SLACK_DEFAULT_COLOR)

    if not run_id:  # verification / non-run events: no run to link to
        lines = [f"*{_slack_escape(message)}*"]
        if run_message:
            lines.append(_slack_escape(run_message))
        blocks: list[dict] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}}
        ]
        return {"text": head, "attachments": [{"color": color, "blocks": blocks}]}

    run_label = _slack_escape(f"Run {run_id}")
    headline = f"*<{run_url}|{run_label}>*" if run_url else f"*{run_label}*"
    if run_message:
        headline = f"{headline}\n{_slack_escape(run_message)}"
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": headline}}]

    # Status first so the word matching the colour is the one read aloud, then
    # who and when. `<!date^...>` renders in each reader's own timezone and
    # replaces the legacy `ts` field.
    context = [run_status.replace("_", " ").title() if run_status else trigger]
    if created_by:
        context.append(f"triggered by {_slack_escape(created_by)}")
    stamp = _slack_timestamp(notif.get("run_updated_at") or payload.get("run_created_at"))
    if stamp:
        context.append(stamp)
    blocks.append(
        {"type": "context", "elements": [{"type": "mrkdwn", "text": " · ".join(context)}]}
    )

    return {"text": head, "attachments": [{"color": color, "blocks": blocks}]}


def _slack_timestamp(value: str | None) -> str:
    """Render an RFC3339 string as Slack's `<!date^...>` token, or "" if it
    cannot be parsed -- a notification is worth more than its timestamp."""
    if not value:
        return ""
    from datetime import datetime

    try:
        epoch = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return ""
    return f"<!date^{epoch}^{{date_short_pretty}} at {{time}}|{_slack_escape(value)}>"


async def deliver_slack(
    url: str,
    payload: dict,
    timeout: int = 30,
) -> dict:
    """Deliver to a Slack webhook URL as Block Kit in a colour attachment."""
    slack_payload = build_slack_payload(payload)

    try:
        # Also user-supplied (#1541). A "Slack" destination is a URL like any
        # other — nothing verifies it points at Slack — so it gets the same
        # check as the generic one rather than being trusted by its label.
        await validate_outbound_url(url)
        async with httpx.AsyncClient(timeout=timeout) as client:
            # Non-idempotent webhook POST — retried only on connection-not-sent
            # errors, never on read-timeout/5xx (avoids a double Slack post).
            resp = await arequest_with_retry(
                client,
                "POST",
                url,
                content=json.dumps(slack_payload).encode(),
                headers={"Content-Type": "application/json"},
            )
        return {
            "status": resp.status_code,
            "body": resp.text[:500],
            "success": 200 <= resp.status_code < 300,
        }
    except Exception as e:
        return {"status": 0, "body": str(e)[:500], "success": False}


async def deliver_email(
    addresses: list[str],
    payload: dict,
) -> dict:
    """Deliver notification via SMTP email.

    Graceful no-op if SMTP is unconfigured (returns failure response).
    """
    smtp_cfg = settings.notifications.smtp
    if not smtp_cfg.host:
        return {"status": 0, "body": "SMTP not configured", "success": False}

    notif = payload.get("notifications", [{}])[0]
    message_text = notif.get("message", "Notification from Terrapod")
    workspace_name = payload.get("workspace_name", "")
    trigger = notif.get("trigger", "")
    run_id = payload.get("run_id", "")
    run_status = notif.get("run_status", "")

    subject = f"[Terrapod] {message_text}"
    body_lines = [
        message_text,
        "",
        f"Workspace: {workspace_name or 'N/A'}",
        f"Run: {run_id or 'N/A'}",
        f"Status: {run_status or 'N/A'}",
        f"Trigger: {trigger}",
    ]
    # The link and who started the run are what make an alert actionable
    # (#1706); each appears only when known.
    if payload.get("run_created_by"):
        body_lines.append(f"Started by: {payload['run_created_by']}")
    if payload.get("run_url"):
        body_lines.extend(["", f"View the run: {payload['run_url']}"])

    msg = EmailMessage()
    msg["From"] = smtp_cfg.from_address
    msg["To"] = ", ".join(addresses)
    msg["Subject"] = subject
    msg.set_content("\n".join(body_lines))

    try:
        import aiosmtplib

        await aiosmtplib.send(
            msg,
            hostname=smtp_cfg.host,
            port=smtp_cfg.port,
            username=smtp_cfg.username or None,
            password=smtp_cfg.password or None,
            use_tls=smtp_cfg.use_tls,
            timeout=settings.notifications.delivery_timeout_seconds,
        )
        return {"status": 250, "body": "Sent", "success": True}
    except Exception as e:
        return {"status": 0, "body": str(e)[:500], "success": False}


async def deliver_notification(
    destination_type: str,
    url: str,
    token: str | None,
    email_addresses: list[str],
    payload: dict,
) -> dict:
    """Dispatch delivery to the correct provider."""
    timeout = settings.notifications.delivery_timeout_seconds

    if destination_type == "generic":
        return await deliver_generic(url, payload, token=token, timeout=timeout)
    elif destination_type == "slack":
        return await deliver_slack(url, payload, timeout=timeout)
    elif destination_type == "email":
        return await deliver_email(email_addresses, payload)
    else:
        return {
            "status": 0,
            "body": f"Unknown destination type: {destination_type}",
            "success": False,
        }


async def record_delivery_response(
    db,  # type: ignore[no-untyped-def]
    nc_id,  # type: ignore[no-untyped-def]
    response: dict,
    max_responses: int = 10,
) -> None:
    """Append a delivery response to a notification config, capping at max."""
    from datetime import datetime

    from sqlalchemy import select

    from terrapod.db.models import NotificationConfiguration

    result = await db.execute(
        select(NotificationConfiguration).where(NotificationConfiguration.id == nc_id)
    )
    nc = result.scalar_one_or_none()
    if nc is None:
        return

    responses = list(nc.delivery_responses) if nc.delivery_responses else []
    response["delivered_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    responses.append(response)
    # Cap at max
    if len(responses) > max_responses:
        responses = responses[-max_responses:]
    nc.delivery_responses = responses
    await db.flush()
