"""Reconcile existing quotes after their source line is split.

A quote records the text an editor selected from one accepted revision. When
that line is later found to carry two voices, the editor splits it into
sub-segments and confirms each part. Every old quote then has to be checked
against the current *confirmed* (active accepted) sub-segments in its split
lineage:

* exactly one sub-segment owns the excerpt (text found in one part only) ->
  ``confirmable``. After an explicit human confirmation the old excerpt is
  carried forward: its selected text is kept, while new publication evidence
  uses the confirmed sub-segment's speaker and timecode;
* the excerpt reaches two different speakers, is verbatim-found in several
  sub-segments, matches no part, or no accepted part exists yet -> ``review``
  (the proof must keep showing "needs check"); publication stays blocked
  until the editor re-selects an excerpt from a specific part;
* a confirmed carry stays effective while its target remains an active
  accepted revision. Splitting or replacing that target again invalidates the
  carry and the quote returns to the worklist for another check round.

Committed editions are immutable snapshots taken at publication time; this
module never rewrites them, so a published old edition keeps playing the
voice that was originally selected.
"""

import re
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher

from ..review import editorial
from ..storage.ledger import RuleError, allocate, require, text_field

EVENT_CHECK = "check"
EVENT_CONFIRM = "confirm"

STATUS_DIRECT = "direct"
STATUS_DISPUTED = "disputed"
STATUS_SUPERSEDED = "superseded"
STATUS_PENDING_PARTS = "pending_parts"
STATUS_REVIEW = "review"
STATUS_CONFIRMABLE = "confirmable"
STATUS_CARRIED = "carried"

STATUS_LABELS = {
    STATUS_DIRECT: "Original line still active",
    STATUS_DISPUTED: "Open objection",
    STATUS_SUPERSEDED: "Revision replaced",
    STATUS_PENDING_PARTS: "Awaiting confirmed parts",
    STATUS_REVIEW: "Needs check",
    STATUS_CONFIRMABLE: "One sub-segment · confirm carry",
    STATUS_CARRIED: "Carried to confirmed sub-segment",
}

REASON_TEXT = {
    "open_objection": "An open objection blocks the selected revision.",
    "base_superseded": "The selected revision was replaced by a correction or an upheld objection; select a new excerpt.",
    "no_confirmed_parts": "The split has no accepted sub-segment yet; accept the split parts first.",
    "crosses_speakers": "The old excerpt reaches more than one speaker across the split parts.",
    "multiple_text_matches": "The old excerpt text can be found in several sub-segments.",
    "no_text_match": "No confirmed sub-segment contains the old excerpt's text.",
    "carry_target_retired": "The previously confirmed sub-segment was split or replaced; re-check the old excerpt.",
    "carry_target_disputed": "The previously confirmed sub-segment now has an open objection.",
    "carry_missing": "The previously confirmed sub-segment no longer exists.",
}

WORD_RE = re.compile(r"\w+", re.UNICODE)
NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
FUZZY_COVERAGE = 0.75


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def match_norm(value):
    """Case-folded text with punctuation treated as spacing for matching."""
    return " ".join(NON_WORD_RE.sub(" ", value.casefold()).split())


def tokens(value):
    return WORD_RE.findall(value.casefold())


def text_relation(excerpt, part_text):
    """How strongly an old excerpt is attributable to one split part.

    ``exact`` means one normalized string is a contiguous substring of the
    other (the excerpt is literally findable in the part, or the part's
    wording is a fragment of the selected excerpt). Otherwise an ordered
    token coverage ratio decides a fuzzy relation.
    """
    envelope, candidate = match_norm(excerpt), match_norm(part_text)
    excerpt_tokens, part_tokens = tokens(excerpt), tokens(part_text)
    if not envelope or not candidate or not excerpt_tokens:
        return {"kind": "none", "exact": False, "coverage": 0.0}
    if envelope in candidate:
        kind = "excerpt_in_part"
    elif candidate in envelope:
        kind = "part_in_excerpt"
    else:
        kind = None
    matcher = SequenceMatcher(a=excerpt_tokens, b=part_tokens, autojunk=False)
    matched_tokens = sum(block.size for block in matcher.get_matching_blocks())
    coverage = round(matched_tokens / len(excerpt_tokens), 3)
    ratio = round(matcher.ratio(), 3)
    if kind is not None:
        return {"kind": kind, "exact": True, "coverage": 1.0, "ratio": ratio}
    if coverage >= FUZZY_COVERAGE:
        return {"kind": "fuzzy", "exact": False, "coverage": coverage, "ratio": ratio}
    return {"kind": "none", "exact": False, "coverage": coverage, "ratio": ratio}


def compact_revision(state, row):
    return {
        "id": row["id"], "parent_id": row.get("parent_id"), "source_id": row["source_id"],
        "start_ms": row["start_ms"], "end_ms": row["end_ms"], "channel": row["channel"],
        "speaker": row["speaker"], "speaker_label": state["speakers"].get(row["speaker"], row["speaker"]),
        "text": row["text"], "status": row["status"],
        "active": editorial.is_active(state, row),
    }


def descendant_ids(state, root_id):
    """All revision ids reachable through successor edges from ``root_id``."""
    found = []
    stack = [root_id]
    seen = {root_id}
    while stack:
        parent = stack.pop()
        for child in state["successors"].get(parent, []):
            if child not in state["revisions"] or child in seen:
                continue
            seen.add(child)
            found.append(child)
            stack.append(child)
    return found


def carry_record(state, quote_id):
    return state.get("quote_carries", {}).get(quote_id)


def valid_carry(state, quote_id):
    """The current carry binding when its target is still publishable."""
    carry = carry_record(state, quote_id)
    if not carry:
        return None
    target = state["revisions"].get(carry["revision_id"])
    if target is None or not editorial.is_active(state, target) or target["status"] != "accepted":
        return None
    if editorial.open_disputes(state, target["id"]):
        return None
    return carry


def carry_snapshot(state, quote_id):
    carry = carry_record(state, quote_id)
    if not carry:
        return None
    target = state["revisions"].get(carry["revision_id"])
    snapshot = {key: carry[key] for key in ("quote_id", "revision_id", "event_id", "actor", "reason", "at")
                if key in carry}
    if target is None:
        snapshot.update({"valid": False, "invalid_reason": "carry_missing", "target": None})
    elif not editorial.is_active(state, target) or target["status"] != "accepted":
        snapshot.update({"valid": False, "invalid_reason": "carry_target_retired",
                         "target": compact_revision(state, target)})
    elif editorial.open_disputes(state, target["id"]):
        snapshot.update({"valid": False, "invalid_reason": "carry_target_disputed",
                         "target": compact_revision(state, target)})
    else:
        snapshot.update({"valid": True, "invalid_reason": None, "target": compact_revision(state, target)})
    return snapshot


def assess(state, quote):
    """Deterministic reconciliation assessment for one stored quote."""
    quote_id = quote["id"]
    base = state["revisions"].get(quote["revision_id"])
    carry = carry_snapshot(state, quote_id)
    result = {
        "quote_id": quote_id, "excerpt": quote["excerpt"],
        "selection": {"start": quote["start"], "end": quote["end"],
                      "actor": quote.get("actor"), "reason": quote.get("reason")},
        "base": compact_revision(state, base) if base else None,
        "base_active": bool(base and editorial.is_active(state, base)),
        "base_disputed": bool(base and editorial.open_disputes(state, base["id"])),
        "has_split": False, "frontier": [], "candidates": [],
        "verdict": "none", "reasons": [], "unique_part": None,
        "carry": carry, "effective": None, "status": STATUS_REVIEW,
    }
    if base is None:
        result["status"] = STATUS_SUPERSEDED
        result["reasons"] = ["base_superseded"]
        return result

    if carry and carry["valid"]:
        result["effective"] = carry["target"]

    descendants = descendant_ids(state, base["id"])
    lineage = [base["id"], *descendants]
    result["has_split"] = any(len(state["successors"].get(node, [])) >= 2 for node in lineage)

    if result["base_active"]:
        # An active base was never split or replaced; the ordinary quote flow applies.
        if result["base_disputed"]:
            result["status"] = STATUS_DISPUTED
            result["reasons"] = ["open_objection"]
        else:
            result["status"] = STATUS_DIRECT
        return result

    if not result["has_split"]:
        # Retired through a single-successor correction or upheld objection. The
        # split reconciliation workflow covers split lineages only; such quotes
        # keep the legacy "select a fresh excerpt from the successor" behavior.
        result["status"] = STATUS_SUPERSEDED
        result["reasons"] = ["base_superseded"]
        return result

    frontier_rows = [state["revisions"][ident] for ident in descendants
                     if editorial.is_active(state, state["revisions"][ident])
                     and state["revisions"][ident]["status"] == "accepted"]
    frontier_rows.sort(key=lambda row: (row["start_ms"], row["channel"], row["id"]))
    result["frontier"] = [row["id"] for row in frontier_rows]

    candidates = []
    for segment in frontier_rows:
        relation = text_relation(quote["excerpt"], segment["text"])
        overlap = max(0, min(base["end_ms"], segment["end_ms"]) - max(base["start_ms"], segment["start_ms"]))
        candidates.append({
            **compact_revision(state, segment),
            "match": relation["exact"] or relation["kind"] == "fuzzy",
            "exact": relation["exact"], "relation": relation["kind"],
            "coverage": relation["coverage"], "token_ratio": relation.get("ratio"),
            "anchor_overlap_ms": overlap,
            "same_channel_as_original": base["channel"] == segment["channel"],
        })
    result["candidates"] = candidates

    reasons = []
    verdict = "none"
    unique_part = None
    if not frontier_rows:
        verdict = "unconfirmed"
        reasons.append("no_confirmed_parts")
    else:
        exact_hits = [candidate for candidate in candidates if candidate["exact"]]
        matched = [candidate for candidate in candidates if candidate["match"]]
        speakers = {candidate["speaker"] for candidate in matched}
        if len(exact_hits) >= 2:
            reasons.append("multiple_text_matches")
        if len(speakers) >= 2:
            reasons.append("crosses_speakers")
        if not matched:
            reasons.append("no_text_match")
        if not reasons and len(matched) == 1:
            verdict = "unique"
            unique_part = matched[0]["id"]
        elif "crosses_speakers" in reasons:
            verdict = "crosses"
        elif "multiple_text_matches" in reasons:
            verdict = "ambiguous"
        else:
            verdict = "no_match"

    result["verdict"] = verdict
    result["unique_part"] = unique_part

    if carry and not carry["valid"] and carry["invalid_reason"]:
        reasons.append(carry["invalid_reason"])
    result["reasons"] = reasons

    if carry and carry["valid"]:
        result["status"] = STATUS_CARRIED
    elif verdict == "unique":
        result["status"] = STATUS_CONFIRMABLE
    elif verdict == "unconfirmed":
        result["status"] = STATUS_PENDING_PARTS
    else:
        result["status"] = STATUS_REVIEW
    return result


def reason_labels(assessment):
    return [REASON_TEXT[code] for code in assessment["reasons"] if code in REASON_TEXT]


def publication_block_message(assessment):
    """Message used when preview/publish tries to cite a non-ready quote."""
    quote_id = assessment["quote_id"]
    if assessment["status"] == STATUS_CONFIRMABLE and assessment["unique_part"]:
        part = next((c for c in assessment["candidates"] if c["id"] == assessment["unique_part"]), None)
        label = part["speaker_label"] if part else assessment["unique_part"]
        return (f"Quote {quote_id} uniquely belongs to confirmed sub-segment "
                f"{assessment['unique_part']} ({label}). Open Quote checks and confirm the carry "
                "before publishing the old excerpt.")
    labels = reason_labels(assessment)
    if labels:
        return f"Quote {quote_id} is not ready for publication: " + " ".join(labels)
    return f"Quote {quote_id} must be reconciled in Quote checks before publication."


def summary(state, quote):
    """Compact reconciliation info for the quote library and draft views."""
    assessment = assess(state, quote)
    return {
        "status": assessment["status"], "status_label": STATUS_LABELS[assessment["status"]],
        "verdict": assessment["verdict"], "reasons": assessment["reasons"],
        "reason_labels": reason_labels(assessment), "unique_part": assessment["unique_part"],
        "carry": assessment["carry"], "effective": assessment["effective"],
        "candidate_count": len(assessment["candidates"]),
        "matched_count": sum(1 for candidate in assessment["candidates"] if candidate["match"]),
        "publishable": assessment["status"] in (STATUS_DIRECT, STATUS_CARRIED),
    }


def quote_view(state, quote):
    return {
        "id": quote["id"], "revision_id": quote["revision_id"],
        "start": quote["start"], "end": quote["end"], "excerpt": quote["excerpt"],
        "actor": quote.get("actor"), "reason": quote.get("reason"),
        "events": list(quote.get("events", [])),
        "reconciliation": assess(state, quote),
    }


def list_view(state, options=None):
    options = options or {}
    rows = [quote_view(state, quote) for quote in state["quotes"].values()]
    wanted = options.get("status")
    if wanted:
        rows = [row for row in rows if row["reconciliation"]["status"] == wanted]
    rows.sort(key=lambda row: (row["reconciliation"]["base"]["start_ms"] if row["reconciliation"]["base"] else 0,
                               row["id"]))
    counts = Counter(row["reconciliation"]["status"] for row in
                     (quote_view(state, quote) for quote in state["quotes"].values()))
    return {"reconciliations": rows, "counts": dict(sorted(counts.items()))}


def _snapshot(assessment):
    return {
        "status": assessment["status"], "verdict": assessment["verdict"],
        "reasons": assessment["reasons"], "unique_part": assessment["unique_part"],
        "frontier": assessment["frontier"],
        "candidates": [{key: candidate[key] for key in
                         ("id", "speaker", "speaker_label", "channel", "start_ms", "end_ms",
                          "text", "relation", "exact", "coverage", "match")}
                        for candidate in assessment["candidates"]],
    }


def _append_event(state, quote, kind, actor, reason, assessment, ledger_revision):
    event = {
        "id": allocate(state, "qevent"), "quote_id": quote["id"], "kind": kind, "at": now(),
        "actor": actor, "reason": reason, "ledger_revision": ledger_revision,
        **_snapshot(assessment),
    }
    quote.setdefault("events", []).append(event)
    return event


def _check_reason(body):
    raw = body.get("reason")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "Re-ran the split reconciliation check"
    return text_field(raw, "check reason", 400)


def record_check(state, quote_id, body, ledger_revision=None):
    quote = require(state["quotes"], quote_id, "quote")
    actor = text_field(body.get("actor"), "actor", 100)
    assessment = assess(state, quote)
    event = _append_event(state, quote, EVENT_CHECK, actor, _check_reason(body),
                          assessment, ledger_revision)
    return {"event": event, "reconciliation": quote_view(state, quote)}


def check_all(state, body, ledger_revision=None):
    actor = text_field(body.get("actor"), "actor", 100)
    reason = _check_reason(body)
    requested = body.get("quote_ids")
    if requested is not None:
        if not isinstance(requested, list) or not all(isinstance(ident, str) for ident in requested):
            raise RuleError("quote_ids must be a list of quote ids")
        targets = [require(state["quotes"], ident, "quote") for ident in requested]
    else:
        targets = [quote for quote in state["quotes"].values() if assess(state, quote)["has_split"]]
    events = []
    for quote in targets:
        assessment = assess(state, quote)
        events.append(_append_event(state, quote, EVENT_CHECK, actor, reason,
                                    assessment, ledger_revision))
    return {"events": events, **list_view(state)}


def confirm_carry(state, quote_id, body, ledger_revision=None):
    quote = require(state["quotes"], quote_id, "quote")
    author = editorial.responsibility(body)
    target_id = body.get("part_revision_id")
    if not isinstance(target_id, str) or not target_id:
        raise RuleError("Choose the confirmed sub-segment that owns this excerpt")
    target = require(state["revisions"], target_id, "revision")
    if not editorial.is_active(state, target) or target["status"] != "accepted":
        raise RuleError("Only a current accepted sub-segment can receive the old excerpt", 409)
    if editorial.open_disputes(state, target_id):
        raise RuleError("Resolve the open objection on that sub-segment first", 409)

    assessment = assess(state, quote)
    if assessment["status"] not in (STATUS_CONFIRMABLE, STATUS_CARRIED):
        raise RuleError(publication_block_message(assessment), 409)
    if assessment["unique_part"] != target_id:
        raise RuleError(
            f"The check does not uniquely attribute quote {quote_id} to {target_id}. "
            + publication_block_message(assessment), 409)

    event = _append_event(state, quote, EVENT_CONFIRM, author["actor"], author["reason"],
                          assessment, ledger_revision)
    event["part_revision_id"] = target_id
    carry = {
        "quote_id": quote_id, "revision_id": target_id, "event_id": event["id"],
        "actor": author["actor"], "reason": author["reason"], "at": event["at"],
    }
    state.setdefault("quote_carries", {})[quote_id] = carry
    return {"carry": carry, "event": event, "reconciliation": quote_view(state, quote)}


def draft_issue(state, quote_id):
    """Issue string for a saved edition draft, or None when the quote is ready."""
    quote = state["quotes"].get(quote_id)
    if quote is None:
        return "Missing quote"
    if valid_carry(state, quote_id) is not None:
        return None
    base = state["revisions"][quote["revision_id"]]
    if editorial.is_active(state, base):
        if editorial.open_disputes(state, base["id"]):
            return "Open objection"
        return None
    assessment = assess(state, quote)
    if assessment["has_split"]:
        detail = " ".join(reason_labels(assessment)) or "the split attribution is unresolved"
        return f"Needs quote reconciliation: {detail}"
    return "Superseded revision"
