"""The agent's model: OpenRouter completions, each request funded by a reservation
in the spending ledger before it is sent."""

import asyncio
import copy
import json
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
import tiktoken

from benchmark.audit import AuditTrail
from benchmark.budgets import AttemptClock
from benchmark.costs import (
    API_URL,
    CostAccountingError,
    Ledger,
    Prices,
    billed_response,
    byok_route,
    full_charge,
    preflight,
    routing,
)


class ContextLimit(RuntimeError):
    """The next request would not fit the model's context window."""


class ModelAPIError(RuntimeError):
    """The model API failed in a way that ends the attempt."""


class RetryableAPIError(ModelAPIError):
    """A failure worth retrying: HTTP 408, 429 or 5xx."""


def retry_after(value: str | None) -> float | None:
    """The seconds a Retry-After header asks for, given as seconds or as a date.

    None when the header is missing or invalid; a date in the past means 0.
    """
    if value is None:
        return None
    try:
        seconds = float(value)
        if seconds < 0:
            return None
    except ValueError:
        try:
            seconds = (
                parsedate_to_datetime(value) - datetime.now(timezone.utc)
            ).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds) if math.isfinite(seconds) else None


def pre_inference_rejection(response: httpx.Response) -> bool:
    """Whether an error is the provider's shared-pool rejection, sent before inference."""
    if response.status_code != 429 or len(response.content) > 16384:
        return False
    try:
        data = response.json()
        return (
            isinstance(data, dict)
            and not data.get("choices")
            and "usage" not in data
            and isinstance(data.get("error"), dict)
            and data["error"].get("code") in (429, "429")
            and isinstance(data["error"].get("metadata"), dict)
            and data["error"]["metadata"].get("limit_source")
            == "upstream_provider_shared_pool"
        )
    except ValueError:
        return False


def redact_credentials(value: object, api_key: str) -> str:
    """The value as text of at most 2048 characters, with any API keys removed."""
    text = str(value).replace(api_key, "[redacted]") if api_key else str(value)
    text = re.sub(r"\b(?:sk-or-v1-|sk-|tvly-)[\w-]+", "[redacted]", text)
    text = re.sub(r"(?i)Bearer\s+\S+", "Bearer [redacted]", text)
    return text[:2048]


# The fields of an OpenRouter error's metadata worth keeping for diagnosis.
ERROR_METADATA = (
    "provider_name",
    "provider_code",
    "error_type",
    "raw",
    "limit_source",
    "reason",
    "remedy_hint",
)


def api_error(data: object, api_key: str) -> dict:
    """The error fields of a response body, without credentials."""
    error = data.get("error") if isinstance(data, dict) else None
    error = error if isinstance(error, dict) else {}
    metadata = error.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    fields = {"code": error.get("code"), "message": error.get("message")}
    fields |= {key: metadata.get(key) for key in ERROR_METADATA}
    return {
        key: redact_credentials(value, api_key)
        for key, value in fields.items()
        if value is not None
    }


def is_generation_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"gen-[\w-]{1,240}", value))


def retryable(code: object) -> bool:
    """Whether a failed request's status code is worth retrying."""
    code = str(code)
    return code.isdigit() and (code in ("408", "429") or int(code) >= 500)


def response_error(data: object) -> dict | None:
    """A provider failure reported inside a successful HTTP response.

    OpenRouter sends one, such as an upstream timeout (504) after the
    connection opened, at the top level or in the completion's only choice. It
    is a failed request, not a bill.
    """
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    choices = data.get("choices")
    if not isinstance(error, dict) and isinstance(choices, list) and len(choices) == 1:
        error = choices[0].get("error") if isinstance(choices[0], dict) else None
    return error if isinstance(error, dict) else None


def error_details(response: httpx.Response, api_key: str, data=None) -> dict:
    """An error response's diagnostic fields and request IDs, without credentials.

    Pass `data` when the body is already parsed. The generation is left out when
    the headers and the body name different ones, so no other bill is settled.
    """
    if data is None:
        try:
            data = response.json() if len(response.content) <= 16384 else {}
        except ValueError:
            data = {}
    data = data if isinstance(data, dict) else {}
    details: dict = {"api_error": api_error(data, api_key)}
    identifiers = [response.headers.get("X-Generation-Id"), data.get("id")]
    identifiers = [v for v in identifiers if is_generation_id(v)]
    if identifiers and len(set(identifiers)) == 1:
        details["generation_id"] = identifiers[0]
    request_id = response.headers.get("X-Request-Id")
    if request_id:
        details["provider_request_id"] = redact_credentials(request_id, api_key)
    delay = retry_after(response.headers.get("Retry-After"))
    if delay is not None:
        details["retry_after_seconds"] = delay
    return details


def input_tokens(
    messages: list[dict],
    tools: list[dict],
    model: str,
    encoding_name: str | None = None,
) -> int:
    """Estimate a request's input tokens. The history is never trimmed to fit."""
    try:
        encoding = (
            tiktoken.get_encoding(encoding_name)
            if encoding_name is not None
            else tiktoken.encoding_for_model(model.rsplit("/", 1)[-1])
        )
    except (KeyError, ValueError):
        raise CostAccountingError("The model needs a reviewed tokenizer") from None
    text = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False)
    # The per-message overhead is a guess. The provider still rejects a request
    # that is too long, and the spending hold covers the whole context window.
    return len(encoding.encode(text, disallowed_special=())) + 32 * len(messages) + 128


def usage_fields(data: dict) -> dict:
    usage = data.get("usage", {})
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    values = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "cached_tokens": cached,
    }
    if any(type(value) is not int or value < 0 for value in values.values()):
        raise CostAccountingError("Provider token usage is missing or invalid")
    if cached > values["prompt_tokens"]:
        raise CostAccountingError("Cached usage exceeds input usage")
    return values


class OpenRouterModel:
    def __init__(
        self,
        config: dict,
        api_key: str,
        ledger: Ledger,
        run_id: str,
        audit: AuditTrail,
        *,
        transport=None,
    ):
        self.config, self.api_key = copy.deepcopy(config), api_key
        self.ledger, self.run_id, self.audit = ledger, run_id, audit
        self.transport = transport
        self.prices = Prices.from_config(config)
        self.ready = False
        self.usage = dict.fromkeys(
            ("prompt_tokens", "completion_tokens", "cached_tokens"), 0
        )
        # The last request's length, its reply and the provider's token count
        # for both, which measure a history that continues from that reply.
        self.measured: tuple[int, dict, int] | None = None

    def context_tokens(self, messages: list[dict], tools: list[dict]) -> int:
        """The input tokens of a request with these messages.

        A history that continues from the last reply is measured from the
        provider's count, with an estimate only for the messages added since:
        the local tokenizer differs from the model's and overcounts a long
        history. Any other history is estimated whole.
        """
        model = self.config["models"]["agent"]
        encoding = self.config["agent_route"].get("token_encoding")
        if self.measured is not None:
            length, reply, tokens = self.measured
            if len(messages) > length and messages[length] is reply:
                added = messages[length + 1 :]
                return tokens + input_tokens(added, [], model, encoding)
        return input_tokens(messages, tools, model, encoding)

    async def check_route(self) -> None:
        """Check the pinned route, its prices and the key's allowance before any request."""
        self.prices = await asyncio.to_thread(preflight, self.config, self.api_key)
        self.ready = True

    async def reconcile_error(
        self, client: httpx.AsyncClient, entry: dict, clock: AttemptClock
    ) -> None:
        generation_id = entry.get("generation_id")
        remaining = clock.remaining()
        if not generation_id or remaining <= 0:
            return
        entry["billing_status"] = "unconfirmed"
        timeout = min(remaining, self.config["requests"]["preflight_timeout_seconds"])
        try:
            response = await asyncio.wait_for(
                client.get(
                    API_URL + "/generation",
                    params={"id": generation_id},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    timeout=timeout,
                ),
                timeout,
            )
            if not response.is_success or len(response.content) > 16384:
                return
            data = response.json().get("data")
            if (
                not isinstance(data, dict)
                or data.get("id") != generation_id
                or data.get("model") != self.config["agent_route"]["generation_model"]
                or not isinstance(data.get("finish_reason"), str)
                or not data["finish_reason"]
            ):
                return
            charge = full_charge(
                data.get("is_byok"),
                data.get("total_cost"),
                data.get("upstream_inference_cost"),
                byok_route(self.config["agent_route"]),
            )
            if data.get("provider_name") != self.config["agent_route"][
                "provider_name"
            ] and not (data.get("provider_name") is None and charge == 0):
                return
        except (
            httpx.TransportError,
            TimeoutError,
            ValueError,
            AttributeError,
            CostAccountingError,
        ):
            return
        self.ledger.settle(entry["call_id"], charge, generation_id)
        entry.update(
            billing_status="confirmed",
            billed_usd=str(charge),
            billing_record={
                key: data[key]
                for key in (
                    "id",
                    "model",
                    "provider_name",
                    "is_byok",
                    "finish_reason",
                    "total_cost",
                    "upstream_inference_cost",
                )
                if key in data
            },
        )
        self.audit.publish(entry)

    async def generate(
        self,
        messages: list[dict],
        tools: list[dict],
        clock: AttemptClock,
        tool_choice: str | None = None,
    ) -> dict:
        """One completion, with a spending reservation and retries per request."""
        if not self.ready:
            raise CostAccountingError("Model preflight must pass before generation")
        body, estimate, output = self._request(messages, tools)
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        retries = self.config["budgets"]["model_retries"]
        async with httpx.AsyncClient(
            transport=self.transport, trust_env=False, follow_redirects=False
        ) as client:
            for attempt in range(retries + 1):
                remaining = clock.remaining()
                if remaining <= 0:
                    raise TimeoutError("Attempt deadline reached")
                request_id = self.ledger.reserve(
                    self.run_id,
                    "agent",
                    self.config["models"]["agent"],
                    self.prices.reservation(output),
                )
                entry = self.audit.record(
                    "model_request",
                    request_id,
                    status="pending",
                    retry=attempt,
                    estimated_input_tokens=estimate,
                    max_output_tokens=output,
                )
                try:
                    reply = await self._attempt(client, body, entry, clock, remaining)
                    usage = reply["usage"]
                    self.measured = (
                        len(messages),
                        reply["message"],
                        usage["prompt_tokens"] + usage["completion_tokens"],
                    )
                    return reply
                except (httpx.TransportError, TimeoutError) as error:
                    # A dropped connection stays the provider's failure, even
                    # when it arrives as the time runs out.
                    timed_out = isinstance(
                        error, (TimeoutError, httpx.TimeoutException)
                    )
                    expired = timed_out and clock.remaining() <= 0
                    entry.update(
                        status="failed" if expired else "transport_error",
                        error_type=type(error).__name__,
                    )
                    if expired:
                        # The model was still working when the attempt's time ran
                        # out. That is the agent's own ending, so it gets no
                        # retry wait, which review reads as the provider's.
                        raise TimeoutError("Attempt deadline reached") from error
                except RetryableAPIError:
                    pass
                except ModelAPIError:
                    raise
                except BaseException as error:
                    entry.update(status="failed", error_type=type(error).__name__)
                    raise
                finally:
                    # A request that may have been charged keeps its reservation,
                    # even when it failed or was cancelled.
                    self.ledger.uncertain(request_id)
                    self.audit.publish(entry)
                if attempt == retries:
                    raise ModelAPIError("Model API retries exhausted")
                await self._backoff(entry, attempt, clock)
        raise ModelAPIError("Model API did not return a completion")

    def _request(
        self, messages: list[dict], tools: list[dict]
    ) -> tuple[dict, int, int]:
        """The request body, its estimated input and the output that still fits."""
        estimate = self.context_tokens(messages, tools)
        output = min(
            self.config["budgets"]["agent_max_output_tokens"],
            self.prices.context_tokens - estimate,
        )
        if output <= 0 or estimate > self.prices.prompt_limit:
            raise ContextLimit("The next request exceeds the context window")
        body = {
            "model": self.config["models"]["agent"].removeprefix("openrouter/"),
            "messages": messages,
            "tools": tools,
            "temperature": self.config["agent_route"]["temperature"],
            "provider": routing(self.config),
            "reasoning": {"effort": self.config["agent_route"]["reasoning_effort"]},
            self.config["agent_route"]["output_token_parameter"]: output,
        }
        return body, estimate, output

    async def _attempt(
        self,
        client: httpx.AsyncClient,
        body: dict,
        entry: dict,
        clock: AttemptClock,
        remaining: float,
    ) -> dict:
        """Send one request; settle its charge and validate the completion."""
        request_id = entry["call_id"]
        response = await asyncio.wait_for(
            client.post(
                API_URL + "/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=body,
                timeout=remaining,
            ),
            remaining,
        )
        if not response.is_success:
            entry.update(
                status="http_error",
                http_status=response.status_code,
                pre_inference_rejection=pre_inference_rejection(response),
                **error_details(response, self.api_key),
            )
            if entry["pre_inference_rejection"]:
                self.ledger.expect_unbilled(request_id, entry.get("generation_id"))
                entry["billing_status"] = "expected_zero_unconfirmed"
            self.audit.publish(entry)
            await self.reconcile_error(client, entry, clock)
            if (
                entry["pre_inference_rejection"]
                and entry.get("billing_status") != "confirmed"
            ):
                entry["billing_status"] = "expected_zero_unconfirmed"
            entry["retryable"] = retryable(response.status_code)
            raise (RetryableAPIError if entry["retryable"] else ModelAPIError)(
                "Model API request failed"
            )
        try:
            data = response.json()
            error = response_error(data)
        except ValueError:
            # An empty or cut-off body is the provider's failure too.
            data, error = {}, {"code": 502, "message": "Unreadable response body"}
        if error is not None:
            # The headers may name the generation, which settles its bill, and
            # the time to wait.
            entry.update(error_details(response, self.api_key, data))
            entry.update(
                status="body_error", api_error=api_error({"error": error}, self.api_key)
            )
            self.audit.publish(entry)
            await self.reconcile_error(client, entry, clock)
            entry["retryable"] = retryable(error.get("code"))
            raise (RetryableAPIError if entry["retryable"] else ModelAPIError)(
                "Model API request failed"
            )
        entry.update(status="received", response=data)
        route = self.config["agent_route"]
        charge, generation_id = billed_response(
            data, route["provider_name"], byok_route(route)
        )
        self.ledger.settle(request_id, charge, generation_id)
        usage = usage_fields(data)
        for name, value in usage.items():
            self.usage[name] += value
        entry.update(status="settled", billed_usd=str(charge))
        if (
            usage["prompt_tokens"] + usage["completion_tokens"]
            > self.prices.context_tokens
        ):
            raise CostAccountingError(
                "Reported usage exceeds the verified context window"
            )
        if len(data.get("choices", [])) != 1:
            raise ModelAPIError("Expected exactly one completion choice")
        message = data["choices"][0]["message"]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise ModelAPIError("Invalid completion message")
        return {"message": message, "usage": usage, "cost_usd": float(charge)}

    async def _backoff(self, entry: dict, attempt: int, clock: AttemptClock) -> None:
        """Exponential backoff, slower for rate limits, at least any Retry-After.

        The wait stops the attempt's clock while its allowance lasts.
        """
        timings = self.config["requests"]
        # A rate limit can arrive as the status or inside a successful response.
        code = entry.get("http_status") or entry.get("api_error", {}).get("code")
        prefix = "rate_limit_retry" if str(code) == "429" else "retry"
        delay = min(
            timings[f"{prefix}_initial_seconds"] * 2**attempt,
            timings[f"{prefix}_max_seconds"],
        )
        delay = max(delay, entry.get("retry_after_seconds", 0))
        entry["retry_wait_seconds"] = delay
        self.audit.publish(entry)
        clock.exclude(delay)
        if delay >= clock.remaining():
            raise TimeoutError("Attempt deadline reached during retry backoff")
        await asyncio.sleep(delay)
