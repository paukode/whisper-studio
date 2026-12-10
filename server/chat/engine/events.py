"""Neutral round events — the vocabulary every provider stream reduces to.

A provider adapter consumes its wire protocol (Bedrock invoke stream, OpenAI
Responses events, llama-server SSE) and yields these events; the turn engine
consumes them without knowing which provider produced them. Pre-stream
failures are retried inside the adapters/SDKs (retry helpers,
PromptTooLongError raised for the engine's reactive-compaction path). A
RoundError marked ``retryable`` is a transient MID-STREAM failure the SDKs
cannot retry (the HTTP response was already 200) — the engine may re-run the
round; any other RoundError is terminal for the turn.

Pure data: no behavior lives here, and nothing here may import provider code.
"""

import json
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ThinkingStart:
    pass


@dataclass(frozen=True)
class ThinkingDelta:
    text: str


@dataclass(frozen=True)
class ThinkingStop:
    pass


@dataclass(frozen=True)
class ToolCallStart:
    """A tool call has begun streaming (arguments not yet complete). The UI
    shows the running tool immediately; the complete call follows.

    ``id`` is the provider's tool_use id, the same one the ToolCall and the
    tool_result carry, so the UI can pair this start with its result even
    when several same-named calls run in one round. Empty only when the
    provider has not named the call yet."""

    name: str
    id: str = ""


@dataclass(frozen=True)
class ToolCall:
    """One complete tool call (adapters buffer argument deltas themselves —
    the engine never sees partial JSON)."""

    id: str
    name: str
    input: dict = field(default_factory=dict)


# Adapters report tool-argument streaming progress once per this many chars.
# A whole single-file app arrives as one tool call's arguments and can take
# minutes; below this size nothing is emitted (small calls stay frame-free).
TOOL_ARGS_PROGRESS_STEP = 1024


@dataclass(frozen=True)
class ToolCallProgress:
    """Tool-call arguments are still streaming: ``chars`` received so far.
    Progress only, never the content; the UI shows a size next to the
    running tool so a long generation does not read as a hang.

    ``named`` holds the arguments that name the result (a path, a file
    name, a title) when they arrived whole before the first report, so the
    UI can say which file is being written. See ``named_arguments``.

    ``id`` is the provider's tool_use id of the call whose arguments are
    streaming (see ToolCallStart); empty only when the provider has none
    yet."""

    name: str
    chars: int
    id: str = ""
    named: dict[str, str] = field(default_factory=dict)


# The arguments that name what a call makes. The UI reads the same keys
# (src/components/chat/activityLabel.ts::describeCall).
NAME_ARGUMENTS = frozenset(
    {"path", "file_path", "filepath", "output_path", "destination_path", "filename", "title"}
)
_NAME_MAX_CHARS = 300
_JSON = json.JSONDecoder()
_JSON_SPACE = " \t\r\n"


def named_arguments(partial_json: str) -> dict[str, str]:
    """The naming arguments that are already whole in tool arguments that
    still stream. Reads the top level of the object only, pair by pair, and
    stops at the first value that is not complete, so a key inside the
    content (a slide's title, quoted text) is never taken for the call's own.
    An adapter calls this at a progress report, until it finds a name."""
    found: dict[str, str] = {}
    start = partial_json.find("{")
    if start < 0:
        return found
    i, n = start + 1, len(partial_json)

    def skip(i: int, chars: str) -> int:
        while i < n and partial_json[i] in chars:
            i += 1
        return i

    while True:
        i = skip(i, _JSON_SPACE + ",")
        try:
            key, i = _JSON.raw_decode(partial_json, i)
            i = skip(i, _JSON_SPACE)
            if i >= n or partial_json[i] != ":":
                break
            i = skip(i + 1, _JSON_SPACE)
            value, i = _JSON.raw_decode(partial_json, i)
        except ValueError:
            break
        if key in NAME_ARGUMENTS and isinstance(value, str) and value.strip():
            found[key] = value[:_NAME_MAX_CHARS]
    return found


@dataclass(frozen=True)
class Usage:
    """Token counts for the round, read from the provider's own payload.

    ``estimated`` names the fields the adapter had to estimate because the
    payload carried no count (mantle's early release skips the usage-bearing
    completed event; a local server may send no usage): always characters / 4
    of the request body actually posted (input) or of the content actually
    received (output). Empty means every count was reported. ``detail``
    holds both reported sources, keyed by name, when they disagreed (Bedrock's
    invocationMetrics trailer against the Anthropic usage block); the fields
    above carry the authoritative one.

    ``context_tokens`` is the prompt size of the request that gave the
    answer, set when the counts add more than one request (a local round
    that asked again after an empty answer). The counts are what was
    processed, for the cost rows. The context readout and the compaction
    triggers use the size of one request. 0 means the counts are of one
    request."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    estimated: tuple[str, ...] = ()
    detail: dict | None = None
    context_tokens: int = 0


@dataclass(frozen=True)
class RoundError:
    """Round failure. ``retryable`` marks a transient provider fault that
    struck mid-stream (server_error/5xx/throttle after HTTP 200 — the SDK
    retry layer never sees these): the engine may re-run the round instead
    of ending the turn. Non-retryable errors end the turn with the message."""

    message: str
    retryable: bool = False


@dataclass(frozen=True)
class Incomplete:
    """The provider truncated output (output-token cap), not an error."""

    reason: str = "max_output_tokens"


@dataclass(frozen=True)
class Frame:
    """A ready SSE payload an engine layer adds between the provider's events
    (the on-device adapter's status line, server/chat/engine/local.py)."""

    payload: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Heartbeat:
    """Idle-gap keepalive; the SSE sink forwards it as a comment frame."""

    pass


@dataclass(frozen=True)
class RoundResult:
    """Terminal event of a successful round: the provider-canonical assistant
    content (Anthropic block shapes — text/thinking/tool_use), the stop
    reason, and the round's token usage. Always the LAST event an adapter
    yields for a round; the engine appends ``content`` to the conversation."""

    stop_reason: str
    content: list = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
