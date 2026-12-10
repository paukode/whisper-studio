"""Carry a call's budget/deadline check through its SDK's waits and retries."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_check = ContextVar[Callable[[], None] | None]("model_send_check", default=None)


@contextmanager
def guarded_model_send(check: Callable[[], None] | None) -> Iterator[None]:
    """Recheck after acquiring the app slot. Bind the same check to each HTTP
    attempt in this task (or, for boto3, in the worker doing the invocation)."""
    if check is not None:
        check()
    token = _check.set(check)
    try:
        yield
    finally:
        _check.reset(token)


def check_model_send(**kwargs) -> None:
    """botocore before-send hook; unguarded users of the shared client pass."""
    check = _check.get()
    if check is not None:
        check()


async def check_http_send(request) -> None:
    """HTTPX async request hook, including SDK retries and HTTP redirects."""
    check_model_send()
