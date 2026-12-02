"""Anthropic-on-Bedrock adapter: wire protocol in, neutral round events out.

Owns everything Bedrock/Claude-specific — request body shape, prompt-cache
checkpoints (tools/system/moving message breakpoints and the canary), the
invoke retry wrapper, the threaded EventStream reader, and the decode of
Anthropic stream events into the neutral vocabulary in ``events``.

``stream_round`` raises ``PromptTooLongError`` at invoke or stream time so the
engine owns bounded compaction. It yields ``RoundResult`` with canonical
assistant content on success. Other stream failures and prior tool-input
rejections become ``RoundError``.
"""

import asyncio
import json
import logging
import threading

from server.chat.infra import _get_bedrock_client
from server.infrastructure.bedrock_retry import invoke_with_retry
from server.infrastructure.errors import (
    WhisperAPIError,
    classify_bedrock_error,
)
from server.infrastructure.model_call_limits import (
    STREAM_IDLE_CUT_S,
    call_cap_message,
    call_deadline,
    time_left,
)
from server.infrastructure.own_thread import run_on_own_thread

from . import cache_watch
from .events import (
    TOOL_ARGS_PROGRESS_STEP,
    RoundError,
    RoundResult,
    TextDelta,
    ThinkingDelta,
    ThinkingStart,
    ThinkingStop,
    ToolCall,
    ToolCallProgress,
    ToolCallStart,
    Usage,
    named_arguments,
)

log = logging.getLogger("whisper-studio")

# One-shot per process: prompt caching is on but nothing ever reads from the
# cache — the breakpoints are misplaced or the prefix churns.
_CACHE_CANARY = {"fired": False}
_NOTHING = object()  # no stream item was taken from the queue

# Bedrock surfaces mid-stream failures as non-chunk events keyed by the
# exception type (lowercase first letter). Map to the canonical name so
# classify_bedrock_error routes them correctly.
_STREAM_ERROR_KEYS = {
    "internalServerException": "InternalServerException",
    "modelStreamErrorException": "ModelStreamErrorException",
    "validationException": "ValidationException",
    "throttlingException": "ThrottlingException",
    "serviceUnavailableException": "ServiceUnavailableException",
}

# Bedrock sends a ping event every 30 s on an open stream, whatever the model
# is doing (measured on Opus 5.5 at max effort, 2026-10-16). Once the first
# event is in, a socket quiet for this long is a dead connection. A ping is
# bytes on the socket, so it resets this timer; it is never model output.
_STREAM_STALL_TIMEOUT_S = STREAM_IDLE_CUT_S
# A tool call that is still being written this many seconds after it began
# sends one early report of what has arrived (the path, when it came first),
# so the UI can say which file is being written long before the first size
# step. A small call ends sooner and stays frame-free.
TOOL_EARLY_REPORT_S = 2.0


def _streamed_tools(tools: list[dict]) -> list[dict]:
    """The tools with their arguments streamed as the model writes them.

    By default the API holds each argument back until it is whole: a file's
    content arrives in one piece after minutes of silence, and nothing can
    show how far the write is. ``eager_input_streaming`` sends the pieces as
    they are written. The API then no longer validates the input, so this
    adapter and the executor do: a strict JSON parse, the tool's schema
    (server/tool_inputs.py), and a round cut off at the output limit runs no
    tool (see the end of stream_round). Copies, never the shared pool."""
    return [{**tool, "eager_input_streaming": True} for tool in tools]


def tighten_read_timeout(stream) -> None:
    """Cut the socket timeout of an open stream to the stall limit.

    The client's read_timeout must stay long: Bedrock holds the response
    headers until prefill is done (11.7 s for a 293k-token prompt), and the
    same client serves non-streaming calls. A timeout set here lasts for this
    response only, because urllib3 sets it again for the next request on the
    connection. botocore's EventStream keeps the urllib3 response private;
    tests/test_bedrock_stream_stall.py pins the path over a real socket.
    """
    raw = getattr(stream, "_raw_stream", None)
    sock = getattr(getattr(raw, "connection", None), "sock", None)
    if sock is not None:
        sock.settimeout(_STREAM_STALL_TIMEOUT_S)


class AnthropicAdapter:
    provider = "anthropic"

    def __init__(
        self,
        *,
        model_key: str,
        model_id: str,
        system_prompt,
        system_static: str,
        system_dynamic: str,
        caching_on: bool,
        cache_ttl: str,
        effort_label: str | None,
        meta: dict | None = None,
    ):
        self.model_key = model_key
        self.model_id = model_id
        self.system_prompt = system_prompt
        self.system_static = system_static
        self.system_dynamic = system_dynamic
        self.caching_on = caching_on
        self.cache_ttl = cache_ttl
        self.effort_label = effort_label
        self._client = _get_bedrock_client()
        # The round in flight, for inflight_usage: (meter, label) and the
        # characters of content received so far.
        self._inflight = None
        self._inflight_received = 0
        # Per-model metadata, driving the output cap (chat_model_meta.max_output)
        # and the effort mapping ("ultracode" has no fixed wire value; it rides
        # this model's own top reasoning rung).
        #
        # The caller passes the metadata it resolved the effort FROM, which for a
        # chat turn is the workspace-aware latched snapshot. Re-reading the global
        # config here would disagree with it for a model defined only in a
        # workspace's .whisper/settings.json: the label would say ultracode and
        # the wire value would come from a config entry that does not exist.
        # The global read stays as the fallback for callers with no metadata.
        if meta is None:
            from server.infrastructure.config import load_config

            meta = (load_config().get("chat_model_meta") or {}).get(model_key) or {}
        self._meta = meta
        # Bedrock rejects max_tokens above the model's output ceiling (Haiku
        # 64K, other current tiers 128K — see windows.anthropic_output_ceiling,
        # which the context budgeting mirrors). A configured max_output wins
        # below the ceiling; at or above it we clamp instead of letting the
        # API error kill the turn.
        from server.chat.engine.windows import anthropic_output_ceiling

        ceiling = anthropic_output_ceiling(model_id)
        try:
            self.max_tokens = min(int(meta.get("max_output") or ceiling), ceiling)
        except (TypeError, ValueError):
            self.max_tokens = ceiling

    def describe_request(self) -> dict:
        """The provider-specific half of a request snapshot — everything this
        adapter contributes to the wire request that the engine cannot see
        (server/chat/request_snapshots.py)."""
        return {
            "system_static": self.system_static,
            "system_dynamic": self.system_dynamic,
            "system_prompt": "" if self.caching_on else self.system_prompt,
            "caching_on": self.caching_on,
            "cache_ttl": self.cache_ttl,
            "effort_label": self.effort_label,
            "max_tokens": getattr(self, "max_tokens", None),
        }

    # ── Request building ─────────────────────────────────────────────────────

    def _build_body(self, messages, tools, core_count, round_num, is_last_round) -> dict:
        from server.infrastructure.effort import api_effort_for
        from server.infrastructure.thinking_binding import drop_mismatched_thinking

        body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": self.max_tokens,
            "system": self.system_prompt,
            "messages": messages,
        }
        # Effort → adaptive thinking + output_config.effort. Models with no
        # effort tier (Haiku) send neither.
        #
        # ``display`` is what puts text in the thinking blocks. It defaults to
        # "omitted" on every current model (Opus 4.7+, Sonnet 5, Fable), which
        # still streams a thinking block — it just carries an empty string. That
        # reads in the UI as a "Thinking…" header that never fills in, because
        # ThinkingStart fires on content_block_start while no ThinkingDelta ever
        # carries text. Asking for "summarized" is what Opus 4.6 and Sonnet 4.6
        # did by default, and it does not change what is thought or billed —
        # only whether the summary comes back on the wire.
        if self.effort_label is not None:
            body["thinking"] = {"type": "adaptive", "display": "summarized"}
            body["output_config"] = {
                "effort": api_effort_for(self.effort_label, self._meta, self.model_key)
            }
            # Fable 5.2 refuses a replayed thinking block once earlier history
            # changed, which in-turn compaction does (thinking_binding.py).
            drop_mismatched_thinking(body, self.model_id)
        if not is_last_round:
            # A found tool is declared deferred and called by its real name;
            # the results that found it become references (claude_tools.py).
            # A request with no tools keeps the stored text (the last round).
            deferred: list[dict] = []
            if tools:
                from server.chat.engine import claude_tools

                tools, deferred, messages = claude_tools.direct_call_form(tools, messages)
                body["messages"] = messages
                body.setdefault("anthropic_beta", []).append(claude_tools.TOOL_SEARCH_BETA)
                deferred = _streamed_tools(deferred)
            tools = _streamed_tools(tools) if tools else tools
            # Prompt caching: checkpoint on the LAST tool and the STATIC system
            # block; third moving checkpoint on the last message. Only when
            # tools are present (the static block alone is below the 4096-token
            # cacheable minimum). Truthy check: an empty static block must not
            # be cached.
            if self.caching_on and tools and self.system_static:
                from server.chat.caching import annotate_messages_cache, cached_tools_and_system

                body["tools"], body["system"] = cached_tools_and_system(
                    tools,
                    self.system_static,
                    self.system_dynamic,
                    self.cache_ttl,
                    core_count=core_count
                    if core_count is not None and core_count < len(tools)
                    else None,
                )
                body["messages"] = annotate_messages_cache(messages, self.cache_ttl)
            else:
                body["tools"] = tools
            # After the checkpoints: the provider keeps a deferred tool out of
            # the cached prefix, so it carries no checkpoint of its own.
            if deferred:
                body["tools"] = [*body["tools"], *deferred]
            # No tool_choice: the model always decides which tool to call. A
            # requested skill (/skill-name) is asked for in the user message
            # (server/chat/routes.py), since Opus 5.5, Sonnet 5.5, Fable 5.2
            # and Mythos 5.2 reject a forced tool_choice with a 400.
        return body

    # ── One streamed round ────────────────────────────────────────────────────

    def inflight_usage(self) -> Usage | None:
        """What the round in flight has cost so far, for the engine to record
        when the round ends without a RoundResult (a mid-stream error, a
        retry, a Stop): the prompt counts message_start reported plus the
        output as characters / 4 of what arrived. None when no round is in
        flight or the provider never started one (nothing was billed)."""
        inflight = getattr(self, "_inflight", None)
        if inflight is None:
            return None
        meter, label, posted = inflight
        if not meter.started:
            return None
        return Usage(**meter.result(posted["chars"], self._inflight_received, label=label))

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        """Yield round events; propagate overflow at invoke or stream time.

        Other invoke-time WhisperAPIError failures also reach the engine.

        One call is open for at most MODEL_CALL_CAP_S from the moment its
        request is sent (server/infrastructure/model_call_limits.py). The
        wait for the response headers is bounded by the client's read_timeout
        (server/chat/infra.py, the same value); the stream is stopped here.
        """
        from server.costs.capture import ClaudeStreamUsage

        meter = ClaudeStreamUsage()
        label = f"{self.model_key} round {round_num}"
        # Keep the posted request estimate on rejection as well as success.
        posted = {"chars": 0}
        self._inflight = (meter, label, posted)
        self._inflight_received = 0
        # When the request in flight reaches the cap. Each invoke attempt is a
        # call of its own, so each one sets it again as it sends.
        sent = {"deadline": call_deadline()}

        def _call(messages=messages):
            built = self._build_body(messages, tools, core_count, round_num, is_last_round)
            # What goes on the wire, for the prompt-cache watch. This runs on
            # the call's own thread, off the event loop.
            cache_watch.sent(
                self,
                round_num,
                lambda known: cache_watch.claude_fingerprint(
                    built,
                    known,
                    model=self.model_id,
                    cache_ttl=self.cache_ttl if self.caching_on else None,
                ),
            )
            body = json.dumps(built)
            posted["chars"] = len(body)
            sent["deadline"] = call_deadline()
            return self._client.invoke_model_with_response_stream(
                modelId=self.model_id,
                contentType="application/json",
                accept="application/json",
                body=body,
            )

        response = await invoke_with_retry(call_fn=_call)

        q: asyncio.Queue = asyncio.Queue()
        stop_reading = threading.Event()
        loop = asyncio.get_running_loop()  # the loop that owns ``q``

        def _post(item) -> None:
            # asyncio.Queue is not thread-safe: a put_nowait from this worker
            # resolves the waiting getter without waking the loop, so each
            # chunk sat until some unrelated wakeup (and under uvloop it
            # touches libuv state off the loop thread). Hand it over through
            # the loop instead. A closed loop (shutdown mid-stream) has nobody
            # left to read, so the item is dropped.
            try:
                loop.call_soon_threadsafe(q.put_nowait, item)
            except RuntimeError:
                stop_reading.set()

        def _read_stream():
            try:
                stream = response.get("body")
                for n, event in enumerate(stream):
                    if stop_reading.is_set():
                        return
                    if n == 0:
                        tighten_read_timeout(stream)
                    chunk = event.get("chunk")
                    if not chunk:
                        for ekey, canonical in _STREAM_ERROR_KEYS.items():
                            if ekey in event:
                                msg = (event[ekey] or {}).get("message", canonical)
                                _post(classify_bedrock_error(Exception(f"{canonical}: {msg}")))
                                return
                        continue
                    _post(json.loads(chunk["bytes"].decode("utf-8")))
                if not stop_reading.is_set():
                    _post(None)
            except Exception as e:
                if not stop_reading.is_set():
                    _post(e)

        # The reader holds its thread for the whole answer, so it gets one of
        # its own and never waits behind tool calls (see own_thread.py).
        run_on_own_thread(_read_stream, name="bedrock-stream")

        from server.tool_inputs import ToolInputError, parse_tool_arguments, validate_call_ids

        content_blocks: list[dict] = []
        blocks_by_index: dict[int, dict] = {}
        stop_reason = "end_turn"
        argument_error = None
        message_stopped = False

        # The tool call whose arguments arrive now and that sent no report yet.
        quiet_tool: dict | None = None

        try:
            while True:
                left = time_left(sent["deadline"])
                if left <= 0:
                    # The total cap, also for a stream that still produces
                    # output. The engine re-runs the round like any other
                    # transient fault.
                    log.warning("Bedrock stream stopped at the call cap (%s)", label)
                    yield RoundError(
                        message=argument_error or call_cap_message(),
                        retryable=not argument_error,
                    )
                    return
                reporting = quiet_tool is not None and not argument_error
                wait = left
                if reporting:
                    # Due: the call is still being written. Sent between two
                    # pieces, or in a silence when the API holds them back.
                    wait = min(left, quiet_tool["report_at"] - loop.time())
                data = _NOTHING
                if wait > 0:
                    try:
                        data = await asyncio.wait_for(q.get(), wait)
                    except TimeoutError:
                        pass
                if data is _NOTHING:
                    if reporting and quiet_tool["report_at"] <= loop.time():
                        block, quiet_tool = quiet_tool, None
                        block["named"] = named_arguments(block["input_json"])
                        yield ToolCallProgress(
                            name=block["name"],
                            chars=len(block["input_json"]),
                            id=block["id"],
                            named=block["named"],
                        )
                    continue
                if data is None:
                    break
                if isinstance(data, Exception):
                    api_err = (
                        data if isinstance(data, WhisperAPIError) else classify_bedrock_error(data)
                    )
                    log.warning("Bedrock stream error: %s", api_err)
                    from server.infrastructure.errors import PromptTooLongError

                    # Overflow requires the engine's bounded compaction path,
                    # never a transient retry of the same oversized request.
                    # Keep any prior tool-input rejection terminal.
                    if isinstance(api_err, PromptTooLongError) and not argument_error:
                        raise api_err
                    yield RoundError(
                        message=argument_error or api_err.user_message,
                        retryable=not argument_error and api_err.is_retryable,
                    )
                    return
                event_type = data.get("type")
                # Drain usage even after invalid arguments, including the
                # authoritative Bedrock trailer. Nothing invalid is executed.
                meter.observe(data)
                if event_type == "content_block_delta":
                    received_delta = data.get("delta", {})
                    received_field = {
                        "thinking_delta": "thinking",
                        "text_delta": "text",
                        "input_json_delta": "partial_json",
                    }.get(received_delta.get("type"))
                    received_text = received_delta.get(received_field) if received_field else None
                    if isinstance(received_text, str):
                        self._inflight_received += len(received_text)
                if event_type == "message_delta":
                    stop_reason = data.get("delta", {}).get("stop_reason", stop_reason)
                elif event_type == "message_stop":
                    message_stopped = True
                if argument_error:
                    continue
                index = data.get("index")
                current_block = blocks_by_index.get(index)

                if event_type == "content_block_start":
                    if type(index) is not int or index < 0 or current_block is not None:
                        argument_error = "Duplicate or missing content block index."
                        continue
                    block = data.get("content_block", {})
                    current_block = {
                        "type": block.get("type"),
                        "text": "",
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "input_json": "",
                        "initial_input": block.get("input"),
                        "input_delta_seen": False,
                        "signature": "",
                        "closed": False,
                    }
                    blocks_by_index[index] = current_block
                    content_blocks.append(current_block)
                    if current_block["type"] == "tool_use":
                        try:
                            validate_call_ids(
                                [b for b in content_blocks if b["type"] == "tool_use"]
                            )
                        except ToolInputError as exc:
                            argument_error = str(exc)
                            continue
                        yield ToolCallStart(name=current_block["name"], id=current_block["id"])
                        current_block["report_at"] = loop.time() + TOOL_EARLY_REPORT_S
                        quiet_tool = current_block
                    elif current_block["type"] == "thinking":
                        yield ThinkingStart()

                elif event_type in ("content_block_delta", "content_block_stop"):
                    if current_block is None or current_block["closed"]:
                        argument_error = "Orphan or duplicate content block event."
                        continue
                    if event_type == "content_block_stop":
                        current_block["closed"] = True
                        if quiet_tool is current_block:
                            quiet_tool = None
                        if current_block["type"] == "thinking":
                            yield ThinkingStop()
                        elif current_block["type"] == "tool_use":
                            try:
                                if current_block["input_delta_seen"]:
                                    parsed = parse_tool_arguments(
                                        current_block["input_json"], current_block["name"]
                                    )
                                    initial = current_block["initial_input"]
                                    if initial is not None and (
                                        not isinstance(initial, dict)
                                        or (initial and initial != parsed)
                                    ):
                                        raise ToolInputError(
                                            "Conflicting initial tool input and argument deltas."
                                        )
                                else:
                                    parsed = current_block["initial_input"]
                                    if not isinstance(parsed, dict):
                                        raise ToolInputError(
                                            "Tool arguments are missing; expected a JSON object."
                                        )
                            except ToolInputError as exc:
                                argument_error = str(exc)
                                continue
                            current_block["parsed_input"] = parsed
                            yield ToolCall(
                                id=current_block["id"], name=current_block["name"], input=parsed
                            )
                        continue

                    delta = data.get("delta", {})
                    kind = delta.get("type")
                    if kind == "thinking_delta" and current_block["type"] == "thinking":
                        text = delta.get("thinking", "")
                        current_block["text"] += text
                        yield ThinkingDelta(text=text)
                    elif kind == "signature_delta" and current_block["type"] == "thinking":
                        current_block["signature"] += delta.get("signature", "")
                    elif kind == "text_delta" and current_block["type"] == "text":
                        text = delta.get("text", "")
                        current_block["text"] += text
                        yield TextDelta(text=text)
                    elif kind == "input_json_delta":
                        piece = delta.get("partial_json")
                        if current_block["type"] != "tool_use" or not isinstance(piece, str):
                            argument_error = "Orphan or invalid tool argument delta."
                            continue
                        # Bedrock opens every tool block with an empty piece, and a call
                        # with no arguments sends only that one, then the stop. An empty
                        # piece carries no arguments, so it does not count as a delta and
                        # the call keeps its declared input ({}).
                        if piece:
                            current_block["input_delta_seen"] = True
                        current_block["input_json"] += piece
                        _n = len(current_block["input_json"])
                        if _n >= current_block.get("next_progress", TOOL_ARGS_PROGRESS_STEP):
                            current_block["next_progress"] = (
                                _n // TOOL_ARGS_PROGRESS_STEP + 1
                            ) * TOOL_ARGS_PROGRESS_STEP
                            if quiet_tool is current_block:
                                quiet_tool = None
                            if not current_block.get("named"):
                                current_block["named"] = named_arguments(
                                    current_block["input_json"]
                                )
                            yield ToolCallProgress(
                                name=current_block["name"],
                                chars=_n,
                                id=current_block["id"],
                                named=current_block["named"],
                            )
        finally:
            stop_reading.set()
            try:
                body_stream = response.get("body")
                if body_stream is not None:
                    body_stream.close()
            except Exception:
                pass

        usage = cache_watch.received(
            self,
            Usage(**meter.result(posted["chars"], self._inflight_received, label=label)),
            round_num,
        )
        # Cache canary: caching on but nothing read from cache by round 3+.
        if (
            self.caching_on
            and round_num >= 2
            and usage.cache_read_tokens == 0
            and not _CACHE_CANARY["fired"]
        ):
            _CACHE_CANARY["fired"] = True
            log.warning(
                "prompt_caching is ON but cache_read is still 0 after %d rounds — "
                "checkpoints may be misplaced or the cache prefix is churning "
                "(tool pool / system prompt instability)",
                round_num + 1,
            )

        tool_blocks = [b for b in content_blocks if b["type"] == "tool_use"]
        if tool_blocks and stop_reason == "max_tokens":
            argument_error = "Output token limit reached while writing tool arguments."
        elif tool_blocks and (not message_stopped or any(not b["closed"] for b in tool_blocks)):
            argument_error = (
                argument_error or "Tool arguments were incomplete: a block never finished."
            )
        if argument_error:
            yield RoundError(message=f"{argument_error} No tools from this round were run.")
            return

        # Only a successful round transfers its cost to RoundResult.
        content = _to_canonical_content(content_blocks)
        self._inflight = None
        yield RoundResult(stop_reason=stop_reason, content=content, usage=usage)


def _to_canonical_content(content_blocks: list[dict]) -> list[dict]:
    """Streamed block accumulators to canonical content, never default arguments."""
    from server.tool_inputs import ToolInputError

    result = []
    for b in content_blocks:
        if b["type"] == "thinking":
            result.append(
                {"type": "thinking", "thinking": b["text"], "signature": b.get("signature", "")}
            )
        elif b["type"] == "text":
            result.append({"type": "text", "text": b["text"]})
        elif b["type"] == "tool_use":
            if not b.get("closed") or not isinstance(b.get("parsed_input"), dict):
                raise ToolInputError("Cannot use incomplete tool arguments.")
            result.append(
                {"type": "tool_use", "id": b["id"], "name": b["name"], "input": b["parsed_input"]}
            )
    return result
