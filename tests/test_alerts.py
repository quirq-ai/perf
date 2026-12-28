"""V1-PRF-01: a sustained regression on a stored benchmark alerts the gardener."""
import json

import pytest

from qqperf import alerts, cli, record, store

# xo-space-server-start's startup_p50 on perf-data, oldest commit first: all 41 ok records from
# 2026-10-04 to 2026-12-25 (perf-data f92823c). Shared runners: values swing by 2x with no change.
XO_SPACE_P50 = [2.655, 2.65, 1.518, 1.939, 2.286, 1.512, 1.96, 2.425, 1.975, 2.466, 2.541, 1.653,
                2.495, 1.96, 1.756, 1.543, 2.747, 2.471, 2.469, 2.391, 2.491, 1.457, 2.635, 2.696,
                2.248, 2.462, 2.458, 2.897, 1.663, 2.153, 2.966, 2.213, 3.623, 2.407, 2.045, 1.358,
                2.064, 1.358, 1.885, 1.614, 1.337]


def write(tmp_path, values, repo="xo-space", metric="xo-space-server-start", name="startup"):
    s = store.FileStore(tmp_path / "data")
    for i, v in enumerate(values):
        s.put(record.make(repo=repo, commit=f"{i + 1:040x}", metric=metric, target="server",
                          committed_at=f"2026-12-{1 + i // 24:02d}T{i % 24:02d}:00:00Z",
                          values=[{"name": f"{name}_p50", "value": v, "unit": "s"},
                                  {"name": f"{name}_max", "value": v * 1.2, "unit": "s"}],
                          runner_info=record.runner("ubuntu-24.04", "github"),
                          run={"url": f"https://example.invalid/runs/{i}"}))
    return s


def xo(report):
    return next(c for c in report["checks"] if c["benchmark"] == "xo-space-server-start")


QUIET = [1.00, 1.01, 0.99, 1.02, 0.98, 1.00, 1.01, 0.99, 1.00, 1.02]


def test_thresholds_come_from_perf_toml(config_root):
    cfg = alerts.load_config(config_root)
    b = {x["name"]: x for x in alerts.benchmarks(cfg)}
    assert b["xo-space-server-start"]["alert_regression_pct"] == 10
    assert alerts.gardeners(cfg) == ["sharmasuraj0123"]      # org.toml policy-owner; rotation empty


def test_planted_10_percent_regression_alerts_the_gardener(config_root, tmp_path, capsys):
    """V1-PRF-01 done-when, offline: a 10 % step over three commits on a quiet stream opens one
    issue, assigned to the gardener (the policy-owner while the rotation is empty)."""
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    args = ["alerts", "--store", str(tmp_path / "data"), "--config", str(config_root),
            "--issues-dir", str(tmp_path / "issues"), "--out", str(tmp_path / "report.json")]
    assert cli.main(args) == 1
    c = xo(json.loads((tmp_path / "report.json").read_text()))
    assert c["state"] == "regressed" and c["value"] == "startup_p50" and c["threshold_pct"] == 10
    assert [x["change_pct"] for x in c["recent"]] == [10.0, 11.0, 12.0]
    body = (tmp_path / "issues" / "1.md").read_text()
    meta = json.loads((tmp_path / "issues" / "1.json").read_text())
    assert body.startswith(f"<!-- qq-perf-alert: xo-space/xo-space-server-start/{11:040x} -->")
    assert meta["assignees"] == ["sharmasuraj0123"] and meta["label"] == "perf-regression"
    assert meta["title"].startswith("[qq perf] xo-space xo-space-server-start: startup_p50 up 10%")
    # The next run sees the same regression and opens nothing new.
    assert cli.main(args) == 1
    assert sorted(p.name for p in (tmp_path / "issues").glob("*.md")) == ["1.md"]
    assert "alert: local://1.md" in capsys.readouterr().out


def test_one_or_two_slow_commits_are_not_a_regression(config_root, tmp_path):
    write(tmp_path, QUIET + [1.20, 1.01, 1.25])
    assert xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root)))["state"] == "ok"


def test_a_step_inside_the_streams_own_noise_is_not_alerted(config_root, tmp_path):
    write(tmp_path, [1.0, 1.3, 0.9, 1.25, 1.0, 0.95, 1.2, 1.0, 1.05, 1.0, 1.12, 1.15, 1.2])
    c = xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root)))
    assert c["state"] == "ok" and "above its max 1.3" in c["reason"]


def test_real_xo_space_history_raises_no_alert(config_root, tmp_path):
    """No false alarm at any point of the real stored history."""
    cfg = alerts.load_config(config_root)
    for n in range(alerts.RECENT + alerts.BASELINE, len(XO_SPACE_P50) + 1):
        d = tmp_path / str(n)
        d.mkdir()
        write(d, XO_SPACE_P50[:n])
        assert xo(alerts.run(store.FileStore(d / "data"), cfg))["state"] == "ok", n


def test_too_few_records_is_unknown_never_ok(config_root, tmp_path, capsys):
    write(tmp_path, QUIET)
    args = ["alerts", "--store", str(tmp_path / "data"), "--config", str(config_root)]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "xo-space xo-space-server-start: unknown: 10 ok records; 13 are needed" in out
    assert "innernet innernet-search: unknown: 0 ok records" in out
    assert cli.main([*args, "--strict"]) == 2


def test_records_without_one_p50_are_unknown(config_root, tmp_path):
    write(tmp_path, QUIET + [1.1, 1.1, 1.1], name="startup")
    s = store.FileStore(tmp_path / "data")
    s.put(record.make(repo="xo-space", commit="f" * 40, metric="xo-space-server-start", target="server",
                      committed_at="2026-12-31T00:00:00Z", values=[{"name": "startup_mean", "value": 1.0, "unit": "s"}],
                      runner_info=record.runner("ubuntu-24.04", "github")))
    c = xo(alerts.run(s, alerts.load_config(config_root)))
    assert c["state"] == "unknown" and "*_p50" in c["reason"]


def test_no_config_is_an_error_not_a_pass(tmp_path, capsys):
    write(tmp_path, QUIET)
    assert cli.main(["alerts", "--store", str(tmp_path / "data"), "--config", str(tmp_path)]) == 2
    assert "not an infra-config checkout" in capsys.readouterr().err


def test_untrusted_values_never_reach_the_issue_as_markup():
    c = {"repo": "xo-space", "benchmark": "b", "value": "startup_p50", "unit": "s", "threshold_pct": 10,
         "baseline_median": 1.0, "baseline_max": 1.1,
         "recent": [{"commit": "a" * 40, "value": 1.2, "change_pct": 20.0, "run": "https://x.invalid/r"}] * 3}
    body = alerts.issue_body(c)
    assert "@" not in body and body.count("`aaaaaaaaaaaa`") >= 3
