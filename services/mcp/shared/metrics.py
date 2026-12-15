"""Prometheus metrics helpers for MCP servers."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import Counter, Histogram

MCP_TOOL_CALLS_TOTAL = Counter(
    "day28_mcp_tool_calls_total",
    "Total MCP tool invocations",
    ["server", "tool", "outcome"],
)

AGENT_TOOL_DENIED_TOTAL = Counter(
    "day28_agent_tool_denied_total",
    "Denied tool calls by tool and role",
    ["tool", "role"],
)

MCP_TOOL_DURATION_SECONDS = Histogram(
    "day28_mcp_tool_duration_seconds",
    "MCP tool latency in seconds",
    ["server", "tool"],
)


class ToolOutcomeTracker:
    """Mutable outcome holder for a single tool invocation."""

    def __init__(self) -> None:
        self.outcome = "ok"

    def mark(self, outcome: str) -> None:
        self.outcome = outcome


@contextmanager
def track_tool_call(server: str, tool: str) -> Iterator[ToolOutcomeTracker]:
    """Measure duration and record call outcome counter for an MCP tool."""
    tracker = ToolOutcomeTracker()
    start = time.perf_counter()
    try:
        yield tracker
    except Exception as exc:
        if tracker.outcome == "ok":
            outcome = getattr(exc, "metric_outcome", None)
            if outcome:
                tracker.outcome = outcome
            elif isinstance(exc, ValueError):
                tracker.outcome = "validation_error"
            else:
                tracker.outcome = "error"
        raise
    finally:
        elapsed = time.perf_counter() - start
        MCP_TOOL_DURATION_SECONDS.labels(server=server, tool=tool).observe(elapsed)
        MCP_TOOL_CALLS_TOTAL.labels(server=server, tool=tool, outcome=tracker.outcome).inc()
