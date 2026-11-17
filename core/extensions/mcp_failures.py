"""Transport-only failure signals. No remote messages or response bodies retained."""

from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math

import anyio
import httpx2
from mcp import types
from mcp.shared.exceptions import MCPError


@contextmanager
def remote_deadline(seconds: float):
    """Tag expiry of our remote operation budget, preserving local timeouts."""
    deadline = None
    try:
        with anyio.fail_after(seconds) as deadline:
            yield
    except TimeoutError:
        if deadline is not None and deadline.cancel_called:
            raise MCPError(types.REQUEST_TIMEOUT, "MCP request deadline exceeded") from None
        raise


def remote_failure(error: BaseException, *, connecting: bool = False) -> bool:
    pending, visited = [error], 0
    while pending and visited < 128:
        item = pending.pop()
        visited += 1
        if isinstance(item, BaseExceptionGroup):
            pending.extend(item.exceptions[:128])
        elif isinstance(item, (httpx2.TransportError, ConnectionError)):
            return True
        elif connecting and isinstance(item, TimeoutError):
            return True
        elif isinstance(item, httpx2.HTTPStatusError) and (item.response.status_code == 429 or item.response.status_code >= 500):
            return True
        elif isinstance(item, MCPError) and item.code in {types.REQUEST_TIMEOUT, types.CONNECTION_CLOSED}:
            return True
    return False


def retry_seconds(value: str) -> float:
    if not value or len(value) > 128:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return min(300, int(value))
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return 0
        seconds = (date - datetime.now(timezone.utc)).total_seconds()
        return max(0, min(300, seconds)) if math.isfinite(seconds) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


@dataclass
class McpFeedback:
    failed: bool = False
    status_failed: bool = False
    retry_after: float = 0

    async def response(self, response):
        if response.status_code == 429 or response.status_code >= 500:
            self.status_failed = True
            self.retry_after = max(self.retry_after, retry_seconds(response.headers.get("Retry-After", "")))

    def record(self, error, *, connecting=False):
        self.failed = self.failed or self.status_failed or remote_failure(error, connecting=connecting)
