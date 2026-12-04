# HearingProof

HearingProof is a local HTTP workbench for preparing a transcript of the synthetic North Bank path hearing. Recognition proposes observations from a checked-in two-channel recording. An editor can inspect the audio, reject doubtful suggestions, split overlapping speakers, correct words and timing, and record the reason for each review. An edition cites only the selected accepted text and retains the evidence that supported publication. When a selected line is later split because it mixed two voices, the Quote checks page compares every old excerpt against the confirmed sub-segments: a unique owner can be carried forward only after explicit human confirmation (keeping the old wording but adopting the sub-segment's speaker and time), while cross-speaker or ambiguous excerpts stay flagged and block publication until a fresh excerpt is selected.

## Run with Python 3.12

The service and tests use the standard library. No network dependency, model, or key is required. From this directory:

```sh
python3 -m hearingproof.service --db var/hearing.sqlite --port 8745
```

From another terminal, run this once against an empty database:

```sh
python3 -m examples.replay
```

The demo prints two quotes with different speakers and channels even though both came from the same merged recognition observation. You can listen to the entire synthesized recording at http://127.0.0.1:8745/recording.wav and to a single channel at http://127.0.0.1:8745/clip?start_ms=4500&end_ms=5400&channel=public.

The reconciliation story has its own script and empty database:

```sh
python3 -m hearingproof.service --db var/reconcile.sqlite --port 8745
python3 examples/reconcile_demo.py
```

It drives the split-and-recheck workflow over HTTP: a uniquely owned excerpt is blocked until a carry is confirmed and then published with the sub-segment's speaker and time; a cross-speaker excerpt is refused confirmation and re-selected from one part; and an edition published before the split is shown to keep its original snapshot, text and audio anchor.

```sh
python3 -m unittest discover -s tests -v
```

## Browser workbench

Open http://127.0.0.1:8745/workbench on the same machine and enter an editor name. The
Review page loads the checked-in recognition suggestions and lets you listen, revise,
split and accept each line. Accepted lines can be selected as publication excerpts or
challenged through the objection tool. Editions supports saved drafts, previews,
publication, and comparison of committed versions. Quote checks (between Editions and
Evidence search in the navigation) lists every old excerpt with its reconciliation
status, the matched confirmed sub-segments with text-coverage and time-overlap signals,
a required confirmation step for a unique owner, a fresh-excerpt action for every other
matched part, and the append-only check/confirmation history of each excerpt.

Use Listen for per-channel waveforms and levels, Notebook for listening points, and
Playlists to replay chosen audio ranges in order. Session plan manages the running
order and speaker directory. Queue maintains editorial work independently of transcript
acceptance. Glossary highlights spelling variants for listening, and the report tabs
show evidence history, coverage, activity, and printable review worksheets. The
worksheet CSV identifies the ledger revision used to build the report.

## HTTP workflow

| Method and path | Input and result |
| --- | --- |
| GET /recording | Recording hash, duration, sample rate, channel names |
| GET /recording.wav | The complete stereo WAV |
| GET /clip | Pass start_ms, end_ms and channel in the query. Returns a mono WAV for that interval. |
| POST /recognize | Send an empty object. Returns accepted-for-review draft IDs and withheld observation IDs. Repeated calls replay the stored outcome. |
| GET /review | Read the original model observations, the speaker roster and all human revision history. |
| POST /review/{revision_id} | Send an action of accept, reject or split. Always include actor and reason. Accept may correct text, speaker, channel, start_ms and end_ms; split requires those five fields for each object in parts. |
| POST /objections | Send revision_id of an active accepted revision, claim, actor and reason. |
| GET /objections | List objections and decisions. |
| POST /objections/{objection_id}/resolve | Send actor and reason with action dismiss or uphold. Uphold also needs a correction object with at least one changed editorial field. |
| POST /quotes | Send revision_id of an eligible accepted revision, actor, reason, and optionally start/end Unicode code-point offsets. Offsets describe a half-open interval in the accepted text. |
| POST /preview | Send title and sections, an ordered array of objects with title and ordered quote_ids. Returns composed quotes and expected_revision. |
| POST /editions | Send the same plan as preview with actor and reason. Pass expected_revision from the preview for an optimistic commit guard. |
| GET /editions | List committed editions. |
| GET /editions/{edition_id} | Return the committed JSON snapshot and its citation evidence. Suffix the ID with .txt for plain text. |
| GET /tools/quote-reconciliations | List quotes with deterministic split assessments, candidate sub-segments, carry state, per-quote events and status counts. Optional query `status` filters the list (direct, confirmable, review, pending_parts, carried, superseded, disputed). |
| POST /tools/quote-reconciliations | Record a check round (actor and optional reason) for every quote whose selected line has a split lineage, or for the optional `quote_ids` list. Returns the recorded events and the same list view as the GET. |
| POST /quotes/{quote_id}/check | Record one manual check round for a single quote: actor required, reason optional. Recomputes the assessment and appends a qevent with verdict, reasons and candidate snapshot. |
| POST /quotes/{quote_id}/confirm | Explicitly confirm a carry to `part_revision_id` (actor and reason required). The target must be the unique matched active accepted sub-segment with no open objection; otherwise 409 with the blocking reason. Stores the current carry binding and appends a confirm event. |

Times are nonnegative integer milliseconds with half-open endpoints. A quote can select a substring. Its audio timecode covers the parent accepted editorial segment. The recognition adapter does not supply word timestamps. When a model marks a draft as overlapping, the editor may split it across channels or reject it before creating any quote. Splits create pending parts, each with the original observation ID and its own interval, channel and speaker. Call accept for each part the editor confirms. Same-channel parts of a split may touch at their endpoints.

Recognition suggestions below 0.70 or without a roster speaker remain visible in raw evidence and produce no draft. An open objection blocks a quote from selection or fresh publication. An upheld objection retires the accepted revision and supplies a new one. Existing quotes continue to point to their selected historical revision and must be selected again for a new publication from its successor. Previously published editions retain their original content and supporting evidence.

## Reconciliation after a split

A quote is an immutable selection: its `revision_id`, excerpt text and code-point offsets always describe the line the editor originally selected, and splitting never rewrites the quote. Reconciliation is a separate, deterministic assessment layer in `hearingproof/edition/reconcile.py`. Whenever the quote's base revision has a split lineage (a revision with at least two successors, or a descendant split), the assessment compares the old excerpt against the **confirmed** (currently active, accepted) sub-segments. Matching is punctuation-insensitive and case-folded normalized substring containment, supplemented by ordered `\w+` token coverage and a `difflib` ratio with a 0.75 fuzzy threshold; candidates also carry text coverage, anchor time overlap with the original selection and same-channel signals. The recognizer supplies no word timestamps, so the assessment deliberately errs toward blocking.

The assessment status drives both the Quote checks page and publication:

- `confirmable` — exactly one confirmed sub-segment contains the excerpt and all matched text belongs to one speaker. The UI highlights that part and requires a typed confirmation reason. `POST /quotes/{id}/confirm` with that `part_revision_id` records the human decision and writes `state["quote_carries"][quote_id]`. From then on the citation keeps the original excerpt text and original text span, but its speaker label, channel and timecode come from the confirmed sub-segment; the publication evidence includes a `reconciliation` block recording the carry event, confirmer, reason and timestamp.
- `carried` — a valid confirmed carry exists. It is revalidated on every assessment: the target must still be active and accepted and must have no open objection. If the target was itself split or replaced (`carry_target_retired`), now carries an open objection (`carry_target_disputed`), or disappeared, the carry is reported invalid, the quote returns to the worklist as `confirmable`/`review` as appropriate, and preview/publication return 409 until the editor confirms again or selects a fresh excerpt.
- `review` — needs check: the excerpt reaches at least two speakers (`crosses_speakers`), its normalized text is found in two or more sub-segments (`multiple_text_matches`), or no confirmed part matches it (`no_text_match`). Confirmation to any part is refused with 409 and `POST /preview`/`POST /editions` are blocked with the joined reasons. The editor's resolution path is to listen to a specific part and create a new quote from it (`POST /quotes` with that part's revision id).
- `pending_parts` — the split exists but none of its parts is accepted yet (`no_confirmed_parts`); accept the parts on Review first.
- `direct` / `disputed` — the quote's own base revision is still active (optionally with an open objection); no split reconciliation is involved and the ordinary selection/objection rules apply.
- `superseded` — the base was retired by a single-successor correction or upheld-objection replacement rather than a split; the legacy flow applies: select again from the successor revision.

Every check round and every confirmation appends an event to the quote's `events` timeline (event id via the shared serial allocator, kind `check`/`confirm`, actor, UTC timestamp, reason, ledger revision, verdict, reason codes and a candidate/carry snapshot). The Quote checks page renders this history per excerpt, so repeated split → re-check → re-confirm cycles leave an auditable, quote-specific record of what happened. The bulk endpoint records a check round for every quote with split lineage by default; pass `quote_ids` to include other quotes.

Published editions are deep-copied state snapshots at commit time under the optimistic revision guard. Later splits, re-checks and carry changes never mutate a committed edition: its JSON, its `.txt` rendering and its `/clip` audio anchors remain exactly what was published, so an old edition keeps playing the originally selected voice and range even when the underlying line was later found to mix speakers.

The local adapter implements the Recognizer protocol in hearingproof/recognition.py. To swap it, construct Hearing with an adapter instance. The included adapter returns deterministic observations paired by hash to the bundled WAV, including a deliberate merge and a withheld hypothesis. The recording uses synthesized voices for fictional participants. The local service binds only to loopback and the editable API is intended for a trusted workstation.
