# svnwt Skill Evals

CLI-backed evaluation kit for `skills/svnwt/`. It verifies whether a Coding Agent + `skills/svnwt/` chooses the right commands, respects safety boundaries, and recovers cleanly from errors in disposable local SVN/Git repositories.

Not part of the `svnwt` runtime or the distributable `skills/svnwt/` package.

## Layout

```text
evals/
├── README.md      # This guide
├── cases.json     # Core and negative_usage eval cases (ZH & EN prompts)
├── fixtures.py    # Real svnadmin/git fixture builder and state snapshot tool
├── run.py         # Batch runner for local Coding Agent CLIs
├── test_run.py    # Offline unit tests for the runner
├── reports/       # Sanitized audit reports and cross-model comparisons
└── artifacts/     # Local raw traces, snapshots, and run reports (git-ignored)
```

## Quick Start

Requires `svnwt` (`python -m pip install -e .`), `git`, `svn`, `svnadmin`, `svnlook`, and a local Coding Agent CLI (`codex`, `agy`, `claude`, or a custom CLI) on `PATH`.

```sh
# 1. Verify the runner offline (no agent account or SVN required)
python -m unittest discover -s evals -p test_run.py -v

# 2. Preview the run plan without invoking any agent
python evals/run.py --agent codex --cases STATUS-01,DIFF-01 --dry-run

# 3. Run A/B evals (no-skill vs with-skill) with a local agent CLI
python evals/run.py --agent codex
python evals/run.py --agent antigravity
python evals/run.py --agent claude
```

Run `python evals/run.py --help` and `python evals/fixtures.py --help` for full CLI options (`--model`, `--effort`, `--cases`, `--category`, `--repeat`, `--interleave`, `--include-en-pairs`, `--extra-arg`, `--cmd-template`, etc.).

## Outputs

- Raw per-run traces, before/after snapshots, `results.json`, and `report.md` are written under git-ignored `evals/artifacts/<timestamp>-<agent>/`.
- `REVIEW` indicates no automated failure; inspect `trace.jsonl` for expectations that require manual grading.
- Sanitized review reports are stored in [reports/](reports/).
