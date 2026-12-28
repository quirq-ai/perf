# perf

Part of **quirq infra** ("qq"), quirq-ai's CI/CD system for repos in any language. This repo records
performance on every post-submit commit, so v1 can alert on regressions and v2 can bisect them.

**Chromium counterpart:** the chrome.perf waterfall, the perf dashboard and Pinpoint. v0 only
records numbers; it does not alert or bisect.

## How it works (v0)

- Every number is stored raw, with its unit and the runner type it was measured on, because shared
  CI runners are noisy. Comparing numbers is v1's job.
- The benchmarks are declared in `quirq-ai/infra-config` (`config/perf.toml`): `xo-space-server-start`
  and `innernet-search`. Kind-specific `bench` code belongs in `quirq-ai/recipes` adapters, not here.
- Every record is written as a `quirq-ai/test-pipelines` results bundle: a Run for the measured
  repo and commit with one Result (`perf::<metric>`) whose `metrics` hold the values as
  `{value, unit}`, and a `raw` JSON with the runner type, toolchains and any raw samples. Its
  scorecard workflow collects them into the results store (V0-TST-02).
- v0 numbers are a record, not a regression signal: one measurement per commit on shared runners,
  few samples, no baseline run beside it. Do not gate or alert on them; that needs v1's repeated,
  A/B runs.

Plan and every v0 item: [quirq-ai/infra-config](https://github.com/quirq-ai/infra-config),
`docs/plan.md` and `docs/v0.md`.

## The perf workflow

`.github/workflows/perf.yml` runs every 30 minutes (or on dispatch). For each measurement it takes
the newest commit on the product repo's `main` (first parent) that has no record yet, so a backlog
drains one commit per run (48 runs a day at best; fewer when runs are slow, delayed or retrying
failures). Every commit on `main` since the oldest one recorded is owed a record and stays pending
until it has one, however far back it falls: no commit drops out of a window. The delay has no
bound while main lands faster than runs measure (newest first, so the oldest wait longest), a
commit that fails three times is given up, and commits that landed before perf first measured a
stream are not owed one. Each run writes the backlog (`qqperf backlog`) to its summary and warns
when more than a day of runs is pending:

| Metric | Item | Repo | What |
|---|---|---|---|
| `build-size` | V0-PRF-02 | innernet | the `.next` output: client static bytes and files, JS and CSS raw and gzipped, fonts, server bytes, total without cache, traces and build-time chunks, the JS every route loads first, legacy polyfills apart |
| `xo-space-server-start` | V0-PRF-01 | xo-space | seconds from starting the server until it answers, over 5 starts (p50, p90, min, max) |
| `innernet-search` | V0-PRF-01 | innernet | milliseconds per search request on the demo build (fixed committed index), 30 requests over 3 queries |

Builds and benchmarks go through recipes' adapters (`build`, and `bench` with `params.bench`), on
the pinned Python, Node and pnpm. A failed build or benchmark is recorded as failed and retried by
later runs, up to three failed records per commit. GitHub turns off a scheduled workflow after 60
days without repo activity; re-enable it in the Actions tab.

Each record goes two places. This repo's [`perf-data`](../../tree/perf-data) branch keeps the
records as JSON Lines, one file per repo and metric (schema `qq-perf-record/1`); it is also how a
run knows what is already measured. Lines are never edited, and a commit gets at most one `ok`
record. The results store is the system of record: `.github/workflows/perf-publish.yml` turns the
records each perf run stored into results bundles (`qq-results-*` artifacts) for the scorecard to
collect.

Trust: the `measure` jobs run product code and its dependencies, so they get read access only and
their records are claims. They upload only a ledger. The `store` job, which runs no product code,
accepts a ledger only for its own leg's repo and metric, only for commits still pending on that
repo's `main`, only for records naming this run, and only finite values of at least 0, then pushes
`perf-data`. perf-publish runs after perf completes, from the default branch, only for a run of
perf.yml whose commit is on `main` while no tag is named `main`, reads only `perf-data`, and is the
only workflow that uploads results bundles; test-pipelines collects perf bundles from it alone.
The tag check holds only while perf-publish runs, so whoever can push to `perf-data` or create a
`main` tag can still publish numbers, until rulesets protect both (S13).

```sh
qqperf pending --store DIR --repo innernet --checkout PATH        # landed commits with no record
qqperf backlog --store DIR --repo innernet --checkout PATH        # how many are owed, and the oldest
qqperf record build-size --store DIR --repo innernet --checkout PATH --dist PATH/.next --runner LABEL
qqperf history --store DIR --repo innernet [--value static_js_gzip_bytes] [--json]
qqperf merge --store DIR --from DIR --repo innernet [--metric M] [--commit SHA]... [--run-url URL]
qqperf record bench --store DIR --repo xo-space --checkout PATH --benchmark xo-space-server-start \
  --target server --bench-dir OUT/bench --runner LABEL
qqperf bundle --store DIR --repo innernet --metric build-size --run-url URL --results-out DIR
qqperf manifest --base repo.toml --target app --params '{"bench": {...}}' --out bench.toml
```

## Regression alerts (V1-PRF-01)

After each perf run on main, `.github/workflows/perf-alerts.yml` runs `qqperf alerts` on the
`perf-data` records for every benchmark in infra-config's `perf.toml` (read at the `pins.toml`
commit), on each record's one `*_p50` value:

- **regressed** when each of the newest 3 ok records is at least `alert_regression_pct` (10)
  above the median of the 10 before them *and* above every one of those 10;
- **unknown** with a reason when there are fewer than 13 ok records or no single `*_p50` value
  (innernet-search has 12 today), never "no regression";
- **ok** otherwise.

Each regression opens one issue in this repo, labelled `perf-regression`, assigned to the gardener
rotation (the policy-owner while infra-config's rotation is empty), with the commits, values and
perf runs. While that issue is open, nothing else is filed for the benchmark, however many new
records keep it regressed, unless the regression grows by another full threshold (a second step
on top of the first), which gets its own issue; once it is closed, only a regression on commits
it does not name opens a new one. A record whose commit time is missing or in the future is left
out of the stream (the check says how many), so one bad record cannot silence a benchmark. The job runs no product code, installs nothing, and its token can only write issues.
Records come from the job that runs product code, so the issue shows only what has a strict
shape: 40-hex commits, a plain value name and unit, and this repo's own run pages; a record with
anything else makes its benchmark `unknown` and files nothing.

Why the second condition: these are single runs on shared runners. On xo-space's stored
server-start records the newest value alone was 10 % over the median of the 5 before it in 9 of
36 cases; with the rule above none of the points alerts (a test replays them). What it catches,
measured by planting steps into streams (2026-12-28 audit):

| Step | Caught |
|---|---|
| 10 %, on a quiet stream with no noise | always |
| 10 %, with 1-5 % noise | about a quarter of the time |
| 20 %, with up to 3 % noise | almost always |
| 10 % / 50 % / 2x, planted into the real xo-space history | 5 / 19 / 24 of 30 positions |

So on today's runners it is a large-step alarm, not a 10 % detector: once the first slow record
enters the baseline its max rises, leaving one or two chances to alert. Slow drift (1 % a commit)
is never seen, since each window's baseline moves with it. Both need v1's repeated A/B runs on
one machine, not a looser threshold.

```sh
qqperf alerts --store DIR --config INFRA_CONFIG [--json] [--out FILE] [--file-issues | --issues-dir DIR] [--strict]
```

Exit 0 no regression, 3 a regression (filed when asked), 2 the check could not run (or, with
`--strict`, a benchmark could not be judged). 1 is any uncaught error; the workflow treats
everything but 0 and 3 as a failed job.

## Bundle-size budget (V1-PRF-02)

`qqperf budget` measures a change's own `.next` output with the same code as the `build-size`
record and fails when a budgeted value is over its limit, or cannot be measured (missing is never
within budget). The limits are infra-config's `perf.toml` `[[budget]]` for the repo, in bytes per
build-size value (for innernet: `shared_first_load_js_gzip_bytes`, the JS every route loads
first, and `static_js_gzip_bytes`).

Generated presubmits run it through this repo's composite action, right after the build, so it is
part of the repo's required check:

```yaml
- uses: quirq-ai/perf/budget@<commit>
  with:
    dist: .next
    limits: '{"shared_first_load_js_gzip_bytes": 143000}'
```

The action runs `tools/qqperf` from source on the runner's python3: nothing is installed and no
token is used. It writes a table to the job summary. Presubmit checks that a planted size jump
fails.

```sh
qqperf budget --dist PATH/.next --limits '{"static_js_gzip_bytes": 256000}' [--json-out FILE]
```

## v0 status

| Item | What | PR | State |
|---|---|---|---|
| V1-PRF-01 | Trend and threshold alerts to the gardener | this branch | in review |
| V1-PRF-02 | Bundle-size budget as a check (`budget` action) | this branch | in review; generated into presubmits by infra-config |
| V0-PRF-02 | Build-size record for Next.js apps | #2 | merged; innernet history on [`perf-data`](../../blob/perf-data/innernet/build-size.jsonl) since run [37202550498](../../actions/runs/37202550498) |
| V0-PRF-01 | `bench` capability and storage | recipes#10, #4, #5 | merged; first records from run [37204645471](../../actions/runs/37204645471), in test-pipelines' results store. Polls `main` until product post-submit exists (V0-GAR-01) |

As of 2026-10-07, the newest record on `perf-data` is from 2026-10-05 (run 37359203431): GitHub is
throttling the scheduled runs, so commits since then are still pending.

## Working here

See [AGENTS.md](AGENTS.md). Run the checks with `python -m pytest`.

## Licence

[Apache-2.0](LICENSE).
