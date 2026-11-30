"""Prometheus metrics (scrape GET /metrics with ``Authorization: Bearer $METRICS_TOKEN``).

Labels are bounded (route templates, enum values) to keep cardinality low:
never put call IDs, phone numbers or names in labels.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry(auto_describe=True)

HTTP_REQUESTS = Counter("hirevoice_http_requests_total", "HTTP requests", ["method", "route", "status"],
                        registry=REGISTRY)
HTTP_LATENCY = Histogram("hirevoice_http_request_duration_seconds", "HTTP request latency", ["method", "route"],
                         buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5), registry=REGISTRY)

CALLS_INITIATED = Counter("hirevoice_calls_initiated_total", "Outbound calls placed", ["provider"], registry=REGISTRY)
CALLS_BLOCKED = Counter("hirevoice_calls_blocked_total", "Call attempts blocked by policy", ["reason"],
                        registry=REGISTRY)
CALL_OUTCOMES = Counter("hirevoice_call_outcomes_total", "Final call outcomes", ["outcome"], registry=REGISTRY)
ACTIVE_STREAMS = Gauge("hirevoice_active_call_streams", "Live telephony media streams", registry=REGISTRY)

AGENT_RESPONSE_LATENCY = Histogram(
    "hirevoice_agent_response_latency_seconds", "Candidate stops speaking -> first agent audio",
    buckets=(0.2, 0.4, 0.6, 0.8, 1.0, 1.25, 1.5, 2, 3, 5), registry=REGISTRY)
GREETING_LATENCY = Histogram(
    "hirevoice_greeting_latency_seconds", "Media stream start -> first agent audio",
    buckets=(0.3, 0.5, 0.75, 1, 1.5, 2, 3, 5, 8), registry=REGISTRY)
BARGE_INS = Counter("hirevoice_barge_ins_total", "Candidate interrupted the agent", registry=REGISTRY)
REALTIME_RECONNECTS = Counter("hirevoice_realtime_reconnects_total", "Model connection recoveries", ["result"],
                              registry=REGISTRY)
TOOL_CALLS = Counter("hirevoice_tool_calls_total", "Agent tool executions", ["tool", "success"], registry=REGISTRY)
WEBHOOKS = Counter("hirevoice_webhooks_total", "Provider webhooks", ["provider", "result"], registry=REGISTRY)
