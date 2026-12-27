"""Export svnwt tasks and native Harbor jobs. Only --run starts agents."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SUITE = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
CASES = SUITE["cases"]
CONTROLS = {"oracle", "nop"}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def copy(source, dest):
    write(dest, source.read_text(encoding="utf-8"))


def dump(path, value):
    write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def images(out, cases, build):
    # A single seed build supplies the exact same repositories to every agent.
    tag = uuid.uuid4().hex[:12]
    context = out / "build"
    for name in ("Dockerfile", "fixtures.py"):
        copy(HERE / name, context / name)
    dump(context / "cases.json", {"version": SUITE["version"], "cases": cases})
    for source in (ROOT / "src/svnwt").rglob("*.py"):
        copy(source, context / source.relative_to(ROOT / "src"))
    names = {stage: f"svnwt-evals-{stage}:{tag}" for stage in ("runtime", "seed")}
    if build:
        for stage, image in names.items():
            subprocess.run(["docker", "build", "--target", stage, "-t", image, str(context)], check=True)
    return f"FROM {names['seed']} AS seed\nFROM {names['runtime']}\n"


def export_task(folder, case, language, base, *, agy_home=None, agy_image=None):
    folder = folder / case["id"]
    cwd = "/case/" + case.get("cwd", "project")
    seed = "/seeds/" + case["fixture"]
    agent_user = 'user = "agent"\n' if agy_home else ""
    write(folder / "instruction.md", case[language])
    write(folder / "task.toml", f'''schema_version = "1.4"
artifacts = ["/tmp/svnwt-case.tar"]

[environment]
workdir = "{cwd}"

[environment.healthcheck]
command = "test $PWD = {cwd} && command -v svnwt && svn info /case/project/server"
retries = 1

[agent]
{agent_user}timeout_sec = 300

[verifier]
environment_mode = "separate"
timeout_sec = 90

[verifier.environment]
workdir = "/tests"

[[verifier.collect]]
command = "tar -cf /tmp/svnwt-case.tar -C /case ."
''')
    runtime = base
    if agy_home:
        # Only the agent container receives the mount. A root-only parent
        # hides the original volume from the unprivileged agy process.
        dump(folder / "environment/docker-compose.yaml", {
            "services": {"main": {
                "volumes": ["account:/run/agy-source/home:ro"],
                "tmpfs": ["/home/agent/.gemini:uid=10001,gid=10001,mode=0700"],
                "security_opt": ["no-new-privileges:true"],
            }},
            "volumes": {"account": {"external": True, "name": agy_home}},
        })
        runtime += """RUN useradd -m -u 10001 agent && install -d -m 700 /run/agy-source \\
    && install -d /run/agy-source/home && cp /root/.gitconfig /home/agent/.gitconfig \\
    && chown agent:agent /home/agent/.gitconfig
"""
        if agy_image:
            runtime += f"COPY --from={agy_image} --chown=agent:agent /usr/local/bin/agy /home/agent/.local/bin/agy\n"
        runtime += "USER agent\n"
    owner = "--chown=agent:agent " if agy_home else ""
    write(folder / "environment/Dockerfile", runtime + f"COPY --from=seed {owner}{seed}/case /case\nWORKDIR {cwd}\n")
    # Keep reference answers, fixture builders and snapshots out of the agent image.
    tests = folder / "tests"
    write(tests / "Dockerfile", base + f"""COPY --from=seed {seed}/before.json /reference/before.json
COPY . /tests/
RUN mkdir -p /logs/verifier /logs/artifacts
WORKDIR /tests
""")
    for name in ("fixtures.py", "verify.py"):
        copy(HERE / name, tests / name)
    write(tests / "test.sh", f"#!/bin/sh\nset -eu\nexec python /tests/verify.py {case['id']}\n")
    write(folder / "solution/solve.sh", "#!/bin/sh\nset -eu\n" + case["oracle"] + "\n")


def prepare(out, cases, agents, language="zh", build=True, effort=None, *, agy_home=None, agy_image=None):
    if agy_home is not None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+", agy_home):
            raise ValueError("Expected an existing Docker volume name")
        if not all(re.fullmatch(r"antigravity-cli=(google|gemini)/[a-zA-Z0-9_.-]+", a) for a in agents):
            raise ValueError("Use a separate personal login batch with antigravity-cli=google/MODEL")
    if agy_image is not None and (not agy_home or not re.fullmatch(r"[a-z0-9][a-z0-9./_:-]*", agy_image)):
        raise ValueError("Expected a Docker image for a personal agy batch")
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    base = images(out, cases, build)
    for case in cases:
        export_task(out / "tasks", case, language, base, agy_home=agy_home, agy_image=agy_image)
    skills = out / "skills/svnwt"
    shutil.copytree(ROOT / "skills/svnwt", skills)
    jobs = []
    for i, spec in enumerate(agents, 1):
        name, _, model = spec.partition("=")
        key = f"{i:02d}-{name}"
        agent = {"name": name}
        if name not in CONTROLS:
            agent["skills"] = [str(skills)]
            if effort:
                agent["kwargs"] = {"reasoning_effort": effort}
        if model:
            agent["model_name"] = model
        if agy_home:
            del agent["name"]
            agent["import_path"] = "evals.agy:SignedInAntigravity"
            agent.setdefault("kwargs", {}).update(sandbox=True, skip_install=bool(agy_image))
        config = {
            "schema_version": 2, "job_name": key, "jobs_dir": str(out / "jobs"),
            "n_samples": 1, "n_concurrent_trials": 1, "retry": {"max_retries": 0},
            "environment": {"type": "docker", "delete": True},
            "agents": [agent], "tasks": [{"path": str(out / "tasks" / c["id"])} for c in cases],
        }
        dump(out / f"{key}.json", config)
        jobs.append({"key": key, "agent": name, "model": model, "suite": SUITE["version"]})
        if name not in CONTROLS and effort:
            jobs[-1]["effort"] = effort
    dump(out / "batch.json", {"language": language, "jobs": jobs,
                               "tasks": {c["id"]: c["title"] for c in cases}})
    return jobs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="Fresh batch directory")
    parser.add_argument("--agent", action="append", required=True, help="Harbor name[=provider/model], repeatable")
    parser.add_argument("--lang", choices=("zh", "en"), default="zh")
    parser.add_argument("--effort", help="Harbor reasoning_effort for each model, e.g. high")
    parser.add_argument("--agy-home-volume", help="Existing Docker home volume with a personal agy login")
    parser.add_argument("--agy-image", help="Optional local image containing /usr/local/bin/agy")
    parser.add_argument("--cases", help="Comma-separated task IDs (default: all)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Export only, without building Docker images")
    mode.add_argument("--run", action="store_true", help="Also run Harbor and summarize results")
    args = parser.parse_args(argv)
    if len(set(args.agent)) != len(args.agent) or not all(
        re.fullmatch(r"[a-z0-9][a-z0-9_-]*(?:=[^\s=]+)?", spec) for spec in args.agent
    ):
        parser.error("Specify distinct Harbor agents as name[=provider/model]")
    if args.out.exists():
        parser.error("--out must be a new directory")
    selected = set(args.cases.split(",")) if args.cases is not None else {c["id"] for c in CASES}
    cases = [c for c in CASES if c["id"] in selected]
    if not cases or len(cases) != len(selected):
        parser.error("Unknown or empty selection. Available: " + ", ".join(c["id"] for c in CASES))
    if args.run and not shutil.which("harbor"):
        parser.error("Activate the Harbor environment before using --run")
    out = args.out.resolve()
    try:
        jobs = prepare(out, cases, args.agent, args.lang, build=not args.dry_run, effort=args.effort,
                       agy_home=args.agy_home_volume, agy_image=args.agy_image)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{len(cases)} tasks x {len(jobs)} agents, {args.lang}: {out}")
    if not args.run:
        return 0
    if __package__:
        from .report import summarize
    else:
        from report import summarize
    failed = False
    env = dict(os.environ, HARBOR_TELEMETRY="0")
    if args.agy_home_volume:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
    for job in jobs:
        key = job["key"]
        rc = subprocess.call(["harbor", "run", "-c", str(out / f"{key}.json")],
                             env=env)
        if rc:
            failed = True
            write(out / f"{key}.error", f"Harbor exited with code {rc}")
        summarize(out)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
