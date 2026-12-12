"""Provider runtime for OpenAI models on Bedrock: model detection, region +
bearer-token auth, client construction, and request mapping.

GPT-6.x models on Amazon Bedrock speak the OpenAI Responses API on
the bedrock-mantle endpoint. We mint a bearer token from the caller's AWS
credentials (aws-bedrock-token-generator), cache it per region (tokens are valid
for min(12h, session) and are NOT refreshable in place, so we re-mint well
before expiry), and point the openai SDK at the mantle base URL.
"""

from __future__ import annotations

import logging
import threading
import time

from server.infrastructure.config import load_config
from server.infrastructure.model_call_limits import STREAM_IDLE_CUT_S

log = logging.getLogger("whisper-studio")

# OpenAI models use the `/openai/v1` path on bedrock-mantle (other mantle models
# use plain `/v1` — using the wrong one 404s).
_BASE_URL = "https://bedrock-mantle.{region}.api.aws/openai/v1"

# Re-mint tokens every 45 min, comfortably under the 12h cap (and under most STS
# session lifetimes). Keyed by region because a token is region-locked.
_TOKEN_TTL_S = 45 * 60
_token_cache: dict[str, tuple[str, float]] = {}
_token_lock = threading.Lock()

# The connect, write and pool waits of the streaming client; its read wait is
# the stream idle cut (build_client).
_CONNECT_TIMEOUT_S = 120.0
# Every wait of the blocking one-shot client.
_ONESHOT_TIMEOUT_S = 120.0

# Tools dropped from the pool for GPT models: they follow instructions literally and
# turn "think for N seconds" into an actual `sleep` call. Excluded so the model
# reasons instead of stalling on a wait tool.
EXCLUDED_TOOLS = {"Sleep"}

# Appended to the (Claude-tuned) system prompt for GPT turns to curb its
# literal interpretation of timing phrases.
GPT_INSTRUCTIONS_SUFFIX = (
    '\n\nInterpret timing phrases like "think for N seconds" as "reason '
    'briefly," not as a literal wait. Never call a sleep or wait tool to '
    "satisfy them."
)

# App effort label -> OpenAI Responses reasoning effort for GPT-6 (accepted
# values low/medium/high/xhigh/max). "extra" stays mapped: a parent agent's
# "extra" reaches a GPT child unclamped. GPT-6 has no "none" rung (GPT-6.2
# Astra and Sol reject it with unsupported_value, verified live 2026-11-24),
# so "none" runs as "low". See effort.EFFORT_TIERS["openai6"].
_EFFORT_MAP = {
    "none": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "extra": "xhigh",
    "max": "max",
}


def _model_meta(model_key: str) -> dict:
    from server.chat.infra import _get_chat_model_meta

    return _get_chat_model_meta().get(model_key, {})


def is_openai_model(model_key: str) -> bool:
    """True iff this model routes through the OpenAI-on-Bedrock provider."""
    return _model_meta(model_key).get("provider") == "openai_bedrock"


def region_for(model_key: str) -> str:
    """Region for an OpenAI-on-Bedrock model, resolved entirely from config —
    no hardcoded default. Same as the Anthropic path: the account-wide
    ``bedrock_region`` drives it. An optional per-model ``openai_region`` in
    config wins when set (escape hatch for a model that isn't in the account's
    default region). ``load_config`` guarantees ``bedrock_region`` is a
    non-empty, stripped region string, so there is nothing to fall back to."""
    override = (_model_meta(model_key).get("openai_region") or "").strip()
    return override or load_config()["bedrock_region"]


# Where bedrock-mantle serves each OpenAI model, measured with one call per
# model and region (us-east-1, us-east-2 and us-west-2): GPT-6 Luna on
# 2026-09-29, GPT-6.1 Terra on 2026-11-13, GPT-6.2 Astra and Sol on
# 2026-11-24, GPT-6.3 Astra on 2026-12-12 (us-east-1 answered 429 for an
# account quota, which is not a 404, and the model card lists bedrock-mantle
# in us-east-1 only). Every EU region answered 404 for the GPT models on
# 2026-09-28.
# Read only to explain a failure (a 404, /doctor): a call always goes to the
# configured region and is never rerouted. A model missing here was never
# measured, so nothing is claimed about where it runs.
_SERVED_IN = {
    "openai.gpt-6.3-astra": ("us-east-1",),
    "openai.gpt-6.2-astra": ("us-east-1",),
    "openai.gpt-6.2-sol": ("us-east-1",),
    "openai.gpt-6.1-terra": ("us-east-1",),
    "openai.gpt-6-luna": ("us-east-1",),
}
# Every region that serves at least one of them.
GPT_REGIONS = tuple(sorted({r for regions in _SERVED_IN.values() for r in regions}))


def _spoken(regions: tuple[str, ...], last: str = "and") -> str:
    if len(regions) < 2:
        return "".join(regions)
    return f"{', '.join(regions[:-1])} {last} {regions[-1]}"


def gpt_serving_regions(model_id: str) -> tuple[str, ...] | None:
    """The regions where bedrock-mantle serves this OpenAI model id, or None
    when it was never measured. A wire prefix before "openai." is ignored."""
    mid = (model_id or "").strip().lower()
    at = mid.find("openai.")
    return _SERVED_IN.get(mid[at:] if at > 0 else mid)


def gpt_regions_note() -> str:
    """Where Bedrock serves GPT at all, as one sentence for an error or /doctor."""
    each = ", and not every model in each" if len(GPT_REGIONS) > 1 else ""
    return f"Bedrock serves the GPT models only in {_spoken(GPT_REGIONS)}{each}."


def _fix(regions: tuple[str, ...], pinned: bool, entry: str) -> str:
    # A pinned model (openai_region set) follows its pin, so bedrock_region
    # would not move it.
    choices = _spoken(regions, "or")
    if pinned:
        return f"change openai_region on {entry} to {choices}"
    return f"set bedrock_region to {choices}, or pin openai_region on {entry}"


def _placement(model_key: str, region: str) -> tuple[tuple[str, ...], bool] | None:
    """(the regions that serve this model, whether its entry pins
    openai_region) when ``region`` is not one of them, else None, also for a
    model whose regions were never measured."""
    meta = _model_meta(model_key)
    regions = gpt_serving_regions(str(meta.get("id") or ""))
    if regions is None or region in regions:
        return None
    return regions, bool((meta.get("openai_region") or "").strip())


def region_fix(model_key: str, region: str) -> str | None:
    """What to set so this GPT model runs where bedrock-mantle serves it, or
    None when ``region`` is already one of those (or nothing is known)."""
    placement = _placement(model_key, region)
    if placement is None:
        return None
    return _fix(*placement, f"the {model_key} entry in chat_models")


def unmeasured_models(model_keys: list[str]) -> list[str]:
    """The names of these GPT models whose serving regions were never
    measured, so a region check cannot judge them."""
    return [
        _model_meta(k).get("label") or k
        for k in model_keys
        if gpt_serving_regions(str(_model_meta(k).get("id") or "")) is None
    ]


def region_problems(model_keys: list[str]) -> list[str]:
    """One sentence per group of these GPT models that resolve (as a call
    resolves them) to a region Bedrock does not serve them in, with the fix;
    empty when every one is served where it runs."""
    groups: dict[tuple, list[str]] = {}
    for key in model_keys:
        region = region_for(key)
        placement = _placement(key, region)
        if placement is not None:
            name = _model_meta(key).get("label") or key
            groups.setdefault((region, *placement), []).append(name)
    out = []
    for (region, regions, pinned), names in groups.items():
        one = len(names) == 1
        entry = "its chat_models entry" if one else "their chat_models entries"
        verb = "resolves" if one else "resolve"
        out.append(f"{_spoken(tuple(names))} {verb} to {region}: {_fix(regions, pinned, entry)}.")
    return out


def not_found_advice(model_key: str, region: str) -> str:
    """What a 404 from bedrock-mantle means for this model in ``region``:
    where the model is served and the setting that gets it there, or, when
    the region serves it (or its regions are unknown), what else to check."""
    meta = _model_meta(model_key)
    name = meta.get("label") or model_key or "The GPT model"
    where = region or "the configured region"
    regions = gpt_serving_regions(str(meta.get("id") or ""))
    fix = region_fix(model_key, region) if model_key and region else None
    if fix:
        return (
            f"{name} is not served in {where}: Bedrock serves it only in "
            f"{_spoken(regions)}. To fix it, {fix}."
        )
    if regions is not None and region in regions:
        return (
            f"{name} was not found in {where}, a region Bedrock serves it in. Check "
            "the model id in chat_models and that OpenAI model access is enabled for "
            "the account there."
        )
    entry = f"the {model_key} entry in chat_models" if model_key else "its chat_models entry"
    return (
        f"{name} was not found in {where}. {gpt_regions_note()} Check the model id "
        "and that OpenAI model access is enabled for the account there; if Bedrock "
        f"does not serve the model in {where}, set bedrock_region, or pin "
        f"openai_region on {entry}, to a region that does."
    )


def reasoning_effort_for(model_key: str, effort_label: str | None) -> str:
    """Map the app's effort level to this model's reasoning.effort value."""
    return _EFFORT_MAP.get(effort_label or "", "medium")


def _get_bearer_token(region: str) -> str:
    now = time.monotonic()
    with _token_lock:
        cached = _token_cache.get(region)
        if cached is not None and (now - cached[1]) < _TOKEN_TTL_S:
            return cached[0]
    # Mint outside the lock (network/crypto). A concurrent double-mint is
    # harmless — last writer wins and both tokens are valid.
    from aws_bedrock_token_generator import provide_token

    token = provide_token(region=region)
    with _token_lock:
        _token_cache[region] = (token, now)
    return token


def build_client(region: str):
    """Fresh AsyncOpenAI client for the bedrock-mantle OpenAI endpoint with a
    current bearer token. Cheap to construct; we make a new one per turn so a
    refreshed token is always picked up.

    Every call on this client streams. The read timeout is the idle cut of a
    stream: a connection that sends no bytes for STREAM_IDLE_CUT_S is dead,
    the same limit a Bedrock Claude stream has. Any bytes reset it, a
    keepalive too, so a model that reasons in silence behind keepalives stays
    open until the total cap of the call (the stream adapter stops it). The
    cut raises a read timeout, which the adapter reports as a retryable
    fault."""
    import httpx
    from openai import AsyncOpenAI, DefaultAsyncHttpx2Client

    from server.infrastructure.model_dispatch import check_http_send

    return AsyncOpenAI(
        api_key=_get_bearer_token(region),
        base_url=_BASE_URL.format(region=region),
        timeout=httpx.Timeout(_CONNECT_TIMEOUT_S, read=STREAM_IDLE_CUT_S),
        max_retries=1,
        # The SDK's default client with a request hook: it runs before each
        # attempt, SDK retries included, so caps and the deadline hold there.
        http_client=DefaultAsyncHttpx2Client(event_hooks={"request": [check_http_send]}),
    )


def build_sync_client(region: str):
    """Blocking twin of build_client, for worker-thread one-shot calls
    (compaction summaries and other non-streaming utility completions)."""
    from openai import OpenAI

    return OpenAI(
        api_key=_get_bearer_token(region),
        base_url=_BASE_URL.format(region=region),
        # The whole answer of a non-streaming call arrives after one wait,
        # so this bounds the call well under the total cap.
        timeout=_ONESHOT_TIMEOUT_S,
        max_retries=1,
    )


def translate_tools(tool_pool: list[dict]) -> list[dict]:
    """Anthropic-style tool defs {name, description, input_schema} -> OpenAI
    Responses FLAT function tools {type, name, description, parameters}.

    Note the FLAT shape (no nested "function" wrapper) — that is the Responses
    API form, unlike Chat Completions."""
    out: list[dict] = []
    for t in tool_pool:
        out.append(
            {
                "type": "function",
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            }
        )
    return out


def _content_parts(blocks: list, role: str) -> list[dict]:
    """Anthropic-style content blocks -> Responses content parts, preserving
    images so GPT (a vision model) sees the pixels, not just OCR text.

    Responses uses ``input_text``/``input_image`` for user/system/developer and
    ``output_text`` for assistant. Anthropic image blocks
    ({type:image, source:{type:base64, media_type, data}}) become an
    ``input_image`` data URL."""
    text_type = "output_text" if role == "assistant" else "input_text"
    parts: list[dict] = []
    for b in blocks:
        if not isinstance(b, dict):
            parts.append({"type": text_type, "text": str(b)})
            continue
        if isinstance(b.get("text"), str):
            parts.append({"type": text_type, "text": b["text"]})
        elif b.get("type") == "image":
            src = b.get("source") or {}
            if src.get("type") == "base64" and src.get("data") and text_type == "input_text":
                media = src.get("media_type", "image/png")
                parts.append(
                    {
                        "type": "input_image",
                        "image_url": f"data:{media};base64,{src['data']}",
                    }
                )
        elif b.get("type") == "tool_result":
            parts.append({"type": text_type, "text": str(b.get("content", ""))})
    if not parts:
        parts.append({"type": text_type, "text": ""})
    return parts


# The role of the item that carries the system prompt. Measured on mantle with
# GPT-6.2 Astra (2026-12-02, four calls per placement): a prompt in the
# request's ``instructions`` field is never read from the prompt cache, so its
# tokens are full price on every call; the same text as the first input item
# is cached with the tools and the conversation after it.
SYSTEM_ROLE = "developer"


def with_system(system: str, items: list[dict]) -> list[dict]:
    """``items`` with the system prompt as the first input item."""
    return [{"role": SYSTEM_ROLE, "content": system}, *items]


def split_system(items) -> tuple[str, list]:
    """The system prompt of a Responses ``input`` and the items after it."""
    rows = list(items) if isinstance(items, list) else []
    first = rows[0] if rows else None
    if (
        isinstance(first, dict)
        and first.get("role") == SYSTEM_ROLE
        and isinstance(first.get("content"), str)
    ):
        return first["content"], rows[1:]
    return "", rows


def to_responses_input(messages: list[dict]) -> list[dict]:
    """App messages [{role, content}] -> Responses ``input`` items. Roles map 1:1
    (user/assistant). String content passes through; list content (multimodal:
    text + image attachments) maps to typed parts so images reach the model. The
    system prompt is not one of them: ``with_system`` puts it first."""
    items: list[dict] = []
    for m in messages:
        role = m.get("role", "user")
        if role not in ("user", "assistant", "system", "developer"):
            role = "user"
        content = m.get("content", "")
        if isinstance(content, list):
            items.append({"role": role, "content": _content_parts(content, role)})
        else:
            items.append({"role": role, "content": content})
    return items


def tool_result_input_items(tool_use_id: str, content) -> list[dict]:
    """Render ONE tool result as Responses ``input`` item(s).

    A plain-text result -> a single ``function_call_output``. An image result
    (the list of Anthropic content blocks a screenshot/preview tool returns via
    ``process_tool_results``) -> the caption as the ``function_call_output``
    output, FOLLOWED by a ``user`` message carrying the image as an
    ``input_image`` part. That second message is how a tool-produced image
    reaches GPT (a vision model): ``function_call_output.output`` is
    text-only on this endpoint, so ``str(content)`` would ship a stringified
    base64 blob the model can't see. Mirrors ``_content_parts`` for user
    attachments."""
    if not isinstance(content, list):
        return [
            {
                "type": "function_call_output",
                "call_id": tool_use_id,
                "output": str(content),
            }
        ]

    texts: list[str] = []
    images: list[dict] = []
    for b in content:
        if not isinstance(b, dict):
            texts.append(str(b))
        elif isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "image":
            src = b.get("source") or {}
            if src.get("type") == "base64" and src.get("data"):
                media = src.get("media_type", "image/png")
                images.append(
                    {
                        "type": "input_image",
                        "image_url": f"data:{media};base64,{src['data']}",
                    }
                )

    caption = "\n".join(t for t in texts if t)
    items: list[dict] = [
        {
            "type": "function_call_output",
            "call_id": tool_use_id,
            # Responses rejects an empty output; the pixels ride in the follow-up
            # user message, so leave a pointer when the tool gave no text.
            "output": caption or "[image result — see the following message]",
        }
    ]
    if images:
        items.append(
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "Tool image output:"}, *images],
            }
        )
    return items
