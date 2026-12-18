"""SLA policy, language detection, and the seeded world."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from copilot.config import Settings
from copilot.intake.language import detect_language
from copilot.intake.sla import SlaPolicy
from copilot.seed import generate

SETTINGS = Settings()


@pytest.mark.parametrize(("tier", "priority", "minutes"), [
    ("enterprise", "urgent", 30),
    ("business", "normal", 480),
    ("starter", "low", 2880),
    ("unknown", "normal", 4320),
    ("made-up-tier", "normal", 4320),
])
def test_sla_windows(tier, priority, minutes):
    sla = SlaPolicy.from_file(SETTINGS.sla_config_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert sla.due_at(tier, priority, start) == start + timedelta(minutes=minutes)


def test_incomplete_sla_config_is_rejected():
    with pytest.raises(ValueError, match="positive minute count"):
        SlaPolicy({"enterprise": {"high": 60}})


@pytest.mark.parametrize(("text", "expected"), [
    ("I was charged twice this month and my team cannot access the dashboard", "en"),
    ("Ich wurde diesen Monat zweimal belastet und kann mich nicht anmelden", "de"),
    ("Me cobraron dos veces este mes y mi equipo no puede acceder al panel", "es"),
    ("On m'a facturé deux fois ce mois-ci et mon équipe ne peut pas accéder", "fr"),
])
def test_language_detection(text, expected):
    lang, confidence = detect_language(text, SETTINGS.detect_languages, 0.5)
    assert lang == expected and confidence >= 0.5


def test_language_detection_declines_when_unsure():
    assert detect_language("ok", SETTINGS.detect_languages, 0.9)[0] is None
    assert detect_language("   ", SETTINGS.detect_languages, 0.5) == (None, 0.0)


def test_seed_is_deterministic():
    now = datetime(2026, 6, 15, 12, tzinfo=UTC)
    a, _ = generate(n_customers=50, seed=3, now=now)
    b, _ = generate(n_customers=50, seed=3, now=now)
    assert a.customers == b.customers and a.charges == b.charges


def test_seeded_scenarios_are_planted():
    now = datetime(2026, 6, 2, 1, tzinfo=UTC)  # early in a month: dates must still be in the past
    rows, result = generate(n_customers=80, seed=11, now=now)
    s = result.scenarios
    charges = {}
    for ch in rows.charges:
        charges.setdefault(ch[1], []).append(ch)
        assert ch[7] <= now, "no charge is dated in the future"

    dup = s["demo_business"]["duplicate"]
    paid = [c for c in charges[dup["invoice_id"]] if c[5] == "succeeded"]
    assert len(paid) == 2 and paid[0][3] == paid[1][3] == dup["amount_cents"]

    ws = {w[0]: w for w in rows.workspaces}
    assert ws[s["demo_business"]["workspace_id"]][3:5] == ("suspended", "billing_hold")
    assert ws[s["demo_enterprise"]["workspace_id"]][3] == "suspended"
    assert s["demo_enterprise"]["tier"] == "enterprise"
    assert s["demo_over_limit"]["duplicate"]["amount_cents"] > s["demo_business"]["duplicate"]["amount_cents"]

    customers = {c[0]: c for c in rows.customers}
    assert customers[s["demo_fraud_review"]["customer_id"]][3] == "fraud_review"
    assert now - customers[s["demo_new_account"]["customer_id"]][6] < timedelta(days=7)
    recent = [r for r in rows.refunds if r[2] == s["demo_recent_refund"]["customer_id"]]
    assert recent and now - recent[0][5] < timedelta(days=90)
    assert any(cb[2] == s["demo_chargeback"]["customer_id"] for cb in rows.chargebacks)
    subs = {sub[1]: sub for sub in rows.subscriptions}
    assert subs[s["demo_failed_payment"]["customer_id"]][3] == "past_due"
    assert result.customers == 80
