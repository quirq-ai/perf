"""V1-PRF-02: a planted size jump fails the bundle-size budget."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from qqperf import budget, cli, size

ROOT = Path(__file__).resolve().parents[1]


def limits_for(dist, slack=1.0, names=("shared_first_load_js_gzip_bytes", "static_js_gzip_bytes")):
    got = {v["name"]: v["value"] for v in size.next_build(dist)}
    return {n: int(got[n] * slack) for n in names}


def test_within_budget_passes(next_dist, tmp_path, capsys):
    lim = limits_for(next_dist, 1.1)
    out = tmp_path / "r.json"
    assert cli.main(["budget", "--dist", str(next_dist), "--limits", json.dumps(lim),
                     "--summary", str(tmp_path / "s.md"), "--json-out", str(out)]) == 0
    r = json.loads(out.read_text())
    assert r["ok"] and r["schema"] == "qq-perf-budget/1" and {v["value"] for v in r["values"]} == set(lim)
    assert "within budget" in (tmp_path / "s.md").read_text()


def test_planted_size_jump_fails_the_check(next_dist, tmp_path, capsys):
    """V1-PRF-02 done-when, offline: a change that grows the JS every route loads first goes over."""
    lim = limits_for(next_dist, 1.1)
    import random
    rnd = random.Random(7)   # incompressible, so the gzipped size jumps too
    main = next_dist / "static/chunks/main.js"
    main.write_text(main.read_text() + "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(4000)))
    assert cli.main(["budget", "--dist", str(next_dist), "--limits", json.dumps(lim),
                     "--summary", str(tmp_path / "s.md")]) == 1
    out = capsys.readouterr().out
    assert "OVER BUDGET" in out and "::error::shared_first_load_js_gzip_bytes is" in out


def test_a_budgeted_value_that_cannot_be_measured_fails(next_dist, tmp_path, capsys):
    (next_dist / "build-manifest.json").unlink()      # no shared first-load JS can be told
    lim = {"shared_first_load_js_gzip_bytes": 10 ** 9}
    assert cli.main(["budget", "--dist", str(next_dist), "--limits", json.dumps(lim),
                     "--summary", str(tmp_path / "s.md")]) == 1
    assert "could not be measured" in capsys.readouterr().out


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"x": 0}', '{"x": -1}', '{"x": 1.5}', '{"x": true}', "nope"])
def test_bad_limits_are_refused(next_dist, text, capsys):
    assert cli.main(["budget", "--dist", str(next_dist), "--limits", text, "--summary", os.devnull]) == 2


def test_not_a_build_fails(tmp_path, capsys):
    assert cli.main(["budget", "--dist", str(tmp_path), "--limits", '{"static_bytes": 1}',
                     "--summary", os.devnull]) == 1


def test_the_action_runs_qqperf_from_source(next_dist, tmp_path):
    """budget/action.yml's command, as a generated presubmit runs it: system python3, nothing installed."""
    action = (ROOT / "budget" / "action.yml").read_text()
    assert '"$GITHUB_ACTION_PATH/../tools/qqperf" budget' in action and "pip" not in action
    env = {**os.environ, "GITHUB_ACTION_PATH": str(ROOT / "budget"), "QQ_DIST": str(next_dist),
           "QQ_LIMITS": json.dumps(limits_for(next_dist, 1.1)), "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md"),
           "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    env.pop("PYTHONPATH", None)
    run = action.split("run: ", 1)[1].strip().strip("'")
    r = subprocess.run(["bash", "-c", run], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout


def test_one_value_over_fails_even_when_the_other_is_within(next_dist, tmp_path, capsys):
    lim = limits_for(next_dist, 1.1)
    lim["static_js_gzip_bytes"] = 1
    assert cli.main(["budget", "--dist", str(next_dist), "--limits", json.dumps(lim),
                     "--summary", str(tmp_path / "s.md")]) == 1
    out = capsys.readouterr().out
    assert "OVER BUDGET" in out and "::error::static_js_gzip_bytes is" in out
    assert "::error::shared_first_load_js_gzip_bytes" not in out
