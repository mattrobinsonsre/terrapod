# Notifications

Terrapod sends notifications on run lifecycle events via webhooks, Slack, or email. Notifications are workspace-scoped — each workspace can have multiple notification configurations, each with its own destination and trigger set.

![Workspace Notifications](images/workspace-notifications.png)

---

## Notification Types

### Generic Webhook

HTTP POST to a custom URL. Optionally signed with HMAC-SHA512 for payload verification.

- **Required**: `url`
- **Optional**: `token` (used as HMAC-SHA512 signing key)
- **Header**: `X-TFE-Notification-Signature` (hex-encoded HMAC digest, present when token is set)

### Slack

HTTP POST to a Slack incoming webhook URL. No token needed — standard Slack webhooks handle authentication via the URL itself.

The message is a `Run notification for <workspace>` line plus a single attachment, colored by trigger — red for `run:errored`, green for `run:completed`, amber for `run:needs_attention` and `run:drift_detected`, blue otherwise. Inside the attachment, Block Kit carries `Run <id>` linked to the run and the run message, over a context line reading `<status> · triggered by <user> · <time>`. The timestamp renders in each reader's own timezone. A verification notification has no run to link to, so it carries the message alone.

The attachment exists only to carry `color`, which is the one attachment field with no Block Kit equivalent; everything else is Block Kit. The top-level line is not a duplicate of the card — screen readers default to it and do not read interior blocks.

- **Required**: `url` (Slack webhook URL)

### Email

SMTP email delivery to one or more addresses.

- **Required**: `email-addresses` (list of recipient addresses)
- **Requires**: SMTP server configured in platform settings (`notifications.smtp`)

---

## Supported Triggers

| Trigger | Description |
|---|---|
| `run:created` | Run enters pending state |
| `run:planning` | Run transitions to planning |
| `run:needs_attention` | Run requires user action |
| `run:planned` | Run reaches planned state |
| `run:applying` | Run transitions to applying |
| `run:completed` | Run reaches applied (success) state |
| `run:errored` | Run enters errored state |
| `run:drift_detected` | Infrastructure drift detected by a [drift detection](drift-detection.md) run |
| `artifact:refused` | An artifact the run tried to pull was refused admission — a publisher signature that failed verification, or a [content allowlist](supply-chain-verification.md) refusal. **One trigger covers both**: to an operator they are the same event, and splitting them would make a complete subscription two boxes to tick. The payload carries `reason` and `coordinates`. A refusal during a pre-warm has no run and so no workspace to notify; it is logged instead, because fanning one refusal out to every workspace would teach people to mute the channel. |

Each notification configuration selects which triggers it responds to.

---

## Payload Format

Payloads are TFE V2-compatible:

```json
{
  "payload_version": 1,
  "notification_configuration_id": "my-notification",
  "run_url": "https://terrapod.local/workspaces/ws-id/runs/run-id",
  "run_id": "run-uuid",
  "run_message": "",
  "run_created_at": "2025-03-05T12:00:00Z",
  "run_created_by": "user@example.com",
  "workspace_id": "ws-uuid",
  "workspace_name": "my-workspace",
  "organization_name": "default",
  "notifications": [
    {
      "message": "Run applied in workspace my-workspace",
      "trigger": "run:completed",
      "run_status": "applied",
      "run_updated_at": "2025-03-05T12:05:00Z",
      "run_updated_by": ""
    }
  ]
}
```

---

## HMAC Verification

For generic webhooks with a token configured, verify the signature:

```python
import hmac
import hashlib

expected = hmac.new(
    token.encode(),
    request_body_bytes,
    hashlib.sha512
).hexdigest()

assert hmac.compare_digest(
    expected,
    request.headers["X-TFE-Notification-Signature"]
)
```

---

## API

All endpoints use JSON:API format. Requires `admin` permission on the workspace for create, update, delete, and verify. Requires `read` for list and show.

### Create

```
POST /api/v1/workspaces/{id}/notification-configurations
```

```json
{
  "data": {
    "attributes": {
      "name": "slack-alerts",
      "destination-type": "slack",
      "url": "https://hooks.slack.com/services/...",
      "enabled": true,
      "triggers": ["run:completed", "run:errored", "run:drift_detected"]
    }
  }
}
```

### List

```
GET /api/v1/workspaces/{id}/notification-configurations
```

### Show

```
GET /api/v1/notification-configurations/{id}
```

### Update

```
PATCH /api/v1/notification-configurations/{id}
```

### Delete

```
DELETE /api/v1/notification-configurations/{id}
```

### Verify (Send Test)

```
POST /api/v1/notification-configurations/{id}/actions/verify
```

Sends a test notification with a verification payload. Useful for confirming webhook URLs and Slack integration before enabling.

---

## Where a webhook may point

> **Changed in v1.7.0.** Loopback and link-local were delivered to before this
> release. A webhook or [run-task](run-tasks.md) callback pointing at one stops
> being delivered on upgrade — name it in `allowed_hosts` to keep it. Private
> space is unaffected by default. See
> [the runbook](runbooks.md#a-webhook-or-run-task-callback-stopped-being-delivered).

Terrapod refuses to deliver to two address ranges, whatever the URL says:

- **loopback** (127.0.0.0/8, ::1) — the API server's own surfaces
- **link-local** (169.254.0.0/16, fe80::/10) — where cloud instance metadata lives

Neither has a legitimate webhook receiver on it, and the server sits inside your
cluster, so a URL naming one reaches something the person configuring it may not
otherwise be able to. The check resolves the hostname and judges every address it
answers with, so a public-looking name pointing inward is refused too.

**Private addresses are allowed by default.** Delivering to an in-cluster service
or an endpoint on your corporate network is the ordinary case for a self-hosted
platform, and refusing it would break far more than it protected.

Tighten or loosen it in your values:

```yaml
api:
  config:
    outbound_requests:
      # Also refuse RFC1918 and friends. For deployments where authenticated
      # users are not trusted with the server's network position.
      block_private_addresses: false
      # Exempt from every check, including the always-refused ranges above.
      # Exact hostnames, no wildcards.
      allowed_hosts: []
      # Same, by network.
      allowed_cidrs: []
```

**Through an egress proxy, the hostname is not resolved.** When the API pod
sends outbound traffic through a forward proxy (the chart's `proxy.*` values,
which set `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY`), and the webhook's host is
not matched by `NO_PROXY`, Terrapod hands the request to the proxy without
resolving the name itself. The proxy resolves and connects, so it is where
egress policy applies — and on a restricted network the API pod may not be able
to resolve external names at all. What needs no lookup is still checked: a URL
whose host is a literal address (loopback and link-local are still refused,
private space per `block_private_addresses`, `allowed_cidrs` honoured), a
`localhost` name, and `allowed_hosts`. A host that `NO_PROXY` sends direct is
resolved and judged as above.

A refused delivery is recorded like any other failure, and the reason names the
address and which allow-list would permit it — so an endpoint that stops working
after an upgrade tells you what to add rather than failing silently.

The same rules apply to [run task](run-tasks.md) callbacks.


## Delivery Responses

Each notification configuration tracks its last 10 delivery responses:

```json
{
  "status": 200,
  "body": "ok",
  "success": true,
  "delivered_at": "2025-03-05T12:05:00Z"
}
```

These are returned in the `delivery-responses` attribute of the notification configuration response.

---

## Response Attributes

| Attribute | Type | Description |
|---|---|---|
| `name` | string | Display name |
| `destination-type` | string | `generic`, `slack`, or `email` |
| `url` | string | Webhook URL (generic/slack) |
| `enabled` | boolean | Whether notifications are active |
| `has-token` | boolean | Whether an HMAC token is configured (value never exposed) |
| `triggers` | string[] | List of trigger event strings |
| `email-addresses` | string[] | Recipient addresses (email type) |
| `delivery-responses` | object[] | Recent delivery history (max 10) |

---

## Delivery Flow

1. A run state change triggers notification delivery via the distributed scheduler
2. The dispatcher queries enabled notification configurations for the workspace
3. Configurations are filtered by trigger match
4. For each matching configuration, the appropriate delivery provider is called (generic webhook, Slack, or email)
5. Delivery responses are recorded on the configuration

Delivery is asynchronous — it does not block the run state transition. Deduplication (per run + trigger, 60s TTL) prevents duplicate deliveries.

---

## See Also

- [Drift Detection](drift-detection.md) — `run:drift_detected` trigger
- [Run Tasks](run-tasks.md) — pre/post-plan webhook validation
- [API Reference](api-reference.md) — full endpoint documentation
