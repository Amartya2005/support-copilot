# Action policy: decides allow, needs_approval or deny for every proposed action.
#
# Milestone 1 ships the safe default only: nothing is allowed until a rule explicitly
# allows it. The business rules (auto-refund limit, Enterprise approval, deny on fraud
# review / chargeback / new account, security never automatic) arrive in milestone 3,
# each with boundary tests, and with their limits in data.json so finance can change a
# number without touching logic.
package copilot.actions

default decision := {
	"outcome": "deny",
	"required_role": null,
	"reasons": ["no policy rule allows this action yet"],
}
