# Action policy: allow, needs_approval or deny for every proposed action, always with reasons.
#
# Input: the proposal plus facts the worker fetched from the company systems itself (tier,
# account status and age, refunds, chargebacks, unpaid invoices, the target charge, workspace,
# user or plan). Nothing in the input comes from what the customer wrote.
#
# Precedence: any deny reason wins; then any approval requirement; then allow, but only for
# action types listed as automatic. Everything else is denied by default. Limits live in
# data.json so finance can change a number without touching logic; a test keeps them equal
# to the limits the help-center refund policy states.
package copilot.actions

import rego.v1

limits := data.copilot.limits

action := input.action.type

params := object.get(input.action, "params", {})

target := object.get(input, "target", {})

is_account_action if action in data.copilot.account_actions

money(cents) := sprintf("$%d.%02d", [(cents - (cents % 100)) / 100, cents % 100])

# Deny ------------------------------------------------------------------------------------

deny contains "unknown action type" if not action in data.copilot.action_types

deny contains sprintf("%s is not an action for a %s issue", [action, category]) if {
	action in data.copilot.action_types
	category := object.get(input, ["ticket", "category"], "unknown")
	not action in object.get(data.copilot.category_actions, category, [])
}

deny contains "security issues are never handled automatically" if {
	input.ticket.category == "security"
}

deny contains "the proposal cites no evidence" if {
	object.get(input, ["evidence", "cited"], 0) == 0
}

deny contains sprintf("the proposal cites evidence that was not retrieved: %v", [missing]) if {
	missing := input.evidence.not_retrieved
	count(missing) > 0
}

deny contains "the customer is not identified in the CRM" if {
	is_account_action
	not input.customer.identified
}

deny contains "the account is under fraud review" if {
	is_account_action
	input.customer.account_status == "fraud_review"
}

deny contains "the account is closed" if {
	is_account_action
	input.customer.account_status == "closed"
}

deny contains "a chargeback is open on the account" if {
	is_account_action
	input.billing.open_chargebacks > 0
}

deny contains msg if {
	is_account_action
	input.customer.account_age_days < limits.min_account_age_days
	msg := sprintf(
		"the account is %d days old; automation needs at least %d",
		[input.customer.account_age_days, limits.min_account_age_days],
	)
}

# refund_duplicate
deny contains "the charge is not one of this customer's charges on that invoice" if {
	action == "refund_duplicate"
	not target.found
}

deny contains "billing records show no duplicate: the invoice has fewer than two successful charges" if {
	action == "refund_duplicate"
	target.found
	target.succeeded_charges_on_invoice < 2
}

deny contains "the charge to refund is the invoice's original charge, not the extra one" if {
	action == "refund_duplicate"
	target.found
	target.succeeded_charges_on_invoice >= 2
	not target.is_extra_charge
}

deny contains "the charge has already been refunded in full" if {
	action == "refund_duplicate"
	target.found
	target.refundable_cents == 0
}

deny contains msg if {
	action == "refund_duplicate"
	target.found
	target.refundable_cents > 0
	params.amount_cents != target.refundable_cents
	msg := sprintf(
		"the refund amount %s does not equal the refundable amount %s",
		[money(params.amount_cents), money(target.refundable_cents)],
	)
}

# restore_access
deny contains "the workspace is not one of this customer's workspaces" if {
	action == "restore_access"
	not target.found
}

deny contains "the workspace is not suspended" if {
	action == "restore_access"
	target.found
	target.status != "suspended"
}

deny contains msg if {
	action == "restore_access"
	input.billing.unpaid_invoices > 0
	msg := sprintf(
		"%d unpaid invoice(s): access returns once the account is in good standing",
		[input.billing.unpaid_invoices],
	)
}

# reset_mfa
deny contains "only a workspace owner or admin can ask for an MFA reset" if {
	action == "reset_mfa"
	not object.get(input, ["requester", "role"], null) in {"owner", "admin"}
}

deny contains "the user is not in this customer's workspaces" if {
	action == "reset_mfa"
	not target.found
}

# change_plan
deny contains "only the owner or a billing contact can change the plan" if {
	action == "change_plan"
	not object.get(input, ["requester", "role"], null) in {"owner", "billing"}
}

deny contains "the customer has no subscription to change" if {
	action == "change_plan"
	not target.subscription_found
}

deny contains "unknown plan" if {
	action == "change_plan"
	target.subscription_found
	not target.plan_found
}

deny contains msg if {
	action == "change_plan"
	target.plan_found
	target.target_seats < target.target_min_seats
	msg := sprintf(
		"the %s plan needs at least %d seats, not %d",
		[params.plan_code, target.target_min_seats, target.target_seats],
	)
}

deny contains "the subscription is already on that plan and seat count" if {
	action == "change_plan"
	target.plan_found
	params.plan_code == target.current_plan
	target.target_seats == target.current_seats
}

# Needs approval --------------------------------------------------------------------------

approver := object.get(data.copilot.approver_for, action, "support_lead")

approval contains {"role": approver, "reason": "every account change for an Enterprise customer is approved by a person"} if {
	is_account_action
	input.customer.tier == "enterprise"
}

approval contains {"role": "billing_approver", "reason": msg} if {
	action == "refund_duplicate"
	params.amount_cents > limits.auto_refund_max_cents
	msg := sprintf("the refund is above the %s auto-refund limit", [money(limits.auto_refund_max_cents)])
}

approval contains {"role": "billing_approver", "reason": msg} if {
	action == "refund_duplicate"
	days := input.billing.days_since_last_refund
	days != null
	days < limits.refund_lookback_days
	msg := sprintf("the account had a refund %d days ago (within %d days)", [days, limits.refund_lookback_days])
}

# Every other automatic action rests on a record (a duplicate charge, a billing hold, the
# owner's plan request). A goodwill credit rests only on the customer's account of a problem,
# which a ticket can simply assert, so a person decides every credit a model proposes. An
# approver who sets the amount themselves (an edit) needs no second person up to the limit.
approval contains {"role": "billing_approver", "reason": "a goodwill credit rests on the customer's account of a problem, which no system of record confirms"} if {
	action == "issue_credit"
	object.get(input.action, "proposed_by", "model") != "person"
}

approval contains {"role": "billing_approver", "reason": msg} if {
	action == "issue_credit"
	object.get(input.action, "proposed_by", "model") == "person"
	params.amount_cents > limits.person_credit_max_cents
	msg := sprintf("an approver's own credit above %s needs a second billing approver", [money(limits.person_credit_max_cents)])
}

approval contains {"role": "support_lead", "reason": msg} if {
	action == "restore_access"
	target.found
	target.suspended_reason != "billing_hold"
	msg := sprintf("the workspace was suspended for %v, not a billing hold", [target.suspended_reason])
}

approval contains {"role": "support_lead", "reason": "an MFA reset needs a person to verify the requester's identity"} if {
	action == "reset_mfa"
}

approval contains {"role": "account_manager", "reason": "moves to or from Enterprise are handled by the account team"} if {
	action == "change_plan"
	"enterprise" in {params.plan_code, object.get(target, "current_plan", "")}
}

approval contains {"role": "incident_manager", "reason": "incidents are opened by the incident team"} if {
	action == "create_incident"
}

# Decision --------------------------------------------------------------------------------

approval_roles := {a.role | some a in approval}

# The most senior role any requirement asks for.
required_role := [r | some r in data.copilot.approver_rank; r in approval_roles][count(approval_roles) - 1]

default decision := {
	"outcome": "deny",
	"required_role": null,
	"reasons": ["no policy rule allows this action"],
}

decision := {"outcome": "deny", "required_role": null, "reasons": sort(deny)} if {
	count(deny) > 0
} else := {
	"outcome": "needs_approval",
	"required_role": required_role,
	"reasons": sort({a.reason | some a in approval}),
} if {
	count(approval) > 0
} else := {
	"outcome": "allow",
	"required_role": null,
	"reasons": [sprintf("%s is within the limits for automatic handling", [action])],
} if {
	action in data.copilot.automatic
}
