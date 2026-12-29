"""Lazy asynchronous work for Textual."""

from typing import Awaitable, Callable, ParamSpec, TypeVar

from textual.worker import WorkType

P = ParamSpec("P")
T = TypeVar("T")


def deferred(
    function: Callable[P, Awaitable[T]], /, *args: P.args, **kwargs: P.kwargs
) -> WorkType[T]:
    """Avoid creating an awaitable if Textual cancels the worker before it starts."""

    async def run() -> T:
        return await function(*args, **kwargs)

    return run
