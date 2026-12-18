package copilot.actions_test

import data.copilot.actions

test_unknown_actions_are_denied if {
	d := actions.decision with input as {"action": {"type": "refund_duplicate", "params": {"amount_cents": 100}}}
	d.outcome == "deny"
	count(d.reasons) > 0
}

test_empty_input_is_denied if {
	actions.decision.outcome == "deny" with input as {}
}
