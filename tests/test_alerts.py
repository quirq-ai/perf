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


RUN = "https://github.com/quirq-ai/perf/actions/runs/{}/attempts/1"


def write(tmp_path, values, repo="xo-space", metric="xo-space-server-start", name="startup", start=0, unit="s"):
    s = store.FileStore(tmp_path / "data")
    for i, v in enumerate(values, start):
        s.put(record.make(repo=repo, commit=f"{i + 1:040x}", metric=metric, target="server",
                          committed_at=f"2026-12-{1 + i // 24:02d}T{i % 24:02d}:00:00Z",
                          values=[{"name": f"{name}_p50", "value": v, "unit": unit},
                                  {"name": f"{name}_max", "value": v * 1.2, "unit": unit}],
                          runner_info=record.runner("ubuntu-24.04", "github"),
                          run={"url": RUN.format(1000 + i)}))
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
    assert cli.main(args) == 3
    c = xo(json.loads((tmp_path / "report.json").read_text()))
    assert c["state"] == "regressed" and c["value"] == "startup_p50" and c["threshold_pct"] == 10
    assert [x["change_pct"] for x in c["recent"]] == [10.0, 11.0, 12.0]
    body = (tmp_path / "issues" / "1.md").read_text()
    meta = json.loads((tmp_path / "issues" / "1.json").read_text())
    assert body.startswith(f"<!-- qq-perf-alert: xo-space/xo-space-server-start commits={11:040x},{12:040x},{13:040x} worst=10.00 -->")
    assert RUN.format(1010) in body
    assert meta["assignees"] == ["sharmasuraj0123"] and meta["label"] == "perf-regression"
    assert meta["title"].startswith("[qq perf] xo-space xo-space-server-start: startup_p50 up 10%")
    # The next run sees the same regression and opens nothing new.
    assert cli.main(args) == 3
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
                      committed_at="2026-12-02T00:00:00Z", values=[{"name": "startup_mean", "value": 1.0, "unit": "s"}],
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


def regressed_args(tmp_path, config_root):
    return ["alerts", "--store", str(tmp_path / "data"), "--config", str(config_root),
            "--issues-dir", str(tmp_path / "issues")]


def issue_count(tmp_path):
    return len(list((tmp_path / "issues").glob("*.md")))


def test_new_records_after_an_alert_open_no_second_issue(config_root, tmp_path):
    """The window moves with every record; one regression is still one issue while it is open."""
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    assert cli.main(regressed_args(tmp_path, config_root)) == 3 and issue_count(tmp_path) == 1
    for i, v in enumerate([1.13, 1.14, 1.15, 1.16, 1.17, 1.18]):
        write(tmp_path, [v], start=13 + i)
        cli.main(regressed_args(tmp_path, config_root))
    assert issue_count(tmp_path) == 1


def test_steady_drift_opens_one_issue_not_one_per_commit(config_root, tmp_path):
    vals = [1.0 * 1.02 ** i for i in range(25)]
    for i in range(alerts.RECENT + alerts.BASELINE, len(vals) + 1):
        write(tmp_path, [vals[i - 1]], start=i - 1) if i > 13 else write(tmp_path, vals[:13])
        cli.main(regressed_args(tmp_path, config_root))
    assert issue_count(tmp_path) == 1


def test_a_closed_issue_covers_its_commits_and_a_later_regression_is_filed(config_root, tmp_path):
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    cli.main(regressed_args(tmp_path, config_root))
    issues = alerts.LocalIssues(tmp_path / "issues")
    issues.close("local://1.md")
    write(tmp_path, [1.13], start=13)            # window still holds two commits of the closed issue
    cli.main(regressed_args(tmp_path, config_root))
    assert issue_count(tmp_path) == 1
    write(tmp_path, [1.6, 1.7, 1.8], start=14)   # a new step on commits no issue names
    assert cli.main(regressed_args(tmp_path, config_root)) == 3
    assert issue_count(tmp_path) == 2


def test_the_threshold_itself_is_applied(config_root, tmp_path):
    """Above the baseline's max but under 10 % over its median: not a regression."""
    write(tmp_path, [1.0] * 10 + [1.05, 1.06, 1.07])
    c = xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root)))
    assert c["state"] == "ok" and c["baseline_max"] == 1.0


def test_records_are_compared_in_commit_order_whatever_the_file_order(config_root, tmp_path):
    s = store.FileStore(tmp_path / "data")
    vals = QUIET + [1.10, 1.11, 1.12]
    for i in reversed(range(len(vals))):          # newest first in the file
        tz = "+05:30" if i % 2 else "Z"
        hour = (i + 5) if tz == "+05:30" else i  # i:00 UTC either way, mixed zone forms
        s.put(record.make(repo="xo-space", commit=f"{i + 1:040x}", metric="xo-space-server-start",
                          target="server", committed_at=f"2026-12-01T{hour:02d}:{30 if tz != 'Z' else 0:02d}:00{tz}",
                          values=[{"name": "startup_p50", "value": vals[i], "unit": "s"}],
                          runner_info=record.runner("ubuntu-24.04", "github")))
    c = xo(alerts.run(s, alerts.load_config(config_root)))
    assert c["state"] == "regressed" and [x["commit"] for x in c["recent"]] == [f"{i:040x}" for i in (11, 12, 13)]


def test_failed_records_are_left_out(config_root, tmp_path):
    s = write(tmp_path, QUIET + [1.10, 1.11])
    s.put(record.make(repo="xo-space", commit="f" * 40, metric="xo-space-server-start", target="server",
                      committed_at="2026-12-31T00:00:00Z", values=None, error="build failed",
                      runner_info=record.runner("ubuntu-24.04", "github")))
    c = xo(alerts.run(s, alerts.load_config(config_root)))
    assert c["state"] == "unknown" and c["reason"].startswith("12 ok records")


def _set_committed(tmp_path, index, value):
    path = tmp_path / "data" / "xo-space" / "xo-space-server-start.jsonl"
    lines = path.read_text().splitlines()
    rec = json.loads(lines[index])
    rec["committed_at"] = value
    lines[index] = json.dumps(rec)
    path.write_text("\n".join(lines) + "\n")


@pytest.mark.parametrize("when", [None, "not a time", "2026-12-01T00:00:00", "2099-01-01T00:00:00Z"])
def test_one_record_with_a_bad_commit_time_never_silences_the_benchmark(config_root, tmp_path, when):
    """Missing, zone-less or far-future commit times are left out and said so; the rest still alerts."""
    write(tmp_path, [1.0] + QUIET + [1.10, 1.11, 1.12])
    _set_committed(tmp_path, 0, when)
    c = xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root),
                      now=alerts.datetime(2026, 12, 28, tzinfo=alerts.timezone.utc)))
    assert c["state"] == "regressed" and "1 record(s) left out" in c["reason"], c["reason"]


def test_a_far_future_record_cannot_hold_the_window(config_root, tmp_path):
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    _set_committed(tmp_path, 12, "2099-01-01T00:00:00Z")      # the newest regressed record
    write(tmp_path, [1.13], start=13)
    c = xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root),
                      now=alerts.datetime(2026, 12, 28, tzinfo=alerts.timezone.utc)))
    assert [x["commit"] for x in c["recent"]] == [f"{i:040x}" for i in (11, 12, 14)]


HOSTILE = ["@victim", "![x](https://evil.invalid/p.png)", "[click](https://evil.invalid)", "<img src=x>",
           "s | x", "s\n# head", "`s`"]


@pytest.mark.parametrize("bad", HOSTILE)
@pytest.mark.parametrize("where", ["name", "unit"])
def test_hostile_record_text_never_reaches_an_issue(config_root, tmp_path, bad, where):
    """A record from the measuring job (product code) with markup in a value name or unit files
    nothing: its benchmark is unknown. Checked through the real merge path's store."""
    kw = {"name": f"startup{bad}"} if where == "name" else {"unit": bad}
    try:
        write(tmp_path, QUIET + [1.10, 1.11, 1.12], **kw)
    except store.StoreError:
        return                                     # the store refused it already
    assert cli.main(regressed_args(tmp_path, config_root)) == 0
    assert issue_count(tmp_path) == 0


@pytest.mark.parametrize("url", ["https://evil.invalid/x", "https://github.com/quirq-ai/perf/actions/runs/1/attempts/1 @victim",
                                 "https://github.com/quirq-ai/perf/actions/runs/1/attempts/1)](https://evil.invalid",
                                 "https://github.com/other/perf/actions/runs/1/attempts/1"])
def test_a_run_url_that_is_not_this_repos_run_page_is_not_shown(config_root, tmp_path, url):
    s = store.FileStore(tmp_path / "data")
    vals = QUIET + [1.10, 1.11, 1.12]
    for i, v in enumerate(vals):
        s.put(record.make(repo="xo-space", commit=f"{i + 1:040x}", metric="xo-space-server-start", target="server",
                          committed_at=f"2026-12-01T{i:02d}:00:00Z",
                          values=[{"name": "startup_p50", "value": v, "unit": "s"}],
                          runner_info=record.runner("ubuntu-24.04", "github"), run={"url": url}))
    assert cli.main(regressed_args(tmp_path, config_root)) == 3
    body = (tmp_path / "issues" / "1.md").read_text()
    assert "evil" not in body and "@" not in body and "other/perf" not in body


def test_the_last_look_refuses_a_report_that_is_not_plain(tmp_path):
    c = {"repo": "xo-space", "benchmark": "b", "state": "regressed", "value": "startup_p50", "unit": "s @victim",
         "threshold_pct": 10, "baseline_median": 1.0, "baseline_max": 1.1,
         "recent": [{"commit": "a" * 40, "value": 1.2, "change_pct": 20.0, "run": ""}] * 3}
    with pytest.raises(alerts.AlertError):
        alerts.file_alerts({"checks": [c]}, alerts.LocalIssues(tmp_path), [])
    assert not tmp_path.joinpath("1.md").exists()


def test_github_issues_reads_closed_alerts_too(monkeypatch):
    gh, calls = alerts.GitHubIssues("quirq-ai/perf", "t"), []

    def fake(method, path, body=None):
        calls.append((method, path))
        return 200, [{"html_url": "u", "state": "closed", "body": "b"}]
    monkeypatch.setattr(gh, "_call", fake)
    assert gh.list() == [{"url": "u", "state": "closed", "body": "b"}]
    assert "state=all" in calls[0][1] and f"labels={alerts.LABEL}" in calls[0][1]


def test_an_uncaught_error_is_not_a_quiet_run(config_root, tmp_path, monkeypatch):
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])

    def boom(*a, **k):
        raise ConnectionResetError("dropped")
    monkeypatch.setattr(alerts.LocalIssues, "list", boom)
    with pytest.raises(ConnectionResetError):
        cli.main(regressed_args(tmp_path, config_root))   # Python exits 1, which the workflow fails on


def test_a_much_worse_regression_is_filed_beside_the_open_issue(config_root, tmp_path):
    """A second full step on top of an open alert gets its own issue; a smaller rise does not."""
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    cli.main(regressed_args(tmp_path, config_root))
    write(tmp_path, [1.15, 1.16, 1.17], start=13)        # worse, but by less than another 10 points
    cli.main(regressed_args(tmp_path, config_root))
    assert issue_count(tmp_path) == 1
    write(tmp_path, [2.0, 2.1, 2.2], start=16)           # a second step, far beyond the first
    assert cli.main(regressed_args(tmp_path, config_root)) == 3
    assert issue_count(tmp_path) == 2
    cli.main(regressed_args(tmp_path, config_root))      # and that one is not filed twice
    assert issue_count(tmp_path) == 2


def test_an_issue_covers_only_its_own_benchmark(config_root, tmp_path):
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    report = alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root))
    c = xo(report)
    other = {"url": "local://9.md", "state": "open",
             "body": alerts.marker({**c, "benchmark": "innernet-search"})}
    elsewhere = {"url": "local://8.md", "state": "open", "body": alerts.marker({**c, "repo": "innernet"})}
    assert alerts.covered_by(c, [other, elsewhere]) == ""
    mine = {"url": "local://7.md", "state": "open", "body": alerts.marker(c)}
    assert alerts.covered_by(c, [other, mine]) == "local://7.md"


def test_an_open_issue_from_before_worst_was_recorded_still_covers(config_root, tmp_path):
    write(tmp_path, QUIET + [1.10, 1.11, 1.12])
    c = xo(alerts.run(store.FileStore(tmp_path / "data"), alerts.load_config(config_root)))
    old = {"url": "local://1.md", "state": "open",
           "body": f"<!-- qq-perf-alert: xo-space/xo-space-server-start commits={'a' * 40} -->"}
    assert alerts.covered_by({**c, "recent": [{**x, "change_pct": 500.0} for x in c["recent"]]}, [old]) == "local://1.md"
