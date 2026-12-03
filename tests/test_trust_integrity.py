"""The Trust Integrity Benchmark runs, is reproducible, and can see failures.

Runs a small version of ``benchmarks/trust_integrity.py`` (the real script, in
throwaway home folders). The release criterion is a Silent Trust Failure Rate of
0%. Scenarios that still fail may be listed in KNOWN_GAPS so the suite stays green
while a gap is open; the test fails the day one closes (remove it from the list).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "benchmarks" / "trust_integrity.py"
TOOLS = {"search", "recall", "get_drawer", "load_room", "wake_up", "replay", "kg_query"}

# Open findings (scenario names). Empty: the deleted-evidence gap was closed in 1.12.0.
KNOWN_GAPS: set[str] = set()


def run(tmp_path, *extra, name="r.json"):
    env = {**os.environ, "EVAL_REAL_HOME": str(tmp_path / "real")}
    out = tmp_path / name
    proc = subprocess.run([sys.executable, str(SCRIPT), "--variants", "1", "--json", str(out), "--no-fail", *extra],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(out.read_text()), proc.stdout


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    return run(tmp_path_factory.mktemp("bench"))[0]


def test_every_read_tool_is_exercised_with_unreliable_memories(result):
    assert set(result["by_tool"]) == TOOLS
    # wake_up leaves unreliable memories out instead of labelling them, so it may deliver none;
    # the --break-trust test below shows it would be caught if it did.
    assert all(row["unreliable_delivered"] > 0 for tool, row in result["by_tool"].items() if tool != "wake_up"), \
        result["by_tool"]
    assert result["after_backup_round_trip"]["unreliable_delivered"] > 0


def test_no_silent_trust_failure_outside_known_gaps(result):
    failing = {name for name, row in result["by_scenario"].items() if row["silent"]}
    assert failing == KNOWN_GAPS, (
        f"scenarios with silent failures: {sorted(failing)}; if a known gap is closed, remove it from "
        f"KNOWN_GAPS, and if a new one appeared, that is a regression: {result['failures'][:5]}")


def test_silent_trust_failure_rate_is_zero(result):
    assert result["overall"]["silent"] == 0 or KNOWN_GAPS, result["failures"][:5]


def test_reliable_memories_are_not_warned_about(result):
    assert result["overall"]["false_warnings"] == 0
    assert result["overall"]["reliable_delivered"] > 0


def test_the_same_seed_gives_the_same_outcomes(tmp_path, result):
    again, _ = run(tmp_path, name="again.json")
    assert again["digest"] == result["digest"]


def test_the_detector_sees_failures_when_the_trust_layer_is_off(tmp_path):
    broken, out = run(tmp_path, "--break-trust", name="broken.json")
    assert all(row["silent"] > 0 for row in broken["by_tool"].values()), broken["by_tool"]
    assert broken["overall"]["stfr"] > 0.9


def test_versions_are_recorded(result):
    v = result["versions"]
    assert v["engram"] and v["python"] and v["backend"] == "sqlitevec" and v["seed"]
