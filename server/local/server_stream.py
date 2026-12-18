"""Model-server protocol helpers for on-device turns (llama-server and mlx_lm).

The agentic loop itself lives in the unified turn engine
(server/chat/engine/runner.py + engine/local.py, the LocalAdapter); this
module keeps the wire specifics the adapter builds on: the
``/v1/chat/completions`` SSE parser, the tool-call accumulator, argument
coercion, tool-result message rendering, and the local post-turn memory hooks.
Both engines speak the same OpenAI-compatible SSE, so one parser serves both
(the only dialect difference, the reasoning delta field name, is folded in
below).

Speaking the engines' OpenAI-compatible endpoint means they do the per-family
work:

  * ``tool_calls`` arrive already parsed into OpenAI shape (name + JSON
    arguments), for every family upstream supports, so a new GGUF in config gets
    tool calling with no marker constants here.
  * reasoning usually arrives on its own field (``reasoning_content`` on
    llama-server, ``reasoning`` on mlx_lm), so the thinking channel needs no
    marker work. The one exception: mlx_lm reports ``has_thinking`` False for
    many Qwen MLX finetunes, so it does NOT claim their thought channel and the
    whole block leaks inline in ``content`` as ``<think>...</think>``. A small
    streaming splitter (``_ThinkSplitter``) catches that one leading block and
    routes it to the thinking channel; otherwise the UI only ever shows
    "Generating...". It never touches a response that has no leading tag.
  * real token counts arrive on ``usage`` (with ``stream_options.include_usage``),
    so the counter and context meter report measured tokens.

Because of that, this module contains NO model-specific tokens. There is no
fallback runtime: if llama-server cannot serve the model, the turn errors.
"""

from __future__ import annotations

import json
import logging
import uuid

log = logging.getLogger("whisper-studio")

_REQUEST_TIMEOUT = 900.0

# A server that does not separate reasoning leaks the thought block inline in
# ``content`` as these tags (mlx_lm with has_thinking False, a llama-server
# whose reasoning parser did not claim the channel). The splitter below
# recognizes ONE leading block, the only place a thinking model puts it, so a
# later literal "<think>" in prose is left in the answer untouched.
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
# How far to read for a leading tag before calling the content a plain answer. A
# thinking model opens within the first token or two, so this only adds a tiny
# start-of-answer hold for a non-thinking response.
_THINK_LEAD_SCAN = 64


def _partial_tail_len(text: str, tags: tuple[str, ...]) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of one
    of ``tags``, so a tag split across two SSE chunks is held, not missed."""
    longest = 0
    for tag in tags:
        for n in range(min(len(tag) - 1, len(text)), 0, -1):
            if text.endswith(tag[:n]):
                longest = max(longest, n)
                break
    return longest


class _ThinkSplitter:
    """Split an inline-reasoning content stream into ``("text"|"thinking",
    piece)``. States: ``lead`` (undecided), ``think`` (inside the block),
    ``text`` (answer; no further tag search). Fed ``content`` deltas; call
    ``flush`` at end of stream to drain a block with no closing tag."""

    __slots__ = ("_buf", "_state")

    def __init__(self) -> None:
        self._buf = ""
        self._state = "lead"

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buf += text
        out: list[tuple[str, str]] = []
        while self._buf:
            if self._state == "text":
                out.append(("text", self._buf))
                self._buf = ""
                break
            if self._state == "think":
                idx = self._buf.find(_THINK_CLOSE)
                if idx == -1:
                    keep = _partial_tail_len(self._buf, (_THINK_CLOSE,))
                    if len(self._buf) > keep:
                        out.append(("thinking", self._buf[: len(self._buf) - keep]))
                        self._buf = self._buf[len(self._buf) - keep :]
                    break
                if idx:
                    out.append(("thinking", self._buf[:idx]))
                self._buf = self._buf[idx + len(_THINK_CLOSE) :]
                self._state = "text"
                continue
            # lead: a thought block is recognized ONLY when <think> opens the
            # content (after optional whitespace). A <think> that appears after
            # real answer text is prose, so a plain answer is never mis-split.
            stripped = self._buf.lstrip()
            if stripped.startswith(_THINK_OPEN):
                self._buf = stripped[len(_THINK_OPEN) :]
                self._state = "think"
                continue
            # Keep waiting only while what we have could still grow into a
            # leading <think> (all whitespace, or a prefix of the tag); once it
            # cannot, or the scan window is used up, it is a plain answer.
            if (not stripped or _THINK_OPEN.startswith(stripped)) and len(
                self._buf
            ) < _THINK_LEAD_SCAN:
                break
            out.append(("text", self._buf))
            self._buf = ""
            self._state = "text"
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        out = [("thinking" if self._state == "think" else "text", self._buf)]
        self._buf = ""
        return out


def _tool_results_to_messages(tool_results: list[dict], names_by_id: dict[str, str]) -> list[dict]:
    """Executed results → native OpenAI ``tool`` messages.

    The template consumes them as real tool responses, a much stronger signal
    than a plain user turn that this text is a tool result rather than the
    user talking.
    """
    msgs = []
    for r in tool_results:
        tid = r.get("tool_use_id", "")
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": tid,
                "name": names_by_id.get(tid, "tool"),
                "content": _result_text(r.get("content", "")),
            }
        )
    return msgs


# What an on-device model reads in place of a picture a tool returned.
IMAGE_NOT_SHOWN = "[Picture not shown: this model cannot see images.]"


def _result_text(content) -> str:
    """One tool result as the text an on-device model reads.

    A result is a string, or the block list a picture tool returns (an image
    block plus its caption). Vision is not wired locally, so the text blocks
    pass and each picture becomes one short note: the base64 payload as text
    would cost the context tens of thousands of tokens and show the model
    nothing.
    """
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts: list[str] = []
    for b in content:
        if not isinstance(b, dict):
            parts.append(str(b))
        elif isinstance(b.get("text"), str):
            parts.append(b["text"])
        elif b.get("type") == "image":
            parts.append(IMAGE_NOT_SHOWN)
    return "\n".join(p for p in parts if p)


class _CallAccumulator:
    """Reassemble indexed calls, retaining errors until usage has arrived."""

    def __init__(self) -> None:
        self._by_index: dict[int, dict] = {}
        self.error: str | None = None
        self.seen = False

    @property
    def names(self) -> list[str]:
        return [c["name"] for c in self._by_index.values()] or (
            ["unknown tool"] if self.seen else []
        )

    @property
    def argument_chars(self) -> int:
        return sum(len(c["args"]) for c in self._by_index.values())

    def feed(self, deltas: list[dict]) -> None:
        self.seen = True
        if not isinstance(deltas, list):
            self.error = "Tool call deltas must be a list."
            return
        for d in deltas:
            if not isinstance(d, dict) or type(d.get("index")) is not int or d["index"] < 0:
                self.error = "Tool call has a missing or invalid index."
                continue
            idx = d["index"]
            fn = d.get("function")
            if not isinstance(fn, dict):
                self.error = "Tool call is missing its function."
                continue
            slot = self._by_index.get(idx)
            if slot is None:
                name = fn.get("name")
                if not isinstance(name, str) or not name.strip():
                    self.error = "Orphan tool arguments: no named call was started."
                    continue
                slot = {"id": None, "name": name, "args": ""}
                self._by_index[idx] = slot
            if "id" in d and d["id"] is not None:
                if not isinstance(d["id"], str) or not d["id"].strip():
                    self.error = "Tool call has an invalid id."
                elif slot["id"] not in (None, d["id"]):
                    self.error = "Conflicting tool call ids."
                else:
                    slot["id"] = d["id"]
            if "name" in fn and fn["name"] not in (None, slot["name"]):
                self.error = "Conflicting tool call names."
            if "arguments" in fn:
                if not isinstance(fn["arguments"], str):
                    self.error = "Tool arguments must be a JSON string."
                else:
                    slot["args"] += fn["arguments"]

    def finish(self) -> list[dict]:
        """Return complete objects only, refusing the whole invalid round."""
        from server.tool_inputs import ToolInputError, parse_tool_arguments, validate_call_ids

        if self.error:
            raise ToolInputError(self.error)
        calls = [
            {
                # Some local servers omit ids; keep the unique-id fallback.
                "id": slot["id"] or f"call_{uuid.uuid4().hex[:24]}",
                "name": slot["name"],
                "input": parse_tool_arguments(slot["args"], slot["name"]),
            }
            for _, slot in sorted(self._by_index.items())
        ]
        validate_call_ids(calls)
        return calls


async def _stream_round(base_url: str, payload: dict):
    """One generation round. Yields ``("text"|"thinking", piece)`` as it decodes,
    then ``("done", {"calls": [...], "finish_reason": str, "usage": {...}})``.

    Raises RuntimeError on transport/HTTP failure so the caller can surface it.
    """
    import httpx

    from server.local import serving

    acc = _CallAccumulator()
    think = _ThinkSplitter()
    # Once the server has sent reasoning on its own field, content is the clean
    # answer and the inline splitter is bypassed (no start-of-answer hold).
    saw_reasoning = False
    finish_reason = None
    usage: dict = {}
    completed = False
    # Counted while the server answers it (serving.requests_in_flight), so a
    # round sent behind it can say it waits.
    with serving.counted_request():
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            async with client.stream(
                "POST",
                f"{base_url}/v1/chat/completions",
                # include_usage is what makes the server append a final chunk
                # carrying prompt/completion token counts; without it the stream
                # ends with only a `timings` object and no counts.
                json={**payload, "stream": True, "stream_options": {"include_usage": True}},
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode(errors="replace")
                    raise RuntimeError(f"model server returned {resp.status_code}: {body[:500]}")
                async for line in resp.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        completed = True
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError as e:
                        # A dropped line can hold text or a tool-call delta, so the
                        # round fails instead of going on with a hole in it.
                        raise RuntimeError(
                            f"model server sent a stream line that is not JSON: {data[:200]!r}"
                        ) from e
                    if obj.get("error"):
                        raise RuntimeError(f"model server error: {str(obj['error'])[:400]}")
                    # The usage chunk arrives last and carries an EMPTY choices list,
                    # so it must be read before the delta handling below.
                    if isinstance(obj.get("usage"), dict):
                        usage = obj["usage"]
                    choices = obj.get("choices") or [{}]
                    choice = choices[0] if choices else {}
                    delta = choice.get("delta") or {}
                    # llama-server puts reasoning on `reasoning_content`; mlx_lm
                    # server puts it on `reasoning`. Same channel either way.
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if reasoning:
                        saw_reasoning = True
                        yield ("thinking", reasoning)
                    content = delta.get("content")
                    if content:
                        if saw_reasoning:
                            yield ("text", content)
                        else:
                            # The server did not claim the thought channel, so a
                            # leading <think> block (if any) is split out here.
                            for kind, piece in think.feed(content):
                                yield (kind, piece)
                    if delta.get("tool_calls"):
                        acc.feed(delta["tool_calls"])
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                if not saw_reasoning:
                    # Drain a thought block the stream ended without closing.
                    for kind, piece in think.flush():
                        yield (kind, piece)
    if not completed and finish_reason is None:
        # Both engines end a successful stream with a finish_reason chunk and
        # then [DONE]. mlx_lm's HTTP/1.0 body is close-delimited, so a
        # mid-generation death (e.g. Metal OOM) reads as a CLEAN EOF here,
        # without this guard a truncated answer would commit as a complete
        # round. (llama-server streams chunked HTTP/1.1, where an abrupt close
        # already raises inside aiter_lines.)
        raise RuntimeError(
            "model server closed the stream mid-generation (no finish_reason/[DONE])"
        )
    from server.tool_inputs import ToolInputError

    calls = []
    error = None
    if acc.seen and finish_reason != "tool_calls":
        error = f"Tool argument round did not finish normally ({finish_reason or 'missing finish reason'})."
    if error is None:
        try:
            calls = acc.finish()
        except ToolInputError as exc:
            error = str(exc)
    if error is None and finish_reason == "tool_calls" and not calls:
        error = "The model reported tool calls without a complete call payload."
    yield (
        "done",
        {
            "calls": calls,
            "finish_reason": finish_reason,
            "usage": usage,
            "argument_error": error,
            "call_names": acc.names,
            "argument_chars": acc.argument_chars,
        },
    )
