"""Antigravity Bridge MCP tool definitions.

Exposes four tools (``agy_consult``, ``agy_consult_with_files``,
``agy_web_search``, ``agy_list_models``), reusable prompts, a config/version
resource, and argument completion — all bridging to the ``agy`` CLI.

SDK features in use: structured output (Pydantic :class:`AgyResult`), proper
``ToolError`` on failure, tool annotations + titles, client-side logging via
:class:`Context`, server ``instructions``, ``@mcp.prompt``, ``@mcp.resource``,
and ``@mcp.completion``.
"""

import asyncio
import json
import re
import signal
import sys
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
from mcp.types import Completion, ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__, cli, command, config, observability, security

# NOTE: deliberately *no* ``from __future__ import annotations`` here. With
# postponed (string) annotations, FastMCP's ``Tool.from_function`` introspects
# the ``ctx`` parameter via ``inspect.signature`` and sees the *string*
# ``"Context[Any, Any, Any]"``; its ``issubclass(str, Context)`` check fails, so
# ``ctx`` is never flagged as the injected context kwarg. It then leaks into the
# tool's input schema as a *required* user argument and is never supplied, which
# makes **every** tool call fail with ``ctx - Field required``. Keeping the
# annotations real (resolved at definition time) lets that check succeed. Verify
# this stays true if ``ctx`` is ever retyped.
#
# Reject unknown/extra arguments on every tool. FastMCP builds each tool's
# argument model with ``__base__=ArgModelBase``; that base ignores extras by
# default (Pydantic ``extra="ignore"``), so unknown parameters are silently
# dropped. Forbidding them turns an unknown option into a hard error server-side
# and advertises ``additionalProperties: false`` in the tool's input schema so
# well-behaved clients reject it before even sending. This must run *before* any
# ``@mcp.tool`` registration, which snapshots the model config.
ArgModelBase.model_config["extra"] = "forbid"

# MCPServer's ``Context`` is generic over (LifespanContextT, RequestT);
# we don't specialise them, so bind each to Any for strict typing.
_Ctx = Context[Any, Any]

# Surface usage guidance to MCP clients (shown by clients that render it).
# Written to be *discoverable*: it states the value (a second, independent AI
# model) and the situations that should trigger each tool, so a client model
# reaches for these without an explicit instruction to do so.
_INSTRUCTIONS = (
    "This server lets you consult OTHER AI models (Gemini, Claude, GPT) on "
    "demand through the free Antigravity (`agy`) CLI — useful for a second "
    "opinion, an independent check on a hard answer, or fresh web information "
    "your own knowledge may not have.\n"
    "- `agy_consult`: ask another model a plain question — ideal for second "
    "opinions, cross-checking a tricky result, or delegating a sub-question.\n"
    "- `agy_consult_with_files`: ask another model to review or analyze "
    "specific files in the workspace (code review, multi-file comparison).\n"
    "- `agy_web_search`: get live, current information from the web with "
    "sources — recent events, latest docs/APIs, version-specific details.\n"
    "- `agy_list_models`: see which models are selectable (`<slug>\\t<name>`); "
    "pass either the slug or display name via `model`.\n"
    "Optional controls: `effort` (`low|medium|high|xhigh|max`; pass a slug or "
    "default model because `agy` rejects `--effort` on tiered display names), "
    "`agy_mode` (`accept-edits|auto|plan`), `agent`, `json_schema`, and "
    "`disable_slash_commands`. Calls are stateless on this side; pass "
    "`conversation_id` or `continue_last` to resume an agy-held conversation. "
    "Each tool returns a structured `AgyResult` (`output`, `model`, "
    "`conversation_id`, `usage`, `warnings`, `duration_ms`) and raises an error "
    "on failure. Read `config://settings` for the live configuration."
)

mcp = MCPServer(
    "antigravity-bridge",
    title="Antigravity Bridge",
    description="Bridge MCP clients to the Antigravity (agy) CLI.",
    instructions=_INSTRUCTIONS,
    version=__version__,
)


# ---------------------------------------------------------------------------
# Structured output model
# ---------------------------------------------------------------------------


class AgyResult(BaseModel):
    """Structured return value of every tool.

    ``output`` always carries the human-readable text (the model response on
    success). Tools raise a ``ToolError`` on failure rather than setting
    ``success=False``, so a returned ``AgyResult`` implies success.
    """

    success: bool
    output: str
    model: str = ""
    conversation_id: str = ""
    usage: dict[str, int] | None = None
    warnings: list[str] = Field(default_factory=list)
    duration_ms: float | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Best-effort cache of ``agy models`` output so completion/validation do not
# spawn a subprocess on every request. Refreshed only on process start or via
# ``agy_list_models``.
_models_cache: list[str] | None = None
_model_slugs_cache: dict[str, str] = {}

# Serializes the cold-start fetch so concurrent first requests (e.g. a client
# firing several tools at once on startup) do not stampede ``agy models`` —
# mirrors the ``_health_lock`` guard on the version probe in ``cli.py``.
_models_lock = asyncio.Lock()


# A model row: an identifier-like slug, a tab, then the display name.
_MODEL_ROW = re.compile(r"^([A-Za-z0-9][\w.\-]*)\t\s*(\S.*)$")


def _parse_model_entries(text: str) -> list[tuple[str, str]]:
    """Extract ``(slug, display_name)`` pairs from ``agy models`` output."""
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        match = _MODEL_ROW.match(line.rstrip())
        if match:
            entries.append((match.group(1).strip(), match.group(2).strip()))
    return entries


def _parse_models(text: str) -> list[str]:
    """Extract display names from ``agy models`` output.

    Each model row is ``<slug><TAB><Display Name>``. Anything else (the
    ``Fetching available models...`` header, error banners, even ones that
    contain a tab) is ignored.
    """
    return [name for _, name in _parse_model_entries(text)]


async def _fetch_model_names() -> list[str]:
    """Return the model names advertised by ``agy models`` (cached, best-effort).

    Returns an empty list on any failure (agy missing, auth error, etc.) so that
    :func:`_validate_model` degrades gracefully (skips validation) rather than
    blocking every request.
    """
    global _models_cache
    if _models_cache is not None:
        return _models_cache
    async with _models_lock:
        # Re-check inside the lock: a racing coroutine may have populated the
        # cache while we waited to acquire it.
        if _models_cache is not None:
            return _models_cache
        try:
            outcome = await cli.execute_antigravity_models_outcome_async()
        except Exception:  # never let model lookup break the tool itself
            return []
        # Use the structured outcome, not the bare string: a failed `agy models`
        # (e.g. the no-output drop) must not have its error text parsed as model
        # names.
        if not outcome.success:
            return []
        # Error banners and empty output contain no tab-separated rows, so they
        # parse to [] and validation is skipped instead of rejecting every model.
        entries = _parse_model_entries(outcome.output)
        if not entries:
            return []
        _model_slugs_cache.clear()
        for slug, name in entries:
            _model_slugs_cache[slug] = name
        names = [name for _, name in entries]
        _models_cache = names
        return names


def _validate_query(query: str) -> None:
    """Validate the prompt, raising :class:`ToolError` on failure."""
    try:
        security.validate_query(query, config.load_settings().max_query_length)
    except security.ValidationError as exc:
        raise ToolError(f"Invalid query: {exc}") from exc


def _validate_effort(effort: str) -> str:
    """Normalize and validate ``effort`` against ``agy --effort`` values."""
    if not effort:
        return ""
    norm = effort.strip().lower()
    if norm not in command.VALID_EFFORTS:
        allowed = ", ".join(sorted(command.VALID_EFFORTS))
        raise ToolError(f"Unsupported effort '{effort}'. Use one of: {allowed}.")
    return norm


def _validate_agy_mode(agy_mode: str) -> str:
    """Normalize and validate ``agy_mode`` against ``agy --mode`` values."""
    if not agy_mode:
        return ""
    norm = agy_mode.strip().lower()
    if norm not in command.VALID_AGY_MODES:
        allowed = ", ".join(sorted(command.VALID_AGY_MODES))
        raise ToolError(f"Unsupported agy_mode '{agy_mode}'. Use one of: {allowed}.")
    return norm


async def _validate_model(model: str) -> None:
    """Validate that the model name or slug is supported, raising ToolError if not."""
    if not model:
        return
    supported = await _fetch_model_names()
    if not supported:
        return
    if model not in supported and model not in _model_slugs_cache:
        supported_str = ", ".join(f"'{m}'" for m in supported)
        raise ToolError(
            f"Model '{model}' is not supported. Pass an exact model name or "
            f"slug as returned by `agy_list_models`. Supported models: {supported_str}"
        )


async def _report_progress(
    ctx: _Ctx | None, progress: float, total: float, message: str
) -> None:
    """Best-effort MCP progress notification."""
    if ctx is None:
        return
    reporter = getattr(ctx, "report_progress", None)
    if reporter is not None:
        try:
            await reporter(progress, total, message)
        except Exception:
            observability.get_logger().debug("client progress notification failed")


async def _notify(ctx: _Ctx | None, level: str, message: str) -> None:
    """Emit a log line both to the server logger and the MCP client UI."""
    getattr(observability.get_logger(), level, lambda m: None)(message)
    if ctx is not None:
        handler = getattr(ctx, level, None)
        if handler is not None:
            try:
                await handler(message)
            except Exception:  # a gone client must never change the tool result
                observability.get_logger().debug("client log notification failed")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(
    name="agy_consult",
    title="Consult Antigravity (agy)",
    description="Get a second opinion or independent answer from a different AI model (via the Antigravity CLI). Use to cross-check a hard answer, get a fresh perspective, or delegate a sub-question. Pass `model` to pick a specific model (see `agy_list_models`).",
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    structured_output=True,
)
async def agy_consult(
    query: str,
    directory: str,
    ctx: _Ctx,
    timeout_seconds: int | None = None,
    model: str = "",
    add_dirs: list[str] | None = None,
    conversation_id: str = "",
    continue_last: bool = False,
    effort: str = "",
    agy_mode: str = "",
    agent: str = "",
    json_schema: str = "",
    disable_slash_commands: bool | None = None,
) -> AgyResult:
    """Send a query directly to the Antigravity CLI.

    Args:
        query: Prompt text forwarded verbatim to the CLI.
        directory: Working directory used for command execution.
        ctx: MCP request context (injected; used for client logging).
        timeout_seconds: Optional per-call timeout override in seconds.
        model: Optional model override (slug or display name).
        add_dirs: Extra directories to attach to the workspace.
        conversation_id: Resume a specific conversation by ID (stateless on our
            side; ``agy`` holds the conversation).
        continue_last: If True, continue the most recent conversation.
        effort: Reasoning effort (``low``, ``medium``, ``high``, ``xhigh``, ``max``).
            Use a slug or default model; ``agy`` rejects ``--effort`` on tiered
            display names (e.g. ``Gemini 4 Hydrogen (Low)``).
        agy_mode: Agent execution mode (``accept-edits``, ``auto``, ``plan``).
        agent: Named agent for the CLI session.
        json_schema: Optional JSON schema string or path to enforce output.
        disable_slash_commands: Disable slash command/skill expansion.

    Returns:
        An :class:`AgyResult` with the response text. Raises an MCP error on
        failure.
    """
    _validate_query(query)
    norm_effort = _validate_effort(effort)
    norm_agy_mode = _validate_agy_mode(agy_mode)
    target_model = model or config.load_settings().model
    await _validate_model(target_model)
    used_model = target_model or "default"
    await _notify(
        ctx, "info", f"agy_consult: query ({len(query)} chars), model={used_model}"
    )
    await _report_progress(ctx, 0, 1, "Running agy_consult")
    outcome = await cli.execute_antigravity_simple_outcome_async(
        query,
        directory,
        timeout_seconds,
        model,
        tuple(add_dirs or ()),
        conversation_id,
        continue_last,
        norm_effort,
        norm_agy_mode,
        agent,
        json_schema,
        disable_slash_commands,
    )
    if not outcome.success:
        await _notify(ctx, "error", f"agy_consult failed: {outcome.output}")
        raise ToolError(outcome.output)
    await _report_progress(ctx, 1, 1, "Completed agy_consult")
    await _notify(ctx, "info", f"agy_consult: done in {outcome.duration_ms} ms")
    return AgyResult(
        success=True,
        output=outcome.output,
        model=outcome.model,
        conversation_id=outcome.conversation_id,
        usage=outcome.usage,
        warnings=outcome.warnings,
        duration_ms=outcome.duration_ms,
    )


@mcp.tool(
    name="agy_consult_with_files",
    title="Consult Antigravity with files",
    description="Get an answer from a different AI model with file attachments (via the Antigravity CLI). Use to have another model review, analyze, or compare specific workspace files — e.g. a code review or multi-file comparison. `mode='inline'` inlines snippets; `mode='at_command'` passes file paths.",
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    structured_output=True,
)
async def agy_consult_with_files(
    query: str,
    directory: str,
    files: list[str] | None,
    ctx: _Ctx,
    timeout_seconds: int | None = None,
    mode: str = "inline",
    model: str = "",
    add_dirs: list[str] | None = None,
    conversation_id: str = "",
    continue_last: bool = False,
    effort: str = "",
    agy_mode: str = "",
    agent: str = "",
    json_schema: str = "",
    disable_slash_commands: bool | None = None,
) -> AgyResult:
    """Send a query to the Antigravity CLI with file context.

    Args:
        query: Prompt text forwarded to the CLI.
        directory: Working directory used for resolving relative file paths.
        files: Relative or absolute file paths to include alongside the prompt.
        ctx: MCP request context (injected).
        timeout_seconds: Optional per-call timeout override in seconds.
        mode: ``"inline"`` streams truncated snippets; ``"at_command"`` emits
            ``@path`` directives so Antigravity CLI resolves files itself.
        model: Optional model override (slug or display name).
        add_dirs: Extra directories to attach to the workspace.
        conversation_id: Resume a specific conversation by ID.
        continue_last: If True, continue the most recent conversation.
        effort: Reasoning effort (``low``, ``medium``, ``high``, ``xhigh``, ``max``).
            Use a slug or default model; ``agy`` rejects ``--effort`` on tiered
            display names (e.g. ``Gemini 4 Hydrogen (Low)``).
        agy_mode: Agent execution mode (``accept-edits``, ``auto``, ``plan``).
        agent: Named agent for the CLI session.
        json_schema: Optional JSON schema string or path to enforce output.
        disable_slash_commands: Disable slash command/skill expansion.

    Returns:
        An :class:`AgyResult`. Raises an MCP error on failure.
    """
    if not files:
        raise ToolError("files parameter is required for agy_consult_with_files")
    if mode.lower() not in {"inline", "at_command"}:
        raise ToolError(
            f"Unsupported files mode '{mode}'. Use 'inline' or 'at_command'."
        )
    _validate_query(query)
    norm_effort = _validate_effort(effort)
    norm_agy_mode = _validate_agy_mode(agy_mode)
    target_model = model or config.load_settings().model
    await _validate_model(target_model)
    await _notify(
        ctx,
        "info",
        f"agy_consult_with_files: {len(files)} file(s), mode={mode}",
    )
    await _report_progress(ctx, 0, 1, "Running agy_consult_with_files")
    outcome = await cli.execute_antigravity_with_files_outcome_async(
        query,
        directory,
        files,
        timeout_seconds,
        mode,
        model,
        tuple(add_dirs or ()),
        conversation_id,
        continue_last,
        norm_effort,
        norm_agy_mode,
        agent,
        json_schema,
        disable_slash_commands,
    )
    if not outcome.success:
        await _notify(ctx, "error", f"agy_consult_with_files failed: {outcome.output}")
        raise ToolError(outcome.output)
    await _report_progress(ctx, 1, 1, "Completed agy_consult_with_files")
    await _notify(
        ctx, "info", f"agy_consult_with_files: done in {outcome.duration_ms} ms"
    )
    return AgyResult(
        success=True,
        output=outcome.output,
        model=outcome.model,
        conversation_id=outcome.conversation_id,
        usage=outcome.usage,
        warnings=outcome.warnings,
        duration_ms=outcome.duration_ms,
    )


@mcp.tool(
    name="agy_web_search",
    title="Antigravity web search",
    description="Look up fresh, current information from the live web via a different AI model with search (Antigravity CLI). Use for recent events, latest docs/APIs, or version-specific details your own knowledge may lack; returns answers with sources.",
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    structured_output=True,
)
async def agy_web_search(
    query: str,
    ctx: _Ctx,
    directory: str,
    timeout_seconds: int | None = None,
    model: str = "",
    add_dirs: list[str] | None = None,
    conversation_id: str = "",
    continue_last: bool = False,
    effort: str = "",
    agy_mode: str = "",
    agent: str = "",
    json_schema: str = "",
    disable_slash_commands: bool | None = None,
) -> AgyResult:
    """Ask Antigravity queries with web search context.

    Uses Antigravity CLI's automatic web search capability. The model decides
    when to search based on query context (best-effort, not guaranteed).

    Args:
        query: Search query or question to look up on the web.
        ctx: MCP request context (injected).
        directory: Working directory for command execution.
        timeout_seconds: Optional per-call timeout override in seconds.
        model: Optional model override (slug or display name).
        add_dirs: Extra directories to attach to the workspace.
        conversation_id: Resume a specific conversation by ID.
        continue_last: If True, continue the most recent conversation.
        effort: Reasoning effort (``low``, ``medium``, ``high``, ``xhigh``, ``max``).
            Use a slug or default model; ``agy`` rejects ``--effort`` on tiered
            display names (e.g. ``Gemini 4 Hydrogen (Low)``).
        agy_mode: Agent execution mode (``accept-edits``, ``auto``, ``plan``).
        agent: Named agent for the CLI session.
        json_schema: Optional JSON schema string or path to enforce output.
        disable_slash_commands: Disable slash command/skill expansion.

    Returns:
        An :class:`AgyResult` with the response (and any web sources).
    """
    search_prompt = f"Please use web search to find current information about: {query}"
    # Validate the prompt actually forwarded to the CLI (the bridge-internal
    # prefix counts toward the limit), not just the raw user query.
    _validate_query(search_prompt)
    norm_effort = _validate_effort(effort)
    norm_agy_mode = _validate_agy_mode(agy_mode)
    target_model = model or config.load_settings().model
    await _validate_model(target_model)
    await _notify(ctx, "info", f"agy_web_search: query ({len(query)} chars)")
    await _report_progress(ctx, 0, 1, "Running agy_web_search")
    outcome = await cli.execute_antigravity_simple_outcome_async(
        search_prompt,
        directory,
        timeout_seconds,
        model,
        tuple(add_dirs or ()),
        conversation_id,
        continue_last,
        norm_effort,
        norm_agy_mode,
        agent,
        json_schema,
        disable_slash_commands,
    )
    if not outcome.success:
        await _notify(ctx, "error", f"agy_web_search failed: {outcome.output}")
        raise ToolError(outcome.output)
    await _report_progress(ctx, 1, 1, "Completed agy_web_search")
    await _notify(ctx, "info", f"agy_web_search: done in {outcome.duration_ms} ms")
    return AgyResult(
        success=True,
        output=outcome.output,
        model=outcome.model,
        conversation_id=outcome.conversation_id,
        usage=outcome.usage,
        warnings=outcome.warnings,
        duration_ms=outcome.duration_ms,
    )


@mcp.tool(
    name="agy_list_models",
    title="List Antigravity models",
    description="List the AI models available to consult as `<slug>\\t<Display Name>` lines. Call this first to discover valid `model` values (either slug or display name) for `agy_consult`, `agy_consult_with_files`, and `agy_web_search`.",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    structured_output=True,
)
async def agy_list_models(ctx: _Ctx) -> AgyResult:
    """List the models available to the Antigravity CLI.

    Args:
        ctx: MCP request context (injected).

    Returns:
        An :class:`AgyResult` whose ``output`` lists one ``<slug>\\t<Display Name>``
        entry per line (either column is accepted by the ``model`` parameter).
    """
    await _notify(ctx, "info", "agy_list_models: enumerating models")
    outcome = await cli.execute_antigravity_models_outcome_async()
    if not outcome.success:
        await _notify(ctx, "error", f"agy_list_models failed: {outcome.output}")
        raise ToolError(outcome.output)
    entries = _parse_model_entries(outcome.output)
    names = [name for _, name in entries]
    if entries:
        # Populate the shared cache as a side effect of a direct listing.
        global _models_cache
        _model_slugs_cache.clear()
        for slug, name in entries:
            _model_slugs_cache[slug] = name
        _models_cache = names
    await _notify(ctx, "info", f"agy_list_models: {len(names)} model(s)")
    formatted = "\n".join(f"{slug}\t{name}" for slug, name in entries)
    return AgyResult(
        success=True,
        output=formatted if entries else outcome.output,
        duration_ms=outcome.duration_ms,
    )


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def _humanize_bytes(n: int) -> str:
    """Render a byte count as a compact, human-readable string (e.g. ``"512.0 KB"``)."""
    for label, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f} {label}"
    return f"{n} B"


@mcp.resource(
    "config://settings",
    name="settings",
    title="Bridge configuration",
    description="Live Antigravity Bridge settings and version (no secrets).",
    mime_type="application/json",
)
def settings_resource() -> str:
    """Return the effective, non-secret configuration plus the package version.

    Scalar values stay machine-parseable. Dimensional settings also carry a
    ``*_human`` companion (bytes → ``"512.0 KB"``, timeouts → ``"600 s"``,
    lengths → ``"100000 chars"``) so the resource reads cleanly when a human
    inspects it in an MCP client.
    """
    s = config.load_settings()
    payload: dict[str, Any] = {
        "version": __version__,
        "default_timeout": s.default_timeout,
        "default_timeout_human": f"{s.default_timeout} s",
        "model": s.model,
        "effort": s.effort,
        "agy_mode": s.agy_mode,
        "agent": s.agent,
        "disable_slash_commands": s.disable_slash_commands,
        "skip_permissions": s.skip_permissions,
        "sandbox": s.sandbox,
        "health_check": s.health_check,
        "force_tty": s.force_tty,
        "align_print_timeout": s.align_print_timeout,
        "max_retries": s.max_retries,
        "retry_backoff_base": s.retry_backoff_base,
        "retry_backoff_base_human": f"{s.retry_backoff_base} s",
        "max_query_length": s.max_query_length,
        "max_query_length_human": f"{s.max_query_length} chars",
        "allowed_dirs": list(s.allowed_dirs),
        "log_level": s.log_level,
        "log_format": s.log_format,
        "max_inline_file_count": s.max_inline_file_count,
        "max_inline_total_bytes": s.max_inline_total_bytes,
        "max_inline_total_bytes_human": _humanize_bytes(s.max_inline_total_bytes),
        "max_inline_file_bytes": s.max_inline_file_bytes,
        "max_inline_file_bytes_human": _humanize_bytes(s.max_inline_file_bytes),
        "inline_chunk_head_bytes": s.inline_chunk_head_bytes,
        "inline_chunk_head_bytes_human": _humanize_bytes(s.inline_chunk_head_bytes),
        "inline_chunk_tail_bytes": s.inline_chunk_tail_bytes,
        "inline_chunk_tail_bytes_human": _humanize_bytes(s.inline_chunk_tail_bytes),
    }
    return json.dumps(payload, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


@mcp.prompt(
    name="investigate_project",
    title="Investigate a project",
    description="Build a thorough, assumption-free investigation prompt for a project directory.",
)
def investigate_project(directory: str, exclude: str = "") -> str:
    parts = [f"Perform a thorough investigation of the project at `{directory}`."]
    if exclude:
        parts.append(f"Exclude: {exclude}.")
    parts.append(
        "Cover architecture, module layout, dependencies, security posture, and "
        "anything noteworthy. Read the code directly — do not assume. Report "
        "findings as concise tables."
    )
    return "\n\n".join(parts)


@mcp.prompt(
    name="code_review",
    title="Review code",
    description="Build a focused code-review prompt for a directory.",
)
def code_review(directory: str, focus: str = "") -> str:
    parts = [
        f"Review the code in `{directory}` for correctness, robustness, and security."
    ]
    if focus:
        parts.append(f"Focus areas: {focus}.")
    parts.append(
        "Cite file:line for each finding and group by severity. No assumptions — "
        "verify against the actual code."
    )
    return "\n\n".join(parts)


@mcp.prompt(
    name="consult",
    title="Consult Antigravity",
    description="Wrap a query for agy_consult; the `model` argument autocompletes.",
)
def consult(query: str, model: str = "") -> str:
    prefix = f"[model: {model}] " if model else ""
    return f"{prefix}{query}"


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------


@mcp.completion()  # type: ignore[no-untyped-call,untyped-decorator]
async def _complete_arguments(
    ref: Any, argument: Any, context: Any
) -> Completion | None:
    """Autocomplete prompt ``model`` arguments from ``agy models``."""
    if getattr(argument, "name", None) == "model":
        return Completion(values=await _fetch_model_names())
    return None


# ---------------------------------------------------------------------------
# Server entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Entry point for the MCP server.

    Configures structured logging, validates configuration (fail-fast), installs
    graceful-shutdown signal handlers, then runs the MCP server.
    """
    observability.setup_logging(config.LOG_LEVEL, config.LOG_FORMAT)
    logger = observability.get_logger()

    try:
        settings = config.validate_config()
    except config.ConfigError as exc:
        logger.error("configuration invalid: %s", exc, extra={"event": "config_error"})
        sys.exit(1)

    if settings is not None:
        observability.setup_logging(settings.log_level, settings.log_format)

    def _shutdown(signum: int, frame: object) -> None:
        logger.info(
            "shutdown signal received", extra={"event": "shutdown", "signal": signum}
        )
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    logger.info("starting antigravity-bridge", extra={"event": "startup"})
    try:
        mcp.run()
    except KeyboardInterrupt:
        logger.info("interrupted", extra={"event": "shutdown"})
