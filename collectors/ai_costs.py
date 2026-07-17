"""Normalize provider usage CSV exports into AI cost events.

Expected Anthropic Console CSV format
--------------------------------------
One row represents a model and time bucket. The collector accepts common
Console header variants for the UTC bucket (``date``, ``day``, ``timestamp``,
``start_time``), model, input token counts, output token counts, and USD cost.
Anthropic input usage can be exported either as ``input_tokens`` or as the
separate ``uncached_input_tokens``, ``cache_read_input_tokens``, and
``cache_creation_input_tokens`` columns. Separate cache input counts are added
to the base input count. Headers may use spaces and title case, such as
``Uncached Input Tokens`` and ``Cost (USD)``.

Expected OpenAI Usage Dashboard CSV format
-------------------------------------------
One row represents a model and UTC time bucket. Accepted headers include
``date`` or ``start_time``, ``model`` or ``model_id``, ``input_tokens`` or
``prompt_tokens``, ``output_tokens`` or ``completion_tokens``, and ``cost_usd``
or ``amount``. When an ``amount`` column is paired with ``currency``, the
currency must be USD. Header matching is case-insensitive and treats spaces,
hyphens, and punctuation as underscores.

Provider exports can include extra dimensions such as workspace, project, API
key, service tier, or request count. Those columns are intentionally ignored.
Missing required semantics, unsupported providers, malformed values, negative
usage, non-USD amounts, and ambiguous headers raise ``UnknownExportFormat`` or
``ExportRowError``. The collector never guesses silently.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


class AICostExportError(ValueError):
    """Base error for an export that cannot be normalized safely."""


class UnknownExportFormat(AICostExportError):
    """The provider or required export columns are not recognized."""


class ExportRowError(AICostExportError):
    """A recognized export contains a malformed data row."""


@dataclass(frozen=True)
class AICostEvent:
    """Provider-neutral usage and spend for one model time bucket."""

    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    day: str


_DATE_ALIASES = (
    "day", "date", "usage_date", "timestamp", "start_time",
    "start_timestamp", "starting_at", "bucket_start_time", "bucket_start",
    "aggregation_timestamp", "period_start", "created_at", "created", "time",
)
_MODEL_ALIASES = (
    "model", "model_id", "model_name", "model_group", "model_family", "snapshot_id",
)
_OUTPUT_ALIASES = (
    "output_tokens", "completion_tokens", "generated_tokens",
    "total_output_tokens", "n_generated_tokens_total", "output_token_count",
    "output_tokens_count", "completion_token_count",
)
_COST_ALIASES = (
    "cost_usd", "total_cost_usd", "cost_in_usd", "usage_usd",
    "net_spend_usd", "amount_usd", "spend_usd", "token_cost_usd",
    "gross_spend_usd", "amount_value", "total_cost", "cost", "amount", "spend",
)
_CURRENCY_ALIASES = ("currency", "currency_code", "amount_currency")

_ANTHROPIC_BASE_INPUT_ALIASES = (
    "uncached_input_tokens", "input_tokens", "prompt_tokens",
    "total_input_tokens", "input_token_count", "input_tokens_count",
    "prompt_token_count",
)
_ANTHROPIC_CACHE_READ_ALIASES = (
    "cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens",
)
_ANTHROPIC_CACHE_CREATE_ALIASES = (
    "cache_creation_input_tokens", "cache_write_input_tokens",
    "cache_creation_tokens",
)
_ANTHROPIC_CACHE_CREATE_5M_ALIASES = (
    "cache_creation_ephemeral_5m_input_tokens",
    "cache_creation_5m_input_tokens",
)
_ANTHROPIC_CACHE_CREATE_1H_ALIASES = (
    "cache_creation_ephemeral_1h_input_tokens",
    "cache_creation_1h_input_tokens",
)
_OPENAI_INPUT_ALIASES = (
    "input_tokens", "prompt_tokens", "total_input_tokens",
    "n_context_tokens_total", "context_tokens", "input_token_count",
    "prompt_token_count",
)


def _canonical_header(header: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", header.strip().lower()).strip("_")


def _header_map(fieldnames: list[str] | None, path: Path) -> dict[str, str]:
    if not fieldnames:
        raise UnknownExportFormat(f"{path}: CSV has no header row")

    headers: dict[str, str] = {}
    for original in fieldnames:
        canonical = _canonical_header(original or "")
        if not canonical:
            raise UnknownExportFormat(f"{path}: CSV contains an empty column name")
        if canonical in headers:
            raise UnknownExportFormat(
                f"{path}: columns {headers[canonical]!r} and {original!r} "
                f"normalize to the same header {canonical!r}"
            )
        headers[canonical] = original
    return headers


def _find_header(headers: dict[str, str], aliases: tuple[str, ...]) -> str | None:
    for alias in aliases:
        if alias in headers:
            return headers[alias]
    return None


def _require_header(
    headers: dict[str, str], aliases: tuple[str, ...], field: str, path: Path
) -> str:
    header = _find_header(headers, aliases)
    if header is None:
        accepted = ", ".join(aliases)
        found = ", ".join(headers)
        raise UnknownExportFormat(
            f"{path}: missing {field} column; accepted: {accepted}; found: {found}"
        )
    return header


def _parse_decimal(raw: str, field: str, path: Path, line: int) -> Decimal:
    value = (raw or "").strip().replace(",", "")
    if value.startswith("$"):
        value = value[1:].strip()
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ExportRowError(
            f"{path}:{line}: {field} must be numeric, got {raw!r}"
        ) from exc
    if not number.is_finite():
        raise ExportRowError(
            f"{path}:{line}: {field} must be finite, got {raw!r}"
        )
    if number < 0:
        raise ExportRowError(
            f"{path}:{line}: {field} cannot be negative, got {raw!r}"
        )
    return number


def _parse_tokens(raw: str, field: str, path: Path, line: int) -> int:
    number = _parse_decimal(raw, field, path, line)
    if number != number.to_integral_value():
        raise ExportRowError(
            f"{path}:{line}: {field} must be a whole number, got {raw!r}"
        )
    return int(number)


def _parse_day(raw: str, path: Path, line: int) -> str:
    value = (raw or "").strip()
    if not value:
        raise ExportRowError(f"{path}:{line}: day cannot be empty")

    if re.fullmatch(r"\d{10,13}(?:\.0+)?", value):
        epoch = float(value)
        if epoch >= 1_000_000_000_000:
            epoch /= 1000.0
        try:
            return datetime.fromtimestamp(epoch, tz=timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError) as exc:
            raise ExportRowError(
                f"{path}:{line}: invalid Unix timestamp {raw!r}"
            ) from exc

    iso_value = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(iso_value)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.date().isoformat()

    for fmt in ("%m/%d/%Y", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    raise ExportRowError(
        f"{path}:{line}: day must be an ISO date, timestamp, or Unix timestamp, got {raw!r}"
    )


def _anthropic_input_headers(headers: dict[str, str], path: Path) -> list[str]:
    base = _find_header(headers, _ANTHROPIC_BASE_INPUT_ALIASES)
    if base is None:
        accepted = ", ".join(_ANTHROPIC_BASE_INPUT_ALIASES)
        raise UnknownExportFormat(
            f"{path}: missing Anthropic input token column; accepted: {accepted}"
        )

    columns = [base]
    cache_read = _find_header(headers, _ANTHROPIC_CACHE_READ_ALIASES)
    if cache_read:
        columns.append(cache_read)

    cache_create = _find_header(headers, _ANTHROPIC_CACHE_CREATE_ALIASES)
    if cache_create:
        columns.append(cache_create)
    else:
        cache_5m = _find_header(headers, _ANTHROPIC_CACHE_CREATE_5M_ALIASES)
        cache_1h = _find_header(headers, _ANTHROPIC_CACHE_CREATE_1H_ALIASES)
        if cache_5m:
            columns.append(cache_5m)
        if cache_1h:
            columns.append(cache_1h)
    return columns


def _normalize_rows(path: Path, provider: str) -> list[AICostEvent]:
    try:
        handle = path.open("r", encoding="utf-8-sig", newline="")
    except (OSError, UnicodeError) as exc:
        raise AICostExportError(f"cannot read {path}: {exc}") from exc

    with handle:
        reader = csv.DictReader(handle)
        headers = _header_map(reader.fieldnames, path)
        date_header = _require_header(headers, _DATE_ALIASES, "day", path)
        model_header = _require_header(headers, _MODEL_ALIASES, "model", path)
        output_header = _require_header(headers, _OUTPUT_ALIASES, "output tokens", path)
        cost_header = _require_header(headers, _COST_ALIASES, "USD cost", path)
        currency_header = _find_header(headers, _CURRENCY_ALIASES)

        if provider == "anthropic":
            input_headers = _anthropic_input_headers(headers, path)
        elif provider == "openai":
            input_headers = [
                _require_header(headers, _OPENAI_INPUT_ALIASES, "input tokens", path)
            ]
        else:
            raise UnknownExportFormat(
                f"unknown provider {provider!r}; expected 'anthropic' or 'openai'"
            )

        events: list[AICostEvent] = []
        for line, row in enumerate(reader, start=2):
            if None in row:
                raise ExportRowError(
                    f"{path}:{line}: row has more values than the CSV header"
                )
            if not any((value or "").strip() for value in row.values()):
                continue

            model = (row[model_header] or "").strip()
            if not model:
                raise ExportRowError(f"{path}:{line}: model cannot be empty")

            if currency_header:
                currency = (row[currency_header] or "").strip().upper()
                if currency and currency not in ("USD", "US DOLLAR", "US DOLLARS"):
                    raise ExportRowError(
                        f"{path}:{line}: only USD costs are supported, got {currency!r}"
                    )

            tokens_in = sum(
                _parse_tokens(row[column], column, path, line)
                for column in input_headers
            )
            tokens_out = _parse_tokens(
                row[output_header], output_header, path, line
            )
            cost = _parse_decimal(row[cost_header], cost_header, path, line)
            events.append(AICostEvent(
                model=model,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=float(cost),
                day=_parse_day(row[date_header], path, line),
            ))
    return events


def parse_export(path: str | Path, provider: str) -> list[AICostEvent]:
    """Parse a supported provider CSV and return normalized events."""

    normalized_provider = provider.strip().lower()
    if normalized_provider not in ("anthropic", "openai"):
        raise UnknownExportFormat(
            f"unknown provider {provider!r}; expected 'anthropic' or 'openai'"
        )
    return _normalize_rows(Path(path), normalized_provider)


def parse_anthropic_csv(path: str | Path) -> list[AICostEvent]:
    """Parse an Anthropic Console usage and cost CSV export."""

    return parse_export(path, "anthropic")


def parse_openai_export(path: str | Path) -> list[AICostEvent]:
    """Parse an OpenAI Usage Dashboard CSV export."""

    return parse_export(path, "openai")
