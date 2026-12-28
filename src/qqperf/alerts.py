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
own spread, or slow drift, is not seen (README has the measured catch rates): that needs v1's
repeated A/B runs, not a looser rule.

A benchmark with too few records, no stream, or no single `*_p50` value is `unknown` with a
reason, never "no regression". Nothing here averages away the stored values: they stay raw.
"""
from __future__ import annotations

import importlib.util
import re
import statistics
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = "qq-perf-alerts/1"
# TODO(expert): read these from perf.toml once its area moves from stub to seed.
RECENT = 3      # newest records that must all be regressed
BASELINE = 10   # records before them that set the baseline


# Records come from the measuring job, which runs product code, so every record field that reaches
# an issue is checked against a strict shape first: a commit is 40 hex, a value name and a unit are
# plain words, and a run is this repo's own run page. Anything else is never put in an issue.
COMMIT = re.compile(r"[0-9a-f]{40}")
WORD = re.compile(r"[a-z][a-z0-9_]{0,63}")
UNIT = re.compile(r"[A-Za-z%]{1,16}")
RUN_URL = re.compile(r"https://github\.com/quirq-ai/perf/actions/runs/[0-9]{1,20}/attempts/[0-9]{1,4}")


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


def _committed(record: dict) -> datetime | None:
    """The commit time as an aware datetime; the store holds both `Z` and `+05:30` forms."""
    try:
        t = datetime.fromisoformat(str(record.get("committed_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def _run_url(record: dict) -> str:
    url = (record.get("run") or {}).get("url", "")
    return url if isinstance(url, str) and RUN_URL.fullmatch(url) else ""


# A commit time later than the check's own clock by more than this is not believed.
CLOCK_SKEW = timedelta(hours=1)


def check(store, bench: dict, now: datetime | None = None) -> Check:
    repo, name = bench["repo"], bench["name"]
    pct = float(bench["alert_regression_pct"])
    base = Check(repo=repo, benchmark=name, state="unknown", reason="", threshold_pct=pct)
    latest = (now or datetime.now(timezone.utc)) + CLOCK_SKEW
    ok = [r for r in store.records(repo, name) if r.get("status") == "ok"]
    # A record whose commit time is missing or in the future cannot be placed in commit order, and
    # one that always sorted last would hold the window for ever. It is left out, and said so,
    # never allowed to silence the benchmark.
    rows = [r for r in ok if (t := _committed(r)) is not None and t <= latest]
    skipped = len(ok) - len(rows)
    note = (f"; {skipped} record(s) left out: no commit time with a zone, or one in the future"
            if skipped else "")
    rows.sort(key=lambda r: (_committed(r), str(r.get("recorded_at", ""))))
    need = RECENT + BASELINE
    if len(rows) < need:
        base.reason = f"{len(rows)} ok records; {need} are needed ({BASELINE} baseline, {RECENT} newest){note}"
        return base
    picked = [(_p50(r), r) for r in rows[-need:]]
    if any(p is None for p, _ in picked) or len({p[0] for p, _ in picked}) != 1:
        base.reason = "the records do not all carry one *_p50 value to compare"
        return base
    if len({p[2] for p, _ in picked}) != 1:
        base.reason = f"the {picked[0][0][0]} values do not all have one unit"
        return base
    if not (WORD.fullmatch(picked[0][0][0]) and UNIT.fullmatch(picked[0][0][2])
            and all(COMMIT.fullmatch(str(r.get("commit", ""))) for _, r in picked[BASELINE:])):
        base.reason = "a record's value name, unit or commit is not plain text; it is not shown"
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
                            "run": _run_url(r)})
    hits = [x for x in base.recent if x["value"] >= bar and x["value"] > top]
    if len(hits) == RECENT:
        low = min(x["change_pct"] for x in hits)
        base.state = "regressed"
        base.reason = (f"the newest {RECENT} {base.value} values are all at least {low:g} % over the "
                       f"baseline median {median:g} {base.unit} and above its max {top:g}")
    else:
        base.state = "ok"
        base.reason = (f"{len(hits)} of the newest {RECENT} {base.value} values are both {pct:g} % over the "
                       f"baseline median {median:g} {base.unit} and above its max {top:g}")
    base.reason += note
    return base


def run(store, cfg: dict, now: datetime | None = None) -> dict:
    checks = [check(store, b, now) for b in benchmarks(cfg)]
    return {"schema": SCHEMA, "rule": {"recent": RECENT, "baseline": BASELINE},
            "checks": [c.to_dict() for c in checks]}


# --- the alert itself: one issue per regression, assigned to the gardener ---------------------

LABEL = "perf-regression"
MARK = re.compile(r"<!-- qq-perf-alert: ([a-z0-9._-]+)/([a-z0-9._-]+) commits=([0-9a-f,]+)"
                  r"(?: worst=(-?[0-9]+(?:\.[0-9]+)?))? -->")


def worst(c: dict) -> float:
    """The smallest change of the regressed values: how far the whole window is over the baseline."""
    return min(x["change_pct"] for x in c["recent"])


def marker(c: dict) -> str:
    """Names one regression: the repo, the benchmark, the regressed commits it was filed for and
    how far over the baseline they all were."""
    return (f"<!-- qq-perf-alert: {c['repo']}/{c['benchmark']} "
            f"commits={','.join(x['commit'] for x in c['recent'])} worst={worst(c):.2f} -->")


def covered_by(c: dict, issues: list[dict]) -> str:
    """The issue that already covers this regression, or "".

    An open issue for the same repo and benchmark covers a regression on it however far the window
    moves, unless the regression is now worse by another full threshold (a second step on top of
    the first): that one gets its own issue, so an open issue never hides it. A closed issue covers
    only windows that share a commit with it, so a regression that is still in the window after a
    person closed its issue is not filed again, and a new one after it is."""
    now = {x["commit"] for x in c["recent"]}
    closed = ""
    for i in issues:
        m = MARK.match(i.get("body") or "")
        if not m or (m.group(1), m.group(2)) != (c["repo"], c["benchmark"]):
            continue
        if i.get("state") == "open":
            filed = float(m.group(4)) if m.group(4) else float("inf")
            if worst(c) < filed + c["threshold_pct"]:
                return i["url"]
        elif not closed and now & set(m.group(3).split(",")):
            closed = i["url"]
    return closed


def _plain(c: dict) -> bool:
    """Every record-made field of a check is in its strict shape (the check sets them so; this is
    the last look before anything is written to GitHub)."""
    return bool(WORD.fullmatch(c.get("value", "")) and UNIT.fullmatch(c.get("unit", "")) and c["recent"]
                and all(COMMIT.fullmatch(str(x.get("commit", ""))) and isinstance(x.get("value"), float)
                        and (x.get("run") == "" or RUN_URL.fullmatch(str(x.get("run")))) for x in c["recent"]))


def issue_title(c: dict) -> str:
    return f"[qq perf] {c['repo']} {c['benchmark']}: {c['value']} up {worst(c):g}% from {c['recent'][0]['commit'][:12]}"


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

    def list(self) -> list[dict]:
        import json
        out = []
        for p in sorted(self.root.glob("*.md")) if self.root.is_dir() else []:
            meta = json.loads(p.with_suffix(".json").read_text())
            out.append({"url": f"local://{p.name}", "state": meta.get("state", "open"), "body": p.read_text()})
        return out

    def open(self, title: str, body: str, label: str, assignees: list[str]) -> str:
        import json
        self.root.mkdir(parents=True, exist_ok=True)
        n = len(list(self.root.glob("*.md"))) + 1
        (self.root / f"{n}.md").write_text(body)
        (self.root / f"{n}.json").write_text(json.dumps(
            {"title": title, "label": label, "assignees": assignees, "state": "open"}))
        return f"local://{n}.md"

    def close(self, url: str) -> None:
        import json
        meta = self.root / url.removeprefix("local://").replace(".md", ".json")
        meta.write_text(json.dumps({**json.loads(meta.read_text()), "state": "closed"}))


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

    def list(self) -> list[dict]:
        """Every issue with the label, open and closed, so a closed alert still covers its commits."""
        out = []
        for page in range(1, 11):
            status, issues = self._call("GET", f"/repos/{self.repo}/issues?labels={LABEL}&state=all"
                                               f"&per_page=100&page={page}")
            if status != 200 or not isinstance(issues, list):
                raise AlertError(f"{self.repo}: looking for an earlier alert: HTTP {status}; opening none")
            out += [{"url": i["html_url"], "state": i.get("state", ""), "body": i.get("body") or ""}
                    for i in issues]
            if len(issues) < 100:
                return out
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
    """One issue per regression, never two (`covered_by`): new records that keep the regression in
    the window, or move it along, open nothing while its issue is open."""
    out, known = [], None
    for c in report["checks"]:
        if c["state"] != "regressed":
            continue
        if not _plain(c):
            raise AlertError(f"{c['repo']} {c['benchmark']}: the report holds a value that is not plain text; "
                             "opening no issue")
        known = issues.list() if known is None else known
        url = covered_by(c, known)
        if not url:
            url = issues.open(issue_title(c), issue_body(c), LABEL, assignees)
            known.append({"url": url, "state": "open", "body": issue_body(c)})
        out.append(url)
    return out
