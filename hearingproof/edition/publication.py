from copy import deepcopy

from ..review import editorial
from ..storage.ledger import RuleError, allocate, require, text_field
from ..audio.recording import timecode
from . import reconcile


def selectable(state, revision_id):
    row = editorial.active_revision(state, revision_id, ("accepted",))
    if editorial.open_disputes(state, row["id"]):
        raise RuleError("Open objection blocks this revision from publication", 409)
    return row


def quote(state, body):
    row = selectable(state, body.get("revision_id"))
    start = body.get("start", 0)
    end = body.get("end", len(row["text"]))
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(row["text"]):
        raise RuleError("Quote needs a non-empty character range in the accepted text")
    excerpt = row["text"][start:end]
    if not excerpt.strip():
        raise RuleError("Quote excerpt cannot be blank")
    entry = {"id": allocate(state, "quote"), "revision_id": row["id"], "start": start,
             "end": end, "excerpt": excerpt, **editorial.responsibility(body)}
    state["quotes"][entry["id"]] = entry
    return entry


def quote_evidence(state, quote_id):
    quote_row = require(state["quotes"], quote_id, "quote")
    carry = reconcile.valid_carry(state, quote_id)
    if carry is not None:
        # The editor manually carried this old excerpt onto one confirmed
        # split sub-segment: keep the old text, adopt the part's attribution.
        row = require(state["revisions"], carry["revision_id"], "revision")
        if not editorial.is_active(state, row) or row["status"] != "accepted":
            raise RuleError("The confirmed sub-segment for this excerpt is no longer eligible; re-check the quote", 409)
        if editorial.open_disputes(state, row["id"]):
            raise RuleError("An open objection blocks the confirmed sub-segment from publication", 409)
    else:
        base = state["revisions"].get(quote_row["revision_id"])
        if base is not None and not editorial.is_active(state, base):
            assessment = reconcile.assess(state, quote_row)
            if assessment["has_split"]:
                raise RuleError(reconcile.publication_block_message(assessment), 409)
        row = selectable(state, quote_row["revision_id"])
    source = state["observations"][row["source_id"]]
    decisions = [{"objection_id": item["id"], "action": item["decision"]["action"],
                  "actor": item["decision"]["actor"], "reason": item["decision"]["reason"]}
                 for item in state["disputes"].values() if item["decision"] and
                 (item["revision_id"] == row["id"] or item["decision"]["replacement_id"] == row["id"])]
    evidence = {
        "quote_id": quote_id, "revision_id": row["id"], "text": quote_row["excerpt"],
        "text_span": [quote_row["start"], quote_row["end"]],
        "speaker": {"id": row["speaker"], "label": state["speakers"][row["speaker"]]},
        "anchor": {"recording_sha256": source["recording_sha256"], "channel": row["channel"],
                   "start_ms": row["start_ms"], "end_ms": row["end_ms"],
                   "from": timecode(row["start_ms"]), "to": timecode(row["end_ms"])},
        "basis": {"observation_id": source["id"], "recognizer": source["recognizer"],
                  "editor": row["actor"], "editor_reason": row["reason"],
                  "selector": quote_row["actor"], "selection_reason": quote_row["reason"],
                  "decisions": decisions},
    }
    if carry is not None:
        evidence["reconciliation"] = {
            "mode": "confirmed_carry",
            "quote_id": quote_id,
            "original_revision_id": quote_row["revision_id"],
            "original_text_span": [quote_row["start"], quote_row["end"]],
            "carry_event_id": carry["event_id"],
            "confirmed_by": carry["actor"], "confirmed_reason": carry["reason"], "confirmed_at": carry["at"],
            "rule": "The original excerpt text is retained; speaker and timecode come from the confirmed split sub-segment.",
        }
    return evidence


def preview(state, body):
    sections = body.get("sections")
    if not isinstance(sections, list) or not 1 <= len(sections) <= 30:
        raise RuleError("Choose between one and thirty publication sections")
    seen = set()
    entries = []
    for section in sections:
        if not isinstance(section, dict):
            raise RuleError("Supply a title and citation list for each section")
        title = text_field(section.get("title"), "section title", 200)
        ids = section.get("quote_ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100:
            raise RuleError("Choose between one and one hundred citations for each section")
        citations = []
        for ident in ids:
            item = quote_evidence(state, ident)
            if ident in seen:
                raise RuleError("A citation can be placed only once in an edition")
            seen.add(ident)
            citations.append(item)
        entries.append({"title": title, "citations": citations})
    return {"title": text_field(body.get("title"), "edition title", 200), "sections": entries}


def publish(state, revision, body):
    if "expected_revision" in body and (type(body["expected_revision"]) is not int
                                        or body["expected_revision"] != revision):
        raise RuleError("Hearing changed after preview; create a new preview", 409)
    result = preview(state, body)
    edition = {"id": allocate(state, "edition"), "hearing_id": state["hearing_id"],
               "source_revision": revision, **result, **editorial.responsibility(body)}
    state["editions"][edition["id"]] = deepcopy(edition)
    return edition


def edition_text(edition):
    lines = [edition["title"]]
    for section in edition["sections"]:
        lines.extend(("", section["title"]))
        for item in section["citations"]:
            anchor = item["anchor"]
            speaker = item["speaker"]["label"]
            lines.append(f"{speaker} [{anchor['from']}–{anchor['to']}, {anchor['channel']}]: {item['text']}")
    return "\n".join(lines) + "\n"
