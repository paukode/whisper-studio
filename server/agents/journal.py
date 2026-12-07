"""On-disk record of every agent run, written while the run is alive.

An agent's work used to exist in three fragile places: the parent's tool
result (gone once it leaves context), the live registry (gone on restart) and
the task registry row (written only after a normal return, so a cancelled or
crashed member left nothing). The journal makes the record primary:

    <session folder>/subagents/<agent_id>/
        meta.json       the whole task, type, model, workflow run, budgets,
                        status, stop reason, usage, and the run ids
        events.jsonl    every progress event as it happened
        messages.json   the API message list, rewritten at every round start
        report.md       the final report: the model's own, or a salvage one

The task registry row (server/tasks/registry.py) is created when the run
starts and points at events.jsonl, so ``Job.output`` tails a live agent and
returns a finished one's report regardless of how it ended. ``messages.json``
is what lets a stopped agent be resumed with its context intact.

The agent id names the conversation; each assignment (the first brief, and
each resume) is a run with its own run id, rounds and deadline. ``run_id`` in
meta.json is the current run, ``run_ids`` every run in order.
"""

from __future__ import annotations

import json
import logging
import os
from collections import Counter
from datetime import UTC, datetime

from server.agents.outcome import END_STATES, TASK_EVENTS, known_reason, run_status
from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")


# What the parent reads per member and what the registry keeps as result_text.
REPORT_CHARS = 6000

# Appended to the final-round reminder of every agent so the last message is a
# report the parent can act on, not the tail of a narration.
# The parts of every agent report after the answer to the brief. The system
# prompt of each built-in type asks for the same parts
# (server/agents/type_prompts.py), so a report has one shape whether the
# agent ends on its own or a limit makes it end.
REPORT_SHAPE = (
    "FINDINGS: what you established, most important first.\n"
    "EVIDENCE: where each finding comes from (file, URL, command output).\n"
    "NOT CHECKED: what remains open and why you stopped there.\n"
    "LEFT AS IT WAS: what you were not sure about and did not change.\n"
    "OUTSIDE THE TASK: problems you saw that the brief did not ask about. Name "
    "them, do not fix them.\n"
    "CONFIDENCE: high, medium or low, with the reason in one line.\n"
    "TOUCHED: files written, artifacts created, branches or PRs.\n"
    "ONE LINE: the sentence the caller can quote to the user.\n"
)

REPORT_TEMPLATE = (
    "<system-reminder>Write your final report now. Give first what the brief "
    "asked you to report back, then this shape:\n"
    + REPORT_SHAPE
    + "If your instructions name a required last line, end with it. "
    "The caller has not seen anything you wrote before this message."
    "</system-reminder>"
)

# Told to the parent alongside every agent report (Claude Code's rule for
# subagent output: the user never saw it, so the parent must relay it).
RELAY_NOTE = (
    "These reports were not shown to the user. Relay what matters, say how "
    "confident each report is, and use Job (action output) <agent_id> for a full record."
)


def session_agents_dir(session_id: str) -> str:
    """Where the journals of a session's agents live
    (server/infrastructure/session_paths.py). Made on first use. They go
    with the session's folder when the session is deleted."""
    return session_paths.subagents_dir(session_id)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_atomic(path: str, text: str) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def with_notes(notes: str, report: str) -> str:
    """One text of a run: the runtime's notes about it, then its report. The
    report comes last, so the fixed last line of a review or verify report
    (server/agents/report_checks.py) stays the last line."""
    notes, report = (notes or "").strip(), report or ""
    if notes and report.strip():
        return f"{notes}\n\n{report}"
    return notes or report


# The longest last line a delivered report keeps, and the share of the
# REPORT_CHARS the notes may take when the report itself is cut.
LAST_LINE_CHARS = 1000
CUT_NOTES_CHARS = REPORT_CHARS // 2
_CUT_MARK = (
    "[... {n} characters of the report cut here; Job (action output) gives the full report ...]"
)


def delivered_text(notes: str, report: str) -> str:
    """``with_notes`` in the REPORT_CHARS the caller reads. The last line of
    the report always stays last: the fixed last line of a review or verify
    report (server/agents/report_checks.py) is what a caller reads. A report
    that fits keeps all of its text and the notes give way. A longer report
    keeps its last non-empty line (capped) first, then the notes, then the
    head of its body with a mark where the cut is. report.md keeps the
    complete report."""
    notes, report = (notes or "").strip(), report or ""
    if len(report) <= REPORT_CHARS:
        room = max(0, REPORT_CHARS - len(report) - 2)
        return with_notes(notes[:room], report)
    lines = report.rstrip().splitlines(keepends=True)
    last = (lines.pop() if lines else "").strip()[:LAST_LINE_CHARS]
    body = "".join(lines).rstrip()
    # The last line and the notes are bounded (LAST_LINE_CHARS,
    # CUT_NOTES_CHARS), so the mark and some head always fit after them.
    notes = notes[:CUT_NOTES_CHARS]
    used = len(last) + (len(notes) + 2 if notes else 0)
    room = REPORT_CHARS - used - len(_CUT_MARK.format(n=len(report))) - 2
    head = body[: max(0, room)].rstrip()
    # Only head and last are copied from the report; notes and the mark's
    # surrounding newlines are added for delivery.
    mark = _CUT_MARK.format(n=len(report) - len(head) - len(last))
    return with_notes(notes, "\n".join(x for x in (head, mark, last) if x))


def find_dir(agent_id: str, session_id: str | None = None) -> str | None:
    """Locate an agent's journal directory; scans every session dir when the
    session is unknown (a resume request only carries the agent id)."""
    if not agent_id or "/" in agent_id or agent_id.startswith("."):
        return None
    if session_id:
        root = session_paths.existing(session_id, session_paths.SUBAGENTS)
        d = os.path.join(root, agent_id) if root else ""
        return d if d and os.path.isdir(d) else None
    for root in session_paths.session_folders(session_paths.SUBAGENTS):
        d = os.path.join(root, agent_id)
        if os.path.isdir(d):
            return d
    return None


def _line_count(path: str) -> int:
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


# Events the pane reads in one request; a chatty run keeps its newest ones.
FEED_EVENTS_MAX = 2000

# A workflow script often opens every agent's task with the same long brief.
# The pane folds an opening at least this long, so the part that differs is
# what shows; a shorter shared opening stays inline.
SHARED_BRIEF_MIN = 500


def shared_brief(agent_dir: str, meta: dict) -> dict | None:
    """The opening this agent's task shares with another agent of the same
    workflow run, as ``{"text": brief, "agents": k}``: the shared text cut
    back to a line or sentence end, and how many other agents' tasks start
    with it. The text, not an offset, because the pane slices in UTF-16 and
    Python counts code points. None outside a workflow, when the shared part
    is short, or when nothing of the agent's own follows it."""
    run_id = meta.get("workflow_run_id")
    task = meta.get("task") or ""
    if not run_id or len(task) <= SHARED_BRIEF_MIN:
        return None
    session_dir, own = os.path.split(agent_dir)
    try:
        names = os.listdir(session_dir)
    except OSError:
        return None
    others: list[str] = []
    for name in names:
        if name == own:
            continue
        try:
            with open(os.path.join(session_dir, name, "meta.json"), encoding="utf-8") as f:
                other = json.load(f)
        except (OSError, ValueError):
            continue
        if other.get("workflow_run_id") == run_id and isinstance(other.get("task"), str):
            others.append(other["task"])
    longest = max((len(os.path.commonprefix([task, o])) for o in others), default=0)
    if longest >= len(task):
        return None
    line_end = task.rfind("\n", 0, longest)
    sentence_end = task.rfind(". ", 0, longest)
    cut = max(line_end + 1 if line_end >= 0 else 0, sentence_end + 2 if sentence_end >= 0 else 0)
    if cut < SHARED_BRIEF_MIN or not task[cut:].strip():
        return None
    brief = task[:cut]
    return {"text": brief, "agents": sum(1 for o in others if o.startswith(brief))}


def load_feed(agent_id: str) -> dict | None:
    """What the agent pane shows: meta, the newest FEED_EVENTS_MAX progress
    events (oldest first), the report, and the brief the task shares with
    its workflow siblings. The API message list is left on disk; the pane
    never needs it."""
    d = find_dir(agent_id)
    if not d:
        return None
    out: dict = {"agent_id": agent_id, "meta": {}, "events": [], "report": "", "shared_brief": None}
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            out["meta"] = json.load(f)
    except (OSError, ValueError):
        pass
    out["shared_brief"] = shared_brief(d, out["meta"])
    try:
        with open(os.path.join(d, "events.jsonl"), encoding="utf-8") as f:
            lines = f.readlines()[-FEED_EVENTS_MAX:]
    except OSError:
        lines = []
    for line in lines:
        try:
            out["events"].append(json.loads(line))
        except ValueError:
            continue
    try:
        with open(os.path.join(d, "report.md"), encoding="utf-8", newline="") as f:
            out["report"] = f.read()
    except OSError:
        pass
    return out


def load(agent_id: str, session_id: str | None = None) -> dict | None:
    """The stored record: meta plus messages and report when present."""
    d = find_dir(agent_id, session_id)
    if not d:
        return None
    out: dict = {"dir": d, "meta": {}, "messages": None, "report": ""}
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            out["meta"] = json.load(f)
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(d, "messages.json"), encoding="utf-8") as f:
            msgs = json.load(f)
        out["messages"] = msgs if isinstance(msgs, list) else None
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(d, "report.md"), encoding="utf-8", newline="") as f:
            out["report"] = f.read()
    except OSError:
        pass
    return out


def run_report(agent_id: str, session_id: str | None, run_id: str) -> str:
    """The complete report of the run ``run_id``, or "" when the record does
    not hold it. report.md and meta.json belong to the last run that wrote
    them: a resume that has not opened its record yet (it waits for a slot)
    still finds the previous run's report there. So the report counts only
    when the record names the same run and that run has ended."""
    if not run_id:
        return ""
    try:
        rec = load(agent_id, session_id or None) or {}
    except Exception:  # noqa: BLE001 - best effort, the caller has a fallback
        return ""
    meta = rec.get("meta") or {}
    if meta.get("run_id") != run_id or meta.get("status") not in END_STATES:
        return ""
    return rec.get("report") or ""


def salvage_report(
    reason: str,
    *,
    texts: list[str],
    tools_called: list[str],
    turns_used: int,
    error: str = "",
    agent_id: str = "",
) -> str:
    """A report assembled by the runtime when the model never got to write
    one. Deterministic: the last things the agent said, its tool trail, and
    where the full record lives."""
    label = {
        "cancelled": "cancelled before it could report",
        "failed": "failed before it could report",
        "cost_cap": "stopped at the cost cap before it could report",
        "deadline": "stopped at the time limit before it could report",
        "round_limit": "stopped at the round limit before it could report",
        "refused_calls": "stopped after repeated refused calls before it could report",
    }.get(reason, f"stopped ({reason}) before it could report")
    lines = [
        f"[Agent {label}. This report was assembled by the runtime from the "
        f"agent's record after {turns_used} tool round(s); the agent did not write it.]"
    ]
    if error:
        lines.append(f"Error: {error[:500]}")
    said = [t.strip() for t in texts if t and t.strip()]
    if said:
        tail = "\n\n".join(said[-3:])
        if len(tail) > 2500:
            tail = "…" + tail[-2500:]
        lines.append("Last things it wrote:\n" + tail)
    else:
        lines.append("It wrote no prose before stopping.")
    if tools_called:
        counts = Counter(tools_called).most_common(10)
        from server.tool_surface import mention

        lines.append("Tools used: " + ", ".join(f"{mention(n)} x{c}" for n, c in counts))
    if agent_id:
        lines.append(f"Full record: Job (action output) {agent_id}")
    return "\n\n".join(lines)


class AgentJournal:
    """One run's on-disk record plus its task registry row."""

    def __init__(self, agent_id: str, dir_path: str):
        self.agent_id = agent_id
        self.dir = dir_path
        self.events_path = os.path.join(dir_path, "events.jsonl")
        self.messages_path = os.path.join(dir_path, "messages.json")
        self.report_path = os.path.join(dir_path, "report.md")
        self.meta_path = os.path.join(dir_path, "meta.json")
        self._meta: dict = {}
        self._closed = False
        # Failure kinds already logged, so a full disk logs one line per kind.
        self._warned: set[str] = set()
        # Sequence number of the last event written: its line index in
        # events.jsonl, which a reopened record continues from.
        self._seq = 0

    def _warn(self, kind: str, err: Exception) -> None:
        if kind not in self._warned:
            self._warned.add(kind)
            log.warning("agent journal: %s not written for %s: %s", kind, self.agent_id, err)

    # ── lifecycle ─────────────────────────────────────────────────────────

    @classmethod
    def open(
        cls,
        agent_id: str,
        *,
        session_id: str,
        task: str,
        agent_type: str,
        model: str | None,
        max_turns: int | None = None,
        deadline_seconds: float | None = None,
        parent_agent_id: str | None = None,
        team_id: str | None = None,
        agent_name: str | None = None,
        workflow_run_id: str | None = None,
        resumed: bool = False,
        run_id: str = "",
        read_only: bool = False,
        isolation: str = "none",
        asks_in_chat: bool = False,
    ) -> AgentJournal | None:
        """Create (or reopen) the record and its registry row. Returns None
        when the disk is not writable; callers treat that as "no journal".
        The task is kept whole: the pane shows the part of it that differs
        from the other agents of the same workflow run."""
        d = ""
        try:
            d = os.path.join(session_agents_dir(session_id), agent_id)
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            log.warning("agent journal: cannot create %s: %s", d, e)
            return None
        j = cls(agent_id, d)
        prev: dict = {}
        if resumed:
            try:
                with open(j.meta_path, encoding="utf-8") as f:
                    prev = json.load(f)
            except (OSError, ValueError):
                prev = {}
            j._seq = _line_count(j.events_path)
        runs = int(prev.get("runs") or 0) + 1
        j._meta = {
            **prev,
            "agent_id": agent_id,
            "session_id": session_id,
            "task": prev.get("task") or task or "",
            "last_message": (task or "")[:4000] if resumed else "",
            "agent_type": agent_type,
            # A resume passes no name; the run keeps the one it started with.
            "agent_name": agent_name or prev.get("agent_name"),
            "model": model or "",
            "parent_agent_id": parent_agent_id,
            "team_id": team_id,
            "workflow_run_id": prev.get("workflow_run_id") or workflow_run_id,
            "max_turns": max_turns,
            "deadline_seconds": deadline_seconds,
            # How the run may act, so a resume runs the same way
            # (server/tasks/agents.py resume_agent).
            "read_only": bool(read_only),
            "isolation": isolation or "none",
            # A background agent a chat started asks in it (agent_asks.py).
            "asks_in_chat": bool(asks_in_chat),
            "status": "running",
            "stop_reason": "",
            "runs": runs,
            "run_id": run_id,
            "run_ids": [*(prev.get("run_ids") or []), run_id],
            "started_at": prev.get("started_at") or _now(),
            "resumed_at": _now() if resumed else None,
            "finished_at": None,
            "rounds": int(prev.get("rounds") or 0),
            "usage": prev.get("usage") or {},
        }
        j._save_meta()
        # The run writes its one "started" event itself, with its limits
        # (server/agents/runtime.py). A resume marks where the new run begins
        # in the record, with the message that resumed it.
        if resumed:
            j.event("resumed", task=(task or "")[:2000], model=model, run_id=run_id)
        # The registry row is what the header's task list shows; announcing it
        # here, and its end in finish(), is what puts every agent there live,
        # however it was started (a chat turn, detached, resumed, a workflow).
        try:
            from server.tasks import registry
            from server.tasks.events import emit_task_event

            registry.ensure_active_task(
                agent_id,
                kind="agent",
                session_id=session_id,
                title=j._meta["task"],
                output_path=j.events_path,
                meta={
                    "agent_type": agent_type,
                    # The list names a named agent (a workflow label, a team
                    # member) by its name; the title keeps the task's start.
                    "agent_name": j._meta["agent_name"] or "",
                    "model": model or "",
                    "journal_dir": d,
                    "team_id": team_id or "",
                    "parent_agent_id": parent_agent_id or "",
                    "run_id": run_id,
                    # Its result goes to the run's script, not to the chat
                    # (server/agents/completion_inject.py).
                    "workflow_run_id": j._meta["workflow_run_id"] or "",
                },
            )
            row = registry.get_task(agent_id)
            if row:
                emit_task_event(session_id, "task_started", row)
        except Exception as e:  # noqa: BLE001 - the registry is a mirror, never the record
            log.warning("agent journal: registry row for %s not written: %s", agent_id, e)
        return j

    def event(self, phase: str, **fields) -> int:
        """Append one progress event and return its sequence number, the key
        the live feed merges on (the agent pane reads the record once, then
        appends only the events numbered past what it holds)."""
        self._seq += 1
        line = {"seq": self._seq, "ts": _now(), "phase": phase, **fields}
        try:
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except (OSError, TypeError, ValueError) as e:
            self._warn("event", e)
        return self._seq

    def checkpoint(self, round_num: int, messages: list) -> None:
        """Snapshot the API message list so a killed run can be resumed from
        its last round; called by the runner at every round start with the
        TurnContext.on_round arguments (round number, then messages)."""
        try:
            _write_atomic(self.messages_path, json.dumps(messages, ensure_ascii=False, default=str))
            self._meta["rounds"] = max(int(self._meta.get("rounds") or 0), round_num)
            self._meta["checkpoint_at"] = _now()
            self._save_meta()
        except (OSError, TypeError, ValueError) as e:
            self._warn("checkpoint", e)

    def finish(
        self,
        *,
        stop_reason: str,
        report: str,
        turns_used: int,
        usage: dict | None = None,
        messages: list | None = None,
        notes: str = "",
    ) -> None:
        """Write the report and the terminal state; the status follows from
        ``stop_reason`` (server.agents.outcome). Idempotent: the first
        terminal write wins (a cancelled run's salvage must not be overwritten
        by a later teardown). ``notes`` is what the runtime says about the run
        (server/agents/run_result.py): report.md holds the report alone, the
        record keeps the notes in meta.json, and the task row gets the notes
        before the report."""
        if self._closed:
            return
        stop_reason = known_reason(stop_reason)
        status = run_status(stop_reason)
        self._closed = True
        if messages is not None:
            try:
                _write_atomic(
                    self.messages_path, json.dumps(messages, ensure_ascii=False, default=str)
                )
            except (OSError, TypeError, ValueError) as e:
                self._warn("messages", e)
        try:
            _write_atomic(self.report_path, report or "")
        except OSError as e:
            self._warn("report", e)
        self._meta.update(
            status=status,
            stop_reason=stop_reason,
            finished_at=_now(),
            rounds=max(int(self._meta.get("rounds") or 0), turns_used),
            usage=usage or self._meta.get("usage") or {},
            notes=notes or "",
        )
        self._save_meta()
        self.event(
            "finished",
            status=status,
            stop_reason=stop_reason,
            turns_used=turns_used,
            run_id=self._meta.get("run_id") or "",
        )
        try:
            from server.tasks import registry
            from server.tasks.events import emit_task_event

            finished = registry.finish_task(
                self.agent_id,
                status=status,
                exit_code=None,
                result_text=delivered_text(notes, report),
            )
            if finished:
                emit_task_event(
                    str(self._meta.get("session_id") or ""), TASK_EVENTS[status], finished
                )
        except Exception as e:  # noqa: BLE001 - mirror only
            log.warning("agent journal: registry finish for %s failed: %s", self.agent_id, e)

    @property
    def closed(self) -> bool:
        return self._closed

    def _save_meta(self) -> None:
        try:
            _write_atomic(self.meta_path, json.dumps(self._meta, ensure_ascii=False, default=str))
        except (OSError, TypeError, ValueError) as e:
            self._warn("meta", e)


def record_outcome(meta: dict) -> dict:
    """``status``, ``stop_reason`` and ``turns_used`` of a record, for a report
    row built from it. A record with no stop reason was cut off by a cancel.
    The status follows the stop reason, so a record written before the
    status did (a limit stop then read "completed") reads right too."""
    reason = known_reason(meta.get("stop_reason") or "cancelled")
    return {
        "status": run_status(reason),
        "stop_reason": reason,
        "turns_used": int(meta.get("rounds") or 0),
    }


def close_quietly(
    journal: AgentJournal | None,
    stop_reason: str,
    report: str,
    *,
    turns_used: int = 0,
    usage: dict | None = None,
    messages: list | None = None,
    notes: str = "",
) -> None:
    """Terminal write to a record; idempotent, never raises into the run."""
    if journal is None or journal.closed:
        return
    try:
        journal.finish(
            stop_reason=stop_reason,
            report=report,
            turns_used=turns_used,
            usage=usage,
            messages=messages,
            notes=notes,
        )
    except Exception as e:  # noqa: BLE001 - the record must never take the run down
        log.warning("agent journal close failed for %s: %s", journal.agent_id, e)
