"""What an agent run reads from the turn engine's SSE frames.

``run_turn`` (server/chat/engine/runner.py) yields SSE strings: ``data: {...}``
frames, ``data: [DONE]`` and ``: hb`` heartbeat comments. THIS PARSING IS
COUPLED TO runner.py's PINNED SSE FRAME VOCABULARY (see its module docstring
on golden-fixture pinning): a frame rename needs a matching update here.

Kept to what the agent loop needs: text (buffered per round and flushed on
the round's usage frame, so one "text" event per round), the running usage
total, tool call and result previews for progress events, the error and cost
cap signals, and Notify payloads folded into the returned output.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from server.agents.runtime_support import budget_readout


def preview(text: str, limit: int = 200) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[:limit] + "…"


class RunFrames:
    """The state one agent run builds from its frames. ``emit`` journals and
    publishes a progress event; ``elapsed`` gives the run's seconds so far."""

    def __init__(self, emit: Callable, *, config, extension: dict | None, elapsed: Callable):
        self._emit = emit
        self._config = config
        self._extension = extension
        self._elapsed = elapsed
        self.rounds_used = 0
        self.turn_no = 0
        self.final_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.0,
        }
        self._round_text: list[str] = []
        self.all_text_parts: list[str] = []
        # The final round's message is the report the caller receives; the
        # earlier rounds are narration that lives in the journal.
        self.last_round_text = ""
        self.error_text: str | None = None
        # Set when the engine reports the session's cost cap: the engine gives
        # the agent one final round to report, then ends the run.
        self.cost_capped = False
        self.tools_called: list[str] = []
        # Notify delivers its message as a side effect, not as tool output or
        # model text, so it is folded into the result at every exit.
        self.notifications: list[str] = []

    def flush_round_text(self) -> None:
        if not self._round_text:
            return
        round_text = "".join(self._round_text)
        self._round_text.clear()
        if round_text.strip():
            self.all_text_parts.append(round_text)
            self.last_round_text = round_text
            self._emit("text", turn=self.turn_no, text=preview(round_text, 2000))

    def feed(self, chunk: str) -> None:
        for raw_line in chunk.splitlines():
            if not raw_line.startswith("data: "):
                continue  # heartbeat comments (": hb") and blank lines
            payload = raw_line[len("data: ") :]
            if payload == "[DONE]":
                continue
            try:
                frame = json.loads(payload)
            except json.JSONDecodeError:
                continue
            self._frame(frame)

    def _frame(self, frame: dict) -> None:
        if "usage" in frame:
            # One usage frame per round, with CUMULATIVE totals: the latest is
            # the running total. It closes the round, so its text is flushed.
            u = frame["usage"]
            self.final_usage = {
                "input_tokens": u.get("total_input", 0),
                "output_tokens": u.get("total_output", 0),
                "cache_read_tokens": u.get("total_cache_read", 0),
                "cache_creation_tokens": u.get("total_cache_creation", 0),
                "cost_usd": u.get("estimated_cost_usd", 0.0),
            }
            self.rounds_used += 1
            self.turn_no = self.rounds_used
            self.flush_round_text()
            self._emit(
                "turn_start",
                turn=self.turn_no + 1,
                **budget_readout(
                    self._config,
                    self._extension,
                    next_turn=self.turn_no + 1,
                    elapsed=self._elapsed(),
                    usage=self.final_usage,
                    cost_capped=self.cost_capped,
                ),
            )
        elif "text" in frame and isinstance(frame.get("text"), str):
            self._round_text.append(frame["text"])
        elif "error" in frame:
            self.error_text = frame["error"]
        elif "budget_warning" in frame:
            self.cost_capped = True
        elif "skill_input" in frame:
            # The engine resolves a dispatched call before it sends the frame
            # (runner.py), so this is the real tool.
            tool_name = frame["skill_input"]
            self.tools_called.append(tool_name)
            visible = json.dumps(frame.get("input") or {})
            self._emit(
                "tool_call",
                turn=self.turn_no,
                tool_name=tool_name,
                tool_input_preview=preview(visible, 240),
                tool_input_full=preview(visible, 4000),
            )
        elif "skill_result" in frame:
            output = frame.get("output") or ""
            self._emit(
                "tool_result",
                turn=self.turn_no,
                tool_name=frame["skill_result"],
                output_preview=preview(output, 240),
                output_full=preview(output, 4000),
                # The gate decided (tool_executor.tool_outcome).
                status="error" if frame.get("is_error") else "ok",
            )
        elif "notify" in frame:
            msg = (frame["notify"] or {}).get("message", "")
            if msg:
                self.notifications.append(msg)

    def finalize(self, text: str) -> str:
        """Captured Notify messages merged with the agent's own text, with
        empties and exact repeats dropped (the model may notify AND echo)."""
        blocks: list[str] = []
        seen: set[str] = set()
        for part in [*self.notifications, text]:
            part = (part or "").strip()
            if part and part not in seen:
                seen.add(part)
                blocks.append(part)
        return "\n\n".join(blocks)
