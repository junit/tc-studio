"""Failure budgets accept transport facts, not arbitrary peer error text."""

import asyncio
from datetime import datetime, timezone

import httpx2
from mcp import types
from mcp.shared.exceptions import MCPError
import pytest

pytestmark = pytest.mark.slow

from core.extensions import mcp_failures as module
from core.extensions.mcp_failures import McpFeedback, remote_failure, retry_seconds


@pytest.mark.parametrize("value,expected", [
    ("", 0), ("0", 0), ("17", 17), ("99999999", 300),
    ("-1", 0), ("1.5", 0), ("NaN", 0), ("inf", 0), ("１２", 0),
    ("9" * 129, 0), ("Mon, 01 Jan 2024 00:01:30 GMT", 90),
    ("Mon, 01 Jan 2024 01:00:00 GMT", 300), ("Sun, 31 Dec 2023 23:59:00 GMT", 0),
    ("Mon, 01 Jan 2024 00:01:30", 0), ("private-upstream-body", 0),
])
def test_retry_after_is_bounded_and_parses_http_date_without_peer_text(value, expected, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2024, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(module, "datetime", Clock)
    assert retry_seconds(value) == expected


@pytest.mark.parametrize("status,expected", [(200, False), (400, False), (401, False), (403, False), (404, False), (429, True), (500, True), (503, True)])
def test_only_service_failure_statuses_affect_availability(status, expected):
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://example.org/mcp"))
    assert remote_failure(httpx2.HTTPStatusError("private-upstream-body", request=response.request, response=response)) is expected


@pytest.mark.parametrize("error,expected", [
    (ValueError("private schema"), False), (PermissionError("refused"), False),
    (TimeoutError("local total budget"), False), (asyncio.CancelledError(), False),
    (MCPError(types.INVALID_PARAMS, "private validation"), False),
    (MCPError(types.INTERNAL_ERROR, "tool business failure"), False),
    (MCPError(types.REQUEST_TIMEOUT, "wire timeout"), True),
    (MCPError(types.CONNECTION_CLOSED, "wire closed"), True),
    (httpx2.ConnectError("transport"), True), (ConnectionError("listener disconnected"), True),
    (ExceptionGroup("outer", [ValueError(), ExceptionGroup("inner", [httpx2.ReadError("private")])]), True),
    (BaseExceptionGroup("cancel", [asyncio.CancelledError(), ValueError()]), False),
])
def test_sdk_local_and_nested_transport_failures_remain_distinct(error, expected):
    assert remote_failure(error) is expected


@pytest.mark.asyncio
async def test_response_feedback_retains_only_failure_and_safe_delay():
    feedback = McpFeedback()
    await feedback.response(httpx2.Response(429, headers={"Retry-After": "900"}, content=b"private body"))
    feedback.record(ValueError("untrusted text"))
    assert feedback.failed and feedback.retry_after == 300
    assert set(vars(feedback)) == {"failed", "status_failed", "retry_after"}
    assert not McpFeedback().failed
    ordinary = McpFeedback()
    ordinary.record(TimeoutError(), connecting=False)
    assert not ordinary.failed
    ordinary.record(TimeoutError(), connecting=True)
    assert ordinary.failed
