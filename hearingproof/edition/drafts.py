"""Store editable publication plans independently from committed editions."""

from datetime import datetime, timezone

from ..storage.ledger import RuleError, allocate, require, text_field
from . import reconcile


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def drafts(state):
    values = state.get("edition_drafts", {}).values()
    return sorted((describe(state, item) for item in values),
                  key=lambda item: (item["updated"], item["id"]), reverse=True)


def describe(state, item):
    issues = []
    for index, section in enumerate(item["sections"], 1):
        for identifier in section["quote_ids"]:
            reason = reconcile.draft_issue(state, identifier)
            if reason:
                issues.append({"section": index, "quote_id": identifier, "reason": reason})
    return {**item, "issues": issues}


def validate_sections(state, sections):
    if not isinstance(sections, list) or len(sections) > 30:
        raise RuleError("A draft may have up to thirty sections")
    result = []
    seen = set()
    for item in sections:
        if not isinstance(item, dict):
            raise RuleError("A draft section needs a heading and selected quotes")
        title = item.get("title", "")
        if not isinstance(title, str) or len(title) > 200:
            raise RuleError("A section heading may contain up to 200 characters")
        if title.strip():
            title = text_field(title, "section heading", 200)
        identifiers = item.get("quote_ids", [])
        if not isinstance(identifiers, list) or len(identifiers) > 100:
            raise RuleError("A draft section may have up to one hundred quotes")
        for identifier in identifiers:
            require(state["quotes"], identifier, "quote")
            if identifier in seen:
                raise RuleError("A quote can appear at most once in the draft")
            seen.add(identifier)
        result.append({"title": title, "quote_ids": list(identifiers)})
    return result


def store(state, body, identifier=None):
    entries = state.setdefault("edition_drafts", {})
    old = require(entries, identifier, "edition draft") if identifier else None
    generation = body.get("generation")
    if old and (type(generation) is not int or old["generation"] != generation):
        raise RuleError("Draft changed. Load the latest draft before editing.", 409)
    if old and body.get("action") == "remove":
        del entries[identifier]
        return {"id": identifier, "removed": True}
    elif body.get("action") == "remove":
        raise RuleError("Choose a saved draft to remove", 404)
    title = text_field(body.get("title"), "draft title", 200)
    actor = text_field(body.get("actor"), "actor", 100)
    sections = validate_sections(state, body.get("sections"))
    key = identifier if old else allocate(state, "plan")
    result = {"id": key, "title": title, "sections": sections, "actor": actor, "updated": timestamp(),
              "generation": old["generation"] + 1 if old else 1}
    entries[key] = result
    return describe(state, result)
