"""Unit tests for the drift guardrail (#922).

check_drift is pure — synthetic prev/curr manifests + a small health config,
no offer files. It's the scheduled-job logic that decides whether a freshly
generated sheet is safe to publish over the last good one.
"""

from __future__ import annotations

import json
import sys

import yaml

from pricegen.drift import check_drift, main


def _recipe(name, rows, unmapped=None, pmax=100.0, provider=None):
    r = {
        "recipe": name,
        "rows": rows,
        "unmapped": unmapped or {},
        "price_min": 0.1,
        "price_max": pmax,
    }
    # Only when asked, so every pre-existing fixture stays exactly as it was —
    # a recipe with no provider can never match `not_reported`.
    if provider is not None:
        r["provider"] = provider
    return r


def _manifest(*recipes):
    return {"recipes": list(recipes)}


_HEALTH = {
    "min_rows": {"aws_db_instance": 1000, "gcp": 50},
    "row_delta_fraction": 0.5,
    "price_swing_factor": 10,
    "known_unmapped": {"aws_db_instance": {"match.engine": ["Aurora", "Db2"]}},
}


def test_no_drift_is_clean():
    m = _manifest(_recipe("aws_db_instance", 3200))
    r = check_drift(m, m, _HEALTH)
    assert not r.blocked and r.findings == []


def test_coverage_collapse_below_floor_blocks():
    prev = _manifest(_recipe("aws_db_instance", 3200))
    curr = _manifest(_recipe("aws_db_instance", 0))  # family regex stopped matching
    r = check_drift(prev, curr, _HEALTH)
    assert r.blocked
    assert "floor" in r.findings[0].message


def test_recipe_vanished_blocks():
    prev = _manifest(_recipe("aws_db_instance", 3200), _recipe("gcp", 90))
    curr = _manifest(_recipe("aws_db_instance", 3200))
    r = check_drift(prev, curr, _HEALTH)
    assert r.blocked
    assert any(f.recipe == "gcp" and "vanished" in f.message for f in r.findings)


def test_new_unmapped_value_warns():
    prev = _manifest(_recipe("aws_db_instance", 3200))
    curr = _manifest(
        _recipe("aws_db_instance", 3200, unmapped={"match.engine": {"Neptune|": 5}})
    )
    r = check_drift(prev, curr, _HEALTH)
    assert not r.blocked  # a warn, not a block
    assert any("Neptune" in f.message and f.severity == "warn" for f in r.findings)


def test_known_unmapped_value_is_allowed():
    prev = _manifest(_recipe("aws_db_instance", 3200))
    # Aurora + Db2 are on the allowlist -> no warning.
    curr = _manifest(
        _recipe(
            "aws_db_instance",
            3200,
            unmapped={"match.engine": {"Aurora MySQL|": 3, "Db2|Standard": 2}},
        )
    )
    r = check_drift(prev, curr, _HEALTH)
    assert r.findings == []


def test_unmapped_value_seen_last_publish_does_not_re_warn():
    prev = _manifest(
        _recipe("aws_db_instance", 3200, unmapped={"match.engine": {"Weird|": 1}})
    )
    curr = _manifest(
        _recipe("aws_db_instance", 3200, unmapped={"match.engine": {"Weird|": 1}})
    )
    r = check_drift(prev, curr, _HEALTH)
    assert r.findings == []  # not new -> no warn


def test_large_row_move_warns():
    prev = _manifest(_recipe("aws_db_instance", 3200))
    curr = _manifest(_recipe("aws_db_instance", 1500))  # -53%, above floor but big move
    r = check_drift(prev, curr, _HEALTH)
    assert not r.blocked
    assert any("row count moved" in f.message for f in r.findings)


def test_price_swing_warns():
    prev = _manifest(_recipe("aws_db_instance", 3200, pmax=100.0))
    curr = _manifest(_recipe("aws_db_instance", 3200, pmax=2000.0))  # 20x
    r = check_drift(prev, curr, _HEALTH)
    assert any("price swung" in f.message for f in r.findings)


def test_issue_body_groups_by_severity():
    prev = _manifest(_recipe("aws_db_instance", 3200), _recipe("gcp", 90))
    curr = _manifest(
        _recipe("aws_db_instance", 0, unmapped={"match.engine": {"Neptune|": 1}})
    )
    body = check_drift(prev, curr, _HEALTH).issue_body()
    assert "Blocking" in body and "Warnings" in body
    assert "gcp" in body and "aws_db_instance" in body


class TestAnAbsenceIsAttributedToTheShardThatFailed:
    """Telling "nothing fetched it" apart from "the vendor withdrew it" (#2808).

    Both BLOCK, and must keep blocking — either is a reason not to publish. What
    differs is the disposition the reader has to reach for: re-run the shard, or
    update the recipes. #2807 reported a rate-limited azure shard as eight
    families that had "vanished from the sheet (was 86287 rows)", which sent the
    investigation after a withdrawn SKU family that never existed.

    The manifest records each recipe's provider, so the attribution is read off
    the data rather than guessed from the recipe's name.
    """

    def test_an_absence_whose_shard_did_not_report_says_so(self):
        prev = _manifest(
            _recipe("azurerm_linux_virtual_machine", 86287, provider="azure")
        )
        curr = _manifest()
        r = check_drift(prev, curr, _HEALTH, frozenset({"azure"}))
        assert r.blocked
        (f,) = r.findings
        assert "not fetched" in f.message and "azure shard did not report" in f.message
        assert "vanished" not in f.message

    def test_a_genuine_withdrawal_is_still_called_vanished(self):
        """The other direction: the shard reported, so the family really is gone."""
        prev = _manifest(
            _recipe("azurerm_linux_virtual_machine", 86287, provider="azure")
        )
        curr = _manifest()
        r = check_drift(prev, curr, _HEALTH, frozenset())
        assert r.blocked
        assert "vanished" in r.findings[0].message

    def test_one_provider_failing_does_not_excuse_another(self):
        """Feeding the exemption what it must refuse: a failed azure shard says
        nothing about an aws family going missing."""
        prev = _manifest(
            _recipe("aws_db_instance", 3200, provider="aws"),
            _recipe("azurerm_public_ip", 74, provider="azure"),
        )
        curr = _manifest()
        r = check_drift(prev, curr, _HEALTH, frozenset({"azure"}))
        by = {f.recipe: f.message for f in r.findings}
        assert "not fetched" in by["azurerm_public_ip"]
        assert "vanished" in by["aws_db_instance"]

    def test_an_attributed_absence_still_blocks(self):
        """A failed shard is as good a reason not to publish as a withdrawal, so
        downgrading it to a warning would publish a sheet missing a whole cloud."""
        prev = _manifest(_recipe("azurerm_managed_disk", 2729, provider="azure"))
        r = check_drift(prev, _manifest(), _HEALTH, frozenset({"azure"}))
        assert r.blocked

    def test_a_recipe_with_no_recorded_provider_is_unaffected(self):
        """Manifests published before the provider key existed still read
        correctly rather than matching every attribution."""
        prev = _manifest(_recipe("aws_db_instance", 3200))
        r = check_drift(prev, _manifest(), _HEALTH, frozenset({"aws"}))
        assert "vanished" in r.findings[0].message

    def test_the_flag_reaches_the_check(self, tmp_path, monkeypatch):
        """The CALL SITE, not the function. Every test above drives `check_drift`
        directly, so dropping `main`'s `--not-reported` wiring left all of them
        green — the workflow would pass the providers and nothing would read them.
        """
        prev = tmp_path / "prev.json"
        prev.write_text(
            json.dumps(_manifest(_recipe("azurerm_public_ip", 74, provider="azure")))
        )
        curr = tmp_path / "curr.json"
        curr.write_text(json.dumps(_manifest()))
        health = tmp_path / "health.yaml"
        health.write_text(yaml.safe_dump(_HEALTH))
        body = tmp_path / "body.md"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "drift",
                "--prev",
                str(prev),
                "--curr",
                str(curr),
                "--health",
                str(health),
                "--issue-body",
                str(body),
                "--not-reported",
                "azure",
            ],
        )
        assert main() == 1  # still blocks
        assert "not fetched" in body.read_text()
