"""AI plan summariser + run-failure analyser (#401, #419).

When enabled via ``ai_summary.enabled``, the API triggers an
asynchronous call after every terminal run transition:
  - ``planned`` → ``kind=plan_summary``: describe changes + rate risk.
  - ``errored`` at any point → ``kind=failure_analysis``: explain why
    the run failed and suggest fixes. Plan-phase errors read the
    plan log; apply-phase errors read the apply log and the prompt
    grows apply-specific guidance (identify the failed resource,
    identify resources that completed before the failure, call out
    partial-state, rank fixes by recovery type). Workspaces flagged
    ``state_diverged`` also surface that in a dedicated prompt block.

The model call goes through the LiteLLM Python library
(``litellm.acompletion``). Terrapod always speaks the OpenAI Chat
Completions request shape; LiteLLM handles the per-provider request
translation, auth, and response normalisation in-process. No gateway
deployment, no second pod.

The model string's prefix selects the provider:

  - ``bedrock/<model-id>`` — AWS Bedrock via boto3. IAM auth via the
    pod's IRSA service account; optional ``sts:AssumeRole`` hop into a
    cross-account role when ``auth.aws_role_arn`` is set. Works for
    Anthropic Claude, Amazon Nova, Mistral, Meta Llama, etc.
  - ``openai/<model-id>`` — OpenAI direct, with ``auth.api_key``.
  - ``anthropic/<model-id>`` — Anthropic direct, with ``auth.api_key``.
  - ``gemini/<model-id>`` — Google AI Studio, with ``auth.api_key``.
  - ``azure/<deployment-name>`` — Azure OpenAI, with ``api_base`` + key.
  - Self-hosted OpenAI-compat (vLLM, deployed LiteLLM proxy, etc.) —
    use ``openai/<model>`` with ``api_base`` pointing at the endpoint.

The model's JSON response is parsed and stored in the
``plan_summaries`` table; an SSE ``plan_summary_ready`` event is
emitted on the per-workspace channel so the UI re-fetches.

Daily token budget (``ai_summary.daily_token_budget``) is tracked in a
Redis counter per UTC day. Once exhausted, further calls are skipped
(``status='skipped'``) without raising — run lifecycle is never
affected by this feature.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import os
import pathlib
import subprocess
import tarfile
import tempfile
import uuid

import litellm
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from terrapod.config import settings
from terrapod.db.models import PlanSummary, PlanSummaryMessage, Run, Workspace, now_utc
from terrapod.db.session import get_db_session
from terrapod.logging_config import get_logger
from terrapod.services.summariser_prompt import render_prompt, tool_for_kind
from terrapod.services.summary_redaction import marked_values, redact_plan_json, redact_text
from terrapod.storage import get_storage
from terrapod.storage.keys import (
    apply_log_key,
    config_version_key,
    cost_estimate_key,
    plan_json_output_key,
    plan_log_key,
)

logger = get_logger(__name__)

# ── LiteLLM noise + resilience ────────────────────────────────────────────────
#
# LiteLLM is chatty by default (an INFO "LiteLLM completion() model=…" line on
# every call) and emits provider-debug banners on errors — pure noise in our
# logs since we wrap every call with our own structured logging. Quiet it.
import logging as _logging  # noqa: E402

litellm.suppress_debug_info = True
_logging.getLogger("LiteLLM").setLevel(_logging.WARNING)

# Bounded retry for the model call. Bedrock (and any provider) occasionally
# fails a connection instantly under concurrency — LiteLLM surfaces these as
# `litellm.Timeout` with ~0s elapsed even though the model isn't slow. Almost
# all calls succeed, so a couple of backed-off retries make the intermittent
# blips self-heal instead of failing the (best-effort) summary and spamming the
# log. LiteLLM retries its own transient classes (Timeout / APIConnectionError /
# RateLimitError / InternalServerError / ServiceUnavailable); a 4xx is final and
# not retried. Matches the "outbound calls use bounded retry" invariant.
_LLM_NUM_RETRIES = 2  # → up to 3 attempts


# --- Input retrieval ---------------------------------------------------------


def _truncate_tail(data: bytes, max_bytes: int) -> str:
    """Return ``data`` decoded as UTF-8 (best-effort), tail-trimmed.

    Logs are tail-relevant — the failure is at the end. We drop the head
    when over budget rather than the tail.
    """
    if max_bytes <= 0 or len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    trimmed = data[-max_bytes:]
    return f"[... {len(data) - max_bytes} bytes truncated from head ...]\n" + trimmed.decode(
        "utf-8", errors="replace"
    )


# Top-level plan keys that carry no information the risk rating needs; dropped
# first when a plan is over budget (configuration is large and is background
# only — the grounding rule forbids rating from it anyway).
_PLAN_BACKGROUND_KEYS = ("configuration", "planned_values", "prior_state", "relevant_attributes")
_PLAN_CHANGE_ARRAYS = ("resource_changes", "resource_drift", "drift_observed_no_apply_action")


#: Appended to a reduced plan so the model can tell that what it received is
#: partial. It must say so even when nothing was dropped outright: a change
#: reduced to address+actions looks complete, and an offending value in
#: ``change.after`` — an open CIDR, a public ACL — is simply absent. Without
#: this the model reports confidently on a plan it never saw in full.
_PLAN_REDUCTION_NOTE = (
    "plan too large to show in full; changes are shown in priority order (all "
    "destroys, then creates, then updates, then a sample of the rest). An entry "
    "shown as address+type+name+actions ONLY has had its attribute detail "
    "withheld: _reduced_changes counts those, and _omitted_changes counts any "
    "not shown at all. A reduced or omitted change has NOT been read — do not "
    "state that it is safe, and say which parts of the plan you could not see."
)

#: Why a mandatory gate refuses a reduced plan. Names all three ways out,
#: because an operator who hits this needs the remedy and not a diagnosis.
INCOMPLETE_EVIDENCE_ERROR = (
    "The plan exceeded ai_summary.plan_json_max_bytes, so the gate was shown a "
    "reduced plan: at least one change reached the model as address and actions "
    "only, or not at all. A gate cannot rule on evidence it was not shown, so "
    "this run is treated as un-ruled. Review the plan and override if it is "
    "acceptable, raise ai_summary.plan_json_max_bytes, or set the gate to "
    "advisory."
)


def _plan_evidence_withheld(primary: str) -> bool:
    """True when ``_fit_plan_json`` had to reduce or omit changes.

    Read off the fitted document rather than returned from the fitter, so the
    fitter's signature stays as it is. A substring match and not a parse: this
    runs on a document up to ``plan_json_max_bytes``, and a full ``json.loads``
    to recover two integers would be sync work in an async handler for nothing
    (AGENTS.md rule 13). Both keys are written by ``_fit_plan_json`` itself, so
    a false positive needs a plan whose own text spells one of them — and it
    would fail CLOSED, holding a mandatory gate rather than passing it.
    """
    return '"_reduced_changes":' in primary or '"_omitted_changes":' in primary


def _change_skeleton(rc: dict) -> dict:
    """address + type + name + change.actions only — the bare risk signal that
    preserves a change's existence and action when its full body won't fit."""
    ch = rc.get("change") if isinstance(rc.get("change"), dict) else {}
    return {
        "address": rc.get("address"),
        "type": rc.get("type"),
        "name": rc.get("name"),
        "change": {"actions": ch.get("actions")},
    }


def _fit_plan_json(data: bytes, max_bytes: int) -> str:
    """Fit cleaned plan JSON within ``max_bytes`` by LOGICAL priority, never
    hiding a destroy.

    The old code head-truncated the bytes, silently dropping the tail of
    ``resource_changes`` — so a destroy near the end of a large plan was
    invisible and the model summarised a plan it only half-read. Instead we keep
    the most consequential changes in FULL and sample the routine ones, in this
    order:

        1. every destroy (delete / replace) — full detail (which resource, what
           data) is exactly what matters most;
        2. every create — full;
        3. every update — full;
        4. a bounded sample of anything else (reads / observed drift).

    A tier is upgraded to full detail only once the tier above it is complete,
    so a destroy too large to fit is never traded for the smaller creates behind
    it. Entries that are not upgraded are kept as address+actions skeletons, so
    their existence is never lost; only when even skeletons don't fit are the
    lowest-priority changes summarised as a count in ``_omitted_changes``.
    Destroys are processed first, so they are the last thing ever reduced — a
    destroy is effectively never hidden.

    Whatever was withheld, the result says so: ``_note`` plus
    ``_reduced_changes`` (present but shown as address+actions) and
    ``_omitted_changes`` (not shown at all). This matters most in the case that
    drops nothing — every change present, all of them skeletons — because that
    reads as a complete plan while every attribute value is absent.
    """
    if max_bytes <= 0 or len(data) <= max_bytes:
        return data.decode("utf-8", errors="replace")
    try:
        plan = json.loads(data)
    except (json.JSONDecodeError, ValueError):
        return data[:max_bytes].decode("utf-8", errors="replace") + "\n[... truncated ...]"
    if not isinstance(plan, dict):
        return data[:max_bytes].decode("utf-8", errors="replace") + "\n[... truncated ...]"

    def _size(obj: object) -> int:
        return len(json.dumps(obj, separators=(",", ":")).encode("utf-8"))

    # 1) drop background blocks the risk rating never needs.
    for k in _PLAN_BACKGROUND_KEYS:
        plan.pop(k, None)
    # 2) drop the verbose computed-attribute map (not a sensitive marker).
    for ck in _PLAN_CHANGE_ARRAYS:
        for rc in plan.get(ck) or []:
            ch = rc.get("change") if isinstance(rc, dict) else None
            if isinstance(ch, dict):
                ch.pop("after_unknown", None)
    if _size(plan) <= max_bytes:
        return json.dumps(plan, separators=(",", ":"))

    # 3) priority reduction of resource_changes (the large array; drift arrays
    # are small and kept intact).
    rcs = [r for r in (plan.get("resource_changes") or []) if isinstance(r, dict)]

    def _acts(rc: dict) -> list:
        return (rc.get("change") or {}).get("actions") or []

    destroys = [r for r in rcs if "delete" in _acts(r)]
    creates = [r for r in rcs if _acts(r) == ["create"]]
    updates = [r for r in rcs if "update" in _acts(r) and "delete" not in _acts(r)]
    seen = {id(r) for r in destroys + creates + updates}
    other = [r for r in rcs if id(r) not in seen]
    real = destroys + creates + updates  # every real change, in priority order

    # Headroom for the _note / _omitted_changes / _reduced_changes appended
    # below. Derived from the note rather than a magic number: the note is the
    # thing that must always fit, and a note edit must not silently push the
    # result over the cap it exists to respect.
    reserve = len(_PLAN_REDUCTION_NOTE) + 200
    omitted: dict[str, int] = {}
    # How many changes are PRESENT but reduced to address+actions. Tracked
    # separately from `omitted` (not shown at all) because both are reasons the
    # model must not claim to have read the plan.
    reduced = 0

    # Pass A: list EVERY real change as a skeleton first, so its existence and
    # action are guaranteed present (a destroy is never hidden).
    skeletons = [_change_skeleton(r) for r in real]
    plan["resource_changes"] = skeletons
    base = _size(plan)

    if base + reserve <= max_bytes:
        used = base
        # Pass B: upgrade skeletons to FULL detail TIER BY TIER — destroys
        # first, then creates, then updates — and move to the next tier only
        # once the current one is entirely upgraded.
        #
        # Greedily walking the flat priority-ordered list is not the same thing.
        # A destroy whose body is too big to fit is skipped, and then the
        # smaller creates behind it fit and spend the budget — so the plan the
        # model reads has full attributes for every create and address+actions
        # for a destroy, which is the inversion the priority order exists to
        # prevent. Stopping instead reserves what remains for the tier that
        # could not be completed, and the note below says the detail is missing.
        upgraded: set[int] = set()
        i = 0
        for tier in (destroys, creates, updates):
            tier_intact = True
            for rc in tier:
                delta = max(_size(rc) - _size(skeletons[i]), 0)
                if used + delta <= max_bytes - reserve:
                    plan["resource_changes"][i] = rc
                    used += delta
                    upgraded.add(i)
                else:
                    tier_intact = False
                i += 1
            if not tier_intact:
                break
        reduced += sum(
            1
            for j, rc in enumerate(real)
            # A skeleton identical to the full entry withheld nothing, so it is
            # not a reduction and must not be announced as one.
            if j not in upgraded and skeletons[j] != rc
        )
        # Pass C: a bounded sample of the lowest-priority changes (reads /
        # observed drift); count the rest.
        sample_budget = 25
        for rc in other:
            sk = _change_skeleton(rc)
            sz = _size(sk) + 1
            if sample_budget > 0 and used + sz + reserve <= max_bytes:
                plan["resource_changes"].append(sk)
                used += sz
                sample_budget -= 1
                if sk != rc:
                    reduced += 1
            else:
                key = ",".join(_acts(rc)) or "other"
                omitted[key] = omitted.get(key, 0) + 1
    else:
        # Pathological: even bare skeletons of the real changes overflow. Keep
        # them in priority order (destroys first) until the budget is spent and
        # count the rest — so any dropped destroy is at least counted, never
        # silently lost.
        plan["resource_changes"] = []
        used = _size(plan)
        for rc in real:
            sk = _change_skeleton(rc)
            sz = _size(sk) + 1
            if used + sz + reserve <= max_bytes:
                plan["resource_changes"].append(sk)
                used += sz
                if sk != rc:
                    reduced += 1
            else:
                key = ",".join(_acts(rc)) or "other"
                omitted[key] = omitted.get(key, 0) + 1
        for rc in other:
            key = ",".join(_acts(rc)) or "other"
            omitted[key] = omitted.get(key, 0) + 1

    if omitted:
        plan["_omitted_changes"] = omitted
    if reduced:
        plan["_reduced_changes"] = reduced
    # Marked whenever ANYTHING was withheld, not only when a change was dropped
    # outright. A plan where every change is present but skeletonised used to
    # carry no marker at all, so the model could not tell it was reading
    # address+actions rather than attributes.
    if omitted or reduced:
        plan["_note"] = _PLAN_REDUCTION_NOTE
    return json.dumps(plan, separators=(",", ":"))


def _extract_tf_sources(tarball: bytes, max_bytes: int) -> str:
    """Read .tf files from a config-version tarball, concatenated.

    Files are read in tar order until the byte cap is hit. Each file is
    prefixed with a header so the model can attribute snippets to paths.
    Defends against zip-bombs by bailing as soon as the cap is reached.
    """
    if max_bytes <= 0:
        return ""

    buf = io.StringIO()
    written = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or not member.name.endswith(".tf"):
                    continue
                if member.size > max_bytes - written:
                    break
                fobj = tar.extractfile(member)
                if fobj is None:
                    continue
                content = fobj.read().decode("utf-8", errors="replace")
                header = f"\n# === {member.name} ===\n"
                buf.write(header)
                buf.write(content)
                written += len(header) + len(content)
                if written >= max_bytes:
                    break
    except tarfile.TarError as e:
        logger.warning("Failed to read CV tarball for AI context", error=str(e))
        return ""
    return buf.getvalue()


def _clean_plan_json_bytes(raw: bytes) -> bytes:
    """Strip definitionally-uninformative noise from terraform plan JSON.

    The model was observed confabulating "upgrade" narratives from
    `before` / `after` snapshot fields on no-op resources. The fix is
    twofold: prompt the model to trust `change.actions` (done in the
    skill prompt), and remove the snapshot noise so it physically
    cannot be hallucinated.

    Drops:
      • resource_changes entries where every action is in
        {no-op, read} AND change.importing is unset
      • output_changes entries with actions == ["no-op"]
      • the top-level "prior_state" key (full pre-refresh state
        snapshot, redundant with resource_changes.before)

    Partitions resource_drift into two top-level keys:
      • resource_drift — entries whose address ALSO has a real
        resource_changes entry. These are drift the apply IS
        reverting; the model treats them as elevated risk.
      • drift_observed_no_apply_action — entries whose address has
        no corresponding resource_changes (terraform refreshed and
        reconciled, apply does nothing). The change.actions array
        is rewritten to ["drift_observed"] so the model cannot
        pattern-match destroy/update framing onto them — that
        conflation produced false destroy summaries in practice.

    Preserves:
      • read-only entries when paired with import (rare but valid)

    On any structural anomaly (non-dict plan, malformed entries) returns
    the input unchanged. Cleaner is best-effort: never fail the call.
    """
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(plan, dict):
        return raw

    plan.pop("prior_state", None)

    rcs = plan.get("resource_changes")
    if isinstance(rcs, list):
        kept_rcs = [r for r in rcs if _resource_change_is_informative(r)]
        plan["resource_changes"] = kept_rcs

    _partition_resource_drift(plan)

    ocs = plan.get("output_changes")
    if isinstance(ocs, dict):
        plan["output_changes"] = {
            k: v
            for k, v in ocs.items()
            if not (isinstance(v, dict) and v.get("actions") == ["no-op"])
        }

    return json.dumps(plan, separators=(",", ":")).encode("utf-8")


def _partition_resource_drift(plan: dict[str, object]) -> None:
    """Split `resource_drift` based on whether each address has a real change.

    Mutates `plan` in place. See `_clean_plan_json_bytes` for the
    rationale. Must be called AFTER `resource_changes` no-ops have been
    pruned so the address lookup is over the informative set only.
    """
    drift = plan.get("resource_drift")
    if not isinstance(drift, list) or not drift:
        return

    rcs = plan.get("resource_changes")
    rc_addresses: set[object] = set()
    if isinstance(rcs, list):
        for r in rcs:
            if isinstance(r, dict):
                addr = r.get("address")
                if addr is not None:
                    rc_addresses.add(addr)

    reverted: list[object] = []
    observed: list[object] = []
    for d in drift:
        if not isinstance(d, dict):
            reverted.append(d)
            continue
        addr = d.get("address")
        if addr in rc_addresses:
            reverted.append(d)
            continue
        observed.append(_neutralize_drift_actions(d))

    plan["resource_drift"] = reverted
    if observed:
        plan["drift_observed_no_apply_action"] = observed


def _neutralize_drift_actions(entry: dict[str, object]) -> dict[str, object]:
    """Replace ["delete"]/["update"] action labels with ["drift_observed"].

    The replacement is intentionally non-standard — the model treats
    `create`/`update`/`delete` as planned actions, so any of those
    appearing on a drift entry is a fertile source of misreads. A
    label the model has never seen before forces it to consult the
    prompt's drift-handling section instead of pattern-matching.
    """
    out = dict(entry)
    change = out.get("change")
    if isinstance(change, dict):
        new_change = dict(change)
        new_change["actions"] = ["drift_observed"]
        out["change"] = new_change
    return out


def _resource_change_is_informative(r: object) -> bool:
    """Return True when this resource_change should reach the model."""
    if not isinstance(r, dict):
        return True
    change = r.get("change")
    if not isinstance(change, dict):
        return True
    if change.get("importing") is not None:
        return True
    actions = change.get("actions")
    if not isinstance(actions, list) or not actions:
        return True
    return any(a not in ("no-op", "read") for a in actions)


def _extract_tf_files_to_dir(tarball: bytes, target: pathlib.Path) -> int:
    """Extract *.tf / *.tfvars files from a config-version tarball.

    Returns the number of files written. Defends against zip-slip via
    member-name normalisation; skips entries whose path escapes target.
    """
    written = 0
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            if not (member.name.endswith(".tf") or member.name.endswith(".tfvars")):
                continue
            safe = pathlib.PurePosixPath(member.name).as_posix()
            if safe.startswith("/") or ".." in safe.split("/"):
                continue
            fobj = tar.extractfile(member)
            if fobj is None:
                continue
            dest = target / safe
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(fobj.read())
            written += 1
    return written


def _build_code_diff(prev_tarball: bytes | None, cur_tarball: bytes, max_bytes: int) -> str:
    """Return a unified diff of *.tf / *.tfvars between two CV tarballs.

    Returns "" when:
      • max_bytes is 0 (feature disabled)
      • prev_tarball is None (first run for this workspace, or the
        previous CV's tarball has been GC'd by artifact retention)
      • either tarball is unreadable
      • the two trees contain no .tf / .tfvars files
      • the trees are identical (empty diff)
      • git is missing or times out

    Uses `git diff --no-index` against two temp directories. Falls back
    silently on any failure: CODE_DIFF is best-effort context, never
    blocks the summariser.
    """
    if max_bytes <= 0 or prev_tarball is None:
        return ""

    # Land the extraction on the CSP-attached PVC when configured (matches
    # cv_diff_service / vcs_archive_cache / provider_cache_service). Only .tf
    # /.tfvars text is extracted here, so the small-file exemption applies and
    # /tmp is acceptable too — but the PVC keeps an unexpectedly large .tf off
    # the RAM-backed tmpfs.
    configured = settings.vcs.tmpdir
    diff_dir = configured if configured and os.path.isdir(configured) else None
    with tempfile.TemporaryDirectory(prefix="tp-aisum-diff-", dir=diff_dir) as tmp:
        tmp_root = pathlib.Path(tmp)
        prev_dir = tmp_root / "previous"
        cur_dir = tmp_root / "current"
        prev_dir.mkdir()
        cur_dir.mkdir()
        try:
            prev_n = _extract_tf_files_to_dir(prev_tarball, prev_dir)
            cur_n = _extract_tf_files_to_dir(cur_tarball, cur_dir)
        except tarfile.TarError as e:
            logger.debug("CODE_DIFF: tarball extract failed", error=str(e))
            return ""

        if prev_n == 0 and cur_n == 0:
            return ""

        try:
            proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
                [
                    "git",
                    "diff",
                    "--no-index",
                    "--unified=3",
                    "--no-color",
                    "--",
                    "previous",
                    "current",
                ],
                cwd=tmp_root,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
            logger.debug("CODE_DIFF: git diff failed", error=str(e))
            return ""

        # git diff --no-index exits 1 when there's a diff, 0 when there
        # isn't — both are success for us. Anything else (e.g. 128 from
        # git missing) is a real failure.
        if proc.returncode not in (0, 1):
            logger.debug(
                "CODE_DIFF: git diff returned unexpected exit code",
                returncode=proc.returncode,
                stderr=proc.stderr[:200],
            )
            return ""

        diff = proc.stdout
        if not diff.strip():
            return ""

        if len(diff) > max_bytes:
            diff = (
                diff[:max_bytes] + f"\n[... {len(diff) - max_bytes} bytes truncated from tail ...]"
            )
        return diff


async def _find_previously_applied_cv_id(
    db: AsyncSession, workspace_id: uuid.UUID, current_run_id: uuid.UUID
) -> uuid.UUID | None:
    """Return the configuration_version_id of the most recently *applied*
    Run on the workspace, excluding ``current_run_id``.

    None when no prior applied run exists (first run, or all prior
    runs were plan-only / errored / discarded). The summariser falls
    back to no CODE_DIFF in that case.
    """
    stmt = (
        select(Run.configuration_version_id)
        .where(
            Run.workspace_id == workspace_id,
            Run.status == "applied",
            Run.id != current_run_id,
            Run.configuration_version_id.is_not(None),
        )
        .order_by(Run.updated_at.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _load_scan_findings(db: AsyncSession, run: Run) -> str:
    """Best-effort compact JSON of the run's deterministic security scan.

    Ground truth for the plan summary's security dimension. Returns "" when
    scanning is off / no result is persisted yet (grounding is additive, so an
    empty string simply omits the SECURITY_FINDINGS section — see the prompt).
    """
    try:
        from terrapod.services import security_scan_service

        scan = await security_scan_service.get_run_scan(db, run.id)
        if scan is None:
            return ""
        findings = [
            {
                "engine": f.get("engine"),
                "rule_id": f.get("rule_id"),
                "severity": f.get("severity"),
                "title": f.get("title"),
                "resource": f.get("resource"),
            }
            for f in (scan.findings or [])[:100]
        ]
        payload = {
            "engine": scan.engine,
            "enforcement": scan.enforcement_level,
            "threshold": scan.severity_threshold,
            "outcome": scan.outcome,
            "summary": scan.summary or {},
            "findings": findings,
        }
        return json.dumps(payload, default=str)
    except Exception as exc:  # best-effort; never break the summary
        logger.debug("scan-findings load failed (non-fatal)", error=str(exc))
        return ""


async def _load_cost_estimate(run: Run) -> str:
    """Best-effort compact JSON of the run's deterministic cost estimate.

    Ground truth for the plan summary's cost dimension. Returns "" when no
    estimate exists (feature off / not uploaded), omitting COST_ESTIMATE.
    """
    if not getattr(run, "has_cost_estimate", False):
        return ""
    try:
        storage = get_storage()
        key = cost_estimate_key(str(run.workspace_id), str(run.id))
        raw = await storage.get(key)
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        payload = {
            "currency": data.get("currency"),
            "total": data.get("total"),
            "diff": data.get("diff"),
            "resources": [
                {"address": r.get("address"), "type": r.get("type"), "monthly": r.get("monthly")}
                for r in (data.get("resources") or [])[:200]
            ],
            "unpriced": [
                {"address": u.get("address"), "type": u.get("type")}
                for u in (data.get("unpriced") or [])[:200]
            ],
        }
        return json.dumps(payload, default=str)
    except Exception as exc:  # best-effort
        logger.debug("cost-estimate load failed (non-fatal)", error=str(exc))
        return ""


async def _gather_inputs(
    db: AsyncSession, run: Run, kind: str, ws: Workspace | None = None
) -> tuple[str, str, str, str, str]:
    """Return ``(primary_input, primary_label, primary_lang, code_context, code_diff)``.

    primary_input is the (cleaned) plan JSON for ``plan_summary`` or
    the plan log for ``failure_analysis``. code_context is the
    concatenated current .tf source. code_diff is a unified diff of
    *.tf / *.tfvars between this run's CV and the previously-applied
    CV (when both tarballs are available).

    **Every one of the five is redacted before it is returned**
    (GHSA-5mpc-79pv-6mq7). This is the only function that assembles what
    leaves the deployment for the model, so it is the only place the
    redaction can be applied once and cover all of them — the finding was
    that plan JSON leaked, but the logs, the .tf source and the .tfvars
    diff carry the same values. See services/summary_redaction.py.
    """
    storage = get_storage()
    cfg = settings.ai_summary
    plan_secrets: list[str] = []

    if kind == "plan_summary":
        key = plan_json_output_key(str(run.workspace_id), str(run.id))
        # A Pulumi preview uploads its digest to the same key, so this path is
        # already reached for Pulumi runs — it just called the document a
        # Terraform plan (#1569). The label is what the prompt shows the model,
        # so getting it wrong asks for a reading of a format the document is
        # not in, and invites Terraform vocabulary for Pulumi work.
        # The workspace comes from the caller, which already has it — a second
        # `db.get` here would be a round-trip for a field the caller is holding.
        engine = getattr(ws, "engine", "") or ""
        is_pulumi = isinstance(engine, str) and engine.strip().lower() == "pulumi"
        primary_label = "PULUMI_PREVIEW" if is_pulumi else "PLAN_JSON"
        primary_lang = "json"
        try:
            raw = await storage.get(key)
        except Exception as e:
            logger.warning(
                "plan JSON not available for summariser", run_id=str(run.id), error=str(e)
            )
            return "", primary_label, primary_lang, "", ""
        if is_pulumi:
            # None of the Terraform passes below apply. `_clean_plan_json_bytes`
            # strips `prior_state` and no-op changes, `marked_values` reads
            # `sensitive_values`, and `redact_plan_json` walks change blocks —
            # a preview digest has none of those keys, so each would be a
            # no-op searching for a shape that is not there.
            #
            # Secrets are already gone: Pulumi's engine replaces a marked
            # property with the literal `[secret]` before it writes the event
            # log this digest is built from, unless `--show-secrets` is passed,
            # which a preview never gets. That is the engine's redaction rather
            # than Terrapod's, and `docs/pulumi.md` records the consequence.
            #
            # Set and fall through, never an early return: the tail of this
            # function gathers the code context and diff and then redacts all
            # five against the workspace's own sensitive variable values
            # (GHSA-5mpc-79pv-6mq7). Returning here would skip that for a
            # Pulumi run — the one thing this function exists to guarantee.
            primary = await asyncio.to_thread(_fit_plan_json, raw, cfg.plan_json_max_bytes)
        else:
            # Clean BEFORE truncation so the head-truncate budget is spent
            # on actual changes, not no-op snapshot noise.
            cleaned = await asyncio.to_thread(_clean_plan_json_bytes, raw)
            # Collect the marked values BEFORE redacting them, or every one
            # comes back as the placeholder and the derived-value pass below
            # matches nothing. Ordering, not an optimisation.
            plan_secrets = await asyncio.to_thread(marked_values, cleaned)
            # Redact BEFORE truncating, so the budget is not spent carrying
            # secrets that are about to be replaced anyway -- and so a secret
            # can never survive by sitting past the truncation point in a
            # payload that is later re-fitted.
            cleaned = await asyncio.to_thread(redact_plan_json, cleaned)
            primary = await asyncio.to_thread(_fit_plan_json, cleaned, cfg.plan_json_max_bytes)
    else:
        # failure_analysis. Choose log key by phase: apply-phase errors
        # carry their detail in the apply log (#419). Plan-phase errors
        # use the plan log as before. apply_started_at is the
        # discriminator: set as soon as the apply phase begins, never
        # unset.
        if run.apply_started_at is not None:
            key = apply_log_key(str(run.workspace_id), str(run.id))
            primary_label = "APPLY_LOG"
        else:
            key = plan_log_key(str(run.workspace_id), str(run.id))
            primary_label = "PLAN_LOG"
        primary_lang = "text"
        try:
            raw = await storage.get(key)
        except Exception as e:
            logger.warning(
                "log not available for failure_analysis",
                run_id=str(run.id),
                label=primary_label,
                error=str(e),
            )
            return "", primary_label, primary_lang, "", ""
        primary = _truncate_tail(raw, cfg.plan_json_max_bytes)

    cur_tarball: bytes | None = None
    code_context = ""
    if (
        cfg.code_context_max_bytes > 0 or cfg.code_diff_max_bytes > 0
    ) and run.configuration_version_id:
        cv_key = config_version_key(str(run.workspace_id), str(run.configuration_version_id))
        try:
            cur_tarball = await storage.get(cv_key)
        except Exception as e:
            logger.debug("Current CV tarball not available", error=str(e))
            cur_tarball = None
        if cur_tarball is not None and cfg.code_context_max_bytes > 0:
            try:
                code_context = await asyncio.to_thread(
                    _extract_tf_sources, cur_tarball, cfg.code_context_max_bytes
                )
            except Exception as e:
                logger.debug("Failed to extract code_context", error=str(e))

    code_diff = ""
    if cfg.code_diff_max_bytes > 0 and cur_tarball is not None:
        prev_cv_id = await _find_previously_applied_cv_id(db, run.workspace_id, run.id)
        if prev_cv_id is not None:
            prev_key = config_version_key(str(run.workspace_id), str(prev_cv_id))
            try:
                prev_tarball = await storage.get(prev_key)
            except Exception as e:
                logger.debug("Previous CV tarball not available (likely GC'd)", error=str(e))
                prev_tarball = None
            if prev_tarball is not None:
                try:
                    code_diff = await asyncio.to_thread(
                        _build_code_diff, prev_tarball, cur_tarball, cfg.code_diff_max_bytes
                    )
                except Exception as e:
                    logger.debug("Failed to build code_diff", error=str(e))

    # The logs and the source are unstructured, so there are no markers to
    # read -- only the values themselves, taken from the workspace's own
    # variables. Structural redaction above already covered the plan JSON;
    # this runs over all five anyway, because a sensitive variable's value
    # can appear in a plan JSON field the provider never marked.
    # Values the plan itself marks sensitive, matched anywhere they appear --
    # including positions no marker points at, which is where a copy of a
    # secret ends up (see summary_redaction.marked_values). Joined with the
    # workspace's own sensitive variable values, which cover the reverse case:
    # a secret that reaches a log or a .tfvars file without ever being marked.
    literals = list(await _sensitive_literals(db, run)) + plan_secrets
    if literals:
        primary = redact_text(primary, literals)
        code_context = redact_text(code_context, literals)
        code_diff = redact_text(code_diff, literals)

    return primary, primary_label, primary_lang, code_context, code_diff


async def _sensitive_literals(db: AsyncSession, run: Run) -> list[str]:
    """The workspace's sensitive variable values, for literal redaction.

    Best-effort: a resolution failure must not stop a summary being produced,
    because the structural pass has already handled the plan JSON and this is a
    backstop over it. It is logged rather than swallowed silently, so a
    deployment where this never works does not look identical to one where
    there are simply no sensitive variables.
    """
    try:
        from terrapod.services import variable_service
        from terrapod.services.variable_service import resolve_variables

        # Deliberately PHASE-BLIND (#2189). This builds the list of literals
        # to scrub from the model prompt, so it wants every sensitive value
        # that could appear -- including an apply-only one, which must still be
        # redacted if it ever reaches a log. Passing a phase here would narrow
        # the list and make redaction WEAKER, which no behavioural test would
        # notice; `test_redaction_stays_phase_blind` exists to stop that.
        resolved = await resolve_variables(db, run.workspace_id)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning(
            "could not resolve variables to redact the AI prompt; "
            "the structural pass still applies",
            run_id=str(run.id),
            error=str(exc),
        )
        return []
    literals = [v.value for v in resolved if v.sensitive and v.value]

    # This run's own `-var` values, scrubbed UNCONDITIONALLY (#2377) -- not
    # filtered on `sensitive`, which they do not carry. `go-tfe`'s
    # `RunVariable` has no such flag, so a value a practitioner typed after
    # `-var` may be a secret and nothing can tell us which; the column
    # storing them is encrypted for that same reason. Marking them sensitive
    # on the resolved list instead would have bought this redaction for free
    # and cost more than it saved: that flag is a DELIVERY instruction, and
    # `pulumi_config` turns it into `config set --secret`, which writes the
    # value into the stack's own state -- somewhere a transient per-run
    # override would outlive the run. So delivery stays unmarked and
    # redaction is unconditional here, which is also strictly stronger.
    literals.extend(
        e["value"] for e in variable_service.decoded_run_variables(run.run_variables) if e["value"]
    )
    return literals


# --- Daily budget ------------------------------------------------------------


def _budget_key() -> str:
    today = dt.datetime.now(dt.UTC).strftime("%Y%m%d")
    return f"tp:ai_summary:budget:{today}"


async def _budget_remaining() -> int | None:
    """Return remaining output-token budget, or None if unlimited."""
    cfg = settings.ai_summary
    if cfg.daily_token_budget <= 0:
        return None
    from terrapod.redis.client import get_redis_client

    r = get_redis_client()
    spent_raw = await r.get(_budget_key())
    spent = int(spent_raw) if spent_raw else 0
    return max(0, cfg.daily_token_budget - spent)


async def _budget_charge(tokens: int) -> None:
    cfg = settings.ai_summary
    if cfg.daily_token_budget <= 0 or tokens <= 0:
        return
    from terrapod.redis.client import get_redis_client

    r = get_redis_client()
    pipe = r.pipeline(transaction=False)
    pipe.incrby(_budget_key(), tokens)
    pipe.expire(_budget_key(), 60 * 60 * 36)  # span at least one UTC day
    await pipe.execute()


# --- Workspace mode resolution ----------------------------------------------


async def _settle_ai_policy_gate(
    db: AsyncSession,
    run: Run,
    ws: Workspace,
    *,
    kind: str = "plan_summary",
    verdict: dict | None = None,
    risk_level: str = "",
    error: str | None = None,
    evidence_incomplete: str | None = None,
) -> None:
    """Record the gate's verdict for this run and release any hold (#1766).

    **Every terminal path through the summariser must reach this**, including
    the ones that skip the model entirely. A mandatory gate holds the run in
    `planning` waiting for a verdict, so a path that returns without recording
    one does not merely lose a verdict — it strands the run forever, with no
    error anywhere to say why. That is the single worst failure this feature
    can have, and it is why `error` is a first-class argument rather than
    something only the exception handler passes.

    A no-op when the gate does not apply to this run, so the ordinary
    summary path is unchanged.
    """
    from terrapod.services import ai_policy_service

    if kind != "plan_summary":
        # The gate rules on a PLAN. An apply-phase failure enqueues a
        # `failure_analysis`, which reaches here with the gate still applying
        # and a verdict parsed out of a failure-analysis response -- overwriting
        # the plan's recorded ruling and, with it, any override attribution.
        # The plan's verdict is the one that gated the run; nothing later
        # re-rules it.
        return

    if not ai_policy_service.gate_applies_to(run, ws):
        return

    enforcement = ai_policy_service.effective_enforcement(ws)

    # A gate cannot rule on evidence it was never shown. `_fit_plan_json`
    # reduces an over-cap plan to skeletons, and the size of the plan is
    # something whoever authored the configuration controls — so padding it
    # past the cap pushed the offending change out of the model's view while
    # the gate still reported a clean pass. Treated exactly as a missing
    # verdict is: un-ruled, which under `mandatory` holds the run and leaves an
    # admin to override after reading the plan themselves.
    #
    # Mandatory only, deliberately. Advisory never blocks, so its recorded
    # verdict is advice, and the model has been told in the prompt which parts
    # it could not see — overwriting that with an error would lose the opinion
    # without protecting anything. The verdict is still recorded below in both
    # cases, so the human deciding whether to override can see what the model
    # made of the part it did read.
    if error is None and evidence_incomplete and enforcement == "mandatory":
        error = evidence_incomplete

    if error is not None:
        outcome, err = "errored", error
    else:
        outcome, err = ai_policy_service.decide_outcome(verdict, risk_level)

    await ai_policy_service.record_evaluation(
        db,
        run_id=run.id,
        enforcement_level=enforcement,
        outcome=outcome,
        verdict=verdict,
        risk_level=risk_level,
        error=err,
    )
    await db.commit()

    logger.info(
        "AI policy gate ruled",
        run_id=str(run.id),
        outcome=outcome,
        enforcement=enforcement,
        risk_level=risk_level or None,
    )

    if enforcement != "mandatory":
        # Advisory never held the run, so there is nothing to release.
        return

    # Re-drive the idempotent complete_plan so a run held for this verdict
    # moves on (or stays held, now with a recorded reason an operator can see
    # and override). The same mechanism an async run-task stage uses.
    try:
        from terrapod.services import run_service

        fresh = await db.get(Run, run.id)
        if fresh is not None and fresh.status == "planning":
            await run_service.complete_plan(db, fresh)
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        # ROLL BACK FIRST. `complete_plan` transitions the run and then does
        # post-transition work (auto-apply, notifications, the gate-hold
        # status); an exception in that tail leaves the session dirty, and
        # `get_db_session` COMMITS on normal exit -- so swallowing the
        # exception without rolling back persists the transition with none of
        # the work that must accompany it, or raises PendingRollbackError at
        # the exit commit and reports a summary that succeeded as failed.
        # Same shape as the fixes in `run_service._open_pre_plan_stages` and
        # `vcs_command_dispatcher`.
        await db.rollback()
        # Never let the re-drive take down the summary that produced the
        # verdict: the evaluation is committed above, so the reconciler and an
        # operator override both still have something to work with.
        logger.error(
            "AI policy gate could not re-drive the held run",
            run_id=str(run.id),
            error=str(exc),
            exc_info=True,
        )


def _gate_needs_verdict(run: Run, ws: Workspace) -> bool:
    """Whether the AI policy gate is waiting on a verdict for this run (#1766)."""
    from terrapod.services import ai_policy_service

    return ai_policy_service.wants_verdict(run, ws)


def _gate_deny_criteria(run: Run, ws: Workspace) -> str:
    """The operator's deny criteria, but only for a run the gate rules on.

    Returning "" for every other run is what keeps the prompt and the forced
    schema identical to their pre-gate shape outside the gated path.
    """
    from terrapod.services import ai_policy_service

    if not ai_policy_service.wants_verdict(run, ws):
        return ""
    return ai_policy_service.deny_criteria()


def _gate_wants_verdict(run: Run, ws: Workspace) -> bool:
    """Whether to ask the model for a `policy_verdict` on this run.

    Deliberately separate from `_gate_deny_criteria`: a gate configured with a
    risk threshold and no criteria still needs a verdict, and conflating the
    two is what made such a gate record every run as `errored`.
    """
    from terrapod.services import ai_policy_service

    return ai_policy_service.wants_verdict(run, ws)


def _resolve_workspace_mode(ws: Workspace) -> bool:
    """Resolve the 3-state per-workspace toggle against the global flag.

    Truth table (global × workspace):
      enabled × default  → ON
      enabled × enabled  → ON  (UX may not even surface this state)
      enabled × disabled → OFF
      disabled × default  → OFF
      disabled × enabled  → OFF  (global wins; UX hides this state)
      disabled × disabled → OFF
    """
    if not settings.ai_summary.enabled:
        return False
    return ws.ai_summary_mode != "disabled"


# --- Model call --------------------------------------------------------------


def _supports_anthropic_cache_control(model: str) -> bool:
    """Whether the model honours ``cache_control: {"type": "ephemeral"}``
    blocks for prompt caching.

    Three families take the marker:
      - ``anthropic/<id>`` — Anthropic direct.
      - ``bedrock/[us\\.|eu\\.]anthropic.<id>`` and any
        ``bedrock/.*claude.*`` — Anthropic models on Bedrock.
      - ``bedrock/[us\\.|eu\\.]amazon.nova-*`` — Amazon Nova on
        Bedrock (Nova Pro / Lite both support the same marker).

    Other providers either cache automatically given a long enough
    repeated prefix (OpenAI direct, DeepSeek direct) or don't cache
    at all (Gemini, Azure OpenAI on older deployments, Bedrock →
    Llama / Mistral / Cohere, Groq, self-hosted vLLM). In both cases
    no marker is needed; the request still works.

    Detection is by model-string prefix only — same routing surface
    LiteLLM uses to pick the provider. No live capability probing.
    """
    if not model:
        return False
    m = model.lower()
    if m.startswith("anthropic/"):
        return True
    if m.startswith("bedrock/"):
        tail = m[len("bedrock/") :]
        # Bedrock cross-region inference prefixes its model IDs with
        # ``us.`` / ``eu.`` / ``apac.``. Strip them so the family
        # check below matches on the same shape as direct-region IDs.
        for prefix in ("us.", "eu.", "apac.", "ap-southeast.", "ap-northeast."):
            if tail.startswith(prefix):
                tail = tail[len(prefix) :]
                break
        if tail.startswith("anthropic.") or "claude" in tail:
            return True
        if tail.startswith("amazon.nova-") or tail.startswith("nova-"):
            return True
    return False


def _apply_anthropic_cache_markers(messages: list[dict]) -> list[dict]:
    """Mark the system + initial user message for ephemeral caching.

    The Anthropic / Bedrock-Anthropic / Bedrock-Nova prompt-caching
    protocol takes plain string ``content`` and rewrites it into a
    one-element list of content blocks with ``cache_control`` on the
    last (and only) block. The cacheable prefix is everything up to
    and including the marked block.

    Two markers are emitted: one on the system prompt (mostly static
    skill + style instructions) and one on the initial user message
    (carries the plan JSON + code diff — the bulk of the prompt).
    Everything after that — follow-up user / assistant turns — is
    uncached and re-sent each turn, which is fine: those payloads
    are small.

    The cached prefix must be byte-identical across turns or the
    provider hashes a different key and the cache misses. Callers
    must not sneak per-turn timestamps / nonces into the cached
    blocks.
    """
    if not messages:
        return messages
    out: list[dict] = []
    seen_user = False
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        # Mark the system prompt + the FIRST user message only;
        # subsequent user / assistant turns stay plain string and
        # land after the cacheable prefix.
        if role == "system" or (role == "user" and not seen_user):
            if isinstance(content, str):
                rewritten = dict(msg)
                rewritten["content"] = [
                    {
                        "type": "text",
                        "text": content,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
                out.append(rewritten)
            else:
                out.append(msg)
            if role == "user":
                seen_user = True
        else:
            out.append(msg)
    return out


def _output_language() -> str:
    """Canonical language name to author summaries in, or '' for English/default (#767)."""
    from terrapod.services.summary_translation import language_name

    name = language_name(settings.ai_summary.summary_language)
    return name if name and name != "English" else ""


#: Models a provider has refused a forcing ``tool_choice`` for, learned in this
#: process. Purely an optimisation: without it an affected model pays one wasted
#: request per summary until LiteLLM's model map catches up. This is NOT
#: cross-replica state -- each replica learns independently, and a wrong entry costs
#: only the ``auto`` path, which already works.
_FORCED_TOOL_CHOICE_REFUSED: set[str] = set()


def _refuses_forced_tool_choice(model: str) -> bool:
    """True when ``model`` is known not to accept a forcing ``tool_choice`` (#2870).

    Two sources, because neither is sufficient alone on the pinned LiteLLM:

    * **LiteLLM's model map**, via ``AnthropicModelInfo.forced_tool_use_unsupported``.
      Authoritative when the model is IN the map -- but that predicate is written
      ``_get_model_capability(...) is False``, so a model ABSENT from the map answers
      ``None`` and reads as supported. Which models are in it depends on the resolved
      LiteLLM: measured, 1.103.1 flags 13 entries and carries no entry at all for the
      5.5 models, where 1.103.11 flags 47 including them. Our images install from the
      committed lock, so they get the later map; the constraint ``>=1.103.1,<1.104``
      permits the earlier one, and a remote-map fetch can move it again at runtime.
      So this source is necessary and not sufficient, which is why the second exists.
    * **What a provider has already refused in this process**, recorded by
      `_call_model`.

    Never raises. The import is LiteLLM-internal and a future version may move it;
    failing to answer must degrade to "assume supported" -- costing one retry -- rather
    than break every summary.
    """
    if model in _FORCED_TOOL_CHOICE_REFUSED:
        return True
    try:
        from litellm.llms.anthropic.common_utils import AnthropicModelInfo

        return bool(AnthropicModelInfo.forced_tool_use_unsupported(model))
    except Exception:
        return False


def _is_forced_tool_choice_refusal(exc: BaseException) -> bool:
    """True when ``exc`` is a refusal of a forcing ``tool_choice`` (#2870).

    Both shapes are matched, because which one a deployment meets depends on whether
    LiteLLM fetched its remote model map: it refuses locally with
    ``UnsupportedParamsError`` when the map knows, and otherwise the request reaches
    the provider and comes back a 400.

    The narrowness is uneven, and the asymmetry is deliberate rather than an
    oversight. The 400 branch requires the message to mention ``tool_choice``:
    retrying every 400 would re-send requests the provider rejected for reasons a
    downgrade cannot fix. The ``UnsupportedParamsError`` branch does NOT narrow,
    so it also matches a refusal of some unrelated parameter -- litellm raises
    that type for ``temperature``, ``max_tokens`` and others.

    That over-breadth is accepted here because it fails SAFE and narrowing it
    blind would not. A wrong match costs one retry with ``auto``, which already
    works, plus a wrong entry in `_FORCED_TOOL_CHOICE_REFUSED` that only ever
    selects the ``auto`` path. A narrowing that missed a genuine refusal would
    stop retrying altogether and the summary would fail. Matching on the message
    is what that would require, and the phrasing differs per provider -- bedrock
    says "does not support forced tool use", others say "Function calling is not
    supported by <provider>", neither containing ``tool_choice`` -- so a safe
    narrowing needs the pinned litellm's messages measured across providers
    rather than guessed. Tracked rather than guessed at.
    """
    unsupported = getattr(litellm, "UnsupportedParamsError", None)
    if unsupported is not None and isinstance(exc, unsupported):
        return True
    if getattr(exc, "status_code", None) != 400:
        return False
    return "tool_choice" in str(exc)


def _build_litellm_kwargs(
    *,
    kind: str,
    system_message: str,
    user_message: str,
    max_output_tokens: int,
    history: list[dict] | None = None,
    use_tools: bool = True,
    force_tool_choice: bool = True,
) -> dict:
    """Assemble the keyword arguments for ``litellm.acompletion``.

    Includes the ``tools`` definition and a forcing ``tool_choice`` so
    the provider returns structured output via its native tool-calling
    surface (Bedrock Converse toolConfig, OpenAI function calling,
    Anthropic direct, etc.). LiteLLM translates per provider; we always
    write OpenAI-shape on the way in.

    Provider-specific keys (``api_key``, ``api_base``, ``aws_*``) are
    passed through unconditionally — LiteLLM ignores the ones that
    don't apply to the resolved provider, so this keeps the dispatch
    table flat (no per-provider branching in Terrapod).

    ``history``: optional chronologically-ordered list of
    ``{"role": ..., "content": ...}`` dicts appended after the
    cacheable prefix. Used by the follow-up chat path (#463) to feed
    prior turns back to the model. The cacheable prefix (system +
    initial user) stays first so prompt caching kicks in for every
    turn against the same plan.

    ``use_tools``: when False, omits the ``tools`` definition and
    ``tool_choice`` from the request. Used by the chat follow-up
    path where we want prose replies, not structured output. The
    initial-user message still contains the prompt's "call the
    tool" instruction — that's referring to the FIRST turn (already
    answered as the synthesised assistant turn-0); the model handles
    multi-turn correctly even with that instruction in the prefix.
    """
    cfg = settings.ai_summary
    auth = cfg.auth

    messages: list[dict] = [
        {"role": "system", "content": system_message},
        {"role": "user", "content": user_message},
    ]
    if history:
        messages.extend(history)
    if _supports_anthropic_cache_control(cfg.model):
        messages = _apply_anthropic_cache_markers(messages)

    kwargs: dict = {
        "model": cfg.model,
        "max_tokens": max_output_tokens,
        "messages": messages,
        "timeout": cfg.request_timeout_seconds,
        # Self-heal transient instant-failures (see _LLM_NUM_RETRIES). LiteLLM
        # backs off between attempts and only retries its transient classes.
        "num_retries": _LLM_NUM_RETRIES,
        "retry_strategy": "exponential_backoff_retry",
    }

    if use_tools:
        tool = tool_for_kind(kind)
        tool_name = tool["function"]["name"]
        kwargs["tools"] = [tool]
        # Force the named tool — without this, models can choose to
        # respond in plain prose and we lose the schema guarantee.
        # Some models REFUSE a forcing choice outright (#2870). For those, ask for
        # `auto` instead: the prompt already instructs the model to call the tool, and
        # `_call_model` already falls back to parsing the body when one answers in
        # prose, so the schema guarantee degrades rather than disappearing.
        #
        # `force_tool_choice` is an upper bound, not a command -- False always yields
        # `auto`, True still defers to what the model is known to accept.
        if force_tool_choice and not _refuses_forced_tool_choice(cfg.model or ""):
            kwargs["tool_choice"] = {"type": "function", "function": {"name": tool_name}}
        else:
            kwargs["tool_choice"] = "auto"

    if cfg.api_base:
        kwargs["api_base"] = cfg.api_base
    if auth.api_key:
        kwargs["api_key"] = auth.api_key

    # AWS / Bedrock — LiteLLM only honours these when the model is
    # ``bedrock/...``; safe to send unconditionally.
    if auth.aws_region:
        kwargs["aws_region_name"] = auth.aws_region
    if auth.aws_role_arn:
        kwargs["aws_role_name"] = auth.aws_role_arn
        kwargs["aws_session_name"] = auth.aws_session_name
        if auth.aws_external_id:
            kwargs["aws_external_id"] = auth.aws_external_id

    return kwargs


async def _call_model(
    *,
    kind: str,
    system_message: str,
    user_message: str,
    max_output_tokens: int,
) -> tuple[dict, int, int]:
    """Drive a tool-calling completion via the LiteLLM library.

    The model is forced (via ``tool_choice``) to call the
    kind-specific submission tool with arguments matching
    ``PLAN_SUMMARY_JSON_SCHEMA``. Provider-side constrained decoding
    (Bedrock Converse, OpenAI function calling, etc.) guarantees the
    arguments are valid JSON — no more mid-string escape bugs.

    Returns ``(parsed_args, input_tokens, output_tokens)``. Raises on
    HTTP errors, missing choices, truncation, or — defensively — if a
    model ignores ``tool_choice`` and returns prose, in which case we
    fall back to parsing the response body as JSON.
    """
    cfg = settings.ai_summary
    if not cfg.model:
        raise RuntimeError("ai_summary.model must be set")

    def _kwargs(*, force_tool_choice: bool) -> dict:
        return _build_litellm_kwargs(
            kind=kind,
            system_message=system_message,
            user_message=user_message,
            max_output_tokens=max_output_tokens,
            force_tool_choice=force_tool_choice,
        )

    try:
        resp = await litellm.acompletion(**_kwargs(force_tool_choice=True))
    except Exception as e:
        if not _is_forced_tool_choice_refusal(e):
            raise
        # Record it so the next summary against this model pays no wasted request.
        _FORCED_TOOL_CHOICE_REFUSED.add(cfg.model)
        logger.warning(
            "Model refused a forcing tool_choice; retrying with 'auto'",
            model=cfg.model,
            error=str(e),
        )
        resp = await litellm.acompletion(**_kwargs(force_tool_choice=False))

    if not resp.choices:
        raise RuntimeError("model response had no choices")
    choice = resp.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)

    # Truncation diagnostic stays — applies to both tool args and
    # plain text. `tool_calls` is the finish_reason for a successful
    # tool call on most providers; `stop` is also valid (Bedrock
    # Converse normalises everything to `stop` after a clean tool call
    # in LiteLLM's translation). `length` always means trouble.
    if finish_reason == "length":
        raise RuntimeError(
            f"model response truncated at max_output_tokens={max_output_tokens} "
            f"(finish_reason=length); raise ai_summary.max_output_tokens"
        )

    tool_calls = getattr(choice.message, "tool_calls", None) or []
    if tool_calls:
        parsed = _parse_tool_call_arguments(tool_calls[0])
    else:
        # Defensive fallback: model ignored tool_choice and replied in
        # prose. Shouldn't happen with constrained-decoding providers
        # but keeps us working against self-hosted endpoints that don't
        # support tool calling.
        text = choice.message.content or ""
        logger.warning(
            "Model returned no tool_calls despite tool_choice; "
            "falling back to body-content JSON parse",
            finish_reason=finish_reason,
            response_length=len(text),
        )
        try:
            parsed = _parse_model_json(text)
        except ValueError as e:
            snippet = text if len(text) <= 800 else f"{text[:400]}…{text[-400:]}"
            logger.warning(
                "Summariser body content did not parse as JSON either",
                finish_reason=finish_reason,
                response_length=len(text),
                response_snippet=snippet,
            )
            raise ValueError(f"{e} (finish_reason={finish_reason}, len={len(text)})") from e

    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
    out_tok = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
    return parsed, in_tok, out_tok


def _parse_tool_call_arguments(tool_call: object) -> dict:
    """Extract the parsed arguments dict from a LiteLLM tool_call object.

    LiteLLM normalises to OpenAI shape: ``tool_call.function.arguments``
    is the canonical location, and it can come back as either a JSON
    string (most providers) or an already-parsed dict (some translations).
    Handles both, plus the failure modes (missing function attr,
    malformed JSON despite the constrained-decode promise).
    """
    fn = getattr(tool_call, "function", None)
    if fn is None and isinstance(tool_call, dict):
        fn = tool_call.get("function")
    if fn is None:
        raise ValueError("tool_call had no `function` attribute")

    args = getattr(fn, "arguments", None)
    if args is None and isinstance(fn, dict):
        args = fn.get("arguments")
    if args is None:
        raise ValueError("tool_call.function had no `arguments`")

    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            return json.loads(args)
        except json.JSONDecodeError as e:
            snippet = args if len(args) <= 800 else f"{args[:400]}…{args[-400:]}"
            logger.warning(
                "Tool-call arguments were not valid JSON despite tool_choice",
                response_length=len(args),
                response_snippet=snippet,
            )
            raise ValueError(f"tool-call arguments invalid JSON: {e}") from e
    raise ValueError(f"tool_call.function.arguments had unexpected type: {type(args).__name__}")


def _parse_model_json(text: str) -> dict:
    """Parse the model's textual response as a JSON object.

    Permits incidental wrapping (a leading ``"Here's the JSON:"`` line, a
    ```json fenced block, a stray sentence after the object) by trying:

      1. Strict parse of the whole stripped body.
      2. Strip a fenced ```json / ``` block if present.
      3. Extract the first balanced ``{...}`` block.

    The strict schema in the prompt should prevent any of this, but the
    fallbacks are cheap and reduce flakes from chatty models.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Strip a ```json ... ``` (or plain ``` ... ```) fence — Opus
    # occasionally adds one despite the "no fences" instruction.
    if text.startswith("```"):
        body = text[3:]
        if body.lower().startswith("json"):
            body = body[4:]
        body = body.lstrip("\n")
        end = body.rfind("```")
        if end >= 0:
            try:
                return json.loads(body[:end].strip())
            except json.JSONDecodeError:
                pass

    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise ValueError("model response was not JSON")


# --- Trigger handler ---------------------------------------------------------


async def _emit_summary_event(
    event: str,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID,
    **extra,
) -> None:
    """Best-effort SSE notify for the per-workspace run-events channel.

    Used by every plan-summary status change so the run-detail page
    updates without a reload (#463 phase 4):

      - ``plan_summary_pending`` — handler dispatched; show spinner.
      - ``plan_summary_ready`` — initial summary landed; render it.
      - ``plan_summary_errored`` — initial summary failed; show error.
      - ``plan_summary_skipped`` — initial summary skipped (budget /
        workspace disabled / runner died); render skipped state.
      - ``plan_summary_message_posted`` — a chat turn landed; refetch
        the transcript so other open browsers see it.

    ``extra`` keys ride the event payload — used by
    ``plan_summary_message_posted`` to carry the new message ID for
    callers that want to scroll-to-message.
    """
    try:
        from terrapod.redis.client import RUN_EVENTS_PREFIX, publish_event

        payload = {
            "event": event,
            "run_id": str(run_id),
            "workspace_id": str(workspace_id),
        }
        payload.update(extra)
        await publish_event(
            f"{RUN_EVENTS_PREFIX}{workspace_id}",
            json.dumps(payload),
        )
    except Exception as e:  # SSE is best-effort
        logger.debug("Failed to publish summary event", event_name=event, error=str(e))


# Backwards-compat shim — existing call sites use _emit_ready_event.
async def _emit_ready_event(workspace_id: uuid.UUID, run_id: uuid.UUID) -> None:
    await _emit_summary_event("plan_summary_ready", workspace_id, run_id)


async def mark_summary_queued(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    kind: str = "plan_summary",
) -> None:
    """Create a `pending` placeholder the moment the work is enqueued.

    Without this the row only appeared when a consumer *started* the item, so
    for the whole time it sat in the queue `GET /runs/{id}/plan-summary`
    returned 404 — identical to "this run has no summary and never will".
    There was no way, from the API, the SDK, the MCP tools or the UI, to tell
    "queued, N minutes out" from "broken" (#1295). Diagnosing which it was
    once cost an afternoon of log archaeology, and the answer was "queued".

    `ON CONFLICT DO NOTHING` rather than an upsert, deliberately: this races
    the consumer pool, and if a handler has already finished the run's real
    result must win. A placeholder is only ever allowed to fill a gap, never
    to overwrite an outcome.

    Called AFTER a successful enqueue, so a failed enqueue leaves no row —
    a permanently-`pending` summary would be a worse lie than the 404 was.
    """
    stmt = (
        pg_insert(PlanSummary)
        .values(
            id=uuid.uuid4(),
            run_id=run_id,
            kind=kind,
            status="pending",
            description="",
            risk_level="",
            risk_factors=[],
            model=settings.ai_summary.model,
            input_tokens=0,
            output_tokens=0,
            error_message="",
            updated_at=now_utc(),
        )
        .on_conflict_do_nothing(index_elements=["run_id"])
    )
    await db.execute(stmt)


async def _upsert_summary(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    kind: str,
    status: str,
    description: str = "",
    risk_level: str = "",
    risk_factors: list[dict] | None = None,
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    error_message: str = "",
) -> None:
    """Idempotent upsert keyed on (run_id).

    Never downgrades a 'ready' row — a later errored retry for the same
    run is a no-op so the UI doesn't lose a good summary to a transient
    network blip.
    """
    existing = (
        await db.execute(select(PlanSummary).where(PlanSummary.run_id == run_id))
    ).scalar_one_or_none()

    if existing is not None and existing.status == "ready" and status != "ready":
        return

    values = {
        "id": uuid.uuid4(),
        "run_id": run_id,
        "kind": kind,
        "status": status,
        "description": description,
        "risk_level": risk_level,
        "risk_factors": risk_factors or [],
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "error_message": error_message,
        "updated_at": now_utc(),
    }
    stmt = pg_insert(PlanSummary).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["run_id"],
        set_={
            "kind": stmt.excluded.kind,
            "status": stmt.excluded.status,
            "description": stmt.excluded.description,
            "risk_level": stmt.excluded.risk_level,
            "risk_factors": stmt.excluded.risk_factors,
            "model": stmt.excluded.model,
            "input_tokens": stmt.excluded.input_tokens,
            "output_tokens": stmt.excluded.output_tokens,
            "error_message": stmt.excluded.error_message,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await db.execute(stmt)


def _slack_trigger_for(run, kind: str) -> str | None:
    """Which deferred Slack event this run's *settled* AI summary should fire
    (#556). Only the fresh-AI, always-posted events — needs_attention and
    errored. Drift / auto-apply / plan-only return None (drift posts from its
    own handler with a no-changes gate; the rest aren't approval events)."""
    if kind == "failure_analysis":
        return "run:errored"
    if getattr(run, "is_drift_detection", False):
        return None
    if run.status == "planned" and not run.auto_apply and not run.plan_only:
        return "run:needs_attention"
    return None


async def handle_ai_plan_summary(payload: dict) -> None:
    """Triggered handler: summarise a plan, then fire any deferred Slack post.

    Payload: ``{"run_id": "<uuid>", "kind": "plan_summary" | "failure_analysis"}``.
    Enqueued from ``run_service.transition_run`` on plan-phase terminal
    transitions when the feature is globally enabled.

    The deferred Slack post (#556) is fired in a ``finally`` so a slow or failed
    model never blocks the approval message: as soon as the summary settles
    (ready OR errored), the deferred needs_attention/errored message posts with
    the review included.
    """
    holder: dict = {}
    try:
        await _summarise_one(payload, holder)
    finally:
        run_stub = holder.get("run")
        trigger = holder.get("trigger")
        if run_stub is not None and trigger:
            try:
                from terrapod.services.slack_notify_service import enqueue_slack_notify

                await enqueue_slack_notify(run_stub, trigger, _from_summariser=True)
            except Exception as e:  # noqa: BLE001
                logger.debug("slack notify after summary failed", error=str(e))


async def _summarise_one(payload: dict, _slack: dict) -> None:
    """The summarisation body. Populates ``_slack`` with the deferred Slack
    target (a run stub + trigger) as soon as the run is loaded, so the wrapper's
    ``finally`` can post even if summarisation raises."""
    cfg = settings.ai_summary
    if not cfg.enabled:
        return

    try:
        run_id = uuid.UUID(payload["run_id"])
    except (KeyError, ValueError):
        logger.warning("Invalid ai_plan_summary payload", payload=payload)
        return

    kind = payload.get("kind") or "plan_summary"
    if kind not in {"plan_summary", "failure_analysis"}:
        logger.warning("Invalid ai_plan_summary kind", kind=kind)
        return

    async with get_db_session() as db:
        run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
        if run is None:
            return

        ws = (
            await db.execute(select(Workspace).where(Workspace.id == run.workspace_id))
        ).scalar_one_or_none()
        if ws is None:
            return

        # Capture the deferred Slack target now, while the run is loaded and
        # fresh, so the wrapper's `finally` can post regardless of how
        # summarisation ends (#556).
        from types import SimpleNamespace

        _slack["run"] = SimpleNamespace(id=str(run.id), workspace_id=str(run.workspace_id))
        _slack["trigger"] = _slack_trigger_for(run, kind)

        # Upsert a `pending` row + emit `plan_summary_pending` so the UI
        # shows a placeholder from the moment the handler starts (#463
        # phase 4). Without this the run-detail page silently 404s on
        # /plan-summary until the handler finishes, leaving users
        # wondering if anything is happening. Every exit path below
        # transitions this row to its terminal state and emits the
        # matching event.
        await _upsert_summary(
            db,
            run_id=run_id,
            kind=kind,
            status="pending",
            model=cfg.model,
        )
        await db.commit()
        await _emit_summary_event("plan_summary_pending", ws.id, run_id)

        # Skip summarisation when the runner died abnormally (#430). The plan
        # log + JSON upload happens AFTER the runner posts plan-result, so an
        # OOM / SIGKILL between those steps leaves us with an empty log + the
        # plan resource at status="finished, has-changes=false". Summarising
        # from the empty log produces a confidently-wrong "no changes here"
        # narrative — exactly the failure mode #430 cites. Mark skipped with
        # a clear reason so the UX can show "summary unavailable, runner
        # died" instead of either silence or the misleading summary.
        if run.runner_exit_status in ("oom", "killed"):
            await _upsert_summary(
                db,
                run_id=run_id,
                kind=kind,
                status="skipped",
                error_message=f"runner exited abnormally ({run.runner_exit_status})",
            )
            await db.commit()
            await _emit_summary_event("plan_summary_skipped", ws.id, run_id)
            await _settle_ai_policy_gate(
                db,
                run,
                ws,
                kind=kind,
                error=(
                    f"The runner exited abnormally ({run.runner_exit_status}), so there "
                    "is no plan for the gate to rule over. Re-run once the cause is "
                    "addressed, or override to release this run."
                ),
            )
            return

        # The per-workspace AI-summary opt-out does NOT release a run from a
        # MANDATORY gate (#1766). Letting it would mean any workspace admin
        # could evade a fleet-wide blocking control by turning summaries off --
        # the same shape of hole as a plan-only run applying past a mandatory
        # policy set. When the gate needs a verdict, the call happens regardless
        # of the summary preference, and the summary it produces rides along.
        if not _resolve_workspace_mode(ws) and not _gate_needs_verdict(run, ws):
            await _upsert_summary(
                db,
                run_id=run_id,
                kind=kind,
                status="skipped",
                error_message="workspace disabled",
            )
            await db.commit()
            await _emit_summary_event("plan_summary_skipped", ws.id, run_id)
            # Reachable only when the gate does not apply (see the guard above),
            # so there is nothing to settle -- but call it anyway rather than
            # relying on that reasoning staying true as the guard evolves. It is
            # a no-op when the gate is off.
            await _settle_ai_policy_gate(
                db, run, ws, kind=kind, error="Summaries are disabled for this workspace."
            )
            return

        remaining = await _budget_remaining()
        if remaining is not None and remaining <= 0:
            logger.info("AI summariser daily budget exhausted, skipping", run_id=str(run_id))
            await _upsert_summary(
                db,
                run_id=run_id,
                kind=kind,
                status="skipped",
                error_message="daily token budget exhausted",
            )
            await db.commit()
            await _emit_summary_event("plan_summary_skipped", ws.id, run_id)
            from terrapod.services.ai_policy_service import BUDGET_EXHAUSTED_ERROR

            await _settle_ai_policy_gate(db, run, ws, kind=kind, error=BUDGET_EXHAUSTED_ERROR)
            return

        primary, label, lang, code_context, code_diff = await _gather_inputs(db, run, kind, ws)
        if not primary:
            await _upsert_summary(
                db,
                run_id=run_id,
                kind=kind,
                status="errored",
                error_message=f"no {label} available",
            )
            await db.commit()
            await _emit_summary_event("plan_summary_errored", ws.id, run_id)
            await _settle_ai_policy_gate(
                db,
                run,
                ws,
                kind=kind,
                error=(
                    f"No {label} was available for this run, so the gate had nothing to rule over."
                ),
            )
            return

        # Sibling of the branch above: there, the gate had nothing to rule
        # over; here it has only part of it.
        evidence_withheld = kind == "plan_summary" and _plan_evidence_withheld(primary)

        # Grounded design-review signals (plan_summary only; #963/#1036) —
        # deterministic scan + cost fed as ground truth. Best-effort: absent →
        # empty → the prompt reviews the change exactly as before.
        security_findings = await _load_scan_findings(db, run) if kind == "plan_summary" else ""
        cost_estimate = await _load_cost_estimate(run) if kind == "plan_summary" else ""

        system_message, user_message = render_prompt(
            kind=kind,
            fleet_context=cfg.context.fleet_context,
            workspace_context=ws.ai_summary_context,
            primary_input=primary,
            primary_input_label=label,
            primary_input_lang=lang,
            code_context_truncated=code_context,
            code_diff=code_diff,
            prompt_prefix=cfg.context.prompt_prefix,
            prompt_suffix=cfg.context.prompt_suffix,
            state_diverged=bool(ws.state_diverged),
            drift_detection=bool(run.is_drift_detection),
            security_findings=security_findings,
            cost_estimate=cost_estimate,
            output_language=_output_language(),
            # The gate rides this same call (#1766) -- both are inert when it
            # does not apply, which makes the request byte-identical to an
            # ungated one. `wants_verdict` is passed SEPARATELY from the
            # criteria: a gate may rule on the risk score alone, and keying the
            # prompt on the criteria meant such a gate never asked for a verdict
            # and then recorded every run as errored for not supplying one.
            deny_criteria=_gate_deny_criteria(run, ws),
            wants_verdict=_gate_wants_verdict(run, ws),
        )

        try:
            parsed, in_tok, out_tok = await _call_model(
                kind=kind,
                system_message=system_message,
                user_message=user_message,
                max_output_tokens=cfg.max_output_tokens,
            )
        except Exception as e:
            logger.warning(
                "AI summariser call failed",
                run_id=str(run_id),
                kind=kind,
                error=str(e),
            )
            await _upsert_summary(
                db,
                run_id=run_id,
                kind=kind,
                status="errored",
                model=cfg.model,
                error_message=str(e)[:500],
            )
            await db.commit()
            await _emit_summary_event("plan_summary_errored", ws.id, run_id)
            await _settle_ai_policy_gate(
                db,
                run,
                ws,
                kind=kind,
                error=(f"The model call failed, so no verdict was reached: {str(e)[:400]}"),
            )
            return

        description = str(parsed.get("description", ""))[:50_000]
        risk_level = str(parsed.get("risk_level", "")).lower()
        if risk_level not in {"low", "medium", "high", "critical"}:
            risk_level = "low"
        risk_factors = parsed.get("risk_factors") or []
        if not isinstance(risk_factors, list):
            risk_factors = []

        # Telemetry for the prompt rule "empty risk_factors is acceptable
        # ONLY when risk_level == low". The schema enforces presence but
        # not non-emptiness, and constrained decoding can't express the
        # conditional, so the model occasionally returns an elevated
        # risk_level with no enumerated factors. Log it so we can see how
        # often the prompt-level guard fails — no auto-repair yet.
        if risk_level != "low" and not risk_factors:
            logger.warning(
                "summariser.risk_factors_empty_at_elevated_level",
                run_id=str(run_id),
                kind=kind,
                risk_level=risk_level,
                model=cfg.model,
            )

        await _upsert_summary(
            db,
            run_id=run_id,
            kind=kind,
            status="ready",
            description=description,
            risk_level=risk_level,
            risk_factors=risk_factors,
            model=cfg.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
        )
        await db.commit()

        # The gate's verdict rode this same response (#1766). The three ways a
        # model can answer badly all end as `errored` rather than as a silent
        # allow, which is the "you cannot gate on fuzzy text" objection
        # answered -- and the one place the summary's graceful degrade would be
        # exactly the wrong behaviour:
        #
        #   * free prose            -> `_call_model` raises, and the except
        #                              branch above settles the gate errored;
        #   * body JSON with no
        #     `policy_verdict`      -> None here, and `decide_outcome` treats
        #                              silence as un-ruled rather than consent;
        #   * a verdict whose
        #     `decision` is neither
        #     allow nor deny        -> `decide_outcome` rejects it.
        #
        # Body-content JSON that DOES carry a well-formed verdict is honoured:
        # it is structured output that happened to arrive outside a tool call,
        # which is a transport detail, not fuzzy text.
        await _settle_ai_policy_gate(
            db,
            run,
            ws,
            kind=kind,
            verdict=parsed.get("policy_verdict"),
            risk_level=risk_level,
            evidence_incomplete=(INCOMPLETE_EVIDENCE_ERROR if evidence_withheld else None),
        )

    # Out-of-transaction side effects
    await _budget_charge(out_tok)
    await _emit_ready_event(ws.id, run_id)

    # PR/MR comment refresh — re-enqueue the existing vcs_commit_status
    # trigger so handle_vcs_commit_status picks up the now-ready
    # PlanSummary and edits it into the per-workspace comment in place.
    # The dedup key includes "aisum" so it doesn't collide with the
    # standard run-state-change enqueues from run_service.
    if run.vcs_pull_request_number:
        try:
            from terrapod.services.scheduler import enqueue_trigger

            # Re-read the status rather than trusting `run`. That row was
            # loaded BEFORE the model call, which takes tens of seconds — long
            # enough for the run to have reached a terminal state since, and
            # the session is already closed so the object cannot have been
            # refreshed. Sending the snapshot rewrote the comment with the
            # status the run had when the summary STARTED: a failed plan ended
            # up reading "Plan in progress" directly above the failure analysis
            # explaining why it failed (#1372).
            status, changed = run.status, run.has_changes
            try:
                async with get_db_session() as fresh:
                    row = (
                        await fresh.execute(
                            select(Run.status, Run.has_changes).where(Run.id == run_id)
                        )
                    ).first()
                    if row is not None:
                        status, changed = row
            except Exception as e:  # pragma: no cover - best effort refresh
                logger.debug("Could not refresh run status for comment", error=str(e))

            await enqueue_trigger(
                "vcs_commit_status",
                {
                    "run_id": str(run_id),
                    "workspace_id": str(ws.id),
                    "target_status": status,
                    "has_changes": changed,
                },
                dedup_key=f"vcs_status:aisum:{run_id}",
                dedup_ttl=60,
            )
        except Exception as e:
            logger.debug("Failed to refresh PR comment after AI summary", error=str(e))

    logger.info(
        "AI summary ready",
        run_id=str(run_id),
        kind=kind,
        risk_level=risk_level,
        in_tok=in_tok,
        out_tok=out_tok,
    )


# ── Follow-up chat (#463) ───────────────────────────────────────────────────


class FollowupError(Exception):
    """Raised by ``post_followup`` for any path the caller must surface
    to the operator (router maps these to HTTP 4xx / 5xx). Pure-domain
    so the service doesn't import FastAPI types."""


class FollowupDisabled(FollowupError):
    """Chat globally off (``ai_summary.enabled=False`` or
    ``followup_max_messages_per_run=0``) or workspace disabled."""


class FollowupCapReached(FollowupError):
    """Run already has ``followup_max_messages_per_run`` user turns."""


class FollowupBudgetExhausted(FollowupError):
    """Daily AI token budget hit before this turn could run."""


async def _build_followup_history(
    db: AsyncSession,
    plan_summary: PlanSummary,
    new_user_text: str,
) -> list[dict]:
    """Return the chat history to append AFTER the cacheable
    (system + initial-user) prefix.

    Layout:
      [0]            assistant — initial summary description (text)
      [1..2N]        prior user / assistant follow-up turns from
                     ``plan_summary_messages`` in chronological order
      [last]         the just-posted user message (caller hasn't
                     committed it yet)

    The initial summary description is rendered as a plain assistant
    text turn rather than synthesising an OpenAI tool_call object —
    keeps history simple, model handles the prose-vs-tool flip fine
    once ``tool_choice`` is omitted from the request. Risk factors are
    deliberately NOT replayed in history; follow-ups rarely need them
    and inflating tokens would defeat the budget gate.
    """

    history: list[dict] = []
    if plan_summary.description:
        history.append({"role": "assistant", "content": plan_summary.description})

    # Mode-switch framing turn. The cacheable prefix's last line tells
    # the model "Now call the submit_plan_summary tool exactly once
    # with your structured answer." Without an explicit hand-off, the
    # model reads any subsequent user turn as off-task and refuses
    # ("I don't answer questions like that — my role here is limited
    # to ... submitting a single structured summary via the tool. I've
    # already done that for this plan."). This synthesised
    # user/assistant exchange establishes follow-up mode — prose
    # replies, no further tool calls — and sits AFTER the cache marker
    # so prompt caching still hits.
    history.append(
        {
            "role": "user",
            "content": (
                "Thanks. The structured summary above has been recorded "
                "via the tool. From here on I'd like to ask follow-up "
                "questions about the plan in plain prose — no more tool "
                "calls. Please answer concisely, grounded in the plan "
                "JSON, code, and diff already provided. If a question "
                "asks for information that isn't in the materials I "
                "shared, say so rather than guessing."
            ),
        }
    )
    history.append(
        {
            "role": "assistant",
            "content": (
                "Understood. I'll answer follow-up questions in prose "
                "based on the plan and the code I've already reviewed. "
                "What would you like to know?"
            ),
        }
    )

    prior = (
        (
            await db.execute(
                sa.select(PlanSummaryMessage)
                .where(PlanSummaryMessage.plan_summary_id == plan_summary.id)
                .order_by(PlanSummaryMessage.created_at, PlanSummaryMessage.id)
            )
        )
        .scalars()
        .all()
    )
    for msg in prior:
        # Skip assistant rows that errored — they have empty content
        # and would just confuse the model. User rows always pass
        # through so the model sees the question they're answering.
        if msg.role == "assistant" and not msg.content.strip():
            continue
        history.append({"role": msg.role, "content": msg.content})

    history.append({"role": "user", "content": new_user_text})
    return history


async def _call_chat_model(
    *,
    system_message: str,
    user_message: str,
    history: list[dict],
    max_output_tokens: int,
) -> tuple[str, int, int]:
    """Drive a prose completion via the LiteLLM library.

    No tools, no tool_choice — follow-ups are text-in / text-out.
    Reuses ``_build_litellm_kwargs`` so the cacheable prefix gets the
    same ``cache_control: ephemeral`` markers the initial summary
    used; the provider's prompt cache amortises plan-context cost
    across every follow-up.

    ``kind`` is irrelevant when ``use_tools=False`` (the tool
    definition isn't included in the request); we pass
    ``"plan_summary"`` for shape only.

    Returns ``(reply_text, input_tokens, output_tokens)``. Raises on
    HTTP failure / truncation / empty response.
    """
    cfg = settings.ai_summary
    if not cfg.model:
        raise RuntimeError("ai_summary.model must be set")

    resp = await litellm.acompletion(
        **_build_litellm_kwargs(
            kind="plan_summary",
            system_message=system_message,
            user_message=user_message,
            max_output_tokens=max_output_tokens,
            history=history,
            use_tools=False,
        )
    )

    if not resp.choices:
        raise RuntimeError("model response had no choices")
    choice = resp.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    if finish_reason == "length":
        raise RuntimeError(
            f"chat reply truncated at max_output_tokens={max_output_tokens} "
            "(finish_reason=length); raise ai_summary.followup_max_output_tokens"
        )

    text = (getattr(choice.message, "content", "") or "").strip()
    if not text:
        raise RuntimeError("chat reply was empty")

    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
    out_tok = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
    return text, in_tok, out_tok


async def post_followup(
    *,
    db: AsyncSession,
    plan_summary: PlanSummary,
    run: Run,
    workspace: Workspace,
    user_message_text: str,
) -> PlanSummaryMessage:
    """Process a single user follow-up turn (#463).

    The router has already authorised the request and loaded the
    PlanSummary / Run / Workspace rows. This function:

      1. Validates feature flags + per-run cap + daily budget.
      2. Persists the user turn (so it's visible even if the model
         call fails — gives the operator a record of what they
         asked).
      3. Calls the model with the SAME cacheable prefix the initial
         summary used (so caching providers serve the prefix hit).
      4. Persists the assistant turn + telemetry, debits the daily
         budget, commits.

    Returns the persisted assistant ``PlanSummaryMessage`` row.

    Raises:
      FollowupDisabled — chat off (global / workspace), 403/503 surface
      FollowupCapReached — per-run user-turn cap hit, 409 surface
      FollowupBudgetExhausted — daily token budget hit, 429 surface
      RuntimeError / ValueError — model HTTP / parse failures; the
        router maps these to 502 and the user row has already been
        committed so the failure is visible in the transcript with
        an errored assistant row recorded too.
    """

    cfg = settings.ai_summary
    if not cfg.enabled or cfg.followup_max_messages_per_run <= 0:
        raise FollowupDisabled("AI follow-up chat is disabled")
    if not _resolve_workspace_mode(workspace):
        raise FollowupDisabled("AI summary is disabled for this workspace")

    text = (user_message_text or "").strip()
    if not text:
        raise FollowupError("message body is empty")
    # 32 KiB hard cap on a single user turn — defends the DB column
    # and the model's context from a paste-bomb. Generous enough that
    # operators pasting a log excerpt are fine.
    if len(text) > 32 * 1024:
        raise FollowupError("message body exceeds 32 KiB")

    # Per-run user-turn cap. Counts USER rows only — assistant rows
    # don't count, otherwise the cap halves silently.
    user_count = (
        await db.execute(
            sa.select(sa.func.count())
            .select_from(PlanSummaryMessage)
            .where(
                PlanSummaryMessage.plan_summary_id == plan_summary.id,
                PlanSummaryMessage.role == "user",
            )
        )
    ).scalar() or 0
    if user_count >= cfg.followup_max_messages_per_run:
        raise FollowupCapReached(
            f"reached the {cfg.followup_max_messages_per_run}-message cap for this run"
        )

    # Daily token budget. Same accounting as the initial summary —
    # output_tokens against the workspace's daily allowance.
    remaining = await _budget_remaining()
    if remaining is not None and remaining <= 0:
        raise FollowupBudgetExhausted("daily AI token budget exhausted")

    # Persist the user row first so an operator sees their question
    # even if the model call fails downstream.
    user_row = PlanSummaryMessage(
        plan_summary_id=plan_summary.id,
        role="user",
        content=text,
    )
    db.add(user_row)
    await db.flush()

    # Build the cacheable prefix — SAME inputs the initial summary
    # used, so the provider's prompt cache serves the prefix hit.
    primary, label, lang, code_context, code_diff = await _gather_inputs(
        db, run, plan_summary.kind, workspace
    )
    if not primary:
        # The CV/log was GC'd or never existed. Record an errored
        # assistant row so the transcript is uniform, commit, surface.
        err = f"no {label} available to ground the follow-up"
        assistant_row = PlanSummaryMessage(
            plan_summary_id=plan_summary.id,
            role="assistant",
            content="",
            model=cfg.model,
            error_message=err,
        )
        db.add(assistant_row)
        await db.commit()
        raise FollowupError(err)

    system_message, initial_user_message = render_prompt(
        kind=plan_summary.kind,
        fleet_context=cfg.context.fleet_context,
        workspace_context=workspace.ai_summary_context,
        primary_input=primary,
        primary_input_label=label,
        primary_input_lang=lang,
        code_context_truncated=code_context,
        code_diff=code_diff,
        prompt_prefix=cfg.context.prompt_prefix,
        prompt_suffix=cfg.context.prompt_suffix,
        state_diverged=bool(workspace.state_diverged),
        output_language=_output_language(),
    )
    history = await _build_followup_history(db, plan_summary, text)

    try:
        reply_text, in_tok, out_tok = await _call_chat_model(
            system_message=system_message,
            user_message=initial_user_message,
            history=history,
            max_output_tokens=cfg.followup_max_output_tokens,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "AI follow-up call failed",
            plan_summary_id=str(plan_summary.id),
            run_id=str(run.id),
            error=str(e),
        )
        assistant_row = PlanSummaryMessage(
            plan_summary_id=plan_summary.id,
            role="assistant",
            content="",
            model=cfg.model,
            error_message=str(e)[:500],
        )
        db.add(assistant_row)
        await db.commit()
        raise

    assistant_row = PlanSummaryMessage(
        plan_summary_id=plan_summary.id,
        role="assistant",
        content=reply_text,
        model=cfg.model,
        input_tokens=in_tok,
        output_tokens=out_tok,
    )
    db.add(assistant_row)
    await _budget_charge(out_tok)
    await db.commit()

    # SSE so other open browsers viewing this run pick up the new
    # turn without a reload. `message_id` lets the client scroll-to.
    await _emit_summary_event(
        "plan_summary_message_posted",
        workspace.id,
        run.id,
        message_id=str(assistant_row.id),
    )

    logger.info(
        "AI follow-up reply",
        plan_summary_id=str(plan_summary.id),
        run_id=str(run.id),
        in_tok=in_tok,
        out_tok=out_tok,
        user_turn=user_count + 1,
    )
    return assistant_row
