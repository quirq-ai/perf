"""V1-PRF-02: a bundle-size budget for Next.js builds, as a check that fails a change.

The budget is infra-config's perf.toml `[[budget]]` for the repo: a byte limit per build-size
value (`size.next_build`'s names, such as `shared_first_load_js_gzip_bytes`). The check measures
the change's own `.next` output the same way perf records it, and fails when any budgeted value is
over its limit, or when a budgeted value cannot be measured (missing is never within budget).
Generated presubmits run it after the build through this repo's `budget` action, so it is part of
the repo's required check.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from qqperf import size

SCHEMA = "qq-perf-budget/1"


class BudgetError(Exception):
    """The budget itself is unusable. The message says what to fix."""


@dataclass
class Line:
    value: str
    limit: int
    measured: int | None
    over: bool

    @property
    def used_pct(self) -> float | None:
        return None if self.measured is None else round(self.measured / self.limit * 100, 1)


def parse_limits(text: str) -> dict[str, int]:
    try:
        limits = json.loads(text)
    except ValueError as e:
        raise BudgetError(f"--limits is not JSON: {e}") from None
    if not isinstance(limits, dict) or not limits:
        raise BudgetError("--limits must be a non-empty JSON object of value name to byte limit")
    for k, v in limits.items():
        if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise BudgetError(f"limit {k!r}: {v!r} must be a positive whole number of bytes")
    return limits


def check(dist: Path, limits: dict[str, int]) -> tuple[bool, list[Line]]:
    measured = {v["name"]: v["value"] for v in size.next_build(Path(dist))}
    lines = []
    for name, limit in sorted(limits.items()):
        got = measured.get(name)
        lines.append(Line(name, limit, got, got is None or got > limit))
    return not any(x.over for x in lines), lines


def report(ok: bool, lines: list[Line]) -> str:
    rows = "\n".join(
        f"| `{x.value}` | {x.limit:,} | {'not measured' if x.measured is None else f'{x.measured:,}'} | "
        f"{'' if x.used_pct is None else f'{x.used_pct:g}%'} | {'over' if x.over else 'ok'} |" for x in lines)
    return (f"## Bundle-size budget (V1-PRF-02): {'within budget' if ok else 'OVER BUDGET'}\n\n"
            "| Value | Limit (bytes) | This change | Used | |\n|---|---|---|---|---|\n" + rows + "\n\n"
            "Limits come from infra-config `config/perf.toml` `[[budget]]`; raising one is a config PR.\n")


def to_json(ok: bool, lines: list[Line]) -> str:
    return json.dumps({"schema": SCHEMA, "ok": ok,
                       "values": [{**asdict(x), "used_pct": x.used_pct} for x in lines]},
                      indent=2, sort_keys=True) + "\n"
