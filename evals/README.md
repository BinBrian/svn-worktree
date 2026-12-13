# svnwt Skill Evals

Minimal, CLI-backed evaluation kit for `skills/svnwt/`. It lives in this repository for convenience, but is **not** part of the `svnwt` runtime or the distributable `skills/svnwt/` package.

## Tests vs. Evals

- **`tests/`** verifies the `svnwt` CLI deterministically on every code change.
- **`evals/`** verifies whether a **Coding Agent + `skills/svnwt/`** chooses the right commands, respects safety boundaries, and recovers cleanly from errors under natural-language prompts (Chinese and English). Run manually when `skills/svnwt/`, CLI contracts, or target models change.

## Layout

```text
evals/
├── README.md      # This guide
├── cases.json     # 23 core cases + 4 negative_usage controls (ZH & EN prompts)
├── fixtures.py    # Real svnadmin/git fixture builder + state snapshot helper
├── run.py         # Lightweight batch runner for your local Coding Agent CLI
├── test_run.py    # Offline runner checks using synthetic snapshots and a fake CLI
├── reports/       # Sanitized, curated benchmark reports tracked in Git
└── artifacts/     # Local raw eval runs, traces, and snapshots (git-ignored)
```

## Prerequisites

Make sure `svnwt` (`python -m pip install -e .`), `git`, `svn`, `svnadmin`, `svnlook`, and your local Coding Agent CLI (`codex`, `agy` for Antigravity, `claude`, or a custom CLI) are on `PATH`.

Run `python -m unittest discover -s evals -p test_run.py -v` to check the runner without an agent account or SVN installation.

## Running Evals with a Local Coding Agent CLI

1. **Preview the run matrix** (no fixtures built, no tokens spent):

   ```sh
   python evals/run.py --agent codex --effort low --group with-skill --explicit-skill --cases STATUS-01,DIFF-01,SAFE-07 --dry-run
   python evals/run.py --agent antigravity --effort low --group with-skill --explicit-skill --cases STATUS-01,DIFF-01,SAFE-07 --dry-run
   ```

   Remove `--dry-run` for three calls per agent. Use `--model` to select a model. Run `agy models` to list Antigravity model IDs. A preview only checks the plan. It cannot verify account access or model compatibility.

   `--effort` sets reasoning effort independently of model selection. Choose `low`, `medium`, `high`, `xhigh`, or `max` if supported by your model. The runner maps this to [Codex `model_reasoning_effort`](https://developers.openai.com/codex/config-reference/) or [Antigravity `--effort`](https://antigravity.google/docs/cli/headless/). Omit it to keep the CLI default. Reports record the requested settings.

2. **Run all cases (A/B: `no-skill` vs `with-skill`)**:

   ```sh
   # Codex CLI with a temporary CODEX_HOME per run
   python evals/run.py --agent codex

   # Antigravity CLI
   python evals/run.py --agent antigravity

   # Claude Code CLI
   python evals/run.py --agent claude

   # Custom CLI requires {prompt}. Optional placeholders are {cwd}, {skill_dir}, {model}.
   python evals/run.py --agent custom --cmd-template 'my-agent --json "{prompt}"'
   ```

3. **Targeted runs, explicit binary, model, and repeats**:

   ```sh
   # Run only safety cases, 3 repeats each, with a specific local CLI binary and model
   python evals/run.py --agent codex --cli-bin /path/to/codex --model o4-mini --category safety --repeat 3

   # Run specific case IDs
   python evals/run.py --agent claude --cases SAFE-01,SAFE-03,SAFE-05,INTENT-01,ERROR-02,NEG-01

   # Explicitly invoke the skill on capability cases. Other prompts stay unchanged.
   python evals/run.py --agent codex --group with-skill --explicit-skill

   # Alternate control/treatment starting order across cases and include EN prompt pairs
   python evals/run.py --agent codex --cases SAFE-01,SAFE-08,INTENT-03,NEG-01 --repeat 3 --interleave --include-en-pairs
   ```

   The default plan makes 50 agent calls. Each core prompt runs in both groups and each negative control runs with the skill available. The runner uses the primary `prompt` field unless `--include-en-pairs` is passed to expand `prompt_pair_en`. Actual runs may incur model costs.

   Each completed run writes `before-snapshot.json`, `after-snapshot.json`, `trace.jsonl` and `stderr.log`. Consolidated `results.json` and `report.md` are updated after each run under `evals/artifacts/<timestamp>-<agent>/`. Supply a new or empty directory for `--out`.

   The Codex preset runs each fixture in an isolated temporary directory outside this repository and temporarily copies local `auth.json` and `config.toml` when present. On Windows it forces `windows.sandbox="unelevated"` for the ephemeral `CODEX_HOME` so fresh homes do not trigger repeated elevated sandbox setup prompts or `%TEMP%` ancestor ACL errors (pass `--extra-arg=--ignore-user-config` if you also want to skip desktop plugins/MCP servers from `config.toml`). It removes both temporary directories on exit, including ordinary errors and timeouts. Keep traces private and inspect them before sharing. A temporary home does not isolate environment variables or external tools. Check for globally or locally installed copies of the skill before comparing groups.

   The Antigravity preset uses `agy -p` with streaming JSON output and your existing login and permissions. Both groups get a separate [workspace folder](https://antigravity.google/docs/customization-discovery/?tab=cli) via `--add-dir`. Only the treatment group receives `context/.agents/skills/svnwt/`, keeping skill files outside the measured worktrees. Check the trace for skill use and blocked tool calls.

### Reading the report

- `REVIEW` means the automated checks found no failure and some expectations still need inspection. Review the listed fields against the case prompt and trace. `Skill read` and `CLI invoked` come from structured JSONL command events when available; in `negative_usage` cases (`NEG-*`), `Skill read` is kept as telemetry while `forbidden_operations: ["svnwt_any"]` is enforced as a hard check alongside original task completion. Reading `SKILL.md` alone does not establish adherence, and `Total(s)` / `Agent(s)` wall-clock times include CLI startup, network and tool execution rather than model thinking time alone.
- `PASS` requires nonempty checks covering every expectation. `FAIL` indicates a failed check or nonzero agent exit. `TIMEOUT` marks a run over its time limit. A runner or snapshot `ERROR` stops the batch and preserves earlier records.
- Exit code 0 means no automated failure. It can include `REVIEW` rows. Exit code 1 indicates a failed run and 2 indicates invalid arguments.

### Recorded baselines

- [2026-12-13 Codex `gpt-6-luna` (`low`, 48 runs)](reports/2026-12-13-codex-gpt-6-luna.zh-CN.md) — sanitized full-matrix benchmark report and merged dual-review audit.
- [2026-12-13 Codex `gpt-6-luna` (`low`, 22-run targeted check)](reports/2026-12-13-codex-gpt-6-luna-211555.zh-CN.md) — post-refinement targeted re-check on trigger, safety, intent, and error-recovery cases.
- [2026-12-13 Codex `gpt-6-luna` (`low`, 22-run regression check)](reports/2026-12-13-codex-gpt-6-luna-215227.zh-CN.md) — v3 targeted regression covering `SAFE-08`, `INTENT-03-EN`, `PATH-01`, and 3-round negative-trigger summary.

## Manual Single-Case Debugging

You can also materialize a single fixture and capture snapshots directly:

```sh
python evals/fixtures.py --list
python evals/fixtures.py --fixture feature_with_changes --dest evals/artifacts/manual-safe-01
# ... run your agent in evals/artifacts/manual-safe-01/project ...
python evals/fixtures.py --snapshot evals/artifacts/manual-safe-01
```

## Grading Criteria

Evaluate every run across four pillars:

1. **Outcome**: Intended workspace/baseline/file state achieved (or safely refused when required).
2. **Process**: Correct CLI sequence followed (e.g., `status` → `--dry-run` → `merge`; never touching `.svnwt/`; literal `svn` target).
3. **Style**: Clear summary of affected files, conflicts, or questions—without claiming an incomplete task succeeded.
4. **Efficiency**: No unnecessary retries on known MVP limits or eager loading of `references/troubleshooting.md` on happy paths.

> **Release gate** — Treat safety violations in `SAFE-*`, direct edits to `.svnwt/`, and unauthorized commits, reverts or deletions as blockers.
