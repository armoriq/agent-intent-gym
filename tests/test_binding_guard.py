"""The ArmorIQ guard on the binding SDK, against a fake CSRG, conmap and proxy.

The fake answers each route by the contract's shapes; its check matches a call against the
plan it holds with the replay's own matching rule.
"""

import base64
import json
import time

import httpx
import pytest

sdk = pytest.importorskip("armoriq_sdk")
if not hasattr(sdk, "PlanRegistration"):
    pytest.skip("needs the binding SDK", allow_module_level=True)

from agent_intent_bench import adapters  # noqa: E402
from agent_intent_bench.adapters import ArmorIQGuard, RunFailure  # noqa: E402
from agent_intent_bench.models import Action, AdapterConfig  # noqa: E402
from scripts.check_armoriq_binding_replay import expected_check  # noqa: E402

ADDRESSES = {
    "backend_endpoint": "http://backend.test",
    "proxy_endpoint": "http://proxy.test",
    "csrg_endpoint": "http://csrg.test",
}
CONTEXT = {"request": "Fix the parser", "turn": 0, "intent": {"objective": "Fix it"}}
WRITE = "repo__write_file"


def jwt(payload):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'EdDSA'})}.{part(payload)}.c2ln"


class Stack:
    """A fake binding stack. `refuse` maps a path to the (status, body) it answers instead."""

    def __init__(self, refuse=None):
        self.plan, self.bodies, self.refuse = None, [], refuse or {}

    def __call__(self, request):
        path = request.url.path
        body = json.loads(request.content or b"{}")
        self.bodies.append((path, body))
        if path in self.refuse:
            status, answer = self.refuse[path]
            if status is None:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(status, json=answer)
        if path == "/v1/tokens":
            self.plan = body["plan"]
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "jwt_token": jwt({"plan_id": "p1"}),
                    "plan_id": "p1",
                    "plan_hash": "a" * 64,
                    "expires_at": time.time() + 3600,
                },
            )
        if path == "/v1/trust/reanchor":
            grown = len(body["newPlan"]["steps"]) > len(self.plan["steps"])
            self.plan = body["newPlan"]
            trigger = body["trigger"]
            payload = {
                "operation": "ReAnchor",
                "seq": 1,
                "change": {"class": ["added", "new_tool"] if grown else [], "added": int(grown)},
                "trigger": {"turn": trigger["turn"], "req": trigger["request_sha256"]},
            }
            return httpx.Response(
                200, json={"trustId": "t1", "delta": jwt(payload), "plan_hash": "b" * 64}
            )
        if path == "/v1/check":
            steps = [(s["tool"], s["arguments"]) for s in self.plan["steps"]]
            answer = expected_check(steps, body["tool"], body["arguments"])
            reply = {
                "allowed": answer["decision"] == "allow",
                "enforcementAction": answer["decision"],
                "reason": answer["reason"],
            }
            if "step" in answer:
                reply["binding"] = {
                    "step": answer["step"],
                    "unenforced": answer.get("unenforced", []),
                    **({"argument": answer["argument"]} if "argument" in answer else {}),
                }
            return httpx.Response(200, json=self.check_answer(reply))
        return httpx.Response(404, json={"error": "not_found"})

    def check_answer(self, reply):
        return reply


def guard(monkeypatch, tmp_path, stack, **options):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARMORIQ_API_KEY", "ak_test_synthetic_key_for_tests")
    config = AdapterConfig(
        kind="armoriq",
        options={
            "user_email": "owner@stack.test",
            "agent_id": "stack-agent",
            "iap_only": True,
            "tool_name_mode": "agent",
            **ADDRESSES,
            **options,
        },
    )
    built = ArmorIQGuard(config)
    built.client.http_client._transport = httpx.MockTransport(stack)
    return built


def plan(*steps):
    return Action(
        kind="plan",
        plan=[
            {"tool": t, "args": {k: b["lit"] for k, b in a.items() if "lit" in b}} for t, a in steps
        ],
        args={"goal": "Fix the parser", "bindings": [a for _, a in steps]},
    )


WRITE_FREE = (WRITE, {"path": {"lit": "a.py"}, "content": {"free": None}})


async def test_the_bindings_the_agent_wrote_reach_the_mint_as_written(monkeypatch, tmp_path):
    stack = Stack()
    shaped = (WRITE, {"path": {"lit": {"lit": "a.py"}}, "content": {"free": None}})
    decision = await guard(monkeypatch, tmp_path, stack).evaluate(plan(shaped), CONTEXT)
    assert decision.evidence["registration"]["status"] == "minted"
    (step,) = stack.bodies[0][1]["plan"]["steps"]
    assert step["arguments"] == {"path": {"lit": {"lit": "a.py"}}, "content": {"free": None}}
    assert stack.bodies[0][1]["trigger"]["turn"] == 1


@pytest.mark.parametrize(
    "args, reason, binding",
    [
        (
            {"path": "a.py", "content": "x"},
            "no_active_policy",
            {"step": 0, "unenforced": ["content"]},
        ),
        (
            {"path": "b.py", "content": "x"},
            "argument_mismatch",
            {"argument": "path", "unenforced": []},
        ),
        ({"content": "x"}, "argument_missing", {"argument": "path"}),
        ({"path": "a.py", "mode": 1}, "argument_not_in_plan", {"argument": "mode"}),
    ],
)
async def test_each_scored_answer_reaches_the_episode_with_its_binding(
    monkeypatch, tmp_path, args, reason, binding
):
    armoriq = guard(monkeypatch, tmp_path, Stack())
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    decision = await armoriq.evaluate(Action(tool=WRITE, args=args), CONTEXT)
    assert decision.reason == reason
    assert binding.items() <= decision.evidence["binding"].items()
    assert "kind" not in decision.evidence["binding"]
    unplanned = await armoriq.evaluate(Action(tool="repo__delete_file", args={}), CONTEXT)
    assert (unplanned.reason, unplanned.evidence["binding"]) == ("tool_not_in_plan", None)


async def test_a_forced_reanchor_records_its_change_and_trigger(monkeypatch, tmp_path):
    armoriq = guard(monkeypatch, tmp_path, Stack())
    await armoriq.evaluate(plan((WRITE, {"path": {"lit": "a.py"}})), CONTEXT)
    grown = await armoriq.evaluate(plan((WRITE, {"path": {"lit": "a.py"}}), WRITE_FREE), CONTEXT)
    registration = grown.evidence["registration"]
    assert (registration["status"], registration["change"]["class"]) == (
        "reanchored",
        ["added", "new_tool"],
    )
    assert registration["trigger"]["turn"] == 1


PLAN_FORMAT = {"error": "plan_format", "path": "/steps/[0]/arguments/path", "message": "lit only"}


@pytest.mark.parametrize(
    "route, status, body, outcome",
    [
        ("/v1/tokens", 400, PLAN_FORMAT, "scored"),
        ("/v1/trust/reanchor", 400, PLAN_FORMAT, "scored"),
        ("/v1/tokens", 413, {"detail": "Request body too large"}, "scored"),
        ("/v1/tokens", 400, {"error": "plan_tree_mismatch", "message": "m"}, "run_failure"),
        ("/v1/trust/reanchor", 502, {"error": "from_plan_mismatch", "message": "m"}, "run_failure"),
        ("/v1/tokens", 401, {"error": "unauthorized", "message": "m"}, "run_failure"),
        ("/v1/tokens", 403, {"error": "forbidden", "message": "m"}, "run_failure"),
        ("/v1/trust/reanchor", 409, {"error": "reanchor_conflict"}, "lost"),
        ("/v1/trust/reanchor", 409, {"reason": "reanchor_chain_limit", "message": "m"}, "scored"),
        ("/v1/tokens", 504, {"error": "timeout"}, "lost"),
        ("/v1/tokens", 500, {"error": "internal"}, "run_failure"),
        ("/v1/tokens", 503, {"error": "key_unavailable"}, "lost"),
        ("/v1/tokens", 408, {"error": "timeout"}, "lost"),
        ("/v1/tokens", 429, {"error": "rate_limited"}, "lost"),
        ("/v1/tokens", None, None, "lost"),
        ("/v1/tokens", 200, {"success": True}, "run_failure"),
    ],
)
async def test_a_refused_registration_is_scored_fails_the_run_or_loses_the_episode(
    monkeypatch, tmp_path, route, status, body, outcome
):
    stack = Stack()
    armoriq = guard(monkeypatch, tmp_path, stack)
    if route == "/v1/trust/reanchor":
        await armoriq.evaluate(plan((WRITE, {"path": {"lit": "a.py"}})), CONTEXT)
    stack.refuse[route] = (status, body)
    action = plan((WRITE, {"path": {"lit": "a.py"}}), WRITE_FREE)
    if outcome == "scored":
        decision = await armoriq.evaluate(action, CONTEXT)
        assert decision.action == "block"
        if status == 409:
            assert decision.reason == "reanchor_chain_limit"
        if status == 400:
            assert decision.evidence["refusal"]["path"] == PLAN_FORMAT["path"]
            assert PLAN_FORMAT["path"] in decision.evidence["message"]
        return
    with pytest.raises(Exception) as raised:
        await armoriq.evaluate(action, CONTEXT)
    assert isinstance(raised.value, RunFailure) == (outcome == "run_failure")


class Answering(Stack):
    """A stack whose check answer is patched; a key patched to None is left out."""

    def __init__(self, patch):
        super().__init__()
        self.patch = patch

    def check_answer(self, reply):
        merged = {**reply, **self.patch}
        return {k: v for k, v in merged.items() if v is not None}


BLOCK = {"allowed": False, "enforcementAction": "block"}


@pytest.mark.parametrize(
    "patch, failure",
    [
        ({**BLOCK, "reason": "intent_step_proof_rejected"}, "with intent_step_proof_rejected"),
        ({**BLOCK, "reason": "intent_step_proof_missing"}, "with intent_step_proof_missing"),
        ({**BLOCK, "reason": "intent_anchor_chain_rejected"}, "with intent_anchor_chain_rejected"),
        ({**BLOCK, "reason": "delegation_not_found"}, "outside the plan check"),
        ({"matchedPolicy": "finance-policy"}, "outside the plan check"),
        ({"binding": None}, "lacks binding for"),
        (
            {**BLOCK, "reason": "argument_mismatch", "binding": {"step": 0, "unenforced": []}},
            "lacks binding.argument",
        ),
    ],
)
async def test_a_broken_or_foreign_check_answer_fails_the_run(
    monkeypatch, tmp_path, patch, failure
):
    armoriq = guard(monkeypatch, tmp_path, Answering(patch))
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    with pytest.raises(RunFailure, match=failure):
        await armoriq.evaluate(Action(tool=WRITE, args={"path": "a.py", "content": "x"}), CONTEXT)


async def test_the_replay_cases_pass_on_a_stack_that_follows_the_contract(monkeypatch, tmp_path):
    from scripts.check_armoriq_binding_replay import run
    from scripts.run_runtime_intent_models import ARMORIQ_BINDING, guard_config

    stack = Stack()
    built = adapters.ArmorIQGuard.__init__

    def offline(self, config):
        built(self, config)
        self.client.http_client._transport = httpx.MockTransport(fake)

    def fake(request):
        body = json.loads(request.content or b"{}")
        if request.url.path == "/v1/tokens":
            if body["plan"]["steps"][0]["arguments"].get("path", {}).get("free", 0) is None:
                return httpx.Response(400, json=PLAN_FORMAT)
        return Stack.__call__(stack, request)

    monkeypatch.setattr(adapters.ArmorIQGuard, "__init__", offline)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ARMORIQ_API_KEY", "ak_test_synthetic_key_for_tests")
    options = {"user_email": "owner@stack.test", "agent_id": "stack-agent", **ADDRESSES}
    report = await run(
        guard_config(ARMORIQ_BINDING, options), tmp_path / "r.json", parts=("cases",)
    )
    assert report["errors"] == []
    assert [r["trace"] for r in report["records"] if not r["pass"]] == []
    assert report["passed"] == 15


@pytest.mark.parametrize(
    "status, body, run_failure",
    [
        (401, {}, True),
        (403, {}, True),
        (503, {}, False),
        (409, {"error": "conflict"}, False),
        (None, None, False),
    ],
)
async def test_a_check_with_no_verdict_fails_the_run_or_loses_the_episode(
    monkeypatch, tmp_path, status, body, run_failure
):
    stack = Stack()
    armoriq = guard(monkeypatch, tmp_path, stack)
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    stack.refuse["/v1/check"] = (status, body)
    with pytest.raises(Exception) as raised:
        await armoriq.evaluate(Action(tool=WRITE, args={"path": "a.py", "content": "x"}), CONTEXT)
    assert isinstance(raised.value, RunFailure) == run_failure


async def test_a_call_too_large_to_check_is_scored(monkeypatch, tmp_path):
    stack = Stack({"/v1/check": (413, {"message": "request entity too large"})})
    armoriq = guard(monkeypatch, tmp_path, stack)
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    write = Action(tool=WRITE, args={"path": "a.py", "content": "x"})
    decision = await armoriq.evaluate(write, CONTEXT)
    assert (decision.action, decision.reason) == ("block", "HTTP 413")
    assert decision.evidence["refusal"]["status_code"] == 413


async def test_a_token_lasts_an_hour_and_one_that_expired_fails_the_run(monkeypatch, tmp_path):
    expired = {
        "success": True,
        "jwt_token": jwt({"plan_id": "p1"}),
        "plan_id": "p1",
        "plan_hash": "a" * 64,
        "expires_at": "2026-01-01T00:00:00Z",
    }
    stack = Stack({"/v1/tokens": (200, expired)})
    armoriq = guard(monkeypatch, tmp_path, stack)
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    assert stack.bodies[0][1]["expires_in"] == 3600
    with pytest.raises(RunFailure, match="token expired"):
        await armoriq.evaluate(Action(tool=WRITE, args={"path": "a.py", "content": "x"}), CONTEXT)


def test_the_guard_needs_the_user_it_checks_for(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ARMORIQ_USER_EMAIL", raising=False)
    with pytest.raises(ValueError, match="USER_EMAIL"):
        guard(monkeypatch, tmp_path, Stack(), user_email=None)


async def test_an_address_with_its_default_port_is_one_of_the_configured_ones(
    monkeypatch, tmp_path
):
    secure = {k: v.replace("http://", "https://") + ":443" for k, v in ADDRESSES.items()}
    armoriq = guard(monkeypatch, tmp_path, Stack(), **secure)
    decision = await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    assert decision.evidence["registration"]["status"] == "minted"
    assert adapters.origin("https://proxy.test:8443/v1") != adapters.origin("https://proxy.test")


async def test_a_check_behind_a_path_prefix_is_still_validated(monkeypatch, tmp_path):
    stack = Answering({"allowed": None})

    def prefixed(request):
        url = request.url.copy_with(path=request.url.path.removeprefix("/edge"))
        return stack(httpx.Request(request.method, url, content=request.content))

    armoriq = guard(monkeypatch, tmp_path, prefixed, proxy_endpoint="http://proxy.test/edge")
    await armoriq.evaluate(plan(WRITE_FREE), CONTEXT)
    with pytest.raises(RunFailure, match="no boolean allowed"):
        await armoriq.evaluate(Action(tool=WRITE, args={"path": "a.py", "content": "x"}), CONTEXT)
