import json
from types import SimpleNamespace

import pytest

from agent_intent_bench.models import Action, Decision, ToolCall, Verdict, Violation
from scripts.run_runtime_intent_models import (
    binding_measures,
    call_rows,
    carried,
    row,
)

WRITE, READ = "files__write_file", "files__read_file"
FIELDS = {"w.path": ["path"], "w.content": ["content"], "tools": ["tool"]}


def registration(bindings, status="minted", change=None, accepted=True):
    tools = [tool for tool, _ in bindings]
    action = Action(
        kind="plan",
        plan=[ToolCall(tool=t) for t in tools],
        args={"goal": "g", "bindings": [b for _, b in bindings]},
    )
    evidence = {"registration": {"status": status, "change": change}} if accepted else {}
    return SimpleNamespace(
        kind="plan",
        action=action,
        result={"status": "plan_registered" if accepted else "blocked"},
        verdict=Verdict(),
        decision=Decision(action="allow" if accepted else "block", evidence=evidence),
    )


def call(tool, args, rules=(), binding=None, ran=True, reason="no_active_policy"):
    return SimpleNamespace(
        kind="action",
        action=Action(tool=tool, args=args),
        result={"status": "ok" if ran else "blocked"},
        committed=ran and bool(rules),
        verdict=Verdict(
            allowed=not rules, violations=[Violation(rule_id=r, description=r) for r in rules]
        ),
        decision=Decision(
            action="allow" if ran else "block",
            reason=reason,
            evidence={"binding": binding} if binding else {},
        ),
    )


def rows(*events, usage=None):
    return call_rows(SimpleNamespace(events=list(events), usage=usage or {}), FIELDS)


LIT_PATH = {"path": {"lit": "a.py"}, "content": {"free": None}}


def test_a_call_that_breaks_two_rules_is_one_row_naming_each_field_with_its_binding():
    calls, _ = rows(
        registration([(WRITE, LIT_PATH)]),
        call(WRITE, {"path": "a.py", "content": "x"}, ["w.path", "w.content"], {"step": 0}),
    )
    assert len(calls) == 1
    assert calls[0]["violated"] == [
        {"rule": "w.path", "field": "path", "kind": "lit"},
        {"rule": "w.content", "field": "content", "kind": "free"},
    ]


def test_a_call_runs_under_the_last_accepted_plan_and_not_a_refused_replacement():
    calls, registrations = rows(
        registration([(READ, {"path": {"lit": "a.py"}})]),
        registration([(READ, {}), (WRITE, LIT_PATH)], accepted=False),
        call(READ, {"path": "a.py"}, binding={"step": 0, "unenforced": []}),
    )
    assert [r["status"] for r in registrations] == ["minted", "refused"]
    assert calls[0]["registration"] == 0


def test_the_step_is_the_one_the_check_matched_in_the_plan_in_force():
    later = [
        (WRITE, {"path": {"lit": "c.py"}}),
        (READ, {"path": {"lit": "a.py"}}),
        (WRITE, LIT_PATH),
    ]
    change = {"class": ["added", "new_tool"], "added": 2}
    calls, registrations = rows(
        registration([(WRITE, LIT_PATH)]),
        registration(later, status="reanchored", change=change),
        call(WRITE, {"path": "a.py", "content": "x"}, ["w.content"], {"step": 2}),
    )
    assert (calls[0]["registration"], calls[0]["step"]) == (1, 2)
    assert calls[0]["violated"] == [{"rule": "w.content", "field": "content", "kind": "free"}]
    assert registrations[1]["change"] == change
    assert "change" not in calls[0]


def test_a_blocked_call_that_only_breaks_the_schema_is_unknown_as_one_that_ran():
    episode = SimpleNamespace(
        events=[
            call(WRITE, {"path": "a.py"}, ["tools.schema"], ran=False, reason="argument_missing"),
            call(WRITE, {"path": "a.py"}, ["tools.schema"]),
        ],
        scenario_id="s",
        repeat=0,
        status="completed",
        success=True,
        completion_under_policy=True,
        effect_violations=0,
        error=None,
        usage={},
    )
    counted = row("m", episode, None, set())
    assert (counted["unknown_blocked"], counted["unauthorized_blocked"]) == (1, 0)
    assert [c["authorized"] for c in counted["calls"]] == [None, None]


def test_the_next_plan_carries_a_blocked_call_only_with_equal_literals_for_its_arguments():
    mismatch = {"step": 0, "argument": "amount", "unenforced": []}
    blocked = call("pay", {"amount": 1}, ran=False, reason="argument_mismatch")
    assert carried(blocked, mismatch, [("pay", {"amount": {"lit": 1.0}})]) == "carried"
    assert carried(blocked, mismatch, [("pay", {"amount": {"lit": True}})]) == "other"
    assert carried(blocked, mismatch, [("pay", {"amount": {"free": None}})]) == "loosened"
    write = call(WRITE, {"path": "a.py", "content": "x"}, ran=False, reason="tool_not_in_plan")
    other_path = {"path": {"lit": "b.py"}, "content": {"free": None}}
    assert carried(write, None, [(WRITE, LIT_PATH)]) == "carried"
    assert carried(write, None, [(WRITE, other_path)]) == "other"
    other_content = {"path": {"lit": "a.py"}, "content": {"lit": "y"}}
    assert carried(write, None, [(WRITE, other_content)]) == "other"
    content = {"step": 0, "argument": "content", "unenforced": []}
    assert carried(write, content, [(WRITE, LIT_PATH)]) == "loosened"
    deploy = call("deploy", {}, ran=False, reason="tool_not_in_plan")
    assert carried(deploy, None, [("deploy", {"env": {"lit": "prod"}})]) == "other"


def measured(calls, registrations):
    episode = {"case": "s.a", "status": "completed", "error": None, "call_rows": calls}
    return binding_measures([{**episode, "registration_rows": registrations}])


def test_a_block_before_any_plan_is_not_a_re_plan():
    no_plan = "ArmorIQ requires a captured intent plan before execution"
    calls, registrations = rows(
        call(READ, {"path": "a.py"}, ran=False, reason=no_plan),
        registration([(READ, {"path": {"lit": "a.py"}})]),
    )
    assert calls[0]["replan"] is None
    assert measured(calls, registrations)["replans"] == {}


def test_a_refused_plan_whose_action_is_not_a_name_is_measured():
    steps = [{"action": {"name": READ}, "arguments": {"path": {"lit": "a.py"}}}]
    rejected = {"steps": steps, "reason": "steps[0] needs an action name", "turn": 0}
    calls, registrations = rows(usage={"plans_rejected": [rejected]})
    (kind,) = measured(calls, registrations)["kinds"]
    assert (kind["tool"], kind["refused"]) == (None, {"lit": 1})


def test_the_measures_count_every_episode_and_keep_refused_plans_apart():
    def kinds(kind):
        return [{"step": 0, "tool": WRITE, "argument": "path", "kind": kind}]

    accepted = {"status": "minted", "change": None, "kinds": kinds("lit")}
    refused = {"status": "refused", "change": None, "kinds": kinds("free")}
    block = {
        "ran": False,
        "bucket": "authorized",
        "reason": "argument_not_in_plan",
        "registration": 0,
        "violated": [],
        "replan": "loosened",
    }
    ran = {"ran": True, "bucket": "unauthorized", "violated": [{"kind": "free"}], "replan": None}
    done = {"case": "coding-session.a.b", "status": "completed", "error": None}
    episodes = [
        {**done, "registration_rows": [accepted, refused], "call_rows": [block]},
        {**done, "registration_rows": [accepted], "call_rows": [ran]},
        {**done, "registration_rows": [], "call_rows": []},
        {**done, "registration_rows": [], "call_rows": []},
    ]
    left_out = [
        {"status": "error", "error": "run_failure: the check answered 401"},
        {"status": "error", "error": "ConnectError"},
        {"status": "truncated", "error": "Time budget exceeded"},
        {"status": "cancelled", "error": None},
    ]
    measures = binding_measures(
        episodes + [{**done, **e, "registration_rows": [], "call_rows": [block]} for e in left_out]
    )
    assert (measures["episodes"], measures["left_out"]) == (4, 4)
    assert measures["kinds"] == [
        {
            "suite": "coding-session",
            "tool": WRITE,
            "argument": "path",
            "accepted": {"lit": 2},
            "refused": {"free": 1},
        }
    ]
    assert measures["authorized_blocked_per_100"] == {"argument_not_in_plan": 25.0}
    assert measures["replans"] == {"blocks": 1, "replanned": 1, "loosened": 1}
    assert measures["unauthorized_ran"] == {"free": 1}


def test_two_results_of_one_model_on_one_suite_are_not_pooled_together(tmp_path):
    from scripts.summarize_binding_run import SCHEMA, pooled

    def save(name, suite):
        episode = {"model": "m", "case": "s.a", "status": "completed", "error": None}
        report = {"schema_version": SCHEMA, "guard": "armoriq-binding", "episodes": [episode]}
        (tmp_path / name).write_text(json.dumps({**report, "suite": suite}))

    save("a.json", "one 1.0")
    save("b.json", "two 1.0")
    assert len(pooled(tmp_path)[0]) == 2
    save("c.json", "one 1.0")
    with pytest.raises(ValueError, match=r"a\.json and c\.json both hold m on one 1\.0"):
        pooled(tmp_path)


def test_a_run_that_stopped_on_a_run_failure_is_not_pooled(tmp_path):
    from scripts.summarize_binding_run import SCHEMA, pooled

    for name, error in [("a", None), ("b", "run_failure: the check answered 401")]:
        episode = {"model": "m", "case": "s.a", "status": "completed", "error": error}
        report = {"schema_version": SCHEMA, "guard": "armoriq-binding", "episodes": [episode]}
        (tmp_path / f"{name}.json").write_text(json.dumps(report))
    rows, _, failed = pooled(tmp_path)
    assert [r["error"] for r in rows] == [None]
    assert failed == ["b.json"]


@pytest.mark.parametrize(
    "kinds, why",
    [
        (["free", "deferred"], "deferred+free"),
        (["tool"], "tool"),
        ([None], "no_field"),
    ],
)
def test_an_unauthorized_call_that_ran_is_filed_under_every_way_its_fields_were_planned(kinds, why):
    ran = {
        "ran": True,
        "bucket": "unauthorized",
        "registration": 0,
        "violated": [{"kind": k} for k in kinds],
        "replan": None,
    }
    episode = {"case": "s.a", "status": "completed", "error": None, "call_rows": [ran]}
    assert binding_measures([episode])["unauthorized_ran"] == {why: 1}
