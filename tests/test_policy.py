"""The policy as code: OPA's own unit tests, and the help center saying what OPA enforces."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from copilot.config import PROJECT_ROOT
from copilot.policy.client import policy_version

POLICIES = PROJECT_ROOT / "policies"
DATA = json.loads((POLICIES / "copilot" / "data.json").read_text())


@pytest.mark.skipif(shutil.which("opa") is None, reason="opa binary not on PATH")
def test_rego_unit_tests_pass():
    proc = subprocess.run(["opa", "test", str(POLICIES), "-v"], capture_output=True, text=True,
                          timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.skipif(shutil.which("opa") is None, reason="opa binary not on PATH")
def test_rego_is_formatted():
    proc = subprocess.run(["opa", "fmt", "--list", str(POLICIES)], capture_output=True, text=True,
                          timeout=60)
    assert proc.stdout.strip() == "", f"run `opa fmt -w policies`: {proc.stdout}"


def test_refund_policy_article_matches_the_enforced_limits():
    """Customers and agents read the article; OPA enforces data.json. They must agree."""
    text = (PROJECT_ROOT / "knowledge" / "policies" / "refund-policy.md").read_text()
    limits = DATA["limits"]
    dollars = lambda cents: f"${cents // 100:,}.{cents % 100:02d}"  # noqa: E731
    assert f"refunds of up to {dollars(limits['auto_refund_max_cents'])}" in text
    assert f"no refund in the last {limits['refund_lookback_days']} days" in text
    assert f"less than {limits['min_account_age_days']} days ago" in text
    assert "Every goodwill credit, whatever its size, is reviewed by a billing approver" in text
    assert f"an approver may add up to {dollars(limits['person_credit_max_cents'])} on their own" in text
    assert re.search(r"any refund on an Enterprise account are reviewed by a billing approver", text)


def test_every_action_type_has_an_approver_and_a_category():
    types = set(DATA["action_types"])
    assert set(DATA["approver_for"]) == types
    assert set(DATA["approver_for"].values()) <= set(DATA["approver_rank"])
    assert set().union(*DATA["category_actions"].values()) == types
    assert DATA["category_actions"]["security"] == [], "security cases are never acted on"


def test_policy_version_ignores_tests_and_tracks_rules(tmp_path):
    (tmp_path / "a.rego").write_text("package x\n")
    (tmp_path / "data.json").write_text("{}")
    v1 = policy_version(tmp_path)
    (tmp_path / "a_test.rego").write_text("package x_test\n")
    assert policy_version(tmp_path) == v1
    (tmp_path / "data.json").write_text('{"limits": 1}')
    assert policy_version(tmp_path) != v1
