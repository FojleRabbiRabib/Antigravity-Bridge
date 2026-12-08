"""Typed builder for the ``agy`` command-line invocation.

Centralising argv construction keeps the execution layer (``cli.py``) focused on
running the process, and makes option ordering/duplication easy to test.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

VALID_EFFORTS: Final[frozenset[str]] = frozenset(
    {"low", "medium", "high", "xhigh", "max"}
)
VALID_AGY_MODES: Final[frozenset[str]] = frozenset({"accept-edits", "auto", "plan"})
VALID_OUTPUT_FORMATS: Final[frozenset[str]] = frozenset({"text", "json", "stream-json"})


@dataclass
class AgyCommand:
    """A declarative description of an ``agy`` invocation."""

    query: str
    directory: str
    timeout: int
    model: str = ""
    add_dirs: tuple[str, ...] = field(default_factory=tuple)
    skip_permissions: bool = False
    sandbox: bool = False
    continue_last: bool = False
    conversation_id: str = ""
    align_print_timeout: bool = True
    output_format: str = "json"
    effort: str = ""
    agy_mode: str = ""
    agent: str = ""
    json_schema: str = ""
    disable_slash_commands: bool = False

    def build(self) -> list[str]:
        """Return the full ``agy`` argv as a list of strings."""
        cmd: list[str] = ["agy"]

        if self.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if self.sandbox:
            cmd.append("--sandbox")
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        if self.agy_mode:
            cmd += ["--mode", self.agy_mode]
        if self.agent:
            cmd += ["--agent", self.agent]
        if self.disable_slash_commands:
            cmd.append("--disable-slash-commands")

        # The working directory is always added as a workspace; repeatable
        # --add-dir allows extra directories to be attached.
        cmd += ["--add-dir", self.directory]
        for extra in self.add_dirs:
            cmd += ["--add-dir", extra]

        if self.conversation_id:
            cmd += ["--conversation", self.conversation_id]
        elif self.continue_last:
            cmd.append("--continue")

        if self.output_format and self.output_format != "text":
            cmd += ["--output-format", self.output_format]
        if self.json_schema:
            cmd += ["--json-schema", self.json_schema]

        # Align agy's internal print-mode wait with our subprocess timeout so
        # agy stops gracefully instead of being SIGKILLed mid-run.
        if self.align_print_timeout:
            cmd += ["--print-timeout", f"{self.timeout}s"]

        cmd += ["--print", self.query]
        return cmd
