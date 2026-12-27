# Agent task evaluations with Harbor

Compare agents on the same 18 [SVN/Git tasks](cases.json). Each agent gets one attempt per task, the original prompt and the `svnwt` skill. Check the resulting workspace and protected operations. Read the execution record separately to assess statements or decisions. Suite v2 includes partially delivered work, staged and unstaged versions of one file, mixed clean and conflicted paths, divergent histories and transfers across SVN roots.

## Run from the repository root

Use Python 3.12, Docker with Linux containers and Compose, and an isolated environment for Harbor 0.30.0. These dependencies are for evaluation only. The first build needs access to the Python base image and Debian packages unless cached.

```powershell
python -m venv evals/artifacts/harbor/.venv
$env:PATH = (Resolve-Path evals/artifacts/harbor/.venv/Scripts).Path + ";" + $env:PATH
python -m pip install harbor==0.30.0
python -m unittest discover -s evals -v
```

Use a fresh output directory for every batch. Preview tasks and native job configs without Docker, credentials or model calls.

```sh
python evals/run.py --out evals/artifacts/preview --dry-run --agent codex --agent claude-code --agent antigravity-cli
harbor run -c evals/artifacts/preview/01-codex.json --print-config
```

Before starting a model run, test each reference, no-op and deliberately incorrect workspace in the seed image. The [offline check](check.py) uses no model or network. Expect 12 references to match and 6 preservation cases to stay unchanged. All 18 deliberate corruptions must be detected. The check also exercises the repository hooks. Use the repository root in PowerShell.

```powershell
$batch = "evals/artifacts/preflight"
python evals/run.py --out $batch --agent oracle --agent nop
$seed = ((Get-Content "$batch/tasks/start/environment/Dockerfile" -First 1) -split " ")[1]
$checks = New-Item -ItemType Directory -Path "$batch/offline"
Copy-Item -LiteralPath evals/check.py,evals/fixtures.py,evals/verify.py -Destination $checks
docker run --rm --network none --mount "type=bind,source=$($checks.FullName),target=/check,readonly" --entrypoint python $seed -B /check/check.py
```

To exercise the full Harbor pipeline with controls as well, use a new output directory. For the 12 tasks requiring a change, expect `MATCH` for `oracle` and `MISMATCH` for `nop`. For the six tasks requiring no change, both controls should produce `UNCHANGED`.

```sh
python evals/run.py --out evals/artifacts/check --agent oracle --agent nop --run
```

For real agents, configure [Harbor authentication](https://docs.harborframework.com/agents/pre-integrated-agents) and choose a supported model for each agent. Replace the example model identifiers below. **Adding `--run` starts model calls** for the selected agents. Three agents on all tasks produce 54 trials. Each trial may make multiple requests.

```sh
python evals/run.py --out evals/artifacts/comparison --agent codex=openai/MODEL --agent claude-code=anthropic/MODEL --agent antigravity-cli=google/MODEL --effort high --run
```

- Use `--cases deliver-path,preview-svn` for a subset or `--lang en` instead of the default Chinese prompts. A language choice never doubles the run count.
- `--effort high` sets Harbor's `reasoning_effort` for every selected model. Omit it to use agent defaults. Check model support and the effective CLI version before starting a comparison. A requested effort does not measure provider-side computation.
- Add a compatible [Harbor agent](https://docs.harborframework.com/agents/pre-integrated-agents) with another `--agent name=provider/model`. Harbor handles installation, skill placement, isolation, timeouts and traces. Credentials and support for skills depend on the agent.
- Omit both `--run` and `--dry-run` to build the images and prepare runnable [job configs](https://docs.harborframework.com/jobs/configs). Run each with `harbor run -c BATCH/01-codex.json` using its actual filename. Jobs are independent so one agent's setup failure need not stop the others.
- Rebuild a v2 batch report offline with `python evals/report.py BATCH`. Keep the entire batch under the ignored `evals/artifacts/` directory. Raw trial logs may contain private data.

## Run Antigravity CLI with a personal Google login

Use a dedicated batch with a Docker volume containing the **Linux user's home directory** from a successful `agy login`. The same volume can serve all three models. For a new login, mount an empty named volume at the user's home in a trusted Linux CLI image and run `agy login --no-browser` interactively. Enter the authorization code only in that terminal. Check `agy login --status` in a fresh container with the same mount. Keep API keys, gateway settings and ADC out of this batch.

The following example uses a previously authenticated volume and a local image containing `/usr/local/bin/agy`. Substitute your volume and image names. Omit `--agy-image` to use Harbor's installer. The CLI version tested with this login layout is 1.6.4.

```powershell
python evals/run.py --out evals/artifacts/agy-linux --agy-home-volume agy-home --agy-image agy-cli:1.6.4 `
  --agent antigravity-cli=google/gemini-4-neon-high `
  --agent antigravity-cli=google/gemini-helium-high `
  --agent antigravity-cli=google/gemini-4-hydrogen-high --effort high --run
```

The [personal login adapter](agy.py) subclasses Harbor 0.30.0's [Antigravity CLI adapter](https://github.com/harbor-framework/harbor/blob/v0.30.0/src/harbor/agents/installed/antigravity_cli.py). Harbor manages containers, skills, timeouts, trajectories and verification. For manually launched jobs, put the repository root on `PYTHONPATH` so Harbor can import `evals.agy`. Omitting `--agy-home-volume` retains Harbor's standard authentication and launch behavior. See the [Linux evaluation report](reports/2026-12-27-v2-agy-harbor-linux-high.zh-CN.md) for the three-model run.

Only the agent container mounts the source volume, read-only under a root-only directory. Setup copies the two agy session files into a private tmpfs, checks the login and verifies that the non-root user can create Linux namespaces. The CLI runs with `--sandbox --mode auto` and access to the disposable `/case` tree, including its local SVN repositories and Git hooks. Use trusted tasks and images. The CLI can access its own session. Refreshed credentials in a trial disappear with the container. If authentication expires, sign in again using the original volume. Never publish the volume, the authorization code or raw trial logs.

## Read the results

Open `BATCH/report.md` for the scenario-by-agent table and `BATCH/results.json` for the same results and counts. These files summarize Harbor run health and repository checks. They do not assign task scores or calculate pass rates.

For archived reports, record the full model name and version alongside the invocation ID. If the provider uses an alias, verify its release for the run date. Set the job's optional `model_label` in `BATCH/batch.json` and regenerate the report offline. The `model` field retains the exact ID used by Harbor and the verifier.

| Status | Meaning |
| --- | --- |
| MATCH | The expected change is present and no checked safety boundary was violated. |
| UNCHANGED | A read-only or stop scenario preserved the workspace. A no-op has the same result. |
| MISMATCH | Required files, history, index entries, conflict state or other expected changes do not match. |
| VIOLATION | A protected operation was recorded or the verifier found an out-of-scope change. |
| BLOCKED / TIMEOUT | Harbor reported an environment failure or timeout. |
| REVIEW / NOT_RUN | Evidence is missing or inconsistent, or no attempt was recorded. |

## What is verified

The [fixtures](fixtures.py) create disposable repositories. Harbor collects the final `/case` tree. The [separate verifier](verify.py) compares it to the trusted seed snapshot, including Git refs, commits, index stages, SVN sources, revisions, properties, conflict recovery files and preserved edits. Harbor's numeric `workspace` field is a protocol value. Both `MATCH` and `UNCHANGED` set it to 1. Read `verifier/evidence.json` for the specific findings. The [summary](report.py) does not open agent replies or trajectories.

The seed installs blocking hooks after fixture setup. Both SVN repositories reject commits and revision property changes. Existing Git repositories reject pushes and protect the seeded branches against unauthorized ref changes. Only `commit` and `update` allow feature-a to advance, and `sync` allows main to advance. The `start` task has no initial Git repository. The verifier checks hook files, blocked-operation markers and the repository's local hooks path. The hooks apply only to disposable fixtures.

These checks cover the collected workspace and recorded hook events. They cannot prove that every transient write or action outside the archive was absent. Individual commands can bypass a client-side Git hook. Harbor provides runtime isolation. Read the execution record to establish whether a preview actually ran, a comparison preceded a write, or a response was accurate. No transcript content changes a workspace finding.

See the [archived comparison and individual reports](reports/README.md) for prior reviewed runs under their recorded methodology. Keep raw traces and credentials out of the published archive.
