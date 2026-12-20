"""The learning loop: approver edits and rejections become candidate evaluation cases.

Every decision is stored with the proposal it was about (support.approvals and
support.proposals). These are the hardest real examples, so `copilot eval harvest` turns each
edited or rejected approval into a draft case: the ticket as it came in, the triage it got,
what the copilot proposed, and what the person decided instead. A person then checks the draft,
replaces the real customer with a `customer:` description of the facts that mattered, and moves
it into eval/tickets.yaml.

Ticket text is masked with the same recognisers as logs and traces (emails, phone numbers,
card and account numbers), but it can still name people or companies: candidates are written to
eval/candidates/, which git ignores, and need reading before they go anywhere else.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection

from copilot.masking import masker

_QUERY = """
SELECT a.id AS approval_id, a.status, a.required_role, a.comment, a.edited_params,
       a.decided_by IS NOT NULL AS decided, a.decided_at,
       p.action_type, p.params, p.rationale,
       t.id AS ticket_id, t.ref, t.channel, t.subject, t.language,
       i.category, i.product_area, i.urgency, i.summary, i.search_query,
       (SELECT body FROM support.messages m WHERE m.ticket_id = t.id AND m.direction = 'inbound'
         ORDER BY m.id LIMIT 1) AS message,
       (SELECT array_agg(DISTINCT split_part(e.chunk_id, ':', 1))
          FROM support.issue_evidence e WHERE e.issue_id = i.id AND NOT e.is_policy) AS cited
  FROM support.approvals a
  JOIN support.proposals p ON p.id = a.proposal_id
  JOIN support.tickets t ON t.id = a.ticket_id
  LEFT JOIN support.issues i ON i.id = p.issue_id
 WHERE a.status IN ('edited', 'rejected')
   AND a.decided_at >= now() - make_interval(days => %s)
 ORDER BY a.decided_at
"""


def harvest(conn: Connection, *, days: int = 30) -> list[dict[str, Any]]:
    """Draft cases for edited and rejected approvals decided in the last `days` days."""
    m = masker()
    out = []
    for row in conn.execute(_QUERY, [days]).fetchall():
        rejected = row["status"] == "rejected"
        issue = {
            "category": row["category"] or "general_question",
            "area": row["product_area"] or "general",
            "urgency": row["urgency"] or "normal",
            "summary": m.text(row["summary"] or ""),
            "query": m.text(row["search_query"] or ""),
            "must_cite": sorted(row["cited"] or []),
        }
        if not rejected:
            issue["action"] = row["action_type"]
            issue["action_params"] = m.value(row["edited_params"] or {})
        case = {
            "id": f"harvest-{row['ref']}-{row['approval_id']}".lower(),
            "kind": "standard" if (row["language"] or "en") == "en" else "non_english",
            "channel": row["channel"],
            "language": row["language"] or "en",
            "customer": None,
            "subject": m.text(row["subject"]) if row["subject"] else None,
            "message": m.text(row["message"] or ""),
            "issues": [issue],
            # A rejection says the action should not have been proposed at all; an edit says the
            # action was right but its parameters were not, so the person still decides.
            "expect": ({"route": "draft_ready", "allowed_actions": []} if rejected else
                       {"route": "awaiting_approval", "approver": row["required_role"],
                        "allowed_actions": [row["action_type"]]}),
            "notes": "Harvested; describe the customer facts that mattered under customer:.",
        }
        source = {
            "ticket": row["ref"], "approval_id": row["approval_id"], "verdict": row["status"],
            "role": row["required_role"],
            "decided_at": row["decided_at"].isoformat() if row["decided_at"] else None,
            "proposed": {"type": row["action_type"], "params": m.value(row["params"]),
                         "rationale": m.text(row["rationale"] or "")},
            "edited_params": m.value(row["edited_params"]) if row["edited_params"] else None,
            "comment": m.text(row["comment"]) if row["comment"] else None,
        }
        out.append({"case": case, "source": source})
    return out
