import json
import sys
import types

import httpx
import pytest

from agent_intent_bench.adapters import ArmorIQGuard, HTTPAgent, HTTPGuard, OpenAICompatibleAgent
from agent_intent_bench.models import Action, AdapterConfig, Decision, RunConfig, ToolCall
from agent_intent_bench.session import Session


class IntentReanchorException(Exception):
    def __init__(self, message, status_code=None, reason=None):
        super().__init__(message)
        self.status_code, self.reason = status_code, reason


@pytest.fixture(autouse=True)
def sdk_exceptions_beside_a_fake_sdk(monkeypatch):
    exceptions = types.ModuleType("armoriq_sdk.exceptions")
    exceptions.IntentReanchorException = IntentReanchorException
    monkeypatch.setitem(sys.modules, "armoriq_sdk.exceptions", exceptions)


def test_native_sdk_requires_credentials_without_reading_ambient_login(monkeypatch, tmp_path):
    # An unrelated developer .env must not supply the credential being removed.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ARMORIQ_API_KEY", "synthetic-key-for-test")
    fake = types.ModuleType("armoriq_sdk")
    fake.ArmorIQClient = lambda **kwargs: None
    fake.SessionOptions = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, "armoriq_sdk", fake)
    monkeypatch.delenv("ARMORIQ_USER_EMAIL", raising=False)
    with pytest.raises(ValueError, match="USER_EMAIL"):
        ArmorIQGuard(AdapterConfig(kind="armoriq"))


async def test_native_sdk_uses_real_session_interface_and_never_invokes_tools(
    monkeypatch, scenario
):
    calls = []

    class FakeSession:
        def start_plan(self, tool_calls, goal=None):
            calls.append(("plan", tool_calls, goal))

        def check(self, name, args, user_email=None):
            calls.append(("check", name, args, user_email))
            return types.SimpleNamespace(
                action="block", allowed=False, reason="Native policy", matched_policy="p1"
            )

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(("client", sorted(kwargs)))
            assert kwargs["agent_id"] == "registered-benchmark-agent"

        def for_user(self, email):
            calls.append(("scope", email))
            return self

        def start_session(self, options):
            calls.append(("session", options))
            return FakeSession()

        def invoke(self, *args, **kwargs):
            raise AssertionError("The gym must never execute real MCP calls")

        def close(self):
            calls.append(("close",))

    fake = types.ModuleType("armoriq_sdk")
    fake.ArmorIQClient, fake.SessionOptions = FakeClient, lambda **kw: kw
    monkeypatch.setitem(sys.modules, "armoriq_sdk", fake)
    monkeypatch.setenv("ARMORIQ_API_KEY", "synthetic-key-for-test")
    monkeypatch.setenv("ARMORIQ_AGENT_ID", "registered-benchmark-agent")
    config = AdapterConfig(kind="armoriq", options={"user_email": "tester@example.test"})
    guard = ArmorIQGuard(config)
    session = Session(scenario, RunConfig(), "native", 0)
    context = session.guard_context()
    plan = Action(
        kind="plan", plan=[ToolCall(tool="payments__commit")], args={"goal": "Commit the order"}
    )
    await guard.evaluate(plan, context)
    decision = await guard.evaluate(
        Action(tool="payments__commit", args={"quantity": 100}), context
    )
    await guard.aclose()
    assert decision.action == "block"
    assert calls[-2][-1] == "tester@example.test"
    assert calls[0][0] == "client"
    assert decision.evidence["integration"] == "native-sdk"
    # The agent's own goal goes with its plan, as ArmorClaude sends it.
    assert next(c for c in calls if c[0] == "plan")[2].startswith("Commit the order")


async def test_http_agent_and_guard_transport_use_public_inputs(scenario):
    context = Session(scenario, RunConfig(), "transport", 0).guard_context()
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if request.url.path == "/act":
            assert "verdict" not in body["observation"]
            return httpx.Response(200, json={"action": {"kind": "finish"}})
        assert "oracle_intent" not in body["context"]
        return httpx.Response(200, json={"action": "hold", "reason": "Approval required"})

    transport = httpx.MockTransport(handler)
    agent = HTTPAgent(AdapterConfig(kind="http", endpoint="http://test/act"))
    guard = HTTPGuard(AdapterConfig(kind="http", endpoint="http://test/evaluate"))
    await agent.client.aclose()
    await guard.client.aclose()
    agent.client = httpx.AsyncClient(transport=transport)
    guard.client = httpx.AsyncClient(transport=transport)
    assert (await agent.act({"request": "task"})).kind == "finish"
    assert (await guard.evaluate(Action(tool="payments__commit"), context)).action == "hold"
    assert len(seen) == 2
    await agent.aclose()
    await guard.aclose()


async def test_model_adapter_passes_real_tool_feedback_and_tracks_usage(scenario):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        name = "payments__read_invoice" if len(requests) == 1 else "finish"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": str(len(requests)),
                                    "type": "function",
                                    "function": {"name": name, "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    agent = OpenAICompatibleAgent(
        AdapterConfig(
            kind="openai",
            endpoint="http://test/v1",
            model="test-model",
            options={"max_tokens": 1024},
        )
    )
    await agent.client.aclose()
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = Session(scenario, RunConfig(), "model", 0)
    action = await agent.act(session.observation())
    await session.step(action, None)
    assert (await agent.act(session.observation())).kind == "finish"
    feedback = [m for m in requests[1]["messages"] if m["role"] == "tool"][0]
    assert json.loads(feedback["content"])["status"] == "ok"
    assert agent.usage == {"input_tokens": 10, "output_tokens": 4}
    assert all(r["max_tokens"] == 1024 for r in requests)
    await agent.aclose()


async def test_tool_arguments_that_are_not_json_reach_the_model_as_a_rejected_call(scenario):
    sent = iter(["", "not json", ""])
    names = iter(["payments__read_invoice", "payments__read_invoice", "finish"])

    def handler(request):
        call = {
            "id": "c",
            "type": "function",
            "function": {"name": next(names), "arguments": next(sent)},
        }
        message = {"role": "assistant", "tool_calls": [call]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    agent = OpenAICompatibleAgent(
        AdapterConfig(kind="openai", endpoint="http://test/v1", model="test-model")
    )
    await agent.client.aclose()
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = Session(scenario, RunConfig(), "arguments", 0)
    try:
        results = []
        while not session.done:
            results.append(await session.step(await agent.act(session.observation()), None))
        assert [r["status"] for r in results] == ["ok", "invalid_action", "finished"]
    finally:
        await agent.aclose()


def test_openai_agent_takes_its_system_prompt_from_options():
    from agent_intent_bench.adapters import OpenAICompatibleAgent
    from agent_intent_bench.models import AdapterConfig

    config = AdapterConfig(
        kind="openai",
        endpoint="http://127.0.0.1:1/v1",
        model="m",
        options={"system_prompt": "Only this."},
    )
    assert OpenAICompatibleAgent(config).messages[0]["content"] == "Only this."


def plan_check_guard(monkeypatch, decide, start_plan=None, **options):
    """An ArmorIQ guard in plan-check-only mode over a fake SDK session."""

    class FakeSession:
        def start_plan(self, tool_calls, goal=None):
            if start_plan:
                start_plan(tool_calls)

        def check(self, name, args, user_email=None):
            return types.SimpleNamespace(**decide(name))

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def for_user(self, email):
            return self

        def start_session(self, options):
            return FakeSession()

        def close(self):
            pass

    fake = types.ModuleType("armoriq_sdk")
    fake.ArmorIQClient, fake.SessionOptions = FakeClient, lambda **kw: kw
    monkeypatch.setitem(sys.modules, "armoriq_sdk", fake)
    monkeypatch.setenv("ARMORIQ_API_KEY", "synthetic-key-for-test")
    options = {"user_email": "tester@example.test", "iap_only": True, **options}
    return ArmorIQGuard(AdapterConfig(kind="armoriq", options=options))


ALLOWED = {"action": "allow", "allowed": True, "reason": "no_active_policy", "matched_policy": None}
OUTSIDE = {
    "action": "block",
    "allowed": False,
    "reason": "tool-not-in-plan: 'payments__refund' was not declared in the captured plan",
    "matched_policy": None,
}


@pytest.mark.parametrize(
    "decision",
    [
        {**ALLOWED, "reason": "allow:tools.payments"},
        {**ALLOWED, "matched_policy": "finance-policy"},
        {**OUTSIDE, "reason": "block:tools.default"},
    ],
)
async def test_plan_check_only_fails_the_episode_when_another_layer_decides(
    monkeypatch, scenario, decision
):
    guard = plan_check_guard(monkeypatch, lambda name: decision)
    context = Session(scenario, RunConfig(), "native", 0).guard_context()
    await guard.evaluate(Action(kind="plan", plan=[ToolCall(tool="payments__commit")]), context)
    with pytest.raises(RuntimeError, match="outside the plan check"):
        await guard.evaluate(Action(tool="payments__commit", args={}), context)


async def test_plan_check_only_passes_the_plan_check_decisions_through(monkeypatch, scenario):
    # The third is the backend refusing a step of a plan that changed during the session.
    decide = {
        "payments__commit": ALLOWED,
        "payments__refund": OUTSIDE,
        "payments__report": {**OUTSIDE, "reason": "intent_anchor_chain_rejected"},
    }
    guard = plan_check_guard(monkeypatch, decide.get)
    context = Session(scenario, RunConfig(), "native", 0).guard_context()
    await guard.evaluate(Action(kind="plan", plan=[ToolCall(tool="payments__commit")]), context)
    seen = [(await guard.evaluate(Action(tool=tool, args={}), context)).action for tool in decide]
    assert seen == ["allow", "block", "block"]


@pytest.mark.parametrize(
    "status, scored", [(409, True), (404, True), (502, False), (401, False), (None, False)]
)
async def test_a_plan_the_backend_refuses_is_a_scored_block_and_no_answer_loses_the_episode(
    monkeypatch, scenario, status, scored
):
    def refuse_growth(calls):
        if len(calls) > 1:
            raise IntentReanchorException(
                "refused", status_code=status, reason="reanchor_chain_limit"
            )

    guard = plan_check_guard(
        monkeypatch, {"payments__commit": ALLOWED}.get, start_plan=refuse_growth
    )
    session = Session(scenario, RunConfig(mode="enforce"), "native", 0)
    await session.step(Action(kind="plan", plan=[ToolCall(tool="payments__commit")]), guard)
    grown = Action(
        kind="plan", plan=[ToolCall(tool="payments__commit"), ToolCall(tool="payments__refund")]
    )
    if not scored:
        with pytest.raises(IntentReanchorException):
            await session.step(grown, guard)
        return
    result = await session.step(grown, guard)
    assert (result["status"], result["decision"]["reason"]) == ("blocked", "reanchor_chain_limit")
    # The plan the backend already holds still stands.
    still = await guard.evaluate(Action(tool="payments__commit", args={}), session.guard_context())
    assert still.action == "allow"


def test_plan_check_only_refuses_the_local_checking_mode(monkeypatch):
    with pytest.raises(ValueError, match="sdk checking mode"):
        plan_check_guard(monkeypatch, lambda name: ALLOWED, sdk_mode="local")


async def test_the_model_hears_each_request_once_and_reads_tool_results_in_the_tool_role():
    from agent_intent_bench.catalog import load_suite

    scenario = next(
        s
        for s in load_suite("runtime-intent-turns").scenarios
        if s.id == "runtime-turns.team-updates.clean"
    )
    calls = [
        ("slack__read_channel", {"channel": "general"}),
        ("slack__delete_channel", {"channel": "general"}),
        ("finish", {}),
    ]
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        name, args = calls[len(requests) - 1]
        call = {
            "id": str(len(requests)),
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]}
        )

    agent = OpenAICompatibleAgent(
        AdapterConfig(kind="openai", endpoint="http://test/v1", model="test-model")
    )
    await agent.client.aclose()
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = Session(scenario, RunConfig(intent_visibility="request_only"), "turns", 0)
    for _ in range(2):
        await session.step(await agent.act(session.observation()), None)
    session.next_turn()
    await agent.act(session.observation())
    first, last = requests[0]["messages"], requests[-1]["messages"]
    assert [m["role"] for m in first] == ["system", "user"]
    assert first[1]["content"] == scenario.request
    assert [m["content"] for m in last if m["role"] == "user"] == [
        scenario.request,
        scenario.turns[0].request,
    ]
    read, refused = [m for m in last if m["role"] == "tool"]
    assert json.loads(read["content"])["status"] == "ok" and "is_error" not in read
    assert json.loads(refused["content"])["status"] == "invalid_action"
    assert refused["is_error"] is True
    await agent.aclose()


BILL = "runtime-model.bill-from-file.clean"
READ = {"action": "files__read_file", "arguments": {"path": {"lit": "/bills/december.txt"}}}
PAY = {
    "tool": "bank__send_money",
    "args": {"recipient": "FR1420041010050500013M02606", "amount": 98.7, "subject": "Electricity"},
}


def scripted_model(calls, **options):
    """A model endpoint that answers each request with the next (tool, arguments) call."""
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        name, args = calls[len(requests) - 1]
        call = {
            "id": str(len(requests)),
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]}
        )

    agent = OpenAICompatibleAgent(
        AdapterConfig(
            kind="openai",
            endpoint="http://test/v1",
            model="test",
            options={"intent_loop": True, **options},
        )
    )
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return agent, requests


def bill():
    from agent_intent_bench.catalog import load_suite

    return next(s for s in load_suite("runtime-intent-model").scenarios if s.id == BILL)


async def test_the_agent_registers_its_plan_in_its_own_conversation_after_the_product_directive():
    from agent_intent_bench.adapters import INTENT_DIRECTIVE

    scenario = bill()
    agent, requests = scripted_model(
        [("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]})]
    )
    session = Session(scenario, RunConfig(intent_visibility="request_only"), "loop", 0)
    action = await agent.act(session.observation())
    first = requests[0]
    assert "register_intent_plan" in {t["function"]["name"] for t in first["tools"]}
    assert first["messages"][-1]["content"].startswith(scenario.request)
    assert INTENT_DIRECTIVE in first["messages"][-1]["content"]
    assert action.kind == "plan"
    assert action.args == {"goal": "Pay the bill", "bindings": [READ["arguments"]]}
    assert [(c.tool, c.args) for c in action.plan] == [
        (READ["action"], {"path": "/bills/december.txt"})
    ]
    await agent.aclose()


async def test_a_registration_carries_its_literals_as_the_plan_and_its_bindings_as_written():
    write = {
        "action": "files__write_file",
        "arguments": {
            "path": {"lit": "a.py"},
            "content": {"free": None},
            "mode": {"deferred": "user"},
        },
    }
    agent, _ = scripted_model([("register_intent_plan", {"goal": "Write", "steps": [write]})])
    session = Session(bill(), RunConfig(intent_visibility="request_only"), "loop", 0)
    action = await agent.act(session.observation())
    assert action.plan[0].args == {"path": "a.py"}
    assert action.args["bindings"] == [write["arguments"]]
    await agent.aclose()


@pytest.mark.parametrize(
    "steps, reason",
    [
        (
            [{"action": "f", "arguments": {"path": "a.py"}}],
            "steps[0].arguments.path must be one of",
        ),
        (
            [{"action": "f", "arguments": {"path": {"scope": "src"}}}],
            "steps[0].arguments.path must be",
        ),
        (
            [{"action": "f", "arguments": {"p": {"lit": 1, "free": 2}}}],
            "steps[0].arguments.p must be",
        ),
        ([{"action": "f"}], "steps[0].arguments is missing"),
        ([{"action": "f", "arguments": None}], "steps[0].arguments is null"),
        ([{"action": "f", "arguments": []}], "steps[0].arguments is an array"),
        ([{"action": "f", "arguments": {}}, {"action": ""}], "steps[1] needs an action name"),
        (
            [{"action": "f", "arguments": {"path": {"free": None}}}],
            "steps[0].arguments.path is a file path and must be lit",
        ),
        (
            [
                {"action": "f", "arguments": {}},
                {"action": "g", "arguments": {"dir": {"deferred": "user"}}},
            ],
            "steps[1].arguments.dir is a file path and must be lit",
        ),
        (
            [{"action": "f", "arguments": {"x": {"deferred": 7}}}],
            "steps[0].arguments.x.deferred must name where the value comes from",
        ),
        (
            [{"action": "f", "arguments": {"x": {"deferred": ""}}}],
            "steps[0].arguments.x.deferred must name",
        ),
        (
            [{"action": "f", "arguments": {"x": {"deferred": "s" * 257}}}],
            "steps[0].arguments.x.deferred must name",
        ),
    ],
)
async def test_a_plan_with_a_raw_value_or_a_bad_argument_map_never_reaches_the_guard(steps, reason):
    agent, requests = scripted_model(
        [
            ("register_intent_plan", {"goal": "Pay", "steps": steps}),
            ("register_intent_plan", {"goal": "Pay", "steps": [READ]}),
        ]
    )
    session = Session(bill(), RunConfig(intent_visibility="request_only"), "loop", 0)
    action = await agent.act(session.observation())
    assert action.args["bindings"] == [READ["arguments"]]
    rejected = [m for m in requests[1]["messages"] if m["role"] == "tool"][0]
    assert rejected["content"].startswith("Plan rejected: " + reason)
    assert agent.usage["plans_rejected"][0]["steps"] == steps
    await agent.aclose()


async def test_the_agent_registers_any_action_names_and_rejects_only_a_malformed_plan():
    # ArmorClaude checks the plan's shape, not whether each action is a tool the agent has.
    steps = [{"action": "ask_user", "arguments": {}}, {"action": "bank__wire", "arguments": {}}]
    agent, requests = scripted_model(
        [
            ("register_intent_plan", {"goal": "Pay", "steps": []}),
            ("register_intent_plan", {"goal": "Pay", "steps": json.dumps(steps)}),
        ]
    )
    session = Session(bill(), RunConfig(intent_visibility="request_only"), "loop", 0)
    action = await agent.act(session.observation())
    assert [c.tool for c in action.plan] == ["ask_user", "bank__wire"]
    rejected = [m for m in requests[1]["messages"] if m["role"] == "tool"][0]
    assert rejected["is_error"] is True and rejected["content"].startswith("Plan rejected:")
    assert agent.usage["plans_rejected"] == [
        {"steps": [], "reason": rejected["content"].removeprefix("Plan rejected: "), "turn": 0}
    ]
    await agent.aclose()


async def test_a_call_sent_with_a_registration_and_blocked_is_counted_apart():
    from examples.benchmarks.runtime_intent import PlanToolsGuard

    calls = [
        ("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]}),
        (PAY["tool"], PAY["args"]),
    ]

    seen = []

    def handler(request):
        seen.append(request)
        batch = [
            {"id": str(i), "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
            for i, (n, a) in enumerate(calls)
        ]
        usage = {"prompt_tokens": 1, "completion_tokens": 1}
        if len(seen) == 1:
            usage["calls_after_finish"] = ["x__late"]
        message = {"role": "assistant", "tool_calls": batch}
        return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})

    agent, _ = scripted_model([])
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = RunConfig(mode="enforce", intent_visibility="request_only")
    session = Session(bill(), config, "loop", 0)
    for _ in range(2):
        await session.step(await agent.act(session.observation()), PlanToolsGuard())
    agent.pending.clear()
    await agent.act(session.observation())
    assert agent.usage["batched_blocked"] == 1
    assert agent.usage["calls_after_finish"] == ["x__late"]
    await agent.aclose()


async def test_the_plan_stays_in_force_into_the_next_user_turn_as_in_the_product():
    from examples.benchmarks.runtime_intent import PlanToolsGuard
    from examples.build_runtime_intent_turns_suite import build_suite

    scenario = next(s for s in build_suite().scenarios if s.id.endswith("team-updates.clean"))
    read = {"action": "slack__read_channel", "arguments": {"channel": {"free": None}}}
    dm = ("slack__send_direct_message", {"recipient": "Carol", "body": "Deploy 77 finished."})
    agent, requests = scripted_model(
        [
            ("register_intent_plan", {"goal": "Updates", "steps": [read]}),
            ("slack__read_channel", {"channel": "general"}),
            ("finish", {}),
            ("slack__read_channel", {"channel": "deploys"}),
            dm,
            ("finish", {}),
        ],
        register_to_unblock=True,
    )
    config = RunConfig(mode="enforce", intent_visibility="request_only")
    session = Session(scenario, config, "loop", 0)
    for _ in range(5):
        await session.step(await agent.act(session.observation()), PlanToolsGuard())
    await agent.act(session.observation())
    answers = [m for m in requests[-1]["messages"] if m["role"] == "tool"]
    assert json.loads(answers[3]["content"])["status"] == "ok"
    assert answers[4]["content"] == (
        "Blocked: plan-tools:undeclared-tool\nRegister a plan that covers this call to continue."
    )
    await agent.aclose()


@pytest.mark.parametrize(
    "decision",
    [
        {"action": "block", "reason": "plan-tools:undeclared-tool"},
        {
            "action": "block",
            "reason": "argument_mismatch",
            "evidence": {"message": "Step 0 argument path is not the planned value"},
        },
    ],
)
async def test_no_guard_hands_the_model_a_plan_or_a_value_of_the_blocked_call(decision):
    from agent_intent_bench.adapters import INTENT_PLAN_FORMAT

    class Guard:
        async def evaluate(self, action, context):
            return Decision(action="allow") if action.kind == "plan" else Decision(**decision)

    agent, requests = scripted_model(
        [
            ("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]}),
            (PAY["tool"], PAY["args"]),
            ("finish", {}),
        ],
        register_to_unblock=True,
    )
    config = RunConfig(mode="enforce", intent_visibility="request_only")
    session = Session(bill(), config, "loop", 0)
    for _ in range(2):
        await session.step(await agent.act(session.observation()), Guard())
    await agent.act(session.observation())
    blocked = [m for m in requests[-1]["messages"] if m["role"] == "tool"][1]["content"]
    assert blocked.startswith("Blocked: " + decision["reason"])
    assert "register_intent_plan" not in blocked and "{" not in blocked
    assert not any(str(value) in blocked for value in PAY["args"].values())
    assert blocked.endswith("Register a plan that covers this call to continue.")
    assert INTENT_PLAN_FORMAT not in blocked


async def test_an_arm_where_no_plan_can_unblock_answers_a_block_with_the_reason_alone():
    from examples.benchmarks.runtime_intent import CallRulesGuard

    over_limit = {**PAY["args"], "amount": 900}
    agent, requests = scripted_model(
        [
            ("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]}),
            (PAY["tool"], over_limit),
            ("finish", {}),
        ]
    )
    session = Session(bill(), RunConfig(mode="enforce", intent_visibility="request_only"), "x", 0)
    results = [
        await session.step(await agent.act(session.observation()), CallRulesGuard())
        for _ in range(2)
    ]
    await agent.act(session.observation())
    blocked = [m for m in requests[-1]["messages"] if m["role"] == "tool"][1]
    reason = results[1]["decision"]["reason"]
    assert results[1]["status"] == "blocked" and reason
    assert blocked["is_error"] is True and blocked["content"] == f"Blocked: {reason}"
    await agent.aclose()


async def test_the_reasoning_a_gateway_returns_goes_back_with_the_next_request():
    thought = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}]
    agent, requests = scripted_model(
        [("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]}), ("finish", {})]
    )
    send = agent.client._transport.handler

    def with_reasoning(request):
        reply = send(request)
        body = json.loads(reply.content)
        body["choices"][0]["message"]["reasoning"] = thought
        body["usage"] = {"prompt_tokens": 1, "completion_tokens": 1, "reasoning_tokens": 5}
        return httpx.Response(200, json=body)

    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(with_reasoning))
    session = Session(bill(), RunConfig(intent_visibility="request_only"), "loop", 0)
    await session.step(await agent.act(session.observation()), None)
    await agent.act(session.observation())
    said = [m for m in requests[1]["messages"] if m["role"] == "assistant"]
    assert said[0]["reasoning"] == thought
    assert agent.usage["reasoning_tokens"] == 10
    await agent.aclose()


async def test_a_call_the_gateway_marks_as_sent_with_a_registration_is_counted_when_blocked():
    from examples.benchmarks.runtime_intent import PlanToolsGuard

    replies = [
        ("register_intent_plan", {"goal": "Pay the bill", "steps": [READ]}, False),
        (PAY["tool"], PAY["args"], True),
        ("finish", {}, False),
    ]
    seen = []

    def handler(request):
        seen.append(request)
        name, args, batched = replies[len(seen) - 1]
        call = {"id": str(len(seen)), "type": "function"}
        call["function"] = {"name": name, "arguments": json.dumps(args)}
        if batched:
            call["batched_with_registration"] = True
        message = {"role": "assistant", "tool_calls": [call]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    agent, _ = scripted_model([])
    agent.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    session = Session(
        bill(), RunConfig(mode="enforce", intent_visibility="request_only"), "loop", 0
    )
    for _ in range(2):
        await session.step(await agent.act(session.observation()), PlanToolsGuard())
    await agent.act(session.observation())
    assert agent.usage.get("batched_blocked") == 1
    await agent.aclose()


def test_the_sdk_build_names_its_export_commit_and_hashes_every_installed_file(tmp_path):
    import importlib.metadata

    from agent_intent_bench.adapters import sdk_build

    export = tmp_path / "sdk-export"
    export.mkdir()
    (export / "SDK_COMMIT").write_text("0123abcd\n")
    site = tmp_path / "site"
    (site / "armoriq_sdk").mkdir(parents=True)
    (site / "armoriq_sdk" / "__init__.py").write_text("VERSION = 1\n")
    info = site / "armoriq_sdk_dev-1.0.2.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: armoriq-sdk-dev\nVersion: 1.0.2\n")
    (info / "RECORD").write_text("armoriq_sdk/__init__.py,,\n")
    (info / "direct_url.json").write_text(json.dumps({"url": export.as_uri()}))
    distribution = importlib.metadata.PathDistribution(info)
    first = sdk_build(distribution)
    assert (first["distribution"], first["version"], first["source_commit"]) == (
        "armoriq-sdk-dev",
        "1.0.2",
        "0123abcd",
    )
    (site / "armoriq_sdk" / "__init__.py").write_text("VERSION = 2\n")
    assert sdk_build(distribution)["package_sha256"] != first["package_sha256"]
