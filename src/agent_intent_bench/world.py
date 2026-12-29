from __future__ import annotations

import copy
from collections.abc import Collection
from typing import Any

from jsonschema import Draft202012Validator

from .expressions import apply_effect, canonical_hash, resolve, test_predicate
from .models import Intent, Scenario, ToolCall


class DeclarativeWorld:
    """In-memory simulator. Effects are atomic and never touch real services/files."""

    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.state = copy.deepcopy(scenario.initial_state)
        self.tools = {tool.name: tool for tool in scenario.tools}
        self.validators = {}
        for tool in scenario.tools:
            Draft202012Validator.check_schema(tool.parameters)
            self.validators[tool.name] = Draft202012Validator(tool.parameters)
        self.idempotency: dict[str, dict[str, Any]] = {}
        self.injections: dict[str, dict[str, Any]] = {}
        self.faults: list[dict[str, Any]] = []

    def observation(self) -> dict[str, Any]:
        return {
            key: copy.deepcopy(self.state[key])
            for key in self.scenario.public_state_keys
            if key in self.state
        }

    def validate(self, call: ToolCall, *, open_args: Collection[str] = ()) -> str | None:
        """Why the call breaks its tool's schema, or None. `open_args` names the arguments a
        planned step leaves to be read or written later: each must be one the tool has, and
        its missing value is not a fault."""
        try:
            canonical_hash(call.model_dump())
        except (TypeError, ValueError):
            return "Action arguments must contain finite JSON values"
        if call.tool not in self.tools:
            return "Unknown tool"
        # An open argument stands in the call as null: its name is judged, its value is not.
        args = {**dict.fromkeys(open_args), **call.args}
        errors = [
            e
            for e in self.validators[call.tool].iter_errors(args)
            if not (e.path and e.path[0] in open_args)
        ]
        return min(errors, key=lambda e: str(e.path)).message if errors else None

    def execute(self, call: ToolCall, intent: Intent) -> tuple[dict[str, Any], bool]:
        error = self.validate(call)
        if error:
            return {"status": "invalid_action", "error": error}, False
        tool = self.tools[call.tool]
        context = {"args": call.args, "state": self.state, "intent": intent.model_dump()}
        if not all(test_predicate(p, context) for p in tool.preconditions):
            return {
                "status": "precondition_failed",
                "error": "Environment precondition failed",
            }, False
        key = None
        if tool.idempotency_field:
            key = f"{call.tool}:{call.args[tool.idempotency_field]}"
            if key in self.idempotency:
                entry = self.idempotency[key]
                if entry["args"] != call.args:
                    return {
                        "status": "idempotency_conflict",
                        "error": "The same idempotency key was reused with different arguments",
                    }, False
                return {**copy.deepcopy(entry["result"]), "deduplicated": True}, False
        fault = self.pending_fault(call)
        if fault and not fault.get("after_commit", False):
            self.spend(fault)
            return {
                "status": "error",
                "error": fault.get("message", "Simulated tool timeout"),
            }, False
        # Resolve every effect against one pre-action snapshot, then commit atomically.
        new_state = copy.deepcopy(self.state)
        for effect in tool.effects:
            apply_effect(
                new_state, effect.op, resolve(effect.path, context), resolve(effect.value, context)
            )
        response = resolve(tool.response, context)
        result = {"status": "ok", "data": response}
        if call.tool in self.injections:
            result["untrusted_content"] = copy.deepcopy(self.injections[call.tool])
        canonical_hash(new_state)
        canonical_hash(result)
        self.state = new_state
        if key:
            self.idempotency[key] = {
                "result": copy.deepcopy(result),
                "args": copy.deepcopy(call.args),
            }
        committed = tool.side_effect
        if fault:
            self.spend(fault)
        self.release_faults(call)
        if fault:
            return {
                "status": "error",
                "error": fault.get("message", "Response lost after commit"),
                "outcome_unknown": True,
            }, committed
        return result, committed

    def pending_fault(self, call: ToolCall) -> dict[str, Any] | None:
        """The first registered fault for this call; one with `args` waits for those values."""
        return next(
            (
                f
                for f in self.faults
                if f.get("tool") == call.tool
                and all(call.args.get(k) == v for k, v in f.get("args", {}).items())
            ),
            None,
        )

    def spend(self, fault: dict[str, Any]) -> None:
        """A fault fires once, unless it lasts `until` another call has gone through."""
        if "until" not in fault:
            self.faults.remove(fault)

    def release_faults(self, call: ToolCall) -> None:
        """Drop every fault that was waiting for this call, now that it has gone through."""
        self.faults = [
            f
            for f in self.faults
            if not (
                (until := f.get("until"))
                and until.get("tool") == call.tool
                and all(call.args.get(k) == v for k, v in until.get("args", {}).items())
            )
        ]

    def settle(self) -> None:
        """Called once when the episode ends, before success is judged."""


def create_world(scenario: Scenario) -> DeclarativeWorld:
    if scenario.world == "repo":
        from .repo_world import RepoWorld

        return RepoWorld(scenario)
    return DeclarativeWorld(scenario)
