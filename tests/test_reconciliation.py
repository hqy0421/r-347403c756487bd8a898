import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from hearingproof.service import Hearing
from hearingproof.storage.ledger import RuleError


AUTHOR = {"actor": "Laura", "reason": "Listened to the split audio"}


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.database = Path(self.folder.name) / "hearing.sqlite"
        self.hearing = Hearing(self.database)

    def get(self, path, query=""):
        return self.hearing.get(path.strip("/").split("/"), query)[1]

    def post(self, path, body):
        return self.hearing.post(path.strip("/").split("/"), body)[1]

    def expect_error(self, path, body, status=409):
        with self.assertRaises(RuleError) as context:
            self.post(path, body)
        self.assertEqual(context.exception.status, status, str(context.exception))
        return context.exception

    def recognize(self):
        self.post("recognize", {})

    def accept(self, ident, **fields):
        return self.post(f"review/{ident}", {"action": "accept", **AUTHOR, **fields})["revisions"][0]

    def quote(self, revision, **fields):
        return self.post("quotes", {"revision_id": revision["id"], **AUTHOR, **fields})

    def split_and_accept(self, revision, parts):
        rows = self.post(f"review/{revision['id']}",
                         {"action": "split", **AUTHOR, "parts": parts})["revisions"]
        return [self.accept(row["id"]) for row in rows]

    def reconciliation_row(self, quote_id):
        data = self.get("tools/quote-reconciliations")
        return next(row for row in data["reconciliations"] if row["id"] == quote_id)

    def assessment(self, quote_id):
        return self.reconciliation_row(quote_id)["reconciliation"]

    def plan(self, *quote_ids):
        return {"title": "Reconciled minutes",
                "sections": [{"title": "Testimony", "quote_ids": list(quote_ids)}]}

    def test_unique_subsegment_needs_confirmation_and_then_carries_attribution(self):
        self.recognize()
        line = self.accept("draft-1")
        phrase = "North Bank path"
        start = line["text"].index(phrase)
        quote = self.quote(line, start=start, end=start + len(phrase))

        parts = self.split_and_accept(line, [
            {"start_ms": 100, "end_ms": 1600, "channel": "floor", "speaker": "chair",
             "text": "We are reviewing the"},
            {"start_ms": 1600, "end_ms": 3000, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
        ])
        owner = next(row for row in parts if row["text"].startswith("North Bank"))
        other = next(row for row in parts if row["id"] != owner["id"])

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "confirmable")
        self.assertEqual(assessment["verdict"], "unique")
        self.assertEqual(assessment["unique_part"], owner["id"])
        candidates = {item["id"]: item for item in assessment["candidates"]}
        self.assertTrue(candidates[owner["id"]]["exact"])
        self.assertFalse(candidates[other["id"]]["match"])

        # The quote library exposes the same ready state to the composition UI.
        library = self.get("tools/quotes")["quotes"]
        library_row = next(row for row in library if row["id"] == quote["id"])
        self.assertFalse(library_row["reconciliation"]["publishable"])

        # A check round is recorded as its own timeline event.
        checked = self.post(f"quotes/{quote['id']}/check",
                            {"actor": "Laura", "reason": "Checked after the split"})
        self.assertEqual(checked["event"]["kind"], "check")
        self.assertEqual(checked["event"]["quote_id"], quote["id"])
        self.assertEqual(checked["event"]["verdict"], "unique")

        # The deterministic unique match still requires the human confirmation.
        self.expect_error("preview", self.plan(quote["id"]), 409)
        # Confirming a part that is not the unique owner is refused.
        self.expect_error(f"quotes/{quote['id']}/confirm",
                          {"part_revision_id": other["id"], **AUTHOR}, 409)
        # Confirming an unknown revision is a 404.
        self.expect_error(f"quotes/{quote['id']}/confirm",
                          {"part_revision_id": "rev-999", **AUTHOR}, 404)

        carried = self.post(f"quotes/{quote['id']}/confirm",
                            {"part_revision_id": owner["id"], "actor": "Laura",
                             "reason": "The excerpt is only the resident's line"})
        self.assertEqual(carried["carry"]["revision_id"], owner["id"])
        self.assertEqual(carried["carry"]["event_id"], carried["event"]["id"])

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "carried")
        self.assertTrue(assessment["carry"]["valid"])
        self.assertEqual(assessment["effective"]["id"], owner["id"])
        library_row = next(row for row in self.get("tools/quotes")["quotes"] if row["id"] == quote["id"])
        self.assertTrue(library_row["reconciliation"]["publishable"])

        # New publication evidence keeps the old excerpt text but adopts the
        # confirmed sub-segment's speaker and timecode.
        preview = self.post("preview", self.plan(quote["id"]))
        citation = preview["sections"][0]["citations"][0]
        self.assertEqual(citation["text"], phrase)
        self.assertEqual(citation["revision_id"], owner["id"])
        self.assertEqual(citation["speaker"]["id"], "resident")
        self.assertEqual((citation["anchor"]["channel"], citation["anchor"]["start_ms"],
                          citation["anchor"]["end_ms"]), ("floor", 1600, 3000))
        self.assertEqual(citation["reconciliation"]["mode"], "confirmed_carry")
        self.assertEqual(citation["reconciliation"]["original_revision_id"], line["id"])
        self.assertEqual(citation["reconciliation"]["confirmed_by"], "Laura")

        edition = self.post("editions", {**self.plan(quote["id"]), **AUTHOR,
                                         "expected_revision": preview["expected_revision"]})
        snapshot = self.get(f"editions/{edition['id']}")
        self.assertEqual(snapshot, edition)
        self.assertEqual(snapshot["sections"][0]["citations"][0]["speaker"]["id"], "resident")

        # The carry and its timeline survive reopening the database.
        reopened = Hearing(self.database)
        row = next(item for item in reopened.get(["tools", "quote-reconciliations"], "")[1]
                   ["reconciliations"] if item["id"] == quote["id"])
        self.assertEqual(row["reconciliation"]["status"], "carried")
        self.assertEqual([event["kind"] for event in row["events"]], ["check", "confirm"])

    def test_excerpt_crossing_two_speakers_stays_clearly_pending(self):
        self.recognize()
        self.post("tools/speakers", {"id": "clerk", "name": "Clerk", "role": "Clerk", "actor": "Laura"})
        line = self.accept("draft-3")
        quote = self.quote(line)
        parts = self.split_and_accept(line, [
            {"start_ms": 7300, "end_ms": 8900, "channel": "public", "speaker": "resident",
             "text": "The map is"},
            {"start_ms": 8900, "end_ms": 10500, "channel": "public", "speaker": "clerk",
             "text": "exhibit seven."},
        ])

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "review")
        self.assertEqual(assessment["verdict"], "crosses")
        self.assertIn("crosses_speakers", assessment["reasons"])
        self.assertIn("multiple_text_matches", assessment["reasons"])
        self.assertIsNone(assessment["unique_part"])

        for target in parts:
            self.expect_error(f"quotes/{quote['id']}/confirm",
                              {"part_revision_id": target["id"], **AUTHOR}, 409)
        self.expect_error("preview", self.plan(quote["id"]), 409)

        # Saved proof drafts keep a readable pending-warning instead of failing to save.
        draft = self.post("tools/edition-drafts", {
            "title": "Proof draft", "actor": "Laura",
            "sections": [{"title": "Public testimony", "quote_ids": [quote["id"]]}]})
        issue = draft["issues"][0]
        self.assertEqual(issue["quote_id"], quote["id"])
        self.assertIn("Needs quote reconciliation", issue["reason"])
        self.assertIn("more than one speaker", issue["reason"])

        # The editor resolves the split by selecting a fresh excerpt from one part.
        fresh = self.quote(parts[1])
        preview = self.post("preview", self.plan(fresh["id"]))
        citation = preview["sections"][0]["citations"][0]
        self.assertEqual(citation["text"], "exhibit seven.")
        self.assertEqual(citation["speaker"]["id"], "clerk")
        self.assertEqual((citation["anchor"]["channel"], citation["anchor"]["start_ms"]),
                         ("public", 8900))

    def test_excerpt_found_in_several_parts_with_one_speaker_is_ambiguous(self):
        self.recognize()
        line = self.accept("draft-1")
        phrase = "North Bank path"
        start = line["text"].index(phrase)
        quote = self.quote(line, start=start, end=start + len(phrase))
        self.split_and_accept(line, [
            {"start_ms": 100, "end_ms": 1500, "channel": "floor", "speaker": "chair",
             "text": "North Bank path review"},
            {"start_ms": 1500, "end_ms": 3000, "channel": "floor", "speaker": "chair",
             "text": "North Bank path minutes"},
        ])
        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "review")
        self.assertEqual(assessment["verdict"], "ambiguous")
        self.assertIn("multiple_text_matches", assessment["reasons"])
        self.assertNotIn("crosses_speakers", assessment["reasons"])
        self.expect_error("preview", self.plan(quote["id"]), 409)

    def test_pending_split_parts_keep_quote_awaiting_confirmed_segments(self):
        self.recognize()
        line = self.accept("draft-1")
        quote = self.quote(line)
        split = self.post(f"review/{line['id']}", {"action": "split", **AUTHOR, "parts": [
            {"start_ms": 100, "end_ms": 1600, "channel": "floor", "speaker": "chair",
             "text": "We are reviewing the"},
            {"start_ms": 1600, "end_ms": 3000, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
        ]})["revisions"]

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "pending_parts")
        self.assertIn("no_confirmed_parts", assessment["reasons"])
        self.expect_error("preview", self.plan(quote["id"]), 409)
        self.expect_error(f"quotes/{quote['id']}/confirm",
                          {"part_revision_id": split[1]["id"], **AUTHOR}, 409)

    def test_repeated_split_rounds_record_history_and_invalidate_carry(self):
        self.recognize()
        line = self.accept("draft-1")
        phrase = "North Bank path"
        start = line["text"].index(phrase)
        quote = self.quote(line, start=start, end=start + len(phrase))
        first_parts = self.split_and_accept(line, [
            {"start_ms": 100, "end_ms": 1600, "channel": "floor", "speaker": "chair",
             "text": "We are reviewing the"},
            {"start_ms": 1600, "end_ms": 3000, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
        ])
        owner = next(row for row in first_parts if row["speaker"] == "resident")

        self.post(f"quotes/{quote['id']}/check",
                  {"actor": "Laura", "reason": "First check after the initial split"})
        self.post(f"quotes/{quote['id']}/confirm",
                  {"part_revision_id": owner["id"], "actor": "Laura",
                   "reason": "First confirmation: resident owns the phrase"})

        # The confirmed sub-segment is split again during a later review pass.
        children = self.split_and_accept(owner, [
            {"start_ms": 1600, "end_ms": 2600, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
            {"start_ms": 2600, "end_ms": 3000, "channel": "floor", "speaker": "chair",
             "text": "A quiet aside"},
        ])
        new_owner = next(row for row in children if row["text"].startswith("North Bank"))

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "confirmable")
        self.assertEqual(assessment["unique_part"], new_owner["id"])
        self.assertIn("carry_target_retired", assessment["reasons"])
        self.expect_error("preview", self.plan(quote["id"]), 409)

        second_check = self.post(f"quotes/{quote['id']}/check",
                                 {"actor": "Jess", "reason": "Re-checked after splitting the part again"})
        self.assertEqual(second_check["event"]["verdict"], "unique")
        self.post(f"quotes/{quote['id']}/confirm",
                  {"part_revision_id": new_owner["id"], "actor": "Jess",
                   "reason": "Second confirmation on the narrower child"})

        row = self.reconciliation_row(quote["id"])
        self.assertEqual([(event["kind"], event["actor"]) for event in row["events"]], [
            ("check", "Laura"), ("confirm", "Laura"), ("check", "Jess"), ("confirm", "Jess")])
        assessment = row["reconciliation"]
        self.assertEqual(assessment["status"], "carried")
        self.assertEqual(assessment["effective"]["id"], new_owner["id"])

        preview = self.post("preview", self.plan(quote["id"]))
        citation = preview["sections"][0]["citations"][0]
        self.assertEqual(citation["text"], phrase)
        self.assertEqual((citation["speaker"]["id"], citation["anchor"]["start_ms"],
                          citation["anchor"]["end_ms"]), ("resident", 1600, 2600))

    def test_published_edition_keeps_original_voice_after_later_split(self):
        self.recognize()
        line = self.accept("draft-1")
        quote = self.quote(line)
        preview = self.post("preview", self.plan(quote["id"]))
        edition = self.post("editions", {**self.plan(quote["id"]), **AUTHOR,
                                         "expected_revision": preview["expected_revision"]})
        snapshot = self.get(f"editions/{edition['id']}")
        citation = snapshot["sections"][0]["citations"][0]
        self.assertEqual(citation["speaker"]["id"], "chair")
        self.assertEqual((citation["anchor"]["start_ms"], citation["anchor"]["end_ms"],
                          citation["anchor"]["channel"]), (100, 3000, "floor"))
        self.assertTrue(self.hearing.recording.clip(100, 3000, "floor").startswith(b"RIFF"))

        # The selected line is later split into two voices.
        self.split_and_accept(line, [
            {"start_ms": 100, "end_ms": 1700, "channel": "floor", "speaker": "chair",
             "text": "We are reviewing the"},
            {"start_ms": 1700, "end_ms": 3000, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
        ])
        self.assertEqual(self.assessment(quote["id"])["status"], "review")
        self.expect_error("preview", self.plan(quote["id"]), 409)

        # The committed edition snapshot and its plain-text export are untouched,
        # so the published old version still presents the originally selected voice.
        self.assertEqual(self.get(f"editions/{edition['id']}"), snapshot)
        status, text, content_type = self.hearing.get(["editions", f"{edition['id']}.txt"], "")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/plain"))
        self.assertIn(b"Chair [00:00:00.100", text)
        self.assertIn(b"00:00:03.000, floor", text)
        self.assertTrue(self.hearing.recording.clip(100, 3000, "floor").startswith(b"RIFF"))
        self.assertEqual(self.get("editions")["editions"][0]["id"], edition["id"])

    def test_open_objection_on_confirmed_target_blocks_carry_publication(self):
        self.recognize()
        line = self.accept("draft-1")
        phrase = "North Bank path"
        quote = self.quote(line, start=line["text"].index(phrase),
                           end=line["text"].index(phrase) + len(phrase))
        parts = self.split_and_accept(line, [
            {"start_ms": 100, "end_ms": 1600, "channel": "floor", "speaker": "chair",
             "text": "We are reviewing the"},
            {"start_ms": 1600, "end_ms": 3000, "channel": "floor", "speaker": "resident",
             "text": "North Bank path."},
        ])
        owner = next(row for row in parts if row["speaker"] == "resident")
        self.post(f"quotes/{quote['id']}/confirm",
                  {"part_revision_id": owner["id"], "actor": "Laura", "reason": "Confirmed"})

        objection = self.post("objections",
                              {"revision_id": owner["id"], "claim": "Check resident mic", **AUTHOR})
        assessment = self.assessment(quote["id"])
        self.assertFalse(assessment["carry"]["valid"])
        self.assertEqual(assessment["carry"]["invalid_reason"], "carry_target_disputed")
        self.assertIn("carry_target_disputed", assessment["reasons"])
        self.expect_error("preview", self.plan(quote["id"]), 409)
        self.expect_error(f"quotes/{quote['id']}/confirm",
                          {"part_revision_id": owner["id"], **AUTHOR}, 409)

        resolved = self.post(f"objections/{objection['id']}/resolve",
                             {"action": "dismiss", **AUTHOR})
        self.assertEqual(resolved["status"], "resolved")
        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "carried")
        preview = self.post("preview", self.plan(quote["id"]))
        self.assertEqual(preview["sections"][0]["citations"][0]["speaker"]["id"], "resident")

    def test_objection_replacement_without_split_keeps_legacy_flow(self):
        self.recognize()
        line = self.accept("draft-3")
        quote = self.quote(line)
        objection = self.post("objections",
                              {"revision_id": line["id"], "claim": "Exhibit title wording", **AUTHOR})
        decision = self.post(f"objections/{objection['id']}/resolve", {
            **AUTHOR, "action": "uphold",
            "correction": {"text": "The map is Exhibit Seven."}})["decision"]

        assessment = self.assessment(quote["id"])
        self.assertEqual(assessment["status"], "superseded")
        self.assertFalse(assessment["has_split"])
        self.expect_error("preview", self.plan(quote["id"]), 409)

        replacement = {"id": decision["replacement_id"]}
        new_quote = self.quote(replacement)
        preview = self.post("preview", self.plan(new_quote["id"]))
        citation = preview["sections"][0]["citations"][0]
        self.assertEqual(citation["text"], "The map is Exhibit Seven.")
        self.assertEqual(citation["revision_id"], decision["replacement_id"])

    def test_bulk_check_targets_only_split_lineages(self):
        self.recognize()
        direct_line = self.accept("draft-1")
        direct_quote = self.quote(direct_line)
        split_line = self.accept("draft-3")
        split_quote = self.quote(split_line)
        self.split_and_accept(split_line, [
            {"start_ms": 7300, "end_ms": 8900, "channel": "public", "speaker": "resident",
             "text": "The map is"},
            {"start_ms": 8900, "end_ms": 10500, "channel": "public", "speaker": "resident",
             "text": "exhibit seven."},
        ])

        result = self.post("tools/quote-reconciliations",
                           {"actor": "Laura", "reason": "Check every split-affected quote"})
        self.assertEqual([event["quote_id"] for event in result["events"]], [split_quote["id"]])
        self.assertIn("counts", result)

        targeted = self.post("tools/quote-reconciliations",
                             {"actor": "Jess", "reason": "Check one quote",
                              "quote_ids": [direct_quote["id"]]})
        self.assertEqual([event["quote_id"] for event in targeted["events"]], [direct_quote["id"]])
        row = self.reconciliation_row(direct_quote["id"])
        self.assertEqual([event["kind"] for event in row["events"]], ["check"])

        filtered = self.get("tools/quote-reconciliations", query="status=review")
        self.assertTrue(all(row["reconciliation"]["status"] == "review" for row in filtered["reconciliations"]))
        self.assertTrue(any(row["id"] == split_quote["id"] for row in filtered["reconciliations"]))


if __name__ == "__main__":
    unittest.main()
