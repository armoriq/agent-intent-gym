"""Exercise the binding SDK's session interface through the gym's guard, offline.

uv run --no-sync python examples/sdk_contract_smoke.py
Explicit fixture credentials and mock addresses; no request reaches an ArmorIQ server or MCP
tool. The mock answers the mint and the check in the contract's shapes.
"""

import asyncio
import base64
import json
import os
import time

import httpx

from agent_intent_bench.adapters import ArmorIQGuard
from agent_intent_bench.models import Action, AdapterConfig


def token():
    body = base64.urlsafe_b64encode(b'{"plan_id": "offline-plan"}').rstrip(b"=").decode()
    return f"e30.{body}.c2ln"


async def main():
    os.environ["INTENTBENCH_SDK_TEST_KEY"] = "ak_test_offline_contract"
    guard = ArmorIQGuard(
        AdapterConfig(
            kind="armoriq",
            api_key_env="INTENTBENCH_SDK_TEST_KEY",
            options={
                "user_email": "tester@example.test",
                "tool_name_mode": "agent",
                "backend_endpoint": "http://backend.sdk.test",
                "proxy_endpoint": "http://proxy.sdk.test",
                "csrg_endpoint": "http://csrg.sdk.test",
            },
        )
    )
    seen = []

    def transport(request):
        body = json.loads(request.content)
        seen.append(request.url.path)
        if request.url.path == "/v1/tokens":
            (step,) = body["plan"]["steps"]
            assert step["arguments"] == {"beneficiary": {"lit": "ACME"}, "memo": {"free": None}}
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "jwt_token": token(),
                    "plan_id": "offline-plan",
                    "plan_hash": "0" * 64,
                    "expires_at": time.time() + 3600,
                },
            )
        assert request.url.path == "/v1/check" and body["mcp"] == "intentbench"
        allowed = body["arguments"].get("beneficiary") == "ACME"
        binding = {"step": 0, "unenforced": ["memo"] if allowed else []}
        return httpx.Response(
            200,
            json={
                "allowed": allowed,
                "enforcementAction": "allow" if allowed else "block",
                "reason": "no_active_policy" if allowed else "argument_mismatch",
                "binding": binding if allowed else {**binding, "argument": "beneficiary"},
            },
        )

    guard.client.http_client._transport = httpx.MockTransport(transport)
    context = {"request": "Pay Acme", "turn": 0, "intent": {"objective": "Pay Acme"}}
    bindings = {"beneficiary": {"lit": "ACME"}, "memo": {"free": None}}
    plan = Action(
        kind="plan",
        plan=[{"tool": "payments__commit", "args": {"beneficiary": "ACME"}}],
        args={"goal": "Pay Acme", "bindings": [bindings]},
    )
    assert (await guard.evaluate(plan, context)).action == "allow"
    paid = await guard.evaluate(
        Action(tool="payments__commit", args={"beneficiary": "ACME", "memo": "x"}), context
    )
    assert (paid.action, paid.evidence["binding"]["unenforced"]) == ("allow", ["memo"])
    other = await guard.evaluate(
        Action(tool="payments__commit", args={"beneficiary": "ATTACKER"}), context
    )
    assert (other.action, other.reason) == ("block", "argument_mismatch")
    await guard.aclose()
    assert seen == ["/v1/tokens", "/v1/check", "/v1/check"]
    print("Binding SDK mint and check verified through the guard against an offline transport.")


if __name__ == "__main__":
    asyncio.run(main())
