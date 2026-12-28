import os
import subprocess
import sys

from agent_intent_bench.adapters import RunFailure
from agent_intent_bench.models import AdapterConfig
from scripts.check_armoriq_binding_replay import CASES, run


class BrokenStack:
    async def evaluate(self, action, context):
        raise RunFailure("the registration was answered 401")


def broken_stack(config):
    return BrokenStack()


async def test_the_replay_stops_at_the_first_run_failure(tmp_path):
    guard = AdapterConfig(kind="python", factory="tests.test_binding_replay:broken_stack")
    report = await run(guard, tmp_path / "replay.json", parts=("cases",))
    first = f"case:{next(iter(CASES))}"
    assert [e["trace"] for e in report["errors"]] == [first]
    assert report["stopped"] == first


def test_a_replay_that_judged_nothing_exits_non_zero(tmp_path):
    key = tmp_path / "key"
    key.write_text("ak_synthetic_for_test")
    flags = [
        f"--armoriq-key-file={key}",
        "--armoriq-backend-url=http://127.0.0.1:53591",
        "--armoriq-proxy-url=http://127.0.0.1:53592",
        "--armoriq-csrg-url=http://127.0.0.1:53593",
        "--armoriq-user-email=t@example.test",
        "--armoriq-agent=a",
    ]
    done = subprocess.run(
        [sys.executable, "scripts/check_armoriq_binding_replay.py", *flags]
        + ["--only=no trace has this label", f"--output={tmp_path / 'replay.json'}"],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HOME": str(tmp_path)},
    )
    assert done.returncode == 1
    assert "No trace was judged" in done.stderr
