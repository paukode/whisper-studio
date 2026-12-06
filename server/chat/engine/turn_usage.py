"""The running usage of one turn: every model call the turn sent.

One place adds a call to the turn's totals, writes its cost row and builds
the ``usage`` SSE frame, so the totals the chat shows are the sum of the
turn's cost rows. That holds for a call that ended with no RoundResult too
(a mid-stream error, a retry, a round stopped to read a mid-turn message):
the provider processed its prompt and billed it.
"""

import logging
from typing import TYPE_CHECKING

from server.utils import ndjson_dumps

if TYPE_CHECKING:
    from server.chat.engine.context import TurnContext
    from server.chat.engine.events import Usage

log = logging.getLogger("whisper-studio")


class TurnUsage:
    """Totals over the calls of a turn, and the frames that report them."""

    def __init__(self, ctx: "TurnContext") -> None:
        self._ctx = ctx
        # input counts what the provider calls input tokens: with caching on
        # that is only the uncached remainder for Claude. prompt is the whole
        # prompt, normalized across the two cache conventions
        # (server.costs.tracker.prompt_token_total).
        self.input = 0
        self.output = 0
        self.cache_read = 0
        self.cache_creation = 0
        self.prompt = 0
        # Each call priced at its own tier (call_cost), never the summed
        # counts, which could cross a long-context threshold no call did.
        self.cost = 0.0
        self._attempt_open = False

    def open_attempt(self) -> None:
        """A model call is about to be sent."""
        self._attempt_open = True

    def finished(self, usage: "Usage", round_num: int, context_max: int) -> tuple[str, int]:
        """A call that returned a RoundResult: record it and return its
        ``usage`` frame with the size of the context it read. The row is
        written before the frame exists: a Stop or disconnect during the send
        closes the generator there, and the call was billed.

        The context size is the prompt of one request. A round that sent
        more than one (Usage.context_tokens) is recorded with the sum of
        them, and its context is the last one."""
        self._attempt_open = False
        prompt = self._add(usage, round_num)
        context = usage.context_tokens or prompt
        return self._frame(usage, {"context_used": context, "context_max": context_max}), context

    def unfinished(self, round_num: int) -> str | None:
        """The attempt ended with no RoundResult. Record what the provider
        billed for it (the adapter's inflight_usage, None when nothing was
        billed) and return a ``usage`` frame with the new totals, or None.
        Once per attempt, so the round's ``finally`` can call it again.
        Never raises: it also runs on cancellation."""
        if not self._attempt_open:
            return None
        self._attempt_open = False
        ctx = self._ctx
        try:
            probe = getattr(ctx.adapter, "inflight_usage", None)
            usage = probe() if callable(probe) else None
            if usage is None:
                return None
            self._add(usage, round_num)
            # No context figures: the call gave no answer, and its prompt
            # count can be an estimate.
            return self._frame(usage, {})
        except Exception as e:  # noqa: BLE001 - a cost write never costs the turn
            log.error("Could not record the unfinished round %d: %s", round_num, e)
            return None

    def _add(self, usage: "Usage", round_num: int) -> int:
        from server.costs.tracker import call_cost, prompt_token_total, record_turn

        ctx = self._ctx
        counts = (
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
        )
        prompt = prompt_token_total(
            counts[0],
            counts[2],
            counts[3],
            cached_in_input=getattr(ctx.adapter, "cached_in_input", False),
        )
        self.input += counts[0]
        self.output += counts[1]
        self.cache_read += counts[2]
        self.cache_creation += counts[3]
        self.prompt += prompt
        self.cost += call_cost(ctx.model_key, *counts)
        record_turn(
            session_id=ctx.session_id,
            turn_number=round_num,
            model=ctx.model_key,
            input_tokens=counts[0],
            output_tokens=counts[1],
            cache_read_tokens=counts[2],
            cache_creation_tokens=counts[3],
            source=ctx.cost_source,
            estimated=usage.estimated,
            detail=usage.detail,
        )
        return prompt

    def _frame(self, usage: "Usage", context: dict) -> str:
        payload = {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_input": self.input,
            "total_output": self.output,
            "total_prompt": self.prompt,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_creation_tokens": usage.cache_write_tokens,
            "total_cache_read": self.cache_read,
            "total_cache_creation": self.cache_creation,
            "estimated_cost_usd": round(self.cost, 6),
            "model": self._ctx.model_key,
            **context,
        }
        return f"data: {ndjson_dumps({'usage': payload})}\n\n"
