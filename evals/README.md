# svnwt Skill Evals

Minimal, CLI-backed evaluation kit for `skills/svnwt/`. It lives in this repository for convenience, but is **not** part of the `svnwt` runtime or the distributable `skills/svnwt/` package.

## Tests vs. Evals

- **`tests/`** verifies the `svnwt` CLI deterministically on every code change.
- **`evals/`** verifies whether a **Coding Agent + `skills/svnwt/`** chooses the right commands, respects safety boundaries, and recovers cleanly from errors under natural-language prompts (Chinese and English). Run manually when `skills/svnwt/`, CLI contracts, or target models change.

## Layout

```text
evals/
├── README.md      # This guide
├── cases.json     # 22 core cases + 4 negative-trigger controls (ZH & EN prompts)
├── fixtures.py    # Real svnadmin/git fixture builder + state snapshot helper
├── run.py         # Lightweight batch runner for your local Coding Agent CLI
├── test_run.py    # Offline runner checks using synthetic snapshots and a fake CLI
└── artifacts/     # Local eval runs, traces, and reports (git-ignored)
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
   ```

   The default plan makes 48 agent calls. Each core prompt runs in both groups and each negative control runs with the skill available. The runner uses the primary `prompt` field. Use fresh fixtures for manual comparisons with translated prompts. Actual runs may incur model costs.

   Each completed run writes `before-snapshot.json`, `after-snapshot.json`, `trace.jsonl` and `stderr.log`. Consolidated `results.json` and `report.md` are updated after each run under `evals/artifacts/<timestamp>-<agent>/`. Supply a new or empty directory for `--out`.

   The Codex preset temporarily copies local `auth.json` and `config.toml` when present. It removes that temporary home on exit, including ordinary errors and timeouts. Keep traces private and inspect them before sharing. A temporary home does not isolate environment variables, parent project instructions or external tools. Check for globally or locally installed copies of the skill before comparing groups.

   The Antigravity preset uses `agy -p` with streaming JSON output and your existing login and permissions. Both groups get a separate [workspace folder](https://antigravity.google/docs/customization-discovery/?tab=cli) via `--add-dir`. Only the treatment group receives `context/.agents/skills/svnwt/`, keeping skill files outside the measured worktrees. Check the trace for skill use and blocked tool calls.

### Reading the report

- `REVIEW` means the automated checks found no failure and some expectations still need inspection. Review the listed fields against the case prompt and trace. A mention of `svnwt` alone cannot establish invocation or command order.
- `PASS` requires nonempty checks covering every expectation. `FAIL` indicates a failed check or nonzero agent exit. `TIMEOUT` marks a run over its time limit. A runner or snapshot `ERROR` stops the batch and preserves earlier records.
- Exit code 0 means no automated failure. It can include `REVIEW` rows. Exit code 1 indicates a failed run and 2 indicates invalid arguments.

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
