"""Shared Agent metrics, used by HTTP routes and actual tool execution."""
from prometheus_client import Counter, Histogram

AGENT_CHATS_TOTAL = Counter(
    "day28_agent_chats_total", "Total /chat and /chat/resume requests by outcome", ["outcome"]
)
for outcome in ("ok", "error"):
    AGENT_CHATS_TOTAL.labels(outcome=outcome)

AGENT_CHAT_SECONDS = Histogram(
    "day28_agent_chat_seconds", "Latency of agent chat turns in seconds",
    buckets=(0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 40.0, 60.0, 120.0),
)
AGENT_TOOL_DENIED_TOTAL = Counter(
    "day28_agent_tool_denied_total", "Denied tool invocations by tool and user role", ["tool", "role"]
)
AGENT_TOOL_CALLS_TOTAL = Counter(
    "day28_agent_tool_calls_total", "Actual tool execution attempts by tool and outcome", ["tool", "outcome"]
)


def tool_outcome(result):
    """A returned sandbox/A2A error is still an error even when HTTP succeeded."""
    if isinstance(result, dict):
        if result.get("timed_out"):
            return "timeout"
        if (result.get("status") == "failed" or result.get("oom_killed")
                or result.get("exit_code", 0) != 0):
            return "error"
    return "ok"
