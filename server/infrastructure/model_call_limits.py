"""How long one model call may wait, for every provider.

Two limits, defined here and nowhere else:

- ``MODEL_CALL_CAP_S``: the total wall clock of one call, from the moment the
  request is sent to the end of its stream. A call that is still open at the
  cap is stopped, also when it still produces output: the cap is on the total
  time, not on silence.
- ``STREAM_IDLE_CUT_S``: how long an open stream may send nothing at all.
  A provider keepalive (a Bedrock ping event, a keepalive line) is bytes on
  the connection, so it resets this timer and the stream stays open: a ping
  shows the connection lives, and it is never counted as model output. The
  cut is therefore set on the transport, the socket of a Bedrock stream
  (server/chat/engine/anthropic.py) and the read timeout of the mantle
  client (server/openai_bedrock/runtime.py).

A call that either limit stops ends as a retryable ``RoundError``, so the
turn loop re-runs the round under its own bounded retry rule
(server/chat/engine/runner.py: ``_ROUND_RETRIES_MAX``, and only while no
answer text has streamed).
"""

import asyncio
import time
from collections.abc import AsyncIterator

MODEL_CALL_CAP_S = 600.0
STREAM_IDLE_CUT_S = 90.0


class ModelCallTimeout(Exception):
    """One model call was open for MODEL_CALL_CAP_S and was stopped."""

    def __init__(self) -> None:
        super().__init__(call_cap_message())


def call_cap_message() -> str:
    minutes = MODEL_CALL_CAP_S / 60
    return (
        f"The model call was still open after {minutes:g} minutes, the limit for one call, "
        "and was stopped."
    )


def call_deadline() -> float:
    """The time.monotonic() value at which a call sent now reaches the cap."""
    return time.monotonic() + MODEL_CALL_CAP_S


def time_left(deadline: float) -> float:
    """Seconds until ``deadline``; zero or less once the cap is reached."""
    return deadline - time.monotonic()


async def capped[T](stream: AsyncIterator[T], deadline: float) -> AsyncIterator[T]:
    """Yield the items of ``stream`` until ``deadline`` (from call_deadline,
    taken when the request was sent), then close it and raise
    ModelCallTimeout. The wait for each item is cut at the deadline, so a
    silent stream and a busy one end at the same moment."""
    items = stream.__aiter__()
    try:
        while True:
            left = time_left(deadline)
            if left <= 0:
                raise ModelCallTimeout
            try:
                item = await asyncio.wait_for(items.__anext__(), left)
            except StopAsyncIteration:
                return
            except TimeoutError:
                if time_left(deadline) <= 0:
                    raise ModelCallTimeout from None
                raise
            yield item
    finally:
        close = getattr(items, "aclose", None)
        if close is not None:
            await close()
