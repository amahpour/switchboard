"""Live Antigravity CLI (``agy``) over HTTPS (DESIGN.md §12.4, §49.20). Test-only; the product never writes
these files.

``agy`` runs with a **temp $HOME** of its own (``agy-home``, mode 0700), so the person's own ``~/.gemini``
(config, plugins, history, conversations) is never read or written. It works in the scratch repository
``<run>/ws``, beside that home. Its sign-in is the person's own, reached by links, not copies: the three files
agy keeps it in (``LINKED``) are linked into the temp home when they exist, so agy reads the real ones and
never writes a second copy; ``onboarding.json`` is copied, so the first-run screens don't show.
``SSH_CONNECTION`` is set in agy's environment so that it reads its sign-in from the file.

``agy plugin install`` copies this checkout's ``plugins/antigravity`` into the temp home, and the run then
writes ``.gemini/config/config.json`` (mode 0600) as agy writes it when its person turns the plugin on in
``/plugin`` and fills in the address and the token: the plugin's values are the only place the hook script
reads them from. ``.gemini/antigravity-cli/settings.json`` allows switchboard's tools
(``mcp(switchboard_switchboard/*)``) and the scratch script (``command(sh hold.sh *)``) and asks for
everything else; any other prompt is declined with Esc, never approved. agy asks once whether to trust the
folder; the driver answers it with Enter for the run's own folder only (``screens.antigravity_dialog``), and
fails the run on any other question or on one after start-up.

With a ``second`` broker the session has two switchboards (#1252): the run adds the other one as its person
would, with agy's own ``agy mcp add``, and allows its tools (``mcp(switchboard-2/*)``) too.

The model is ``SWITCHBOARD_LIVE_AGY_MODEL`` or ``gemini-helium-low``. Google's capacity may answer ``Model
unavailable (attempt N/9)``; the run waits that out, so its timeouts are three times the other harnesses'.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from . import screens
from .run import Run
from .tmuxdrv import REAL_HOME, clean_env
from .world import Broker, wait_for

REPO = Path(__file__).resolve().parents[3]
DEFAULT_MODEL = "gemini-helium-low"
# what agy's sign-in is kept in, relative to the home: linked into the temp home, never copied
LINKED = (
    ".gemini/antigravity-cli/antigravity-oauth-token-unified",
    ".gemini/antigravity-cli/antigravity-oauth-token-unified-session",
    ".config/antigravity/credential-user-scope",
)
COPIED = (".gemini/antigravity-cli/cache/onboarding.json",)  # the first-run screens, already seen
ALLOW = ["mcp(switchboard_switchboard/*)", "command(sh hold.sh *)"]
TRUST_FAIL = (
    "agy asked whether to trust a folder the live run doesn't own, or asked it after start-up. The run"
    " answers only the start-up question for its own scratch folder, and never answers this one. What it"
    " asked:\n"
)
TIMEOUT_FACTOR = 3  # Google's capacity ("Model unavailable (attempt N/9)") is waited out


def plugin_dir() -> Path:
    return Path(os.environ.get("SWITCHBOARD_LIVE_ANTIGRAVITY_PLUGIN") or REPO / "plugins" / "antigravity")


def model() -> str:
    return os.environ.get("SWITCHBOARD_LIVE_AGY_MODEL") or DEFAULT_MODEL


def config_json(url: str, token: str) -> str:
    """``.gemini/config/config.json`` as agy writes it when its person turns the plugin on and fills it in."""
    server = {"variables": {"SWITCHBOARD_AGENT_TOKEN": token, "SWITCHBOARD_URL": url}}
    return json.dumps(
        {"plugins": {"switchboard": {"enabled": True, "mcp": {"switchboard_switchboard": server}}}}
    )


def settings_json(*more: str) -> str:
    """``.gemini/antigravity-cli/settings.json``: switchboard's tools, the scratch script and ``more``
    allowed, the rest asked about."""
    return json.dumps({"permissions": {"allow": [*ALLOW, *more]}, "toolPermission": "request-review"})


class AntigravityRun(Run):
    harness = "antigravity"
    tier = "antigravity:https"
    binaries = ("agy",)
    input_marker = ">"
    second: Broker | None = None  # another switchboard, the person's own MCP entry in agy (#1252)

    def __init__(self, name: str, *, second: Broker | None = None) -> None:
        super().__init__(name)
        self.second = second

    def start(self) -> AntigravityRun:
        if self.second is not None:
            self.second.start()
        super().start()
        return self

    def stop(self) -> None:
        try:
            super().stop()
        finally:
            if self.second is not None:
                try:
                    self.second.stop()
                finally:
                    self.second.cleanup()

    def prepare(self) -> None:
        self.agy_home = self.base / "agy-home"
        self.agy_home.mkdir(mode=0o700, exist_ok=True)
        self.agy_home.chmod(0o700)
        real = Path(REAL_HOME)
        self.linked: list[Path] = []
        for rel in LINKED:
            if (real / rel).exists():
                link = self.agy_home / rel
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(real / rel)
                self.linked.append(link)
        for rel in COPIED:
            if (real / rel).exists():
                dst = self.agy_home / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes((real / rel).read_bytes())
        self.agy("plugin", "install", str(plugin_dir()))
        self.write_private(
            self.agy_home / ".gemini" / "config" / "config.json", config_json(self.broker.url, self.token)
        )
        more = []
        if self.second is not None:
            _, token = self.second.make_token(self.device)
            auth = f"Authorization: Bearer {token}"  # a throwaway broker's own
            self.agy("mcp", "add", "--header", auth, "switchboard-2", f"{self.second.url}/mcp")
            more.append("mcp(switchboard-2/*)")
        self.write_private(
            self.agy_home / ".gemini" / "antigravity-cli" / "settings.json", settings_json(*more)
        )

    def agy(self, *args: str) -> None:
        """One of agy's own set-up commands, in the temp home."""
        subprocess.run(
            ["agy", *args],
            env=clean_env(self.path, **self.env()),
            check=True,
            capture_output=True,
            timeout=120,
        )

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.agy_home),
            "SSH_CONNECTION": "127.0.0.1 1 127.0.0.1 22",  # so agy reads its sign-in from the file
            "NO_PROXY": "switchboard.localhost,localhost,127.0.0.1",
        }

    def argv(self, resume: bool) -> list[str]:
        return ["agy", "--model", model(), *(["--continue"] if resume else [])]

    def ready_step(self, screen: str) -> bool:
        assert not screens.quota_exhausted(screen), "agy's usage limit is hit:\n" + screen
        key = screens.antigravity_dialog(screen, {str(self.ws), str(self.ws.resolve())})
        assert key != "FAIL", TRUST_FAIL + screen
        if key:
            self.tmux.key(self.session, key)
            return False
        return "? for shortcuts" in screen

    def quit(self) -> None:
        """Ctrl+C until agy ends, as a person quits it: the first ends the waiting Stop hook, and the next
        two, close together, quit ("press ctrl+c again to exit")."""

        def pressed() -> bool:
            if self.tmux.pane_dead(self.session):
                return True
            self.tmux.key(self.session, "C-c")
            return False

        wait_for(pressed, 60, "agy to quit on Ctrl+C", step=0.5, on_fail=self.dump)

    def wait(self, fn: Any, timeout: float, what: str, step: float = 0.25) -> Any:
        return super().wait(fn, timeout * TIMEOUT_FACTOR, what, step)

    def input_text(self, screen: str) -> str:
        return screens.antigravity_input_text(screen)

    def decline_stray_prompt(self) -> None:
        """A start-up trust question never comes again; one that does is not a tool's prompt, is never
        answered, and fails the run. A tool's prompt no scenario asked for is declined with Esc, never
        approved."""
        screen = self.tmux.capture(self.session)
        assert not screens.antigravity_trust_prompt(screen), TRUST_FAIL + screen
        super().decline_stray_prompt()

    def start_subagent(self) -> None:
        raise NotImplementedError

    def cost_note(self) -> str:
        return f"the person's Antigravity plan, model {model()}"

    def scrub(self) -> None:
        """Remove the links to the person's sign-in first, before anything can fail (the files they point to
        are never touched)."""
        for link in getattr(self, "linked", []):
            link.unlink(missing_ok=True)
