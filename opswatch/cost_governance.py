"""AI spend reports and routing policy enforcement for provider exports.

The policy file intentionally supports one small, dependency-free YAML shape:

    routing:
      frontier_models:
        - claude-opus-*
        - gpt-5*
      frontier_max_token_percent: 30

Model entries use shell-style wildcards. Every model that does not match a
frontier pattern is counted as workhorse traffic. Unknown YAML sections and
keys fail loudly so a misspelled policy cannot appear to pass.
"""

from __future__ import annotations

import argparse
import fnmatch
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

from collectors.ai_costs import (
    AICostEvent,
    AICostExportError,
    parse_anthropic_csv,
    parse_openai_export,
)


class PolicyError(ValueError):
    """A routing policy cannot be understood or enforced safely."""


@dataclass(frozen=True)
class RoutingPolicy:
    """Token-share limit and model patterns for the frontier class."""

    frontier_models: tuple[str, ...]
    frontier_max_token_percent: float

    def is_frontier(self, model: str) -> bool:
        return any(
            fnmatch.fnmatchcase(model, pattern)
            for pattern in self.frontier_models
        )


@dataclass(frozen=True)
class PolicyCheck:
    """Observed token mix compared with one routing policy."""

    frontier_tokens: int
    workhorse_tokens: int
    frontier_token_percent: float
    max_frontier_token_percent: float
    violated: bool

    @property
    def total_tokens(self) -> int:
        return self.frontier_tokens + self.workhorse_tokens


def _yaml_error(source: str, line: int, message: str) -> PolicyError:
    return PolicyError(f"{source}:{line}: {message}")


def _unquote_yaml_scalar(value: str, source: str, line: int) -> str:
    scalar = value.strip()
    if not scalar:
        raise _yaml_error(source, line, "list item cannot be empty")
    if scalar[0] in ("'", '"'):
        if len(scalar) < 2 or scalar[-1] != scalar[0]:
            raise _yaml_error(source, line, "unterminated quoted scalar")
        scalar = scalar[1:-1]
    return scalar


def parse_policy(text: str, source: str = "<policy>") -> RoutingPolicy:
    """Parse the supported routing policy YAML subset."""

    if "\t" in text:
        raise PolicyError(f"{source}: tabs are not allowed in policy YAML")

    saw_routing = False
    saw_models = False
    saw_threshold = False
    in_models = False
    models: list[str] = []
    threshold: float | None = None

    for line_number, original in enumerate(text.splitlines(), start=1):
        content_without_comment = original.split("#", 1)[0].rstrip()
        if not content_without_comment.strip():
            continue

        indent = len(content_without_comment) - len(content_without_comment.lstrip(" "))
        content = content_without_comment.strip()

        if indent == 0:
            if content != "routing:":
                raise _yaml_error(
                    source, line_number,
                    f"unknown top-level section {content!r}; expected 'routing:'",
                )
            if saw_routing:
                raise _yaml_error(source, line_number, "duplicate routing section")
            saw_routing = True
            in_models = False
            continue

        if not saw_routing:
            raise _yaml_error(source, line_number, "content appears before routing section")

        if indent == 2:
            in_models = False
            if content == "frontier_models:":
                if saw_models:
                    raise _yaml_error(source, line_number, "duplicate frontier_models key")
                saw_models = True
                in_models = True
                continue
            if content.startswith("frontier_max_token_percent:"):
                if saw_threshold:
                    raise _yaml_error(
                        source, line_number,
                        "duplicate frontier_max_token_percent key",
                    )
                key, raw_value = content.split(":", 1)
                if key != "frontier_max_token_percent":
                    raise _yaml_error(source, line_number, f"unknown routing key {key!r}")
                try:
                    threshold = float(raw_value.strip())
                except ValueError as exc:
                    raise _yaml_error(
                        source, line_number,
                        "frontier_max_token_percent must be numeric",
                    ) from exc
                if not math.isfinite(threshold) or not 0 <= threshold <= 100:
                    raise _yaml_error(
                        source, line_number,
                        "frontier_max_token_percent must be between 0 and 100",
                    )
                saw_threshold = True
                continue
            key = content.split(":", 1)[0]
            raise _yaml_error(source, line_number, f"unknown routing key {key!r}")

        if indent == 4 and in_models and content.startswith("- "):
            pattern = _unquote_yaml_scalar(content[2:], source, line_number)
            if pattern in models:
                raise _yaml_error(
                    source, line_number, f"duplicate frontier model pattern {pattern!r}"
                )
            models.append(pattern)
            continue

        raise _yaml_error(
            source, line_number,
            "unsupported indentation or value; use the documented policy shape",
        )

    if not saw_routing:
        raise PolicyError(f"{source}: missing routing section")
    if not saw_models or not models:
        raise PolicyError(f"{source}: frontier_models must contain at least one pattern")
    if not saw_threshold or threshold is None:
        raise PolicyError(f"{source}: missing frontier_max_token_percent")
    return RoutingPolicy(tuple(models), threshold)


def load_policy(path: str | Path) -> RoutingPolicy:
    """Load and parse a routing policy from disk."""

    policy_path = Path(path)
    try:
        text = policy_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PolicyError(f"cannot read {policy_path}: {exc}") from exc
    return parse_policy(text, str(policy_path))


def check_routing_policy(
    events: Iterable[AICostEvent], policy: RoutingPolicy
) -> PolicyCheck:
    """Compare actual frontier token share with the configured maximum."""

    frontier_tokens = 0
    workhorse_tokens = 0
    for event in events:
        tokens = event.tokens_in + event.tokens_out
        if policy.is_frontier(event.model):
            frontier_tokens += tokens
        else:
            workhorse_tokens += tokens

    total_tokens = frontier_tokens + workhorse_tokens
    frontier_percent = 100.0 * frontier_tokens / total_tokens if total_tokens else 0.0
    return PolicyCheck(
        frontier_tokens=frontier_tokens,
        workhorse_tokens=workhorse_tokens,
        frontier_token_percent=frontier_percent,
        max_frontier_token_percent=policy.frontier_max_token_percent,
        violated=frontier_percent > policy.frontier_max_token_percent,
    )


def _period_key(event: AICostEvent, period: str) -> tuple[date, date, str]:
    try:
        event_day = date.fromisoformat(event.day)
    except ValueError as exc:
        raise ValueError(f"event has invalid normalized day {event.day!r}") from exc

    if period == "daily":
        return event_day, event_day, event.day
    if period == "weekly":
        start = event_day - timedelta(days=event_day.weekday())
        end = start + timedelta(days=6)
        iso_year, iso_week, _ = start.isocalendar()
        label = f"{start.isoformat()} to {end.isoformat()} (ISO week {iso_year}-W{iso_week:02d})"
        return start, end, label
    raise ValueError(f"unknown report period {period!r}; expected 'daily' or 'weekly'")


def _group_events(
    events: Iterable[AICostEvent], period: str
) -> list[tuple[str, list[AICostEvent]]]:
    groups: dict[tuple[date, date, str], list[AICostEvent]] = defaultdict(list)
    for event in events:
        groups[_period_key(event, period)].append(event)
    return [
        (key[2], groups[key])
        for key in sorted(groups)
    ]


def period_policy_checks(
    events: Iterable[AICostEvent], policy: RoutingPolicy, period: str
) -> list[tuple[str, PolicyCheck]]:
    """Return one routing policy check for every report period."""

    return [
        (label, check_routing_policy(group, policy))
        for label, group in _group_events(events, period)
    ]


def _money(value: float) -> str:
    return f"${value:,.6f}"


def _percent(value: float) -> str:
    return f"{value:.2f}%"


def generate_markdown_report(
    events: Iterable[AICostEvent], policy: RoutingPolicy, period: str
) -> str:
    """Generate a daily or weekly AI cost-governance Markdown report."""

    normalized_events = list(events)
    groups = _group_events(normalized_events, period)
    title_period = "Daily" if period == "daily" else "Weekly" if period == "weekly" else None
    if title_period is None:
        raise ValueError(f"unknown report period {period!r}; expected 'daily' or 'weekly'")

    lines = [f"# {title_period} AI Cost Governance Report", ""]
    if not groups:
        lines.extend(["No usage events were found.", ""])
        return "\n".join(lines)

    checks = period_policy_checks(normalized_events, policy, period)
    violation_count = sum(1 for _, check in checks if check.violated)
    lines.extend([
        f"Policy violations: {violation_count} of {len(groups)} periods.",
        "",
    ])

    for label, group in groups:
        total_spend = math.fsum(event.cost_usd for event in group)
        total_tokens = sum(event.tokens_in + event.tokens_out for event in group)
        check = check_routing_policy(group, policy)
        status = "VIOLATION" if check.violated else "PASS"
        comparison = "above" if check.violated else "within"

        lines.extend([
            f"## {label}",
            "",
            f"- Total spend: {_money(total_spend)}",
            f"- Total tokens: {total_tokens:,}",
            (
                f"- Routing policy: {status}. Frontier traffic is "
                f"{_percent(check.frontier_token_percent)}, {comparison} the "
                f"{_percent(check.max_frontier_token_percent)} maximum."
            ),
            "",
            "### Per-model share",
            "",
            "| Model | Spend (USD) | Spend share | Tokens | Token share |",
            "|---|---:|---:|---:|---:|",
        ])

        by_model: dict[str, dict[str, float | int]] = defaultdict(
            lambda: {"spend": 0.0, "tokens": 0}
        )
        for event in group:
            by_model[event.model]["spend"] += event.cost_usd
            by_model[event.model]["tokens"] += event.tokens_in + event.tokens_out

        ordered_models = sorted(
            by_model.items(),
            key=lambda item: (-float(item[1]["spend"]), item[0]),
        )
        for model, values in ordered_models:
            spend = float(values["spend"])
            tokens = int(values["tokens"])
            spend_share = 100.0 * spend / total_spend if total_spend else 0.0
            token_share = 100.0 * tokens / total_tokens if total_tokens else 0.0
            lines.append(
                f"| {model} | {_money(spend)} | {_percent(spend_share)} | "
                f"{tokens:,} | {_percent(token_share)} |"
            )

        frontier_share = check.frontier_token_percent
        workhorse_share = 100.0 - frontier_share if check.total_tokens else 0.0
        lines.extend([
            "",
            "### Frontier vs workhorse routing mix",
            "",
            "| Class | Tokens | Token share |",
            "|---|---:|---:|",
            f"| Frontier | {check.frontier_tokens:,} | {_percent(frontier_share)} |",
            f"| Workhorse | {check.workhorse_tokens:,} | {_percent(workhorse_share)} |",
            "",
        ])

    return "\n".join(lines)


def write_reports(
    events: Iterable[AICostEvent],
    policy: RoutingPolicy,
    daily_path: str | Path,
    weekly_path: str | Path,
) -> None:
    """Write daily and weekly Markdown reports to the requested paths."""

    normalized_events = list(events)
    outputs = (
        (Path(daily_path), generate_markdown_report(normalized_events, policy, "daily")),
        (Path(weekly_path), generate_markdown_report(normalized_events, policy, "weekly")),
    )
    for output_path, content in outputs:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")


def build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m opswatch.cost_governance",
        description="Generate AI cost reports and enforce routing policy",
    )
    parser.add_argument(
        "--anthropic", action="append", default=[], metavar="CSV",
        help="Anthropic Console CSV export; repeat for multiple files",
    )
    parser.add_argument(
        "--openai", action="append", default=[], metavar="CSV",
        help="OpenAI Usage Dashboard CSV export; repeat for multiple files",
    )
    parser.add_argument("--policy", default="policy.yaml", help="routing policy YAML")
    parser.add_argument(
        "--daily-out", default="reports/ai-costs-daily.md",
        help="daily Markdown output path",
    )
    parser.add_argument(
        "--weekly-out", default="reports/ai-costs-weekly.md",
        help="weekly Markdown output path",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_argparser().parse_args(argv)
    if not args.anthropic and not args.openai:
        print("error: provide at least one --anthropic or --openai export", file=sys.stderr)
        return 1

    try:
        events: list[AICostEvent] = []
        for export in args.anthropic:
            events.extend(parse_anthropic_csv(export))
        for export in args.openai:
            events.extend(parse_openai_export(export))
        policy = load_policy(args.policy)
        write_reports(events, policy, args.daily_out, args.weekly_out)
    except (AICostExportError, PolicyError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    violations = [
        (period, label, check)
        for period in ("daily", "weekly")
        for label, check in period_policy_checks(events, policy, period)
        if check.violated
    ]
    print(
        f"wrote {args.daily_out} and {args.weekly_out} from {len(events)} events"
    )
    for period, label, check in violations:
        print(
            f"policy violation ({period}, {label}): frontier tokens "
            f"{check.frontier_token_percent:.2f}% exceed "
            f"{check.max_frontier_token_percent:.2f}%",
            file=sys.stderr,
        )
    return 2 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
