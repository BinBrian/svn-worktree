"""Personal Google login for Harbor 0.30's installed Antigravity CLI agent."""

import shlex

from harbor.agents.installed.antigravity_cli import AntigravityCli
from harbor.agents.installed.base import AgentAuthenticationError, with_prompt_template
from harbor.utils.env import parse_bool_env_value


class SignedInAntigravity(AntigravityCli):
    """Use agy's account session instead of an API provider in disposable Linux tasks."""

    @classmethod
    def check_model_credentials(cls, connection, *, kwargs, env, explicit_env=None):
        # The login lives in Docker. Check it in configure(), never on the host.
        adc = parse_bool_env_value((env.get("AGY_ADC_AUTH") or "").strip() or "false", name="AGY_ADC_AUTH")
        if connection.api_key or connection.execution_base_url or adc:
            raise ValueError("Personal agy jobs cannot use API keys, gateways or ADC")
        if not kwargs.get("sandbox"):
            raise ValueError("Personal agy jobs require the terminal sandbox")

    async def configure(self, environment):
        # Only trusted setup can access the read-only source. Give each CLI a
        # private, writable session in tmpfs, without sharing other trials' state.
        await self.exec_as_root(environment, command="""
            set -eu
            src=/run/agy-source/home/.gemini/antigravity-cli
            dst=/home/agent/.gemini/antigravity-cli
            test "$(stat -f -c %T /home/agent/.gemini)" = tmpfs
            install -d -m 700 -o agent -g agent "$dst"
            for name in antigravity-oauth-token-unified antigravity-oauth-token-unified-session; do
                test -f "$src/$name" && test ! -L "$src/$name" || exit 1
                install -o agent -g agent -m 600 "$src/$name" "$dst/$name"
            done
            chown agent:agent /logs/agent
        """)
        await self.exec_as_agent(environment, command="""
            set -eu
            test "$(id -un)" = agent
            test ! -x /run/agy-source
            unshare -Urnm true
            test -x "$HOME/.local/bin/agy"
        """)
        result = await environment.exec(
            command='"$HOME/.local/bin/agy" login --status >/dev/null 2>&1',
            timeout_sec=30,
        )
        if result.return_code:
            raise AgentAuthenticationError("Sign in to the agy Docker home before running this job")

    def _build_settings_config(self, *args, **kwargs):
        settings = super()._build_settings_config(*args, **kwargs)
        settings.pop("modelProvider", None)
        settings["allowNonWorkspaceAccess"] = False
        settings["enableTerminalSandbox"] = True
        settings["toolPermission"] = "proceed-in-sandbox"
        return settings

    @with_prompt_template
    async def run(self, instruction, environment, context):
        # Harbor's stock run() selects an API provider and auto-approves all
        # permissions. Keep its installer, skills, settings, log formats and ATIF.
        # These consumer IDs are not in LiteLLM's API provider registry.
        provider, _, model = (self.model_name or "").partition("/")
        if provider not in ("google", "gemini") or not model or not self.options.sandbox:
            raise ValueError("Expected a sandboxed Google model")
        skills = self._build_register_skills_command()
        if skills:
            await self.exec_as_agent(
                environment, command=skills + "\ntest -s ~/.gemini/antigravity-cli/skills/svnwt/SKILL.md"
            )
        await self.exec_as_agent(environment, command=self._build_settings_command(model, register_model=False))
        args = ["--no-server", "--sandbox", "--mode", "auto", "--add-dir", "/case",
                "--output-format", "stream-json", "--print-timeout", self._PRINT_TIMEOUT,
                "--model", model]
        if self.options.reasoning_effort:
            args.extend(["--effort", self.options.reasoning_effort])
        args.extend(["--print", instruction])
        await self.exec_as_agent(environment, command=f"touch {self._RUN_MARKER}")
        try:
            await self.exec_as_agent(
                environment,
                command=(
                    f'"$HOME/.local/bin/agy" {shlex.join(args)} </dev/null '
                    f'2>/logs/agent/{self._STDERR_LOG_FILENAME} '
                    f'| tee /logs/agent/{self._STREAM_LOG_FILENAME}; '
                    'rc=$?; if [ $rc -ne 0 ]; then '
                    f'tail -c {self._STDERR_REPLAY_BYTES} /logs/agent/{self._STDERR_LOG_FILENAME} >&2; '
                    'fi; exit $rc'
                ),
                env={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
            )
        finally:
            try:
                await self.exec_as_agent(environment, command=self._build_collect_trajectory_command(scoped=True))
            except Exception:
                self.logger.warning("Could not collect the agy trajectory", exc_info=True)
