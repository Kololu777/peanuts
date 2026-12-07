"""Event-driven GitHub Pull Request subscriber bot (direct HTTP webhook only, stdlib only)."""

from __future__ import annotations

from bots.github_pr.config import (
    ConcurrencyPolicy,
    ConfigError,
    GitHubPRBotConfig,
    RuleConfig,
    ServerConfig,
    load_config,
    parse_config_dict,
)
from bots.github_pr.events import (
    COMMAND_PLACEHOLDER_TOKENS,
    SUPPORTED_GITHUB_EVENTS,
    EventSource,
    PullRequestEvent,
    normalize_github_event,
    verify_github_signature,
)
from bots.github_pr.outputs import (
    OutputConfig,
    OutputDeliveryResult,
    OutputType,
    OutputWhen,
    build_event_payload,
)
from bots.github_pr.runner import (
    DeliveryOutcome,
    DeliveryStatus,
    GitHubPRBot,
    RuleResult,
    event_passes_global_policy,
    rule_matches_event,
)
from bots.github_pr.state import (
    CheckEntry,
    CheckState,
    OverallStatus,
    PRCheckSummary,
    PRStateStore,
    classify_check_state,
    resolve_required_checks,
)
from bots.github_pr.webhook_server import WebhookServer

__all__ = [
    "__version__",
    "COMMAND_PLACEHOLDER_TOKENS",
    "CheckEntry",
    "CheckState",
    "ConcurrencyPolicy",
    "ConfigError",
    "DeliveryOutcome",
    "DeliveryStatus",
    "EventSource",
    "GitHubPRBot",
    "GitHubPRBotConfig",
    "OutputConfig",
    "OutputDeliveryResult",
    "OutputType",
    "OutputWhen",
    "OverallStatus",
    "PRCheckSummary",
    "PRStateStore",
    "PullRequestEvent",
    "RuleConfig",
    "RuleResult",
    "SUPPORTED_GITHUB_EVENTS",
    "ServerConfig",
    "WebhookServer",
    "build_event_payload",
    "classify_check_state",
    "event_passes_global_policy",
    "load_config",
    "normalize_github_event",
    "parse_config_dict",
    "resolve_required_checks",
    "rule_matches_event",
    "verify_github_signature",
]

__version__ = "0.1.0"
