import {
    accept, action, api, choice, element, input, muted, notice, panel, query,
    required, row, span, stack, toneBadge, title,
} from "./ui.js";

const FILTERS = [
    ["all", "All old excerpts"],
    ["review", "Needs check"],
    ["confirmable", "Unique part · confirm"],
    ["pending_parts", "Awaiting accepted parts"],
    ["carried", "Carried to part"],
    ["superseded", "Replaced revision"],
    ["disputed", "Open objection"],
    ["direct", "Original line active"],
];

const TONE = {
    direct: "ok", carried: "ok",
    confirmable: "warn", review: "warn", pending_parts: "warn", disputed: "warn",
    superseded: "info",
};

const EVENT_LABEL = {check: "Check round", confirm: "Carry confirmed"};
const VERDICT_LABEL = {
    none: "No split", unique: "Unique sub-segment", crosses: "Crosses speakers",
    ambiguous: "Found in several parts", unconfirmed: "No confirmed parts", no_match: "No text match",
};

function timeStamp(value) {
    return value ? String(value).replace("T", " ").slice(0, 19) : "";
}

function relationBadge(candidate) {
    if (candidate.relation === "excerpt_in_part") return toneBadge("Excerpt found in part", "ok");
    if (candidate.relation === "part_in_excerpt") return toneBadge("Part wording inside excerpt", "ok");
    if (candidate.relation === "fuzzy") return toneBadge(`Partial text match · ${Math.round(candidate.coverage * 100)}%`, "info");
    return toneBadge("No text match", "warn");
}

function eventLine(event) {
    const details = [
        `${EVENT_LABEL[event.kind] ?? event.kind} · ${event.actor} · ${timeStamp(event.at)}`,
        event.reason,
        event.verdict && event.verdict !== "none" ? `Assessment: ${VERDICT_LABEL[event.verdict] ?? event.verdict}${event.reasons?.length ? ` (${event.reasons.join(", ")})` : ""}` : "",
    ].filter(Boolean);
    return element("li", {class: "event"},
        row(toneBadge(EVENT_LABEL[event.kind] ?? event.kind, event.kind === "confirm" ? "ok" : "info"),
            element("span", {class: "muted"}, `${event.actor} · ${timeStamp(event.at)}`)),
        element("p", {class: "event-reason"}, event.reason || ""),
        event.verdict && event.verdict !== "none"
            ? muted(`${VERDICT_LABEL[event.verdict] ?? event.verdict}${event.reasons?.length ? ` · ${event.reasons.join(", ")}` : ""}`)
            : null);
}

function timeline(events) {
    if (!events.length) return muted("No check or confirmation has been recorded for this excerpt yet.");
    return element("details", {class: "card timeline-card"},
        element("summary", {}, `Review history · ${events.length} recorded round(s)`),
        element("ul", {class: "timeline"}, ...events.map(eventLine)));
}

function candidateCard(rowData, candidate, context, reload) {
    const recon = rowData.reconciliation;
    const isUnique = recon.status === "confirmable" && recon.unique_part === candidate.id;
    const reason = input("", {maxlength: 400, placeholder: "Why does the old excerpt belong to this sub-segment?"});
    const children = [
        row(element("strong", {}, candidate.speaker_label), relationBadge(candidate),
            muted(`${candidate.id} · ${span(candidate)}`)),
        element("p", {class: "quote"}, candidate.text),
        muted(`Text coverage ${Math.round((candidate.coverage ?? 0) * 100)}% · ` +
            `time overlap with the original selection ${candidate.anchor_overlap_ms} ms · ` +
            `${candidate.same_channel_as_original ? "same channel as original" : "different channel from original"}`),
        row(action("Listen to part", () => context.play(candidate, `${candidate.speaker_label} · ${candidate.id}`))),
    ];
    if (isUnique) {
        children.push(fieldLike("Confirmation reason", reason),
            row(action("Confirm carry to this part", accept(async () => {
                await api(`/quotes/${encodeURIComponent(rowData.id)}/confirm`, {
                    part_revision_id: candidate.id, actor: context.getActor(),
                    reason: required(reason, "confirmation reason"),
                });
                notice(`Old excerpt ${rowData.id} now uses ${candidate.speaker_label} at ${span(candidate)}.`);
                await reload();
            }), {class: "primary"})));
    } else if (candidate.match) {
        children.push(row(action("Use full part as a new excerpt", accept(async () => {
            const saved = await api("/quotes", {
                revision_id: candidate.id, actor: context.getActor(),
                reason: "Re-selected from a confirmed split sub-segment after reconciliation",
            });
            notice(`New quote ${saved.id} created from ${candidate.id}; add it in Editions.`);
            await reload();
        }))));
    }
    return element("article", {class: `card stack recon-candidate${isUnique ? " unique" : ""}`}, ...children);
}

function fieldLike(label, node) {
    return element("label", {class: "field full"}, element("span", {}, label), node);
}

function quoteCard(rowData, context, reload) {
    const recon = rowData.reconciliation;
    const tone = TONE[recon.status] ?? "info";
    const checkReason = input("", {maxlength: 400, placeholder: "Check note (optional)"});
    const cardClass = `card stack recon-card recon-${recon.status}`;
    const children = [
        row(element("strong", {}, rowData.id), toneBadge(recon.status_label || recon.status, tone),
            muted(`Selected from ${rowData.revision_id} · ${rowData.actor ?? "editor"}`)),
        element("p", {class: "quote"}, rowData.excerpt),
    ];
    if (recon.reason_labels?.length) {
        children.push(element("div", {class: "recon-reasons"},
            ...recon.reason_labels.map(text => element("p", {}, `⚠ ${text}`))));
    }
    if (recon.carry?.valid && recon.effective) {
        const target = recon.effective;
        children.push(element("div", {class: "card carry-banner"},
            row(toneBadge("Carry active", "ok"),
                element("strong", {}, `${target.speaker_label} · ${span(target)}`)),
            muted(`Old excerpt text retained; publication uses this sub-segment's speaker and time. ` +
                `Confirmed by ${recon.carry.actor} on ${timeStamp(recon.carry.at)}: ${recon.carry.reason}`)));
    }
    if (recon.base) {
        children.push(row(
            action("Listen to original selection", () =>
                context.play(recon.base, `Original ${rowData.id} · ${recon.base.speaker_label}`)),
            element("a", {href: "#editions", class: "inline-link"}, "Open Editions compose →"),
            action("Record check round", accept(async () => {
                await api(`/quotes/${encodeURIComponent(rowData.id)}/check`, {
                    actor: context.getActor(), reason: checkReason.value.trim(),
                });
                notice(`Check round recorded for ${rowData.id}.`);
                await reload();
            })),
            checkReason,
        ));
    }
    if (recon.candidates.length) {
        children.push(element("h3", {}, `Confirmed sub-segments (${recon.candidates.length})`),
            ...recon.candidates.map(candidate => candidateCard(rowData, candidate, context, reload)));
    } else if (recon.status === "superseded") {
        children.push(muted("This revision was replaced outside a split (correction or upheld objection). " +
            "Select a fresh excerpt from the successor on the Review page."));
        children.push(row(element("a", {href: "#review", class: "inline-link"}, "Open Review →")));
    }
    children.push(timeline(rowData.events));
    return element("article", {class: cardClass}, ...children);
}

export async function checksView(root, context) {
    const filter = choice(FILTERS, "all");
    const summary = stack();
    const list = stack();
    let generation = 0;

    async function reload() {
        const version = ++generation;
        const options = filter.value === "all" ? {} : {status: filter.value};
        const result = await api(query("/tools/quote-reconciliations", options));
        if (version !== generation) return;
        const counts = Object.entries(result.counts);
        summary.replaceChildren(row(...counts.map(([status, count]) =>
            toneBadge(`${STATUS_LABEL[status] ?? status}: ${count}`, TONE[status] ?? "info"))));
        const rows = result.reconciliations;
        if (!rows.length) {
            list.replaceChildren(muted("No old excerpts in this view. Select excerpts from accepted lines, " +
                "then split a line and return here to check them."));
            return;
        }
        list.replaceChildren(...rows.map(rowData => quoteCard(rowData, context, reload)));
    }

    filter.addEventListener("change", () => { void reload(); });
    const checkAll = action("Run check on all split quotes", accept(async () => {
        const result = await api("/tools/quote-reconciliations", {
            actor: context.getActor(), reason: "Bulk reconciliation check after split review",
        });
        notice(`Recorded ${result.events.length} check round(s).`);
        await reload();
    }), {class: "primary"});

    title(root, "Quote checks",
        panel(element("h2", {}, "Old excerpts after a split"),
            muted("When a selected line is split because it mixed voices, each old excerpt is checked against " +
                "the current accepted sub-segments. A unique match can be carried forward only after you confirm " +
                "it; cross-speaker or ambiguous excerpts stay flagged until a new excerpt is selected. " +
                "Published editions keep their original snapshot and audio."),
            row(fieldLike("Show", filter), checkAll), summary),
        panel(element("h2", {}, "Reconciliation worklist"), list));
    await reload();
}

const STATUS_LABEL = {
    direct: "Active line", carried: "Carried", confirmable: "Unique to confirm",
    review: "Needs check", pending_parts: "Awaiting parts", superseded: "Replaced", disputed: "Disputed",
};
