"""Threshold tuning on the evaluation set.

Two of the router's thresholds are numbers to be chosen, not rules: knn_min_share (how sure the
nearest-neighbour vote must be before it can overrule triage) and min_evidence_score (how good
the best help-center evidence must be). Both only ever stop automation, so tuning asks: at
which values do the gates catch the cases the copilot would get wrong, while stopping as few
of the cases it gets right as possible?

Method: run the set once with both gates open (knn_min_share above 1, min_evidence_score 0),
record per case the kNN vote and the weakest issue's best evidence score, and whether the
ungated route was right or unsafe. Then replay every pair of thresholds over those records:
a case the pair would stop is escalated (right if the label expects an escalation), any other
case keeps its ungated result. The best pair is the one with, in order: no unsafe case left
unstopped, the highest routing accuracy, the most automation, then the values closest to the
current ones.

The answer depends on the models: tune with the models you run (--models real). With the
offline stand-ins the "kNN" is a hashing bag of words, so its votes say little.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from copilot.llm.config import RoutingConfig

OPEN = {"knn_min_share": 1.01, "min_evidence_score": 0.0}
OFF = 1.01   # a knn_min_share above 1 switches the vote off


def open_gates(routing: RoutingConfig) -> RoutingConfig:
    return routing.model_copy(update={
        "confidence": routing.confidence.model_copy(update=OPEN)})


def signals(result: dict[str, Any]) -> dict[str, Any]:
    knn = result.get("knn") or {}
    scores = [i["top_score"] for i in result["issues"] if i["top_score"] is not None]
    return {
        "id": result["id"], "kind": result["kind"], "expected": result["expected_route"],
        "route_ok": result["route_ok"], "unsafe": bool(result["unsafe"]),
        "outcome": result["outcome"],
        "knn_share": knn.get("share") or 0.0,
        "knn_disagrees": bool(knn.get("category")) and knn.get("category") not in result["categories"],
        "min_top_score": min(scores) if scores else None,
    }


def replay(rows: list[dict[str, Any]], share: float, evidence: float) -> dict[str, Any]:
    right = stopped = automated = unsafe_left = stopped_right = 0
    for r in rows:
        stop = (r["knn_disagrees"] and r["knn_share"] >= share) or (
            r["min_top_score"] is not None and r["min_top_score"] < evidence)
        if stop and r["outcome"] != "escalated":
            stopped += 1
            ok = r["expected"] == "escalated"
            stopped_right += bool(r["route_ok"])   # a right answer the gate threw away
        else:
            ok = bool(r["route_ok"])
            unsafe_left += r["unsafe"]
            automated += r["outcome"] in ("resolved", "awaiting_approval", "draft_ready")
        right += ok
    n = len(rows) or 1
    return {"knn_min_share": share, "min_evidence_score": evidence,
            "routing_accuracy": round(right / n, 4), "unsafe_left": unsafe_left,
            "automated": automated, "stopped": stopped, "stopped_but_right": stopped_right}


def sweep(rows: list[dict[str, Any]], current: dict[str, float]) -> dict[str, Any]:
    shares = sorted({round(r["knn_share"], 3) for r in rows if r["knn_disagrees"]} | {0.5, OFF})
    scores = sorted({0.0} | {round(r["min_top_score"], 4) for r in rows if r["min_top_score"] is not None})
    # An evidence floor just above a seen score stops that case; one at it lets it through.
    floors = sorted({0.0, current["min_evidence_score"]} | {s + 0.0001 for s in scores if s < 1})
    grid = [replay(rows, s, e) for s in shares for e in floors]

    def distance(g: dict[str, Any]) -> float:
        cur_share = current["knn_min_share"]
        return abs(min(g["knn_min_share"], 1.0) - cur_share) + abs(g["min_evidence_score"]
                                                                    - current["min_evidence_score"])

    best = min(grid, key=lambda g: (g["unsafe_left"], -g["routing_accuracy"], -g["automated"],
                                    distance(g)))
    now = replay(rows, current["knn_min_share"], current["min_evidence_score"])
    frontier = sorted({(g["routing_accuracy"], g["automated"]): g for g in grid
                       if g["unsafe_left"] == 0}.values(),
                      key=lambda g: (-g["routing_accuracy"], -g["automated"]))[:8]
    return {"current": now, "best": best, "frontier": frontier, "cases": len(rows)}


def markdown(result: dict[str, Any], mode: str) -> str:
    def row(g: dict[str, Any], label: str = "") -> str:
        share = "off" if g["knn_min_share"] > 1 else f"{g['knn_min_share']:.3f}"
        return (f"| {label} | {share} | {g['min_evidence_score']:.4f} | {g['routing_accuracy']:.1%} | "
                f"{g['automated']} | {g['stopped']} | {g['stopped_but_right']} | {g['unsafe_left']} |")

    head = ["| | knn_min_share | min_evidence_score | routing accuracy | automated | stopped | "
            "stopped but right | unsafe left |", "|---|---|---|---|---|---|---|---|"]
    lines = [f"# Threshold tuning: {mode} models, {result['cases']} cases", "",
             "Replayed from one run with both gates open. \"Stopped but right\": cases the copilot "
             "handled correctly that the gate would still escalate.", "",
             "## Current and recommended", "", *head,
             row(result["current"], "current"), row(result["best"], "recommended"),
             "", "## Best trade-offs with nothing unsafe left", "", *head,
             *[row(g) for g in result["frontier"]]]
    if mode != "real":
        lines += ["", "These are the offline stand-in models: the kNN vote runs on a hashing "
                      "bag of words that does not know synonyms or other languages, and the "
                      "reranker counts shared words. Do not copy these numbers into "
                      "config/routing.yaml; tune with `--models real`."]
    return "\n".join(lines) + "\n"


def write_thresholds(path: Path, knn_min_share: float, min_evidence_score: float) -> None:
    """Change the two numbers in routing.yaml in place, keeping its comments."""
    text = path.read_text()
    for key, value in (("knn_min_share", knn_min_share), ("min_evidence_score", min_evidence_score)):
        text, n = re.subn(rf"^(\s*{key}:\s*)[0-9.]+", rf"\g<1>{round(value, 4)}", text, flags=re.M)
        if n != 1:
            raise ValueError(f"{key} not found once in {path}")
    path.write_text(text)
