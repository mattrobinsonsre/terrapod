"""Auto-merge pins the merge to the head the gate evaluated (#2805).

Without the SHA, a push that lands before Terrapod records it is merged with
no plan or apply of its own. Both providers refuse a mismatched SHA with a 409.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from terrapod.services import github_service, gitlab_service, vcs_auto_merge
from terrapod.services.vcs_provider import PRMergeResult

HEAD = "a" * 40
PROVIDERS = pytest.mark.parametrize(
    ("provider", "module"),
    [("github", github_service), ("gitlab", gitlab_service)],
    ids=["github", "gitlab"],
)


def _sess() -> SimpleNamespace:
    return SimpleNamespace(repo="acme/infra", pr_number=42, head_sha=HEAD, state="open")


@PROVIDERS
async def test_the_merge_names_the_head_the_gate_evaluated(monkeypatch, provider, module):
    merge = AsyncMock(return_value=PRMergeResult(merged=True, sha="m" * 40))
    monkeypatch.setattr(module, "merge_pull_request", merge)
    conn = SimpleNamespace(provider=provider)

    await vcs_auto_merge._execute_merge(conn, _sess(), "squash")

    merge.assert_awaited_once()
    assert merge.await_args.args == (conn, "acme", "infra", 42, "squash")
    assert merge.await_args.kwargs == {"sha": HEAD}


@PROVIDERS
async def test_a_head_moved_refusal_leaves_the_session_open(monkeypatch, provider, module):
    refused = PRMergeResult(merged=False, error_reason="409: Head branch was modified.")
    monkeypatch.setattr(module, "merge_pull_request", AsyncMock(return_value=refused))
    sess = _sess()

    await vcs_auto_merge._execute_merge(SimpleNamespace(provider=provider), sess, "merge")

    assert sess.state == "open"
