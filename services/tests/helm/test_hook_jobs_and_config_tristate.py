"""Three chart properties from the 2.1 hardening pass (#2840, #2832).

Source-level, deliberately. `docker/Dockerfile.test` ships the chart but no helm
binary, so anything in `tests/helm` that shells out to `helm template` SKIPS in
CI -- which `test_rendered_config_matches_settings.py` names in its own docstring
as "exactly how a gate becomes decorative". Each property below is therefore
checked by reading the templates, and each clause carries literal fixtures that
are asserted BEFORE the tree is scanned, so a matcher that stops matching fails
by name instead of passing on nothing.

The three:

1. **Every Helm-hook Job can be excluded from sidecar injection.** Helm BLOCKS on
   a hook Job until it completes; under namespace-wide injection (Istio sidecar
   mode, Linkerd) the sidecar outlives the main container, the Job never reaches
   Completed, and the install fails on a timeout. The only escape is an
   annotation on the pod, so a hook Job with no `podAnnotations` path cannot be
   rescued at all. Derived from the tree rather than naming the Jobs: the change
   that prompted this was briefed as two Jobs and the derivation found three.

2. **`encryption.state_enabled` stays a TRISTATE.** Absent follows
   `encryption.enabled`; true forces state encryption on; false leaves state to
   the object store. `test_no_boolean_default_swallow` bans `| default true` but
   says nothing about `dig`, and `dig` is just as wrong here -- its default
   substitutes on absence, so unset and false both render false and the third
   state is silently lost.

3. **Both `API_URL` sites resolve through one helper.** The web container and the
   storage-rewrite init container must agree; if they disagree the pod proxies
   storage reads to one host and everything else to another, which is #47 with
   the two halves of the deployment arguing.
"""

from __future__ import annotations

import json
import pathlib
import re

_HELM_ROOT = pathlib.Path("/app/helm/terrapod")
if not _HELM_ROOT.exists():  # local checkout fallback (running outside the image)
    _HELM_ROOT = pathlib.Path(__file__).resolve().parents[3] / "helm" / "terrapod"

TEMPLATES = _HELM_ROOT / "templates"

#: A Job (not a CronJob) that Helm runs as a hook, and therefore BLOCKS on.
_IS_JOB = re.compile(r"^kind:\s*Job\s*$", re.M)
_IS_HOOK = re.compile(r'^\s*"?helm\.sh/hook"?\s*:', re.M)

#: `{{- with .Values.<path>.podAnnotations }}` immediately followed by
#: `annotations:` -- the idiom the three Deployments use. Matching the pair, not
#: the bare word, because a file that merely MENTIONS podAnnotations (in a
#: comment, say) offers an operator no path at all.
_POD_ANNOTATIONS = re.compile(
    r"\{\{-?\s*with\s+\.Values\.[A-Za-z0-9_.]*podAnnotations\s*\}\}\s*\n\s*annotations:"
)

#: Hook Jobs that still have no annotation path. An EXPIRING entry: the test
#: refuses it once the gap is closed, so it cannot quietly become permanent.
#:
#: Empty, and it earned that: `job-preflight.yaml` was the one entry, and the
#: expiry clause below is what forced it out -- the Job was fixed in the same
#: change, the exemption went stale within the hour, and the gate refused it
#: rather than letting it settle in. Keep it empty; a new hook Job gets the
#: annotation path, not a line here.
_NO_ANNOTATION_PATH_YET: set[str] = set()


def _hook_jobs() -> dict[str, str]:
    return {
        f.name: s
        for f in sorted(TEMPLATES.glob("*.yaml"))
        if _IS_JOB.search(s := f.read_text()) and _IS_HOOK.search(s)
    }


class TestEveryHookJobCanBeExcludedFromSidecarInjection:
    def test_the_matchers_work(self) -> None:
        """Fixtures first: a matcher that stops matching must fail by name."""
        job_hook = 'kind: Job\nmetadata:\n  annotations:\n    "helm.sh/hook": pre-install\n'
        assert _IS_JOB.search(job_hook) and _IS_HOOK.search(job_hook)
        # A CronJob is not a hook Job; Helm does not block on it.
        assert not _IS_JOB.search("kind: CronJob\n")
        # An unquoted hook key is the other spelling in the wild.
        assert _IS_HOOK.search("  helm.sh/hook: post-install\n")

        good = "      {{- with .Values.migrations.podAnnotations }}\n      annotations:\n"
        assert _POD_ANNOTATIONS.search(good)
        # The bare word is NOT enough -- a comment mentioning it offers no path.
        assert not _POD_ANNOTATIONS.search("      # set podAnnotations to exclude it\n")
        # Nor is `with` without the annotations key it is supposed to open.
        assert not _POD_ANNOTATIONS.search(
            "      {{- with .Values.migrations.podAnnotations }}\n      labels:\n"
        )

    def test_the_population_is_found(self) -> None:
        """Two independent derivations of the same set must AGREE.

        An equality, not a `>=` floor. A floor catches a matcher that stopped
        matching and is structurally blind to the set GROWING -- which is the
        whole defect this class exists for: a fourth hook Job added tomorrow
        with no annotation path would leave a floor of three green while the
        chart became uninstallable under a mesh again.

        The two derivations share nothing. `by_name` is the naming convention
        and reads no file content; `by_content` is what the matchers above
        actually find. They cannot drift apart without one of the two
        directions named in the message being true.
        """
        by_name = {f.name for f in TEMPLATES.glob("job-*.yaml")}
        by_content = set(_hook_jobs())
        assert by_name == by_content, (
            "the two derivations of 'every Helm-hook Job template' disagree.\n"
            f"  named job-*.yaml but NOT detected as a hook Job: {sorted(by_name - by_content)}\n"
            "    -> either a matcher in this file stopped matching, or a Job template\n"
            "       was added that is deliberately not a hook. Say which, here.\n"
            f"  detected as a hook Job but NOT named job-*.yaml: {sorted(by_content - by_name)}\n"
            "    -> a hook Job under another name: rename it, or widen `by_name`.\n"
            "Either way this is a conscious act, not a regen."
        )

    def test_each_hook_job_offers_a_pod_annotation_path(self) -> None:
        missing = [
            name
            for name, body in _hook_jobs().items()
            if name not in _NO_ANNOTATION_PATH_YET and not _POD_ANNOTATIONS.search(body)
        ]
        assert missing == [], (
            "Helm BLOCKS on a hook Job until it completes. Under namespace-wide "
            "sidecar injection the sidecar outlives the main container, the Job "
            "never completes, and the install fails on a timeout -- with no "
            "annotation path the operator cannot exclude it. Add, in the POD "
            "template:\n"
            "  {{- with .Values.<component>.podAnnotations }}\n"
            "  annotations:\n"
            "    {{- toYaml . | nindent 8 }}\n"
            "  {{- end }}\n"
            f"missing: {missing}"
        )

    def test_the_exemptions_have_not_gone_stale(self) -> None:
        """The ledger entry expires: a fixed Job must be removed from it."""
        jobs = _hook_jobs()
        for name in sorted(_NO_ANNOTATION_PATH_YET):
            assert name in jobs, (
                f"{name} is exempted here but is no longer a Helm-hook Job template. "
                "Remove the entry rather than leaving it to describe nothing."
            )
            assert not _POD_ANNOTATIONS.search(jobs[name]), (
                f"{name} now HAS a pod-annotation path, so the exemption is spent. "
                f"Delete it from _NO_ANNOTATION_PATH_YET so the Job is gated like "
                "its siblings."
            )


class TestEncryptionStateEnabledStaysATristate:
    """#2832. Three states, and the one nobody tests is `absent`."""

    def test_the_render_line_exists(self) -> None:
        """Every other clause here reads that line; without it they pass on nothing."""
        assert _render_line() is not None, (
            "no `state_enabled:` render line in configmap-api.yaml -- the key is "
            "declared in values.yaml and the schema but never reaches the pod, which "
            "is the silently-inert third leg of the config-channel contract."
        )

    def test_it_is_rendered_only_when_the_operator_set_it(self) -> None:
        body = (TEMPLATES / "configmap-api.yaml").read_text()
        assert re.search(
            r'\{\{-?\s*if\s+hasKey\s+\.Values\.api\.config\.encryption\s+"state_enabled"\s*\}\}',
            body,
        ), (
            "`state_enabled` must be guarded by `hasKey`, so an unset key renders "
            "NOTHING and the model's own None (follow `enabled`) stands. Any default "
            "collapses the tristate."
        )

    def test_the_render_line_uses_no_default_and_no_dig(self) -> None:
        line = _render_line()
        assert line is not None, "no `state_enabled:` render line in configmap-api.yaml"
        assert "default" not in line and "dig " not in line, (
            "Go templates treat false as empty, so `| default` renders `true` for an "
            "operator who set `false`; and `dig`'s default substitutes on ABSENCE, so "
            "unset and false both render false and the third state is lost. Render the "
            f"value directly under a `hasKey` guard instead. Offending line: {line!r}"
        )

    def test_the_chart_default_is_null_and_the_schema_permits_it(self) -> None:
        """A live `null` default is what makes `hasKey` false by default.

        Helm strips an explicit null when coalescing values, so the key is absent
        at render time -- but `helm lint` validates values.yaml BEFORE that, so a
        bare `"type": "boolean"` fails lint on the chart's own default (measured).
        """
        values = (_HELM_ROOT / "values.yaml").read_text()
        assert re.search(r"^      state_enabled:\s*(null|~)\s*$", values, re.M), (
            "values.yaml should declare `state_enabled: null` so the default is "
            "discoverable and `hasKey` is false until an operator sets it."
        )
        schema = json.loads((_HELM_ROOT / "values.schema.json").read_text())
        enc = schema["$defs"]["apiConfig"]["properties"]["encryption"]["properties"]
        assert "state_enabled" in enc, (
            "values.schema.json uses additionalProperties: false, so an operator "
            "setting this would be refused by `helm lint` without a schema entry."
        )
        assert enc["state_enabled"]["type"] == ["boolean", "null"], (
            "the type must admit null, or `helm lint` rejects the chart's own "
            f"`state_enabled: null` default. Got {enc['state_enabled']!r}"
        )


def _render_line() -> str | None:
    for raw in (TEMPLATES / "configmap-api.yaml").read_text().splitlines():
        stripped = raw.strip()
        if stripped.startswith("state_enabled:"):
            return raw
    return None


class TestBothApiUrlSitesResolveThroughOneHelper:
    """#47: the web container and the storage-rewrite init container must agree."""

    def test_every_api_url_value_is_the_helper(self) -> None:
        body = (TEMPLATES / "deployment-web.yaml").read_text()
        lines = body.splitlines()
        values = [
            lines[i + 1].strip()
            for i, line in enumerate(lines)
            if line.strip() == "- name: API_URL" and i + 1 < len(lines)
        ]
        assert len(values) == 2, (
            "expected exactly two API_URL env entries in deployment-web.yaml (the web "
            f"container and the storage-rewrite init container); found {len(values)}. "
            "If a third appeared it must go through the same helper."
        )
        expected = 'value: {{ include "terrapod.web.apiUrl" . | quote }}'
        assert values == [expected, expected], (
            "Both API_URL sites must resolve through `terrapod.web.apiUrl`. If they "
            "disagree the pod proxies storage reads to one host and serves everything "
            f"else from another -- #47. Got {values!r}"
        )

    def test_the_helper_is_operator_overridable(self) -> None:
        helpers = (TEMPLATES / "_helpers.tpl").read_text()
        block = helpers.split('{{- define "terrapod.web.apiUrl" -}}')[-1]
        assert ".Values.web.apiUrl" in block, (
            "`web.apiUrl` should override the computed in-cluster default, so the BFF "
            "is not alone in being hardcoded to http:// while `listener.apiUrl` has "
            "always been an operator value (#2840)."
        )
        schema = json.loads((_HELM_ROOT / "values.schema.json").read_text())
        assert "apiUrl" in schema["properties"]["web"]["properties"], (
            "values.schema.json is additionalProperties: false, so setting web.apiUrl "
            "would be refused by `helm lint` without a schema entry."
        )
