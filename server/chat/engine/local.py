"""On-device (llama-server) adapter: OpenAI chat-completions SSE in, neutral
round events out.

Owns everything local-specific:

  - canonical messages → OpenAI chat messages with native tool fidelity
    (assistant ``tool_use`` blocks become ``tool_calls``, tool_result user
    messages become ``role: tool`` messages — the chat template then renders
    them as real tool traffic instead of user text). A model that sees images
    (server/local/vision.py) gets each picture as an ``image_url`` data-URL
    part, a picture a tool returned in a user message right after the tool
    message; a text-only model gets none. Thinking blocks are not replayable.
  - loose-argument coercion against the declared schema before a call reaches
    an executor (small models emit "5" for 5 etc.).
  - context-overflow detection: llama-server rejections raise
    ``PromptTooLongError`` so the engine's fail-closed compaction applies to
    local turns too. Only the configured summary model may run; Local mode
    refuses a cloud selection rather than substituting a different model.
  - the model-quality quirk where a fine-tune ends its turn with neither text
    nor a tool call: surfaced as a legible message instead of an empty bubble.
  - rounds the output cap cut off (finish_reason ``length``): continued when
    cut mid-answer, otherwise ended with a note naming the limit. A tool call
    cut off mid-arguments is never run.

The llama-server SSE parsing (``_stream_round``, ``_CallAccumulator``) and the
message/coercion helpers live in server/local/server_stream.py and are reused
here — this adapter only bridges them to the engine's event vocabulary.
"""

import json
import logging
import re

from server.infrastructure.errors import PromptTooLongError
from server.infrastructure.model_call_limits import ModelCallTimeout, call_deadline, capped

from . import cache_watch
from .events import (
    Frame,
    RoundError,
    RoundResult,
    TextDelta,
    ThinkingDelta,
    ThinkingStart,
    ThinkingStop,
    ToolCall,
    ToolCallStart,
    Usage,
)

log = logging.getLogger("whisper-studio")

_CTX_OVERFLOW_MARKERS = ("exceed_context_size", "context size", "too long", "context window")

# The streaming bubble's label while a round waits for llama-server, which
# answers one request at a time (--parallel 1). The first token clears it.
WAITING_FOR_MODEL = "Waiting for the on-device model to finish another request..."


def _joined_text(content: list) -> str:
    """The text blocks of a canonical content list, a blank line between them.

    Blocks are separate on purpose (the user's words, then a reminder or a
    mid-turn note the engine appended), so they are never glued together.
    A block whose text is missing or null counts as empty.
    """
    return "\n\n".join(
        b.get("text") or ""
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
    )


def _is_plain(m: dict) -> bool:
    content = m.get("content")
    return (
        m.get("role") in ("user", "assistant")
        and (isinstance(content, str) or (m.get("role") == "user" and isinstance(content, list)))
        and not m.get("tool_calls")
    )


def _merged_content(a, b):
    """Two neighbours' contents as one: text joined by a blank line, or a part
    list when either carries pictures."""
    if isinstance(a, str) and isinstance(b, str):
        return f"{a}\n\n{b}"

    def parts(c):
        return c if isinstance(c, list) else [{"type": "text", "text": c}]

    return parts(a) + parts(b)


# What an on-device model reads in place of a picture over its request limit.
PICTURE_OVER_LIMIT = "[Older picture removed: this model takes a limited number of pictures.]"
# The tool message's note for a picture sent in the user message after it.
PICTURE_FOLLOWS = "[Picture: shown in the next message.]"


def _image_part(block: dict) -> dict | None:
    """An Anthropic base64 image block as an OpenAI ``image_url`` part."""
    source = block.get("source")
    if not isinstance(source, dict) or source.get("type") != "base64" or not source.get("data"):
        return None
    media_type = source.get("media_type") or "image/jpeg"
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{media_type};base64,{source['data']}"},
    }


def _limit_pictures(out: list[dict], cap: int) -> list[dict]:
    """``out`` with at most ``cap`` pictures: the oldest over it become a
    short text note. Under the cap the same list comes back."""
    slots = [
        (m, i)
        for m in out
        if isinstance(m.get("content"), list)
        for i, part in enumerate(m["content"])
        if isinstance(part, dict) and part.get("type") == "image_url"
    ]
    if len(slots) <= cap:
        return out
    for m, i in slots[: len(slots) - cap]:
        m["content"] = list(m["content"])
        m["content"][i] = {"type": "text", "text": PICTURE_OVER_LIMIT}
    return out


def _alternating(out: list[dict]) -> list[dict]:
    """Shape the wire messages the way strict chat templates require.

    Several sources put two plain messages of one role side by side: an empty
    assistant row dropped from the history, the attachment message that leads
    the first user turn, the text after tool results, the empty-completion
    nudge. Strict templates (Gemma 2 and 3 style) reject that, so such
    neighbours are merged with a blank line between them. Tool traffic
    (assistant tool_calls, tool messages) is never merged. A history window
    that opens on an assistant reply starts at the first user turn instead,
    as compaction's ensure_valid_start does.
    """
    merged: list[dict] = []
    for m in out:
        prev = merged[-1] if merged else None
        if prev is not None and _is_plain(prev) and _is_plain(m) and prev["role"] == m["role"]:
            merged[-1] = {**prev, "content": _merged_content(prev["content"], m["content"])}
            continue
        merged.append(m)
    first = 1 if merged and merged[0].get("role") == "system" else 0
    while (
        first < len(merged)
        and _is_plain(merged[first])
        and merged[first]["role"] == "assistant"
        and any(m.get("role") == "user" for m in merged[first + 1 :])
    ):
        del merged[first]
    return merged


def _continue_nudge(messages: list[dict]) -> dict:
    """The one-shot retry message for an empty completion, worded for what
    the model is answering. Request-only by design: a recovery retry within
    one round, never persisted, so invariant 3 (persisted reminders) does not
    apply. It merges into a trailing user message on the wire."""
    tail = messages[-1] if messages else {}
    content = tail.get("content")
    after_tool = (
        tail.get("role") == "user"
        and isinstance(content, list)
        and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )
    if after_tool:
        text = (
            "(Continue: give your final answer now, in plain text, based on the "
            "tool result above. Do not call another tool unless it is truly necessary.)"
        )
    else:
        text = "(Continue: reply to the message above now, in plain text.)"
    return {"role": "user", "content": text}


# A short reply that says what the model will do next and then stops. The
# loop resumes a model only after a tool call, so such a reply ends the turn
# with nothing done. Measured 2026-10-23: Ministral 3 14B answered "can you
# review this code for me?" with "Let me first list the files ... I'll then
# read and analyze them" and no call in 2 of 5 runs; a Gemma 4 coder
# fine-tune did it on most turns. Asking the user something is a real reason
# to stop, so a question or a request for input never counts.
_ANNOUNCES = re.compile(
    r"\b(?:I'll|I will|I'm going to|I am going to|let me(?! know)|let's|first,? I|next,? I"
    r"|to get started)\b",
    re.IGNORECASE,
)
_ASKS_USER = re.compile(
    r"\?|\b(?:please (?:provide|share|tell|paste|specify)|could you|can you|would you"
    r"|let me know)\b",
    re.IGNORECASE,
)
_ANNOUNCE_MAX_CHARS = 600

_ANNOUNCE_NUDGE = (
    "(Continue: you said what you will do next, but your reply has no tool call. "
    "Make that tool call now. If no tool is needed, give your final answer instead.)"
)


def _announces_next_step(text: str) -> bool:
    """Whether ``text`` only announces a next step (see _ANNOUNCES)."""
    t = text.strip()
    return (
        0 < len(t) <= _ANNOUNCE_MAX_CHARS
        and _ANNOUNCES.search(t) is not None
        and _ASKS_USER.search(t) is None
    )


def _local_usage(spent: list) -> Usage:
    """One round's counts across its attempts. ``spent`` holds one record per
    attempt that returned: ``(usage, request_chars, received_chars)``, with
    the llama-server usage dict (None when the server sent none), the chars
    of that attempt's own payload and of what that attempt streamed back.

    An attempt with usage counts its full prompt minus KV reuse (a cache
    read, kept apart); an attempt without is estimated from its own chars
    (characters / 4) and its fields are marked estimated. The counts add
    every attempt: the retry's prompt reuses the cached prefix, so each
    prefilled token counts once. The context size is the prompt of the last
    attempt alone, measured or estimated (Usage.context_tokens): two
    attempts of one prompt do not make the context twice as large."""
    from server.costs.capture import estimated_counts

    total_in = total_out = total_cached = 0
    estimated: list[str] = []
    last_prompt = 0
    for usage, request_chars, received_chars in spent:
        u = usage if isinstance(usage, dict) else {}
        prompt = int(u.get("prompt_tokens") or 0)
        completion = int(u.get("completion_tokens") or 0)
        if prompt or completion:
            details = u.get("prompt_tokens_details")
            cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
            cached = min(cached, prompt)
        else:
            guess = estimated_counts(request_chars, received_chars)
            prompt, completion, cached = guess["input_tokens"], guess["output_tokens"], 0
            estimated += [f for f in guess["estimated"] if f not in estimated]
        total_in += prompt - cached
        total_out += completion
        total_cached += cached
        last_prompt = prompt
    return Usage(
        input_tokens=total_in,
        output_tokens=total_out,
        cache_read_tokens=total_cached,
        estimated=tuple(estimated),
        context_tokens=last_prompt,
    )


class LocalAdapter:
    provider = "local"
    # Set by the engine each round: called with ``(body, attempt)`` for every
    # request this adapter posts after the first one of the round (the
    # empty-completion retry), so request snapshots cover it (runner.py).
    on_retry_request = None

    def __init__(
        self,
        *,
        model_key: str,
        base_url: str,
        system_prompt: str,
        thinking_level: str | None,
        tools_enabled: bool,
        wire_model: str | None = None,
        supports_tool_choice: bool = True,
    ):
        self.model_key = model_key
        self.base_url = base_url
        self.system_prompt = system_prompt
        # The composer's thinking level, resolved against this model's own
        # levels; None when the model cannot think (server/local/thinking.py).
        self.thinking_level = thinking_level
        self.tools_enabled = tools_enabled
        # What the `model` field on the wire says. llama-server just echoes it;
        # mlx_lm maps "default_model" to its --model path and treats any OTHER
        # name as a new repo to load, so the registry key must not leak there.
        self.wire_model = wire_model or model_key
        # mlx_lm ignores OpenAI `tool_choice`, so the final-round "no more
        # tools" contract is enforced by omitting the tools list instead.
        self.supports_tool_choice = supports_tool_choice
        # Per-model output cap: chat_model_meta.max_output when configured,
        # else a conservative local default.
        from server.infrastructure.config import load_config

        meta = (load_config().get("chat_model_meta") or {}).get(model_key) or {}
        try:
            self.max_tokens = int(meta.get("max_output") or 4096)
        except (TypeError, ValueError):
            self.max_tokens = 4096
        # max_tokens plus the thinking switches for the level: thinking gets
        # its own room on top of the answer cap.
        from server.local import thinking as local_thinking

        self._thinking_fields = local_thinking.fields_for(
            model_key, thinking_level, self.max_tokens
        )
        # Cumulative visible-text chars across the TURN (all rounds), for the
        # empty-turn quirk message.
        self._turn_out_chars = 0

    def describe_request(self) -> dict:
        """Provider half of a request snapshot (server/chat/request_snapshots.py)."""
        return {
            "system_prompt": self.system_prompt,
            "thinking_level": self.thinking_level,
            "tools_enabled": self.tools_enabled,
            "wire_model": self.wire_model,
            "base_url": self.base_url,
            "max_tokens": self._thinking_fields["max_tokens"],
            "supports_tool_choice": self.supports_tool_choice,
        }

    def wire_request(
        self, messages, tools, is_last_round, *, retry: bool = False, announced: str = ""
    ) -> dict:
        """The exact chat-completions body posted for a round (the transport
        adds only the stream options). ``retry`` adds the empty-completion
        nudge. ``announced`` is the reply of an attempt that only announced a
        step: it goes back as the model's own words, followed by a nudge to
        make the call. Both nudges are request-only, never persisted. Pure, so
        a request snapshot can rebuild it off the loop and record what the
        model server actually receives."""
        from server.local.tools import _to_openai_fn

        schemas = [_to_openai_fn(t) for t in tools] if (tools and self.tools_enabled) else []
        if is_last_round and not self.supports_tool_choice:
            # tool_choice:"none" would be ignored (mlx_lm): undeclare the tools
            # so the final round genuinely cannot call one. Costs this round's
            # prompt-cache prefix, but the final round is the last one anyway.
            schemas = []
        if announced:
            sent = [
                *messages,
                {"role": "assistant", "content": announced},
                {"role": "user", "content": _ANNOUNCE_NUDGE},
            ]
        elif retry:
            sent = [*messages, _continue_nudge(messages)]
        else:
            sent = messages
        body: dict = {
            "model": self.wire_model,
            "messages": self.to_openai_messages(sent),
            **self._thinking_fields,
        }
        if schemas:
            # Final-round parity with the cloud paths: forbid calls on the
            # last round so the model synthesizes from what it has.
            body["tools"] = schemas
            body["tool_choice"] = "none" if is_last_round else "auto"
        return body

    # ── Canonical → OpenAI chat conversion ───────────────────────────────────

    def to_openai_messages(self, messages: list[dict]) -> list[dict]:
        from server.local.server_stream import _tool_results_to_messages
        from server.local.vision import local_sees_images, request_picture_cap

        sees_images = local_sees_images(self.model_key)
        out: list[dict] = []
        if self.system_prompt:
            out.append({"role": "system", "content": self.system_prompt})
        names_by_id: dict[str, str] = {}
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if role == "assistant" and isinstance(content, list):
                text = _joined_text(content)
                calls = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
                if calls:
                    for c in calls:
                        names_by_id[c.get("id", "")] = c.get("name", "tool")
                    out.append(
                        {
                            "role": "assistant",
                            "content": text or None,
                            "tool_calls": [
                                {
                                    "id": c.get("id", ""),
                                    "type": "function",
                                    "function": {
                                        "name": c.get("name", ""),
                                        "arguments": json.dumps(c.get("input") or {}),
                                    },
                                }
                                for c in calls
                            ],
                        }
                    )
                elif text.strip():
                    out.append({"role": "assistant", "content": text})
                continue
            if (
                role == "user"
                and isinstance(content, list)
                and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            ):
                results = []
                pictures: list[dict] = []
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    result = b.get("content", "")
                    if sees_images and isinstance(result, list):
                        # A tool message is text in the chat templates: each
                        # picture leaves a note there and goes in a user
                        # message after the tool messages.
                        kept = []
                        for part in result:
                            image = (
                                _image_part(part)
                                if isinstance(part, dict) and part.get("type") == "image"
                                else None
                            )
                            if image is None:
                                kept.append(part)
                            else:
                                pictures.append(image)
                                kept.append({"type": "text", "text": PICTURE_FOLLOWS})
                        result = kept
                    results.append({"tool_use_id": b.get("tool_use_id", ""), "content": result})
                out.extend(_tool_results_to_messages(results, names_by_id))
                extra = _joined_text(content)
                if pictures:
                    out.append(
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "[Pictures from the tool results above]"},
                                *pictures,
                                *([{"type": "text", "text": extra}] if extra.strip() else []),
                            ],
                        }
                    )
                elif extra.strip():
                    out.append({"role": "user", "content": extra})
                continue
            # Plain turn: string content, or text and image blocks. A text-only
            # model gets the text alone; the attachment renderer gave it the
            # OCR text of each picture (server/chat/attachment_context.py).
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = _joined_text(content)
            else:
                text = ""
            images = []
            if sees_images and role == "user" and isinstance(content, list):
                images = [
                    p
                    for p in (
                        _image_part(b)
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "image"
                    )
                    if p is not None
                ]
            if images:
                parts = [*images, *([{"type": "text", "text": text}] if text.strip() else [])]
                out.append({"role": role, "content": parts})
            elif text.strip():
                out.append({"role": role, "content": text})
        out = _alternating(out)
        if sees_images:
            out = _limit_pictures(out, request_picture_cap(self.model_key))
        return out

    # ── One streamed round ────────────────────────────────────────────────────

    def inflight_usage(self) -> Usage | None:
        """A rejected argument round still bills the usage its done chunk reported."""
        return getattr(self, "_inflight_usage", None)

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        from server.costs.capture import json_chars
        from server.local import serving
        from server.local.server_stream import _stream_round
        from server.tool_inputs import ToolInputError, validate_call_ids

        self._inflight_usage = None
        # Another chat, agent or side call has the model's one slot: this
        # round queues behind it, so the user sees why nothing streams yet.
        # mlx_lm batches requests that arrive together, so it never queues.
        if serving.engine_of(self.model_key) == "gguf" and serving.requests_in_flight() > 0:
            yield Frame(payload={"status": WAITING_FOR_MODEL})
        # One empty-completion or announcement retry, as before. Invalid tool
        # arguments are terminal, not an empty completion that can be nudged.
        announced = ""
        # One record per attempt that returned (see _local_usage).
        spent: list[tuple[dict | None, int, int]] = []
        round_text = ""
        calls: list[dict] = []
        finish_reason: str | None = None
        for attempt in range(2):
            payload = self.wire_request(
                messages,
                tools,
                is_last_round,
                retry=attempt > 0 and not announced,
                announced=announced,
            )
            # What goes on the wire, for the prompt-cache watch (each attempt:
            # the server's KV cache holds the last request it was sent).
            cache_watch.sent(
                self,
                round_num,
                lambda known, _sent=payload: cache_watch.chat_fingerprint(
                    _sent, known, base_url=self.base_url
                ),
            )
            if attempt and self.on_retry_request is not None:
                try:
                    self.on_retry_request(payload, attempt)
                except Exception as e:  # noqa: BLE001 - a snapshot never costs the round
                    log.debug("retry request hook failed: %s", e)

            request_chars = json_chars(payload)
            received_chars = 0  # this attempt's reasoning, text and arguments
            hold = bool(announced)
            held: list = []
            thinking_open = False
            attempt_calls: list[dict] = []
            attempt_usage: dict | None = None
            attempt_finish: str | None = None
            argument_error = None
            call_names = []
            attempt_text = ""
            try:
                # Each attempt is one model call: open for at most
                # MODEL_CALL_CAP_S from the moment it is sent.
                async for kind, piece in capped(
                    _stream_round(self.base_url, payload), call_deadline()
                ):
                    events: list = []
                    if kind == "thinking":
                        if not thinking_open:
                            thinking_open = True
                            events.append(ThinkingStart())
                        received_chars += len(piece)
                        events.append(ThinkingDelta(text=piece))
                    elif kind == "text":
                        if thinking_open:
                            thinking_open = False
                            events.append(ThinkingStop())
                        received_chars += len(piece)
                        attempt_text += piece
                        events.append(TextDelta(text=piece))
                    else:  # ("done", {...}), including rejected argument rounds
                        attempt_calls = piece.get("calls") or []
                        attempt_usage = piece.get("usage")
                        attempt_finish = piece.get("finish_reason")
                        argument_error = piece.get("argument_error")
                        call_names = piece.get("call_names") or [
                            c.get("name", "unknown tool") for c in attempt_calls
                        ]
                        received_chars += piece.get(
                            "argument_chars", sum(json_chars(c.get("input")) for c in attempt_calls)
                        )
                    if hold:
                        held.extend(events)
                        continue
                    for ev in events:
                        if isinstance(ev, TextDelta):
                            self._turn_out_chars += len(ev.text)
                        yield ev
            except Exception as e:
                if hold:
                    log.warning("Local model round %d call retry failed: %r", round_num, e)
                    break
                if thinking_open:
                    yield ThinkingStop()
                msg = str(e)
                if any(marker in msg.lower() for marker in _CTX_OVERFLOW_MARKERS):
                    raise PromptTooLongError(msg) from e
                if not msg.strip():
                    msg = f"connection to the local model server was lost ({e.__class__.__name__})"
                log.warning("Local model round %d failed: %r", round_num, e)
                # A call stopped at the cap is a transient fault: the engine
                # re-runs the round under its retry rule.
                yield RoundError(message=msg, retryable=isinstance(e, ModelCallTimeout))
                return
            if thinking_open:
                if hold:
                    held.append(ThinkingStop())
                else:
                    yield ThinkingStop()
            spent.append((attempt_usage, request_chars, received_chars))
            self._inflight_usage = _local_usage(spent)
            if attempt_finish == "length" and call_names:
                _, _, note = self._output_limit_outcome(
                    round_num, attempt_text, [{"name": n} for n in call_names]
                )
                yield RoundError(message=note)
                return
            try:
                validate_call_ids(attempt_calls)
                if any(not isinstance(c.get("input"), dict) for c in attempt_calls):
                    raise ToolInputError("Tool arguments must be a JSON object.")
            except ToolInputError as exc:
                argument_error = argument_error or str(exc)
            if argument_error:
                yield RoundError(message=f"{argument_error} No tools from this round were run.")
                return

            if hold:
                if attempt_calls:
                    if attempt_text.strip():
                        held.insert(0, TextDelta(text="\n\n"))
                        round_text = f"{announced}\n\n{attempt_text}"
                    for ev in held:
                        if isinstance(ev, TextDelta):
                            self._turn_out_chars += len(ev.text)
                        yield ev
                    calls, finish_reason = attempt_calls, attempt_finish
                log.info(
                    "Local turn (%s) only announced a step at round %d; the retry %s.",
                    self.model_key,
                    round_num,
                    "made the call" if attempt_calls else "made no call either",
                )
                break
            calls, finish_reason, round_text = attempt_calls, attempt_finish, attempt_text
            if calls or finish_reason == "length" or attempt == 1:
                break
            if round_text:
                offered = bool(payload.get("tools")) and payload.get("tool_choice") != "none"
                if not (offered and _announces_next_step(round_text)):
                    break
                announced = round_text
                log.info(
                    "Local turn (%s) only announced a step at round %d; retrying once with a call nudge.",
                    self.model_key,
                    round_num,
                )
                continue
            log.info(
                "Local turn (%s) got an empty completion at round %d; retrying once with a continuation nudge.",
                self.model_key,
                round_num,
            )

        stop_reason = "tool_use" if calls else "end_turn"
        content: list[dict] = []
        if finish_reason == "length":
            stop_reason, calls, note = self._output_limit_outcome(round_num, round_text, calls)
            if note:
                shown = f"\n\n{note}" if round_text else note
                self._turn_out_chars += len(shown)
                yield TextDelta(text=shown)
                content.append({"type": "text", "text": note})

        # Preserve model arguments exactly. The shared boundary validates their
        # declared schema rather than coercing a small model's loose types.
        for c in calls:
            yield ToolCallStart(name=c["name"], id=c["id"])
            yield ToolCall(id=c["id"], name=c["name"], input=c["input"])

        if not calls and self._turn_out_chars == 0 and finish_reason != "length":
            log.warning(
                "Local turn (%s) ended with no text or call at round %d.", self.model_key, round_num
            )
            note = (
                "(No answer: the model ended its turn without producing any "
                "text. Try again, or switch model: some fine-tunes stall "
                "after a tool result.)"
            )
            self._turn_out_chars += len(note)
            yield TextDelta(text=note)
            content.append({"type": "text", "text": note})

        if round_text:
            content.insert(0, {"type": "text", "text": round_text})
        for c in calls:
            content.append(
                {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]}
            )
        usage = cache_watch.received(self, _local_usage(spent), round_num)
        self._inflight_usage = None
        yield RoundResult(stop_reason=stop_reason, content=content, usage=usage)

    def _output_limit_outcome(
        self, round_num: int, round_text: str, calls: list[dict]
    ) -> tuple[str, list[dict], str | None]:
        """How a round that hit the output cap (finish_reason ``length``) ends:
        ``(stop_reason, calls to keep, visible note or None)``.

        Cut off mid-answer, the round reports ``max_tokens`` so the engine
        shows it and continues the answer, as it does for cloud models. Cut
        off inside a tool call, the call's arguments are incomplete, so it is
        never run. Cut off before any text (a thinking model can spend the
        whole cap reasoning), a continuation would only reason again from
        scratch. Those two end the turn with a note naming the limit.
        """
        cap = self._thinking_fields["max_tokens"]
        fix = f"raise max_output for {self.model_key} in chat_model_meta"
        if self.thinking_level not in (None, "none"):
            fix = f"pick a lower Thinking level, or {fix}"
        if calls:
            names = ", ".join(sorted({c["name"] for c in calls}))
            log.warning(
                "Local turn (%s) hit the %d-token output cap inside a tool call (%s) at round %d.",
                self.model_key,
                cap,
                names,
                round_num,
            )
            note = (
                f"(Stopped: the model reached its output limit of {cap} tokens while "
                f"writing a call to {names}, so the call was not run. Ask for a "
                f"smaller step, or {fix}.)"
            )
            return "end_turn", [], note
        if not round_text:
            log.warning(
                "Local turn (%s) spent the %d-token output cap without an answer at round %d.",
                self.model_key,
                cap,
                round_num,
            )
            note = (
                f"(No answer: the model used its whole output limit of {cap} tokens "
                f"before writing a reply. Ask for something shorter, or {fix}.)"
            )
            return "end_turn", [], note
        return "max_tokens", [], None
