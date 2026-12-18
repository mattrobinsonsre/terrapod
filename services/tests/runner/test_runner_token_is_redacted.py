"""The run's own runner token is registered with the log redactor.

`_register_workspace_secrets`' docstring draws the line at "protected by
MECHANISM rather than by scrubbing": `exec_subprocess.run` removes
`TP_AUTH_TOKEN` from the child's environment, so the engine and its provider
plugins never hold it and there is nothing to redact.

An execution hook is the exception, and the reason this exists. It is handed
`os.environ.copy()` at every call site, deliberately -- docs/execution-hooks.md
promises a hook "can read the run's environment ... and the short-lived runner
API token" -- so the one credential the scrub protects is the one a hook holds
legitimately. Since #2867 a hook's output is written through `sys.stdout.write`
into the durable `{phase}-log` artifact rather than only the live stream, so a
hook running `env` or `set -x` would persist the token for
`run_artifacts_retention_days` (default 90).

This asserts the WIRING, not the helper: `register_secret` is already covered,
and the defect was that nothing called it for this value.
"""

from __future__ import annotations

import ast
import pathlib

_ENTRYPOINT = pathlib.Path(__file__).resolve().parents[2] / "terrapod/runner/job_entrypoint.py"


def _run_body_source() -> str:
    tree = ast.parse(_ENTRYPOINT.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == "_run_body":
            seg = ast.get_source_segment(_ENTRYPOINT.read_text(), node)
            assert seg, "could not read _run_body's source"
            return seg
    raise AssertionError("_run_body not found -- has it been renamed?")


def test_the_runner_token_is_registered_with_the_redactor() -> None:
    """Derived from the AST rather than a text match, so a call that merely
    mentions the name in a comment does not satisfy it."""
    src = _run_body_source()
    tree = ast.parse(ast.unparse(ast.parse(src)))

    # The token reaches `register_secret` through a walrus binding, so the
    # env-var name is in the ASSIGNMENT and not in the call's arguments. Match on
    # the enclosing statement carrying both, which is what "this value is
    # registered" actually means -- a matcher over the call's args alone reports a
    # correct fix as missing.
    registers = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.stmt)
        and "TP_AUTH_TOKEN" in ast.unparse(n)
        and any(
            isinstance(c, ast.Call) and getattr(c.func, "attr", None) == "register_secret"
            for c in ast.walk(n)
        )
    ]
    assert registers, (
        "_run_body does not register TP_AUTH_TOKEN with the log redactor. A hook is "
        "handed the run's environment and its output now lands in the durable "
        "artifact, so an unregistered token is persisted in clear."
    )


def test_it_is_registered_before_any_hook_can_run() -> None:
    """Order matters: `register_secret` arms a module-level registry every
    `StreamRedactor` reads, so a hook that runs BEFORE the call is unprotected.
    `pre_init` is the earliest hook point."""
    full = _ENTRYPOINT.read_text()
    # The CALL's position, not the first mention of the name: the comment above
    # it names the variable too, and indexing that measured the comment rather
    # than the code -- which a mutation moving the call proved, by failing a
    # different test while this one passed.
    reg = full.index("_exec_subprocess.register_secret(")
    first_hook = full.index('run_point("pre_init"')
    assert reg < first_hook, (
        "TP_AUTH_TOKEN is registered after the first hook point can run, so a "
        "pre_init hook's output would not be redacted."
    )


def test_the_scrub_is_still_what_protects_the_engine() -> None:
    """The registration must not be read as replacing the scrub. The engine is
    protected by not holding the value at all, which is the stronger guarantee;
    this test fails if that scrub is removed on the strength of the redaction."""
    src = (_ENTRYPOINT.parent / "exec_subprocess.py").read_text()
    assert "TP_AUTH_TOKEN" in src, (
        "exec_subprocess no longer scrubs TP_AUTH_TOKEN from the child environment. "
        "Redaction is a backstop for the hook path, not a replacement for the scrub."
    )
