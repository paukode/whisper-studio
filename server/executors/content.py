from server.executors import register_executor

# The meeting_notes style of SummarizeTranscript: the write-up a person sends
# to the people who were in the meeting.
MEETING_NOTES_STYLE = """Write meeting notes that a colleague who missed the meeting can act on.

Use this structure. Omit a section, heading included, when the transcript has nothing for it.

## [Topic] ([date, only when the transcript gives one])
**Who was there:** names from the speaker labels. Omit the line when no name is known.

### What we covered
2 or 3 sentences: what the meeting was about and its goal.

### Decisions made
One bullet for each decision, stated plainly.

### Actions
A table with the columns Who, What, By when. One row for each action. Write TBC when no owner or date was given.

### What came up
The main discussion threads, grouped by topic, one or two lines each.

### Blockers or issues
What is in the way and why it matters.

### Next up
What happens next, or what people wait for.

Rules:
- Every name, date, number, decision and action must come from the transcript. Do not guess an owner or a deadline. Keep a relative date as it was said ("by Friday").
- Keep technical terms, system names and numbers. Make each action specific.
- Drop greetings, small talk and false starts. Compress a long exchange into the point it reached.
- Match the length to the meeting: a short check-in gets a short summary.
- Speech-to-text can mangle names, numbers and dates. Do not state a doubtful one as fact.
- End with a short note in italics that lists what was unclear or missing, when there is something to list.
- No filler openers ("It was noted that"), no em dashes, no emoji, no horizontal rules."""


@register_executor("SummarizeTranscript", read_only=True, concurrent_safe=True, emits_prompt=True)
def exec_summarize(tool_input, transcript, current_attachments):
    style = tool_input.get("style", "brief")
    if not transcript.strip():
        return "No transcript available to summarize."
    instructions = {
        "action_items": "Extract all action items, tasks, and commitments. List each with who is responsible if mentioned.",
        "meeting_notes": MEETING_NOTES_STYLE,
        "key_points": "Extract the key points and main takeaways as a bulleted list.",
        "brief": "Provide a 2-3 sentence summary.",
    }
    return f"STYLE: {instructions.get(style, instructions['brief'])}\n\nTRANSCRIPT:\n{transcript}"


@register_executor("AnalyzeDocument", read_only=True, concurrent_safe=True, emits_prompt=True)
def exec_analyze_document(tool_input, transcript, current_attachments):
    filename = tool_input["filename"]
    question = tool_input["question"]
    section = tool_input.get("section")
    store = current_attachments
    if not store:
        return "No documents attached."
    # Mirror the per-file cap used when injecting attachments so a huge
    # document can't blow the context window even when re-fetched whole.
    CAP = 150_000
    for att in store.values():
        if att.get("filename") == filename:
            if att["kind"] == "document":
                text = att["text"]
                if section is not None and str(section).strip():
                    from server.extract.outline import get_section

                    sec = get_section(text, att.get("sections") or [], section)
                    if sec is not None:
                        return (
                            f"DOCUMENT [{filename}] section {section}:\n{sec}\n\n"
                            f"ANALYSIS QUESTION: {question}"
                        )
                    return (
                        f"Section '{section}' not found in '{filename}'. "
                        f"Outline:\n{att.get('outline') or '(no headings)'}"
                    )
                if len(text) > CAP:
                    text = (
                        text[:CAP] + f"\n\n[Truncated at {CAP:,} chars. "
                        f"Pass section=<number from the outline> for more.]"
                    )
                return f"DOCUMENT [{filename}]:\n{text}\n\nANALYSIS QUESTION: {question}"
            if att["kind"] == "image":
                return f"'{filename}' is an image already visible in the conversation. Analyze it directly from the image content above."
    available = [a["filename"] for a in store.values()]
    return f"Document '{filename}' not found. Available files: {', '.join(available) if available else 'none'}"
