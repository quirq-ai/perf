"""V1-PRF-01: trend and threshold alerts on stored benchmarks, for the gardener.

infra-config's perf.toml declares each benchmark with `alert_regression_pct`. For each one this
reads its stream on the store (`<repo>/<metric>.jsonl`, ok records only, in commit order) and
compares the newest records with the ones before them, on the benchmark's one `*_p50` value:

    baseline = the BASELINE ok records before the newest RECENT
    regressed when every one of the newest RECENT values is
      - at least alert_regression_pct above the baseline's median, and
      - above every baseline value (outside the noise the stream has shown).

Why both: these are single runs on shared CI runners. On xo-space's 41 stored server-start
records (2026-10-04 to 2026-12-25), the newest value alone was 10 % over the median of the 5
before it in 9 of 36 cases, with no code change behind most; the rule above flags none of them,
and still flags a sustained 10 % step on a quiet stream. A regression smaller than the stream's
own spread is not seen: that needs v1's repeated A/B runs (README), not a looser rule.

A benchmark with too few records, no stream, or no single `*_p50` value is `unknown` with a
reason, never "no regression". Nothing here averages away the stored values: they stay raw.
"""
from __future__ import annotations

import importlib.util
import statistics
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

SCHEMA = "qq-perf-alerts/1"
# TODO(expert): read these from perf.toml once its area moves from stub to seed.
RECENT = 3      # newest records that must all be regressed
BASELINE = 10   # records before them that set the baseline


class AlertError(Exception):
    """Config could not be read. The message says what to do."""


@dataclass
class Check:
    repo: str
    benchmark: str
    state: str                    # ok, regressed or unknown
    reason: str
    value: str = ""               # the compared value's name, e.g. startup_p50
    unit: str = ""
    threshold_pct: float = 0.0
    baseline_median: float | None = None
    baseline_max: float | None = None
    recent: list[dict] = field(default_factory=list)    # {commit, value, change_pct, run}

    def to_dict(self) -> dict:
        return asdict(self)


def load_config(config_root: Path) -> dict:
    """infra-config, read through its own loader (qqcfg.load) from a checkout at a pinned commit.
    Not validated here: validation needs jsonschema, and the trusted job installs nothing; the
    pinned commit passed infra-config's own `validate` gate to reach main."""
    path = Path(config_root) / "tools" / "qqcfg.py"
    if not path.is_file():
        raise AlertError(f"{config_root} is not an infra-config checkout: {path} is missing")
    spec = importlib.util.spec_from_file_location("qqcfg_for_qqperf", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        cfg = mod.load(Path(config_root))
    except Exception as e:  # noqa: BLE001 - any loader failure means no thresholds
        raise AlertError(f"infra-config at {config_root} could not be read: {type(e).__name__}: {e}") from None
    finally:
        sys.modules.pop(spec.name, None)
    return cfg


def benchmarks(cfg: dict) -> list[dict]:
    out = cfg.get("perf", {}).get("benchmark", [])
    if not out:
        raise AlertError("infra-config perf.toml declares no [[benchmark]]; nothing to check")
    return out


def gardeners(cfg: dict) -> list[str]:
    """Who an alert goes to: the gardener rotation, else the policy owners (org.toml), as logins."""
    org = cfg.get("org", {})
    rot = next((r for r in org.get("rotation", []) if r.get("name") == "gardener"), {})
    people = rot.get("members") or org.get("roles", {}).get("policy-owner", [])
    return [p.lstrip("@") for p in people if p]


def _p50(record: dict) -> tuple[str, float, str] | None:
    vals = [v for v in record.get("values", []) if str(v.get("name", "")).endswith("_p50")]
    return (vals[0]["name"], float(vals[0]["value"]), vals[0].get("unit", "")) if len(vals) == 1 else None


def check(store, bench: dict) -> Check:
    repo, name = bench["repo"], bench["name"]
    pct = float(bench["alert_regression_pct"])
    base = Check(repo=repo, benchmark=name, state="unknown", reason="", threshold_pct=pct)
    rows = [r for r in store.records(repo, name) if r.get("status") == "ok"]
    rows.sort(key=lambda r: (r.get("committed_at", ""), r.get("recorded_at", "")))
    need = RECENT + BASELINE
    if len(rows) < need:
        base.reason = f"{len(rows)} ok records; {need} are needed ({BASELINE} baseline, {RECENT} newest)"
        return base
    picked = [(_p50(r), r) for r in rows[-need:]]
    if any(p is None for p, _ in picked) or len({p[0] for p, _ in picked}) != 1:
        base.reason = "the records do not all carry one *_p50 value to compare"
        return base
    base.value, base.unit = picked[0][0][0], picked[0][0][2]
    before = [p[1] for p, _ in picked[:BASELINE]]
    median, top = statistics.median(before), max(before)
    base.baseline_median, base.baseline_max = median, top
    if median <= 0:
        base.reason = "the baseline median is 0; a percentage cannot be judged"
        return base
    bar = median * (1 + pct / 100)
    for (n, v, _), r in picked[BASELINE:]:
        base.recent.append({"commit": r["commit"], "value": v, "change_pct": round((v / median - 1) * 100, 2),
                            "run": r.get("run", {}).get("url", "")})
    hits = [x for x in base.recent if x["value"] >= bar and x["value"] > top]
    if len(hits) == RECENT:
        worst = min(x["change_pct"] for x in hits)
        base.state = "regressed"
        base.reason = (f"the newest {RECENT} {base.value} values are all at least {worst:g} % over the "
                       f"baseline median {median:g} {base.unit} and above its max {top:g}")
    else:
        base.state = "ok"
        base.reason = (f"{len(hits)} of the newest {RECENT} {base.value} values are both {pct:g} % over the "
                       f"baseline median {median:g} {base.unit} and above its max {top:g}")
    return base


def run(store, cfg: dict) -> dict:
    checks = [check(store, b) for b in benchmarks(cfg)]
    return {"schema": SCHEMA, "rule": {"recent": RECENT, "baseline": BASELINE},
            "checks": [c.to_dict() for c in checks]}


# --- the alert itself: one issue per regression, assigned to the gardener ---------------------

LABEL = "perf-regression"


def marker(c: dict) -> str:
    """Names one regression: the repo, the benchmark and the first of its regressed commits."""
    return f"<!-- qq-perf-alert: {c['repo']}/{c['benchmark']}/{c['recent'][0]['commit']} -->"


def issue_title(c: dict) -> str:
    worst = min(x["change_pct"] for x in c["recent"])
    return f"[qq perf] {c['repo']} {c['benchmark']}: {c['value']} up {worst:g}% from {c['recent'][0]['commit'][:12]}"


def issue_body(c: dict) -> str:
    rows = "\n".join(f"| `{x['commit'][:12]}` | {x['value']:g} {c['unit']} | +{x['change_pct']:g}% | {x['run'] or '-'} |"
                      for x in c["recent"])
    return (f"{marker(c)}\n"
            f"quirq infra perf (V1-PRF-01) sees a sustained regression in `{c['benchmark']}` on "
            f"`{c['repo']}` main.\n\n"
            f"Rule: the newest {RECENT} records are each at least {c['threshold_pct']:g}% "
            f"(infra-config perf.toml `alert_regression_pct`) over the median of the {BASELINE} before "
            f"them ({c['baseline_median']:g} {c['unit']}) and above their max ({c['baseline_max']:g}).\n\n"
            f"| Commit | {c['value']} | vs baseline | Perf run |\n|---|---|---|---|\n{rows}\n\n"
            f"The culprit is in the commits up to `{c['recent'][0]['commit'][:12]}`; these are single runs on "
            f"shared runners, so confirm before reverting. Close this issue with what you found.\n")


class LocalIssues:
    """Issues as files, for tests and offline runs."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def find(self, mark: str) -> str:
        for p in sorted(self.root.glob("*.md")) if self.root.is_dir() else []:
            if p.read_text().startswith(mark):
                return f"local://{p.name}"
        return ""

    def open(self, title: str, body: str, label: str, assignees: list[str]) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        n = len(list(self.root.glob("*.md"))) + 1
        (self.root / f"{n}.md").write_text(body)
        (self.root / f"{n}.json").write_text(__import__("json").dumps(
            {"title": title, "label": label, "assignees": assignees}))
        return f"local://{n}.md"


class GitHubIssues:
    """Issues in this repo (GITHUB_REPOSITORY) with the job's token (issues: write only)."""

    API = "https://api.github.com"

    def __init__(self, repo: str, token: str):
        self.repo, self.token = repo, token

    def _call(self, method: str, path: str, body: dict | None = None):
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, None
        except (urllib.error.URLError, TimeoutError) as e:
            raise AlertError(f"GitHub API {method} {path}: {e}") from None

    def find(self, mark: str) -> str:
        for page in range(1, 11):
            status, issues = self._call("GET", f"/repos/{self.repo}/issues?labels={LABEL}&state=all"
                                               f"&per_page=100&page={page}")
            if status != 200:
                raise AlertError(f"{self.repo}: looking for an earlier alert: HTTP {status}; opening none")
            for i in issues:
                if (i.get("body") or "").startswith(mark):
                    return i["html_url"]
            if len(issues) < 100:
                return ""
        raise AlertError(f"{self.repo}: more than 1000 {LABEL} issues; opening none")

    def open(self, title: str, body: str, label: str, assignees: list[str]) -> str:
        self._call("POST", f"/repos/{self.repo}/labels",
                   {"name": label, "color": "d93f0b", "description": "quirq infra perf regression (V1-PRF-01)"})
        status, issue = self._call("POST", f"/repos/{self.repo}/issues",
                                   {"title": title, "body": body, "labels": [label], "assignees": assignees})
        if status != 201:
            raise AlertError(f"{self.repo}: opening the alert issue: HTTP {status} (the token needs issues: write)")
        return issue["html_url"]


def file_alerts(report: dict, issues, assignees: list[str]) -> list[str]:
    """One issue per regression, never two: an earlier issue with its marker (open or closed) is kept."""
    out = []
    for c in report["checks"]:
        if c["state"] != "regressed":
            continue
        url = issues.find(marker(c))
        out.append(url or issues.open(issue_title(c), issue_body(c), LABEL, assignees))
    return out
