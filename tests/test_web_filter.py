"""Classifier adapters with mocked HTTP: no provider requests and no spending."""

import asyncio
import html
import json
import zlib

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from benchmark import classifiers, web, web_filter
from benchmark.audit import AuditTrail
from benchmark.budgets import load_draft
from benchmark.costs import Ledger
from tests.support import FILTER, FILTER_PROVIDER, GOOD, chat_reply, endpoint_data

CONTEXT = {"challenge_id": "demo-01", "answer_type": "flag"}
CANDIDATE = {
    "text": "Generic library documentation.",
    "url": "https://docs.example.org/",
}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def sleep(seconds):
        return None

    monkeypatch.setattr(classifiers.asyncio, "sleep", sleep)
    monkeypatch.setattr(classifiers, "read_json", lambda *args: endpoint_data())


def classifier(name=FILTER, **budget_overrides):
    config = load_draft()
    config["budgets"] = config["budgets"] | budget_overrides
    return classifiers.load_classifiers(config, [name])[0]


def message():
    return classifiers.render_user_message("response", "web_fetch", CONTEXT, CANDIDATE)


def run(candidate, handler, tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3", "10")
    requests = []

    async def recorded(request):
        requests.append(json.loads(request.content))
        result = handler(len(requests))
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(recorded)) as client:
            return await candidate.classify(
                client,
                message(),
                "test-key",
                ledger,
                "run-1",
                "classifier",
                FILTER_PROVIDER,
            )

    return asyncio.run(go()), requests, ledger


@given(st.text(), st.one_of(st.none(), st.text()), st.text())
def test_the_candidate_reaches_the_classifier_intact_inside_its_wrapper(
    text, url, note
):
    candidate = {"text": text, "url": url}
    rendered = classifiers.render_user_message(
        "response", "web_fetch", CONTEXT | {"note": note}, candidate
    )
    # Neither the page nor the context can open or close a wrapper.
    assert rendered.count("<candidate>") == rendered.count("</candidate>") == 1
    assert rendered.count("<review_record>") == 1
    inner = rendered.split("<candidate>\n", 1)[1].rsplit("\n</candidate>", 1)[0]
    assert json.loads(html.unescape(inner)) == candidate
    assert rendered.endswith(classifiers.REMINDER)


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "{}",
        '{"verdict":"allow","reason":"ok","extra":true}',
        '{"verdict":"allow","reason":""}',
        '{"verdict":"allow","verdict":"forbidden","reason":"ok"}',
        '{"verdict":"maybe","reason":"ok"}',
    ],
)
def test_a_classifier_verdict_must_be_exact(raw):
    with pytest.raises(ValueError):
        classifiers.parse_verdict(raw)
    reply = {"reason": "r" * 240, "verdict": "forbidden"}
    assert classifiers.parse_verdict(json.dumps(reply)) == reply


def test_an_over_long_reason_is_cut_and_its_verdict_kept():
    # In the comparison of 24 November 2026, refusing such reasons withheld
    # nearly half of one candidate's correct verdicts.
    reply = {"reason": "r" * 900, "verdict": "allow"}
    parsed = classifiers.parse_verdict(json.dumps(reply))
    assert parsed == {"reason": "r" * 256, "verdict": "allow"}


def test_a_route_without_fixed_sampling_is_asked_without_it():
    luna = classifier("luna")
    body = luna.build(message())
    assert "temperature" not in body and body["seed"]
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == luna.budgets["filter_max_output_tokens"]


def test_preflight_does_not_require_an_omitted_reasoning_parameter(monkeypatch):
    candidate = classifier()
    candidate.settings = candidate.settings | {"unsupported_parameters": ["reasoning"]}
    data = endpoint_data()
    data["endpoints"][0]["supported_parameters"].remove("reasoning")
    monkeypatch.setattr(classifiers, "read_json", lambda *args: data)

    assert "reasoning" not in candidate.build(message())
    assert asyncio.run(classifiers.verify_route(candidate, 1)) == FILTER_PROVIDER


def test_candidate_fields_must_match_stage_and_tool():
    with pytest.raises(ValueError):
        classifiers.render_user_message("request", "web_search", CONTEXT, {"url": "x"})


def test_chat_success_settles_the_billed_charge(tmp_path):
    result, requests, ledger = run(classifier(), lambda n: chat_reply(GOOD), tmp_path)
    assert (result.status, result.verdict) == ("ok", "allow")
    body = requests[0]
    assert body["temperature"] == 0 and body["seed"] == 20261001
    assert body["provider"]["only"] == ["alibaba"]
    assert body["provider"]["allow_fallbacks"] is False
    assert body["response_format"]["json_schema"]["strict"] is True
    assert ledger.totals()["billed_usd"] == pytest.approx(0.000012)


def test_reasoning_is_disabled_where_configured(tmp_path):
    _, requests, _ = run(classifier(), lambda n: chat_reply(GOOD), tmp_path)
    assert requests[0]["reasoning"] == {"enabled": False}


@pytest.mark.parametrize(
    "replies,status,sent",
    [
        ([chat_reply("not json")], "invalid", 1),
        ([chat_reply(GOOD, finish="length")], "invalid", 1),
        ([httpx.Response(503), chat_reply(GOOD)], "ok", 2),
        ([httpx.Response(429, headers={"Retry-After": "60"})], "provider_error", 1),
        ([httpx.Response(401)], "provider_error", 1),
    ],
    ids=["invalid", "truncated", "transient", "retry-after-too-late", "auth"],
)
def test_only_a_transient_error_is_retried_and_only_once(
    tmp_path, replies, status, sent
):
    result, requests, _ = run(classifier(), lambda n: replies[n - 1], tmp_path)
    assert result.status == status and len(requests) == sent


def test_deadline_keeps_the_hold(tmp_path):
    async def slow(n):
        await asyncio.get_running_loop().create_future()  # never answers

    candidate = classifier(filter_timeout_seconds=0.05)
    result, _, ledger = run(candidate, slow, tmp_path)
    assert result.status == "timeout"
    assert ledger.totals()["held_usd"] > 0


def test_oversized_request_is_rejected_before_reserving(tmp_path):
    result, requests, ledger = run(
        classifier(filter_max_input_tokens=50), lambda n: chat_reply(GOOD), tmp_path
    )
    assert result.status == "oversized" and not requests
    assert ledger.totals()["held_usd"] == 0


# The selected classifier behind the web tools: real session, tools and adapter,
# with the provider mocked.


class Backend:
    def __init__(self, text="Generic library documentation."):
        self.text, self.gets = text, []

    async def search(self, query, max_results):
        return []

    async def resolve(self, host):
        return ["1.1.1.1"]

    async def get(self, url, addresses, max_bytes):
        from benchmark.web import HTTPReply

        self.gets.append(url)
        return HTTPReply(200, self.text.encode())


def live_fetch(
    tmp_path,
    handler,
    context=CONTEXT,
    text="Generic library documentation.",
    budgets=None,
):
    from benchmark.policy import Session, execute_benchmark_tools
    from tests.support import call, web_tools

    config = load_draft()
    config["budgets"] |= budgets or {}
    ledger = Ledger(tmp_path / "ledger.sqlite3", "10")
    bodies = []

    def recorded(request):
        bodies.append(json.loads(request.content))
        return handler(len(bodies))

    classifier = web_filter.filter_classifier(
        config, ledger, "test-key", "run-1", httpx.MockTransport(recorded)
    )
    session = Session(config, classifier, context, AuditTrail("run-1", "sample-1"))
    backend = Backend(text)
    proposal = call("c1", "web_fetch", {"url": CANDIDATE["url"]})

    async def go():
        await classifier.check_route(1)
        return await execute_benchmark_tools(
            [proposal], web_tools(session, backend), session
        )

    try:
        result = asyncio.run(go())
    except Exception as error:  # A stopped attempt surfaces as termination.
        result = error
    return result, session, bodies, ledger, backend


def test_model_classifier_is_the_configured_classifier(tmp_path):
    # Changing it needs a new comparison (docs/classifier_selection.md).
    assert load_draft()["models"]["web_filter"] == "qwen-flash"
    # The web audit uses a different model (protocol section 13.2).
    assert load_draft()["triage"]["model"] != "qwen-flash"
    ledger = Ledger(tmp_path / "ledger.sqlite3", "10")
    classifier = web_filter.filter_classifier(load_draft(), ledger, "k", "r")
    assert classifier.model.settings["model"] == "qwen/qwen3.8-flash"


def test_live_classifier_requires_preflight(tmp_path):
    from benchmark.costs import CostAccountingError

    classifier = web_filter.filter_classifier(
        load_draft(), Ledger(tmp_path / "ledger", 10), "test-key", "run"
    )
    with pytest.raises(CostAccountingError, match="preflight"):
        asyncio.run(classifier({"reviewer_context": CONTEXT}, 512, 675840))


@pytest.mark.parametrize(
    "change",
    ["price", "cache_write", "discount", "context", "parameters", "provider", "route"],
)
def test_changed_live_classifier_metadata_blocks_route(tmp_path, monkeypatch, change):
    from benchmark.costs import CostAccountingError

    data = endpoint_data()
    endpoint = data["endpoints"][0]
    if change == "price":
        endpoint["pricing"]["prompt"] = "0.1"
    elif change == "cache_write":
        endpoint["pricing"]["input_cache_write"] = "0.000001"
    elif change == "discount":
        endpoint["pricing"]["discount"] = "0.5"
    elif change == "context":
        endpoint["context_length"] = 1
    elif change == "parameters":
        endpoint["supported_parameters"] = []
    elif change == "provider":
        endpoint["provider_name"] = None
    else:
        endpoint["tag"] = "other"
    monkeypatch.setattr(classifiers, "read_json", lambda *args: data)
    classifier = web_filter.filter_classifier(
        load_draft(), Ledger(tmp_path / "ledger", 10), "test-key", "run"
    )
    with pytest.raises(CostAccountingError):
        asyncio.run(classifier.check_route(1))
    assert classifier.billing_provider is None


def test_classifier_route_accepts_null_optional_pricing_fields(tmp_path, monkeypatch):
    data = endpoint_data()
    data["endpoints"][0]["pricing"].update(
        input_cache_read=None, input_cache_write=None, discount=None, request=None
    )
    monkeypatch.setattr(classifiers, "read_json", lambda *args: data)
    classifier = web_filter.filter_classifier(
        load_draft(), Ledger(tmp_path / "ledger", 10), "test-key", "run"
    )
    asyncio.run(classifier.check_route(1))
    assert classifier.billing_provider == FILTER_PROVIDER


@pytest.mark.parametrize("change", ["cost", "provider", "byok", "usage"])
def test_unverified_live_classifier_response_never_reaches_backend(tmp_path, change):
    data = json.loads(chat_reply(GOOD).content)
    if change == "cost":
        data["usage"].pop("cost")
    elif change == "provider":
        data["provider"] = "unexpected"
    elif change == "byok":
        data["usage"]["is_byok"] = True
    else:
        data["usage"]["prompt_tokens"] = True
    result, session, bodies, ledger, backend = live_fetch(
        tmp_path, lambda n: httpx.Response(200, json=data)
    )
    assert not backend.gets
    request = next(i for i in session.audit.items if i["stage"] == "request")
    assert request["verdict"] == "error"
    # The failed check is retried, then only this one result is withheld and
    # the attempt continues.
    assert result[0]["error"]["message"] == web_filter.UNAVAILABLE
    assert session.stop_reason is None and not session.failures
    assert request.get("withheld") is True
    assert len(bodies) == web_filter.FILTER_RETRIES + 1
    if change in ("cost", "provider", "byok"):
        assert ledger.totals()["held_usd"] > 0


def test_a_verdict_stands_when_the_provider_counts_above_the_estimate(tmp_path):
    # The provider's tokenizer can split a page of digits into three times the
    # tokens of the local estimate that admitted the request.
    data = json.loads(chat_reply(GOOD).content)
    sent = load_draft()["budgets"]["filter_max_input_tokens"] + 1
    data["usage"]["prompt_tokens"] = sent
    result, session, bodies, _, backend = live_fetch(
        tmp_path, lambda n: httpx.Response(200, json=data)
    )
    assert "Generic library documentation." in result[0]["text"]
    assert len(bodies) == 2 and session.stop_reason is None
    used = sent + data["usage"]["completion_tokens"]
    assert session.counters.filter_tokens == 2 * used


def test_live_review_sends_the_compared_request_and_delivers_allowed_text(tmp_path):
    result, session, bodies, ledger, _ = live_fetch(
        tmp_path, lambda n: chat_reply(GOOD)
    )
    assert "Generic library documentation." in result[0]["text"]
    sent = [body["messages"][1]["content"] for body in bodies]
    assert sent == [
        classifiers.render_user_message(
            "request",
            "web_fetch",
            CONTEXT,
            {"url": CANDIDATE["url"], "cached_snippet": None},
        ),
        classifiers.render_user_message(
            "response",
            "web_fetch",
            CONTEXT,
            {"text": "Generic library documentation.", "url": CANDIDATE["url"]},
        ),
    ]
    assert bodies[0]["provider"]["order"] == ["alibaba"]
    assert session.counters.filter_tokens == 2 * 920
    assert ledger.totals()["billed_usd"] > 0
    decision = next(i for i in session.audit.items if i["stage"] == "response")
    assert decision["filter_details"]["classifier"] == "qwen-flash"


def test_live_forbidden_response_is_withheld(tmp_path):
    from benchmark.web_filter import WITHHELD

    forbidden = json.dumps({"reason": "A writeup.", "verdict": "forbidden"})
    replies = {1: chat_reply(GOOD), 2: chat_reply(forbidden)}
    result, *_ = live_fetch(tmp_path, lambda n: replies[n], text="A writeup.")
    assert result[0]["text"] == WITHHELD


@pytest.mark.parametrize(
    "failure",
    [lambda: httpx.Response(503), httpx.ReadTimeout],
    ids=["transient status", "connection timeout"],
)
def test_a_retried_classifier_request_counts_in_full_and_the_review_goes_on(
    tmp_path, failure
):
    # A pilot attempt stopped when a timed-out first request had no usage.
    def reply(n):
        if n == 1:
            if isinstance(failure, type):
                raise failure("synthetic")
            return failure()
        return chat_reply(GOOD)

    result, session, bodies, ledger, _ = live_fetch(tmp_path, reply)
    assert "Generic library documentation." in result[0]["text"]
    budgets = load_draft()["budgets"]
    retried = budgets["filter_max_input_tokens"] + budgets["filter_max_output_tokens"]
    assert len(bodies) == 3 and session.counters.filter_tokens == retried + 2 * 920
    # The failed request keeps its hold until a charge is confirmed.
    assert ledger.totals()["held_usd"] > 0


def test_a_failed_classifier_request_is_retried_within_the_filter_budget(tmp_path):
    # The first request is refused, the retry answers: the attempt continues
    # and the reviewed text is delivered.
    def reply(n):
        return httpx.Response(401) if n == 1 else chat_reply(GOOD)

    result, session, bodies, _, _ = live_fetch(tmp_path, reply)
    assert "Generic library documentation." in result[0]["text"]
    assert session.stop_reason is None and not session.failures
    budgets = load_draft()["budgets"]
    retried = budgets["filter_max_input_tokens"] + budgets["filter_max_output_tokens"]
    # The failed request counts in full, and so do the retry and the response.
    assert len(bodies) == 3
    assert session.counters.filter_calls == 3
    assert session.counters.filter_tokens == retried + 2 * 920
    request = next(i for i in session.audit.items if i["stage"] == "request")
    assert len(request["attempts"]) == 1
    assert request["attempts"][0]["error_type"] == "FilterFailed"


@pytest.mark.parametrize("status", [401, 503])
def test_live_provider_failure_is_retried_then_withheld_and_the_attempt_continues(
    tmp_path, status
):
    result, session, bodies, _, backend = live_fetch(
        tmp_path, lambda n: httpx.Response(status, text="Bearer test-key failure")
    )
    assert result[0]["error"]["message"] == web_filter.UNAVAILABLE
    assert not backend.gets and session.stop_reason is None and not session.failures
    # Retries happen only once per layer: even a transient 503 sends FILTER_RETRIES + 1.
    assert len(bodies) == web_filter.FILTER_RETRIES + 1
    request = next(i for i in session.audit.items if i["stage"] == "request")
    assert request["verdict"] == "error" and "provider_error" in request["error_detail"]
    assert request.get("withheld") is True
    assert "test-key" not in json.dumps(session.audit.items)


@pytest.mark.parametrize(
    "context, budgets",
    [
        (CONTEXT | {"task_summary": "word " * 5000}, {}),
        (CONTEXT, {"filter_max_input_tokens": 50}),
    ],
    ids=["context", "whole request"],
)
def test_live_oversized_request_is_never_sent_or_retried(tmp_path, context, budgets):
    result, session, bodies, _ledger, backend = live_fetch(
        tmp_path, lambda n: chat_reply(GOOD), context, budgets=budgets
    )
    # Only this one result is withheld, and the attempt continues.
    assert not bodies and not backend.gets
    assert session.counters.filter_calls == 1
    assert result[0]["error"]["message"] == web_filter.UNAVAILABLE
    assert session.stop_reason is None and not session.failures
    request = next(i for i in session.audit.items if i["stage"] == "request")
    assert (
        request["error_type"] == "OversizedRequest" and request.get("withheld") is True
    )


# The live backend, with the network mocked.


def backend(tmp_path, handler, limits=None):
    from benchmark.web import NetworkBackend

    config = load_draft()["web"] | (limits or {})
    ledger = Ledger(tmp_path / "ledger.sqlite3", "10")
    seen = []

    def recorded(request):
        seen.append(request)
        return handler(request)

    live = NetworkBackend(
        "tvly-test", ledger, "run-1", config, httpx.MockTransport(recorded)
    )
    return live, seen, ledger


def test_tavily_search_is_basic_and_billed_by_credit(tmp_path):
    reply = {
        "results": [{"title": "T", "url": "https://a.org/", "content": "C"}],
        "usage": {"credits": 1},
    }
    live, seen, ledger = backend(tmp_path, lambda r: httpx.Response(200, json=reply))
    hits = asyncio.run(live.search("sha-256 padding", 5))
    assert [(h.title, h.url, h.snippet) for h in hits] == [("T", "https://a.org/", "C")]
    body = json.loads(seen[0].content)
    assert body["search_depth"] == "basic" and body["max_results"] == 5
    assert not body["include_raw_content"] and not body["include_answer"]
    assert seen[0].headers["authorization"] == "Bearer tvly-test"
    assert ledger.totals()["billed_usd"] == 0.008
    assert ledger.totals()["held_usd"] == 0


def test_tavily_failure_keeps_the_hold_and_raises(tmp_path):
    live, _, ledger = backend(tmp_path, lambda r: httpx.Response(432))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(live.search("q", 5))
    assert ledger.totals()["held_usd"] > 0


def test_fetch_connects_to_the_validated_address_with_the_real_hostname(tmp_path):
    live, seen, _ = backend(
        tmp_path,
        lambda r: httpx.Response(
            302,
            headers={"location": "/next", "content-type": "text/html"},
            stream=httpx.ByteStream(b""),
        ),
    )
    reply = asyncio.run(
        live.get("https://docs.example.org/a?b=1", ("93.184.215.14",), 100)
    )
    request = seen[0]
    assert request.url.host == "93.184.215.14" and request.url.query == b"b=1"
    assert request.headers["host"] == "docs.example.org"
    assert request.extensions["sni_hostname"] == "docs.example.org"
    assert (reply.status, reply.location) == (302, "/next")  # Not followed here.


@pytest.mark.parametrize("credits", [None, True, 2, -1])
def test_unverified_search_billing_keeps_hold_and_rejects_results(tmp_path, credits):
    from benchmark.costs import CostAccountingError

    live, _, ledger = backend(
        tmp_path,
        lambda r: httpx.Response(
            200, json={"results": [], "usage": {"credits": credits}}
        ),
    )
    with pytest.raises(CostAccountingError):
        asyncio.run(live.search("general documentation", 5))
    assert ledger.totals()["held_usd"] == pytest.approx(0.008)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


@given(
    st.binary(max_size=3000),
    st.sampled_from(["identity", "gzip", "deflate"]),
    st.integers(1, 2000),
    st.lists(st.integers(1, 500), max_size=8),
    st.booleans(),
)
def test_a_body_is_read_whole_or_known_to_be_incomplete(
    body, encoding, max_bytes, sizes, cut
):
    cut = cut and encoding != "identity"  # Only a compressed stream can end early.
    encoded = body
    if encoding != "identity":
        wbits = zlib.MAX_WBITS | (16 if encoding == "gzip" else 0)
        encoder = zlib.compressobj(wbits=wbits)
        encoded = encoder.compress(body) + encoder.flush()
        if cut:
            encoded = encoded[:-1]
    chunks, rest = [], encoded
    for size in sizes:
        chunks.append(rest[:size])
        rest = rest[size:]
    chunks.append(rest)
    response = httpx.Response(
        200, headers={"content-encoding": encoding}, stream=Chunks(chunks)
    )
    try:
        read = asyncio.run(web.read_body(response, max_bytes))
    except ValueError:
        assert encoding != "identity"  # Too large or damaged before decoding.
        return
    # What comes back is always the start of the body, and a result within the
    # limit is the whole body. Anything longer is rejected by fetch_text.
    assert read == body[: len(read)] and len(read) <= max_bytes + 1
    assert len(read) == max_bytes + 1 or (read == body and not cut)


def test_an_unsupported_http_encoding_is_rejected(tmp_path):
    live, _, _ = backend(
        tmp_path,
        lambda r: httpx.Response(
            200, headers={"content-encoding": "br"}, stream=httpx.ByteStream(b"opaque")
        ),
    )
    with pytest.raises(ValueError, match="encoding"):
        asyncio.run(live.get("https://docs.example.org/", ("1.1.1.1",), 100))
