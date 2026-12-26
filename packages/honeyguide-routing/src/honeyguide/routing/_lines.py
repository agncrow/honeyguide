"""Reading a response that arrives line by line."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx

__all__ = ["read_lines"]


async def read_lines(response: httpx.Response) -> AsyncIterator[str]:
    """The lines of a streamed response, without their line ends.

    A line ends at a line feed, at a carriage return or at both, which is the format of
    server-sent events. ``response.aiter_lines`` ends one at characters such as U+2028 as
    well. JSON allows those inside a string, so an answer that holds one would arrive as two
    broken halves.
    """
    rest = b""
    async for part in response.aiter_bytes():
        # Of bytes, splitlines knows the line feed and the carriage return only.
        lines = (rest + part).splitlines(keepends=True)
        # The last line may go on in the next part, and so may the end of it.
        rest = lines.pop() if lines and not lines[-1].endswith(b"\n") else b""
        for line in lines:
            yield line.rstrip(b"\r\n").decode("utf-8", "replace")
    if rest:
        yield rest.rstrip(b"\r\n").decode("utf-8", "replace")
