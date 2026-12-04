# Audit Logging

Terrapod maintains an immutable audit log of all API requests for compliance and operational visibility. Every API call is recorded with the actor, action, resource, status code, and timing.

![Audit Log](images/admin-audit-log.png)

---

## What Gets Logged

All API requests are logged except:

- `/health*` and `/ready*` (health checks and readiness probes)
- `/metrics` (Prometheus metrics endpoint)
- `/api/docs`, `/api/redoc`, `/api/openapi.json` (OpenAPI documentation)

Each audit entry captures:

| Field | Description |
|---|---|
| `timestamp` | Request time (RFC3339 UTC) |
| `actor-email` | Authenticated user's email (empty if unauthenticated) |
| `actor-ip` | Client IP address (IPv4 or IPv6) |
| `actor-type` | `terrapod_user` for normal API/UI/CLI calls; `vcs_user` for PR-comment-driven actions in [apply-then-merge](vcs-workflows.md) |
| `actor-login` | VCS-side display login (e.g. GitHub username) when `actor-type=vcs_user`; empty otherwise |
| `actor-id` | Provider-side immutable user id (e.g. GitHub user id) when `actor-type=vcs_user`; empty otherwise |
| `origin` | How the request entered the system: `api` (default), `terrapod_ui`, `pr_comment`, `system` |
| `action` | HTTP method (GET, POST, PATCH, DELETE), or the comment verb (`plan`, `apply`, `unlock`, `override`) for `actor-type=vcs_user`; `run.override` for the run a `terrapod override` released |
| `resource-type` | Extracted from URL (e.g. `workspaces`, `runs`) |
| `resource-id` | Resource identifier from URL (empty for collection endpoints) |
| `status-code` | HTTP response status code |
| `request-id` | Unique request identifier |
| `duration-ms` | Request execution time in milliseconds |
| `detail` | Additional context (e.g. resource name, action detail) |

Logging is asynchronous — it does not block the API response.

### Dual-actor model

Apply-then-merge workflows delegate authorization to the VCS provider (see [VCS Workflows](vcs-workflows.md#authorization-model-for-apply-then-merge--read-this-carefully)). Comment-driven actions (`terrapod plan`, `terrapod apply`, `terrapod unlock`, `terrapod override`) are recorded with `actor-type=vcs_user` and the **VCS user's login and numeric id**. Only a commenter with push access to the repository can produce one of these rows, except `terrapod override`, which needs no push access: its rows are written only once the commenter is known to be a linked account, and only for workspaces that were overridden or refused. Each run a `terrapod override` releases also gets a `run.override` row (`resource-type` `run`, `origin` `pr_comment`) whose detail names the gates overridden, any refused, the commit, the pull request and the commenter's reason. The reason is recorded on the run as well, and that is what the pull request's status comment reads, so purging this row leaves the attribution on the pull request intact. When that VCS account is [linked](vcs-workflows.md#linking-your-vcs-identity) to a Terrapod user, the row also carries that user's email as `actor-email`, so `filter[actor]` finds it; an unlinked commenter's row has an empty `actor-email`, and the audit row is the authoritative trail of who acted even if that person has no Terrapod account. A command refused for want of a link is recorded with status `401` (an override refused that way writes no row), and a workspace refused for a missing capability with `403`. A command refused because the linked Terrapod user is deactivated or idle is `403` on every affected workspace, with no `actor-email`.

---

## Query API

```
GET /api/v1/admin/audit-log
```

Requires `admin` or `audit` role.

### Filters

All filters are optional and use JSON:API query parameter syntax:

| Parameter | Description |
|---|---|
| `filter[actor]` | Filter by actor email (exact match) |
| `filter[actor-login]` | Filter by VCS login (exact match). A `vcs_user` entry from an unlinked account carries a login and an **empty** `actor-email`, so only this filter reaches it; a linked account's entry also carries the linked user's `actor-email` |
| `filter[resource-type]` | Filter by resource type (exact match) |
| `filter[action]` | Filter by HTTP method (exact match) |
| `filter[since]` | Entries after this timestamp (ISO 8601) |
| `filter[until]` | Entries before this timestamp (ISO 8601) |

### Pagination

| Parameter | Default | Range |
|---|---|---|
| `page[number]` | 1 | 1+ |
| `page[size]` | 20 | 1–100 |

### Example

```bash
# Last 50 POST requests by a specific user
curl "https://terrapod.local/api/v1/admin/audit-log?\
filter[actor]=admin@example.com&\
filter[action]=POST&\
page[size]=50" \
  -H "Authorization: Bearer $TOKEN"
```

```bash
# Everything a VCS identity did, by its provider login
curl "https://terrapod.local/api/v1/admin/audit-log?\
filter[actor-login]=octocat&\
page[size]=50" \
  -H "Authorization: Bearer $TOKEN"
```

The two actor filters are **ANDed**, like every other pair here, so sending both
with the same value matches nothing: an `actor-email` is an address and an
`actor-login` is a VCS login, so no value is both. Pick the one the value belongs to — which is what the audit
log's own **Actor Kind** selector does.

### Response

```json
{
  "data": [
    {
      "id": "uuid",
      "type": "audit-log-entries",
      "attributes": {
        "timestamp": "2026-03-05T14:32:10Z",
        "actor-email": "admin@example.com",
        "actor-ip": "203.0.113.42",
        "action": "POST",
        "resource-type": "workspaces",
        "resource-id": "ws-abc123",
        "status-code": 201,
        "request-id": "req-xyz789",
        "duration-ms": 145,
        "detail": "Created workspace prod-infrastructure"
      }
    }
  ],
  "meta": {
    "pagination": {
      "current-page": 1,
      "page-size": 50,
      "total-count": 156,
      "total-pages": 4
    }
  }
}
```

Results are ordered by timestamp descending (newest first).

---

## Retention

Audit log entries are automatically purged after a configurable retention period. A background task runs daily to delete entries older than the threshold.

| Setting | Default | Description |
|---|---|---|
| `audit.retention_days` | 90 | Days to retain audit log entries |

Helm configuration:

```yaml
api:
  config:
    audit:
      retention_days: 90
```

The retention task uses the distributed scheduler — it runs exactly once per day across all API replicas.

---

## See Also

- [RBAC](rbac.md) — `admin` and `audit` roles
- [API Reference](api-reference.md) — full endpoint documentation
