"""Where a billed model call came from: the ``source`` of a cost-log row.

Every writer names one of these, so the Costs tab can split spend by source
and nothing lands in the log unlabelled. Some sources only label old rows and
take no new ones: ``unattributed`` for rows written before sources were
recorded (migration 021), ``activity_label`` for the model-written activity
captions, which no longer exist (the activity rows are named by fixed text,
with no model call), and ``query_rewrite`` and ``index`` for the retrieval
query rewrite and the folder index, which were removed.
"""

from __future__ import annotations

# Sources that only label rows already in the log; no writer may use them.
HISTORY_ONLY: frozenset[str] = frozenset(
    {"unattributed", "activity_label", "query_rewrite", "index"}
)

SOURCE_LABELS: dict[str, str] = {
    "chat": "Chat",
    "agent": "Agents",
    "workflow": "Workflows",
    "cron": "Scheduled tasks",
    "headless": "Headless runs",
    "wake": "Replies to agent reports",
    "memory": "Memory",
    "compaction": "Compaction",
    "title": "Titles",
    "query_rewrite": "Query rewrite",
    "classifier": "Auto-mode classifier",
    "explainer": "Permission explainer",
    "evaluator": "Goal evaluator",
    "activity_label": "Activity labels",
    "condensation": "Transcript condensation",
    "ocr": "OCR",
    "index": "Workspace index",
    "buddy": "Buddy",
    "doctor": "Doctor checks",
    "unattributed": "Unattributed (recorded before sources)",
}


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, source or SOURCE_LABELS["unattributed"])


def require_source(source: str) -> str:
    """The source, validated: an unknown or empty one is a programming error
    that would leave spend unlabelled, so it raises instead of guessing."""
    if source not in SOURCE_LABELS or source in HISTORY_ONLY:
        raise ValueError(f"unknown cost source {source!r}")
    return source
