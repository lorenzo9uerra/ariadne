"""Persistent request reservations and OpenRouter billing checks for paid runs."""

import json
import os
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from uuid import uuid4

import httpx

API_URL = "https://openrouter.ai/api/v1"
MICRODOLLARS = Decimal(1_000_000)


class SpendingLimit(RuntimeError):
    """The configured spending allowance cannot fund another request."""


class AttemptSpendingLimit(SpendingLimit):
    """One attempt's safety ceiling cannot fund another request."""


class CostAccountingError(RuntimeError):
    """Billing or routing cannot be verified; stop before executing agent tools."""


def amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise CostAccountingError("Expected a numeric dollar amount")
    try:
        result = Decimal(str(value))
    except ArithmeticError:
        raise CostAccountingError("Invalid dollar amount") from None
    if not result.is_finite() or result < 0:
        raise CostAccountingError("Dollar amounts must be finite and nonnegative")
    return result


def microdollars(value: object) -> int:
    # Round up to whole microdollars, so rounding never adds room to spend.
    return int((amount(value) * MICRODOLLARS).to_integral_value(ROUND_CEILING))


# The shared spending ledger, relative to the repository root. Keep it between
# runs: it holds every reservation and charge across experiments.
SPEND_LEDGER = Path("logs/spending.sqlite3")

# What each request commits against a limit: its charge once settled, nothing
# for an expected-unbilled rejection, and otherwise its whole reservation.
COMMITTED = (
    "SELECT COALESCE(SUM(COALESCE(billed, CASE WHEN status="
    "'expected_unbilled' THEN 0 ELSE reserved END)), 0) FROM requests"
)


class Ledger:
    """Every paid request's reservation and charge, with any local spending limits.

    A request holds its reservation until the provider's charge settles it. If
    the charge can't be confirmed, for example after a crash, the hold stays. A
    rejection the provider reports before inference is expected to cost nothing
    and holds nothing. Excluding a faulty attempt from the results never removes
    its real spending from the ledger.
    """

    def __init__(
        self,
        path: Path,
        limit_usd: object = None,
        attempt_limit_usd: object | None = None,
    ):
        self.path = path
        if limit_usd is None:
            limit_usd = os.environ.get("ARIADNE_SPENDING_LIMIT_USD")
        self.limit = microdollars(limit_usd) if limit_usd is not None else None
        # A run_id is one attempt, so this limit applies per attempt.
        self.attempt_limit = (
            microdollars(attempt_limit_usd) if attempt_limit_usd is not None else None
        )
        if self.limit is not None and self.limit <= 0:
            raise CostAccountingError("The local spending ceiling must be positive")
        if self.attempt_limit is not None and self.attempt_limit <= 0:
            raise CostAccountingError(
                "The per-attempt spending ceiling must be positive"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS requests ("
                "id TEXT PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL, "
                "model TEXT NOT NULL, reserved INTEGER NOT NULL, billed INTEGER, "
                "status TEXT NOT NULL, generation_id TEXT, "
                "created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def reserve(self, run_id: str, role: str, model: str, dollars: object) -> str:
        reserved = microdollars(dollars)
        if reserved <= 0:
            raise CostAccountingError("A request reservation must be positive")
        request_id = uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            committed = db.execute(COMMITTED).fetchone()[0]
            if self.limit is not None and committed + reserved > self.limit:
                raise SpendingLimit("Local spending allowance exhausted")
            if self.attempt_limit is not None:
                (spent,) = db.execute(
                    COMMITTED + " WHERE run_id=?", (run_id,)
                ).fetchone()
                if spent + reserved > self.attempt_limit:
                    raise AttemptSpendingLimit("Attempt spending ceiling reached")
            db.execute(
                "INSERT INTO requests (id, run_id, role, model, reserved, status) "
                "VALUES (?, ?, ?, ?, ?, 'reserved')",
                (request_id, run_id, role, model, reserved),
            )
        return request_id

    def uncertain(self, request_id: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE requests SET status='uncertain' WHERE id=? AND billed IS NULL "
                "AND status != 'expected_unbilled'",
                (request_id,),
            )

    def expect_unbilled(self, request_id: str, generation_id: str | None) -> None:
        """Stop holding a reviewed rejection without claiming a confirmed charge."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT billed FROM requests WHERE id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise CostAccountingError("Unknown reservation")
            if row[0] is not None:
                return
            db.execute(
                "UPDATE requests SET status='expected_unbilled', generation_id=? WHERE id=?",
                (generation_id, request_id),
            )

    def settle(
        self, request_id: str, dollars: object, generation_id: str | None
    ) -> None:
        billed = microdollars(dollars)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT reserved, billed FROM requests WHERE id=?", (request_id,)
            ).fetchone()
            if row is None or row[1] is not None:
                raise CostAccountingError("Unknown or already settled reservation")
            db.execute(
                "UPDATE requests SET billed=?, status='settled', generation_id=? "
                "WHERE id=?",
                (billed, generation_id, request_id),
            )
        # The charge is recorded first, so an overcharge stays in the ledger
        # when the error below is raised.
        if billed > row[0]:
            raise CostAccountingError("Reported charge exceeded its reservation")

    def totals(self, run_id: str | None = None) -> dict:
        query = (
            "SELECT COALESCE(SUM(billed), 0), "
            "COALESCE(SUM(CASE WHEN billed IS NULL AND status != 'expected_unbilled' "
            "THEN reserved ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN status='expected_unbilled' AND billed IS NULL "
            "THEN 1 ELSE 0 END), 0) "
            "FROM requests"
        )
        with self.connect() as db:
            db.execute("BEGIN")
            billed, held, expected_unbilled = db.execute(
                query + (" WHERE run_id=?" if run_id is not None else ""),
                (run_id,) if run_id is not None else (),
            ).fetchone()
            committed = db.execute(COMMITTED).fetchone()[0]
        return {
            "billed_usd": billed / 1_000_000,
            "held_usd": held / 1_000_000,
            "expected_unbilled_requests": expected_unbilled,
            "remaining_usd": (
                max(0, self.limit - committed) / 1_000_000
                if self.limit is not None
                else None
            ),
        }


def read_json(path: str, api_key: str | None, timeout: int) -> dict:
    """Read only fixed OpenRouter control endpoints, without proxies or redirects."""
    headers = {"Accept-Encoding": "identity"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    raw = bytearray()
    try:
        with httpx.stream(
            "GET",
            API_URL + path,
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_raw(chunk_size=65536):
                if len(raw) + len(chunk) > 1_048_576:
                    raise ValueError("Response size")
                raw.extend(chunk)
        result = json.loads(raw)
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ValueError("Response schema")
        return result["data"]
    except Exception:
        # Credentials and response bodies must not enter a diagnostic.
        raise CostAccountingError("OpenRouter preflight failed") from None


@dataclass(frozen=True)
class Prices:
    input: Decimal
    output: Decimal
    cached_input: Decimal
    context_tokens: int
    cache_write: Decimal = Decimal(0)
    max_prompt_tokens: int | None = None

    @property
    def prompt_limit(self) -> int:
        return self.max_prompt_tokens or self.context_tokens

    @classmethod
    def from_config(cls, config: dict) -> "Prices":
        pricing = config["agent_route"]["pricing"]
        context = pricing["context_tokens"]
        if type(context) is not int or context <= 0:
            raise CostAccountingError("A positive context-token limit is required")
        prompt_limit = pricing.get("max_prompt_tokens")
        if prompt_limit is not None and (
            type(prompt_limit) is not int or not 0 < prompt_limit <= context
        ):
            raise CostAccountingError("Invalid prompt-token limit")
        return cls(
            amount(pricing["input_per_million"]),
            amount(pricing["output_per_million"]),
            amount(pricing["cached_input_per_million"]),
            context,
            amount(pricing.get("cache_write_per_million", 0)),
            prompt_limit,
        )

    def reservation(self, output_tokens: int) -> Decimal:
        # Reserve a whole context window, not a tokenizer estimate: the server
        # rejects longer input. Pricing every input token at the higher of the
        # regular and cached rates, plus any cache-write charge, covers both costs.
        return (
            self.context_tokens
            * (max(self.input, self.cached_input) + self.cache_write)
            + output_tokens * self.output
        ) / MICRODOLLARS


def check_key(data: dict) -> None:
    if "limit" not in data:
        raise CostAccountingError("OpenRouter key allowance is missing")
    if data["limit"] is not None:
        if amount(data["limit"]) <= 0:
            raise SpendingLimit("OpenRouter key allowance exhausted")
        if data.get("limit_remaining") is None:
            raise CostAccountingError("OpenRouter key remaining allowance is missing")
        if amount(data["limit_remaining"]) <= 0:
            raise SpendingLimit("OpenRouter key allowance exhausted")


def find_endpoint(data: dict, provider: str, label: str = "OpenRouter") -> dict:
    """Return the unique pinned endpoint matching provider tag."""
    endpoints = [
        endpoint for endpoint in data["endpoints"] if endpoint["tag"] == provider
    ]
    if len(endpoints) != 1:
        raise CostAccountingError(f"The pinned {label} endpoint is unavailable")
    return endpoints[0]


def check_endpoint(data: dict, config: dict, prices: Prices) -> None:
    route = config["agent_route"]
    endpoint = find_endpoint(data, route["provider"])
    pricing = endpoint["pricing"]
    discount = amount(pricing.get("discount") or 0)
    if discount > 1:
        raise CostAccountingError("Invalid endpoint discount")
    if (
        amount(pricing["prompt"]) * MICRODOLLARS != prices.input
        or amount(pricing["completion"]) * MICRODOLLARS != prices.output
        or amount(pricing.get("input_cache_read") or 0) * MICRODOLLARS
        != prices.cached_input
        or amount(pricing.get("input_cache_write") or 0) * MICRODOLLARS
        != prices.cache_write
        or discount != amount(route["pricing"].get("discount", 0))
        or amount(pricing.get("request") or 0) != 0
        or endpoint["context_length"] != prices.context_tokens
        or endpoint.get("max_prompt_tokens") != prices.max_prompt_tokens
        or "reasoning" not in endpoint["supported_parameters"]
        or endpoint["max_completion_tokens"]
        < config["budgets"]["agent_max_output_tokens"]
        or "tools" not in endpoint["supported_parameters"]
        or "tool_choice" not in endpoint["supported_parameters"]
        or route["output_token_parameter"]
        not in ("max_tokens", "max_completion_tokens")
        or route["output_token_parameter"] not in endpoint["supported_parameters"]
    ):
        raise CostAccountingError(
            "Pinned model pricing or limits changed; review config"
        )


def routing(config: dict) -> dict:
    prices = Prices.from_config(config)
    return {
        "only": [config["agent_route"]["provider"]],
        "allow_fallbacks": False,
        "require_parameters": True,
        "max_price": {
            "prompt": float(prices.input),
            "completion": float(prices.output),
        },
    }


def preflight(config: dict, api_key: str) -> Prices:
    """Check configured pricing, routing and the provider-side key allowance."""
    name = config["models"].get("agent", "")
    if "agent_route" not in config or not name.startswith("openrouter/"):
        raise CostAccountingError("Choose an agent profile with --model")
    if not api_key:
        raise CostAccountingError("OPENROUTER_API_KEY is required")
    prices = Prices.from_config(config)
    byok_route(config["agent_route"])
    timeout = config["requests"]["preflight_timeout_seconds"]
    check_key(read_json("/key", api_key, timeout))
    model_id = name.removeprefix("openrouter/")
    check_endpoint(
        read_json(f"/models/{model_id}/endpoints", None, timeout), config, prices
    )
    return prices


def byok_route(route: dict) -> bool:
    """Whether the route's provider bills the owner's own key (OpenRouter BYOK)."""
    billing = route.get("billing", "openrouter")
    if billing not in ("openrouter", "byok"):
        raise CostAccountingError("Unknown route billing")
    return billing == "byok"


def full_charge(is_byok: object, fee: object, upstream: object, byok: bool) -> Decimal:
    """OpenRouter's fee, plus on a BYOK route the provider's charge to the
    owner's key, which OpenRouter reports but does not bill. A record billed
    the other way, such as OpenRouter falling back to its own capacity, is
    refused."""
    if is_byok is not byok:
        raise CostAccountingError(
            'Billing does not match the route; a route with billing = "byok" in '
            "benchmark/draft.toml needs the provider's key in OpenRouter's BYOK settings"
        )
    return amount(fee) + (amount(upstream) if byok else 0)


def billed_response(
    response: object, provider_name: str, byok: bool = False
) -> tuple[Decimal, str]:
    """Read the request's full charge from the raw HTTP response."""
    if not isinstance(response, dict):
        raise CostAccountingError("Expected one raw model response")
    usage = response.get("usage")
    generation_id = response.get("id")
    if (
        response.get("provider") != provider_name
        or not isinstance(generation_id, str)
        or not generation_id
        or not isinstance(usage, dict)
        or "cost" not in usage
    ):
        raise CostAccountingError("OpenRouter billing or provider identity is missing")
    details = usage.get("cost_details")
    upstream = (
        details.get("upstream_inference_cost") if isinstance(details, dict) else None
    )
    return full_charge(
        usage.get("is_byok"), usage["cost"], upstream, byok
    ), generation_id
