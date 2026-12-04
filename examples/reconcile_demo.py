"""Drive the quote reconciliation workflow over HTTP.

Run the service against an empty database first::

    python3 -m hearingproof.service --db var/reconcile.sqlite --port 8745

Then::

    python3 examples/reconcile_demo.py

The script shows, in order:

1. An old excerpt that uniquely belongs to one confirmed split sub-segment is
   blocked from publication until a human confirms the carry, after which the
   edition cites the sub-segment's speaker and time.
2. A second old excerpt that crosses two speakers stays flagged "needs check";
   confirming it is refused and the editor re-selects from one part.
3. An edition published before the split keeps its original snapshot and audio
   attribution even after the line is split and the old quote is flagged.
"""
import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8745")
    args = parser.parse_args()
    base = args.url.rstrip("/")
    actor = {"actor": "Demo editor", "reason": "Checked the split voices"}

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(base + path, data, {"Content-Type": "application/json"}, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                payload = response.read()
                return response.status, json.loads(payload) if payload else {}
        except HTTPError as error:
            payload = json.loads(error.read().decode())
            return error.code, payload

    def post(path, body, expected=201):
        status, payload = call("POST", path, body)
        if status != expected:
            raise SystemExit(f"POST {path} returned {status}: {payload}")
        return payload

    def get(path):
        status, payload = call("GET", path)
        if status != 200:
            raise SystemExit(f"GET {path} returned {status}: {payload}")
        return payload

    post("/recognize", {}, 200)

    # --- Story 1: a substring excerpt that belongs to exactly one new part ---
    line = post("/review/draft-1", {"action": "accept", **actor,
                                    "text": "We are reviewing the North Bank path."})["revisions"][0]
    phrase = "North Bank path"
    start = line["text"].index(phrase)
    quote = post("/quotes", {"revision_id": line["id"], "start": start,
                             "end": start + len(phrase), **actor})
    split = post(f"/review/{line['id']}", {"action": "split", **actor, "parts": [
        {"start_ms": 100, "end_ms": 1600, "channel": "floor", "speaker": "chair",
         "text": "We are reviewing the"},
        {"start_ms": 1600, "end_ms": 3000, "channel": "floor", "speaker": "resident",
         "text": "North Bank path."},
    ]})["revisions"]
    parts = [post(f"/review/{row['id']}", {"action": "accept", **actor})["revisions"][0]
             for row in split]
    owner = next(row for row in parts if row["speaker"] == "resident")

    report = get("/tools/quote-reconciliations")
    state = next(row["reconciliation"] for row in report["reconciliations"] if row["id"] == quote["id"])
    print(f"[1] {quote['id']} assessment: {state['status']} / {state['verdict']} "
          f"(unique part {state['unique_part']})")
    post(f"/quotes/{quote['id']}/check", {"actor": actor["actor"], "reason": "Demo check round"})

    plan = {"title": "North Bank path proof",
            "sections": [{"title": "Opening", "quote_ids": [quote["id"]]}]}
    status, error = call("POST", "/preview", plan)
    print(f"[1] preview before confirmation -> HTTP {status}: {error.get('error')}")
    if status != 409:
        raise SystemExit("Expected publication to be blocked before manual confirmation")

    wrong = next(row for row in parts if row["id"] != owner["id"])
    status, error = call("POST", f"/quotes/{quote['id']}/confirm",
                         {"part_revision_id": wrong["id"], **actor})
    print(f"[1] confirm wrong part -> HTTP {status}: {error.get('error')}")
    if status != 409:
        raise SystemExit("Expected confirmation of the non-unique part to be refused")

    post(f"/quotes/{quote['id']}/confirm",
         {"part_revision_id": owner["id"], "actor": actor["actor"],
          "reason": "The selected phrase is only the resident's sub-segment"})
    preview = post("/preview", plan, 200)
    edition = post("/editions", {**plan, **actor, "expected_revision": preview["expected_revision"]})
    citation = edition["sections"][0]["citations"][0]
    print(f"[1] published {edition['id']}: {citation['speaker']['label']} "
          f"[{citation['anchor']['from']}–{citation['anchor']['to']}, {citation['anchor']['channel']}] "
          f"“{citation['text']}” (carry from {citation['reconciliation']['original_revision_id']})")

    # --- Story 2: an older full-line quote that crosses two speakers ---
    post("/tools/speakers", {"id": "clerk", "name": "Clerk", "role": "Clerk", "actor": actor["actor"]}, 200)
    map_line = post("/review/draft-3", {"action": "accept", **actor})["revisions"][0]
    old_map_quote = post("/quotes", {"revision_id": map_line["id"], **actor})
    earlier_plan = {"title": "Map exhibit (earlier proof)",
                    "sections": [{"title": "Exhibit", "quote_ids": [old_map_quote["id"]]}]}
    earlier_preview = post("/preview", earlier_plan, 200)
    earlier_edition = post("/editions", {**earlier_plan, **actor,
                                          "expected_revision": earlier_preview["expected_revision"]})
    print(f"[2] Published earlier edition {earlier_edition['id']} before discovering the mixed voices")

    map_split = post(f"/review/{map_line['id']}", {"action": "split", **actor, "parts": [
        {"start_ms": 7300, "end_ms": 8900, "channel": "public", "speaker": "resident",
         "text": "The map is"},
        {"start_ms": 8900, "end_ms": 10500, "channel": "public", "speaker": "clerk",
         "text": "exhibit seven."},
    ]})["revisions"]
    map_parts = [post(f"/review/{row['id']}", {"action": "accept", **actor})["revisions"][0]
                 for row in map_split]
    report = get("/tools/quote-reconciliations")
    map_state = next(row["reconciliation"] for row in report["reconciliations"]
                     if row["id"] == old_map_quote["id"])
    print(f"[2] old map quote assessment: {map_state['status']} / {map_state['verdict']} "
          f"reasons={','.join(map_state['reasons'])}")
    status, error = call("POST", f"/quotes/{old_map_quote['id']}/confirm",
                        {"part_revision_id": map_parts[0]["id"], **actor})
    print(f"[2] confirm crossing quote -> HTTP {status}: {error.get('error')}")
    if status != 409:
        raise SystemExit("Expected a cross-speaker quote to stay pending")

    # The published earlier edition is unchanged and still plays the old anchor.
    stored = get(f"/editions/{earlier_edition['id']}")
    old_citation = stored["sections"][0]["citations"][0]
    print(f"[2] old edition snapshot intact: {old_citation['speaker']['id']} "
          f"{old_citation['anchor']['start_ms']}-{old_citation['anchor']['end_ms']} "
          f"{old_citation['anchor']['channel']}")
    with urlopen(f"{base}/editions/{earlier_edition['id']}.txt", timeout=5) as response:
        print("[2] old edition text:\n" + response.read().decode())

    # Editor re-selects the excerpt from the clerk sub-segment and publishes a revised proof.
    new_quote = post("/quotes", {"revision_id": map_parts[1]["id"], **actor})
    revised_plan = {"title": "Map exhibit (revised proof)",
                    "sections": [{"title": "Exhibit", "quote_ids": [new_quote["id"]]}]}
    revised_preview = post("/preview", revised_plan, 200)
    revised = post("/editions", {**revised_plan, **actor,
                                 "expected_revision": revised_preview["expected_revision"]})
    revised_citation = revised["sections"][0]["citations"][0]
    print(f"[2] revised edition {revised['id']}: {revised_citation['speaker']['label']} "
          f"[{revised_citation['anchor']['from']}–{revised_citation['anchor']['to']}] "
          f"“{revised_citation['text']}”")
    print("Reconciliation demo complete.")


if __name__ == "__main__":
    main()
