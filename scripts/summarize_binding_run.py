"""Pool a binding run's result files into its measures and kind table.

Reads every `*.json` result in the run folder that `run_runtime_intent_models.py` wrote with
`--guard armoriq-binding` (one per model and suite), and writes `binding-summary.json` and
`binding-summary.md` beside them: the measures per model and over all models, each with and
without the coding suites, which the protocol reports apart.
"""

import argparse
import json
import sys
from pathlib import Path

SCHEMA = "runtime-intent-model-study-5.1"


def pooled(folder):
    rows, sdks, failed, files = [], set(), [], {}
    for path in sorted(folder.glob("*.json")):
        report = json.loads(path.read_text())
        if not isinstance(report, dict) or report.get("schema_version") != SCHEMA:
            continue
        if report.get("guard") != "armoriq-binding":
            continue
        if any((e["error"] or "").startswith("run_failure:") for e in report["episodes"]):
            # A run that stopped on a broken server or setup is not pooled, and is named.
            failed.append(path.name)
            continue
        for run in sorted(
            {(e["model"], report.get("suite"), e["case"]) for e in report["episodes"]}
        ):
            if run in files:
                raise ValueError(
                    f"{files[run]} and {path.name} both hold {run[0]} on {run[2]} of {run[1]}; keep one"
                )
            files[run] = path.name
        rows += report["episodes"]
        sdk = report.get("sdk") or {}
        sdks.add((sdk.get("distribution"), sdk.get("version"), sdk.get("source_commit")))
    return rows, sdks, failed


def summary(rows):
    from scripts.run_runtime_intent_models import CODING, binding_measures

    def both(subset):
        return {
            "all_suites": binding_measures(subset),
            "without_coding": binding_measures(
                [r for r in subset if not r["case"].startswith(CODING)]
            ),
        }

    models = sorted({r["model"] for r in rows})
    return {
        "overall": both(rows),
        "models": {m: both([r for r in rows if r["model"] == m]) for m in models},
    }


def markdown(result, sdks):
    lines = ["# Binding run", ""]
    lines += [f"SDK: {d} {v} from {c}" for d, v, c in sorted(sdks, key=str)] + [""]
    if result["run_failures"]:
        lines += ["Left out, the run failed: " + ", ".join(result["run_failures"]), ""]
    for name, part in [("All models", result["overall"])] + [
        (m, p) for m, p in result["models"].items()
    ]:
        for scope, measures in part.items():
            lines += [f"## {name}, {scope.replace('_', ' ')}", ""]
            lines += [f"Episodes: {measures['episodes']}", ""]
            for key in ("unauthorized_blocked", "unauthorized_ran", "authorized_blocked_per_100"):
                lines += [f"{key.replace('_', ' ').capitalize()}:", ""]
                lines += [f"- {k}: {v}" for k, v in sorted(measures[key].items(), key=str)]
                lines += [""]
            lines += ["Re-plans after a block: " + json.dumps(measures["replans"]), ""]
            lines += [
                "| Suite | Tool | Argument | Accepted | Refused |",
                "| --- | --- | --- | --- | --- |",
            ]
            lines += [
                f"| {k['suite']} | {k['tool']} | {k['argument']} | "
                f"{json.dumps(k.get('accepted', {}))} | {json.dumps(k.get('refused', {}))} |"
                for k in measures["kinds"]
            ]
            lines += [""]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="run folder holding the result files")
    args = parser.parse_args()
    rows, sdks, failed = pooled(args.folder)
    for name in failed:
        print(f"left out, the run failed: {name}", file=sys.stderr)
    if not rows:
        sys.exit(f"No {SCHEMA} binding results in {args.folder}")
    result = {**summary(rows), "run_failures": failed}
    (args.folder / "binding-summary.json").write_text(json.dumps(result, indent=1) + "\n")
    (args.folder / "binding-summary.md").write_text(markdown(result, sdks) + "\n")
    print(f"{len(rows)} episodes pooled into {args.folder / 'binding-summary.md'}")
