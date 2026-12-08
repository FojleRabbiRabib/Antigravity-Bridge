import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _FakeCtx:
    """Minimal stand-in for mcp.server.fastmcp.Context — records log calls."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def info(self, message: str, **extra: object) -> None:
        self.events.append(("info", message))

    async def warning(self, message: str, **extra: object) -> None:
        self.events.append(("warning", message))

    async def error(self, message: str, **extra: object) -> None:
        self.events.append(("error", message))

    async def debug(self, message: str, **extra: object) -> None:
        self.events.append(("debug", message))


@pytest.fixture(autouse=True)
def clear_env_vars(monkeypatch):
    for v in [
        "ANTIGRAVITY_BRIDGE_TIMEOUT",
        "ANTIGRAVITY_BRIDGE_SKIP_PERMISSIONS",
        "ANTIGRAVITY_BRIDGE_SANDBOX",
        "ANTIGRAVITY_BRIDGE_MODEL",
        "ANTIGRAVITY_BRIDGE_MAX_QUERY_LENGTH",
        "ANTIGRAVITY_BRIDGE_ALLOWED_DIRS",
        "ANTIGRAVITY_BRIDGE_FORCE_TTY",
    ]:
        monkeypatch.delenv(v, raising=False)
    # The model-name cache is module-global; reset it between tests.
    import src.tools as tools

    tools._models_cache = None


def _ok(output: str = "response", model: str = "", warnings=None, duration_ms=1.0):
    from src.cli import AgyOutcome

    return AgyOutcome(
        success=True,
        output=output,
        model=model,
        warnings=warnings or [],
        duration_ms=duration_ms,
    )


def _err(output: str = "boom", model: str = ""):
    from src.cli import AgyOutcome

    return AgyOutcome(success=False, output=output, model=model)


# ---------------------------------------------------------------------------
# agy_consult
# ---------------------------------------------------------------------------


async def test_agy_consult_is_async_and_delegates(tmp_path, monkeypatch):
    import inspect

    import src.tools as tools

    assert inspect.iscoroutinefunction(tools.agy_consult)

    captured = {}

    async def fake(
        query,
        directory,
        timeout_seconds=None,
        model="",
        add_dirs=(),
        conversation_id="",
        continue_last=False,
        *extra,
        **kwargs,
    ):
        captured.update(query=query, directory=directory, model=model)
        return _ok("response", model=model)

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    result = await tools.agy_consult("Hello", str(tmp_path), None)
    assert isinstance(result, tools.AgyResult)
    assert result.success is True
    assert result.output == "response"
    assert result.model == ""
    assert captured["query"] == "Hello"
    assert captured["directory"] == str(tmp_path)


async def test_agy_consult_forwards_model(tmp_path, monkeypatch):
    import src.tools as tools

    tools._models_cache = ["gemini-3.5-flash"]
    captured = {}

    async def fake(
        query,
        directory,
        timeout_seconds=None,
        model="",
        add_dirs=(),
        conversation_id="",
        continue_last=False,
        *extra,
        **kwargs,
    ):
        captured["model"] = model
        return _ok("ok", model=model)

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    result = await tools.agy_consult(
        "Hi", str(tmp_path), None, model="gemini-3.5-flash"
    )
    assert captured["model"] == "gemini-3.5-flash"
    assert result.model == "gemini-3.5-flash"


async def test_agy_consult_rejects_unsupported_model(tmp_path, monkeypatch):
    import src.tools as tools

    tools._models_cache = ["Gemini 3.5 Flash (Low)", "Claude Sonnet 4.6 (Thinking)"]
    with pytest.raises(tools.ToolError) as exc_info:
        await tools.agy_consult("Hi", str(tmp_path), None, model="sonnet")
    msg = str(exc_info.value)
    # Names the bad value, explains the exact-name rule, points at the list
    # tool, and enumerates the supported models.
    assert "'sonnet'" in msg
    assert "agy_list_models" in msg
    assert "exact" in msg.lower()
    assert "Claude Sonnet 4.6 (Thinking)" in msg


async def test_validate_model_accepts_supported(tmp_path, monkeypatch):
    import src.tools as tools

    tools._models_cache = ["Model A", "Claude Opus 4.6 (Thinking)"]
    # Must not raise.
    await tools._validate_model("Claude Opus 4.6 (Thinking)")


async def test_validate_model_skips_empty_model(tmp_path, monkeypatch):
    import src.tools as tools

    # Empty model short-circuits without touching the cache.
    tools._models_cache = None
    await tools._validate_model("")


async def test_validate_model_skips_when_models_unavailable(tmp_path, monkeypatch):
    import src.tools as tools

    # Empty list (agy unavailable) → validation degrades gracefully.
    tools._models_cache = []
    await tools._validate_model("anything")


async def test_agy_consult_rejects_oversized_query(tmp_path, monkeypatch):
    import src.tools as tools

    monkeypatch.setenv("ANTIGRAVITY_BRIDGE_MAX_QUERY_LENGTH", "10")
    with pytest.raises(tools.ToolError):
        await tools.agy_consult("x" * 50, str(tmp_path), None)


async def test_agy_consult_raises_on_failure(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake(*a, **k):
        return _err("Antigravity CLI Error: connection reset")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    with pytest.raises(tools.ToolError):
        await tools.agy_consult("Hi", str(tmp_path), None)


async def test_agy_consult_empty_output_raises_toolerror(tmp_path, monkeypatch):
    """agy returning no output must surface as a structured ToolError, not a
    success result — regression for the silent 'No output from Antigravity
    CLI' success-string bug."""
    import src.tools as tools

    async def fake(*a, **k):
        return _err(
            "Antigravity CLI produced no output. This is a known intermittent "
            "issue with `agy --print`; please retry the call."
        )

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    with pytest.raises(tools.ToolError) as exc_info:
        await tools.agy_consult("Hi", str(tmp_path), None)
    assert "no output" in str(exc_info.value).lower()


async def test_fetch_model_names_empty_when_models_fails(tmp_path, monkeypatch):
    """A failing `agy models` must yield an empty list — never parse the error
    message as model names."""
    import src.tools as tools
    from src.cli import AgyOutcome

    async def fake_models(*a, **k):
        return AgyOutcome(success=False, output="Antigravity CLI produced no output.")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    tools._models_cache = None
    assert await tools._fetch_model_names() == []


async def test_agy_consult_logs_to_context(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake(*a, **k):
        return _ok("response")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    ctx = _FakeCtx()
    await tools.agy_consult("Hi", str(tmp_path), ctx)
    levels = [lvl for lvl, _ in ctx.events]
    assert "info" in levels  # start + done


# ---------------------------------------------------------------------------
# agy_consult_with_files
# ---------------------------------------------------------------------------


async def test_agy_consult_with_files_requires_files(tmp_path, monkeypatch):
    import src.tools as tools

    with pytest.raises(tools.ToolError):
        await tools.agy_consult_with_files("Hello", str(tmp_path), None, None)


async def test_agy_consult_with_files_delegates(tmp_path, monkeypatch):
    import src.tools as tools

    captured = {}

    async def fake(
        query,
        directory,
        files_list=None,
        timeout_seconds=None,
        mode="inline",
        model="",
        add_dirs=(),
        conversation_id="",
        continue_last=False,
        *extra,
        **kwargs,
    ):
        captured.update(mode=mode, files_list=files_list)
        return _ok("review")

    monkeypatch.setattr(tools.cli, "execute_antigravity_with_files_outcome_async", fake)
    result = await tools.agy_consult_with_files(
        "Review", str(tmp_path), ["a.py"], None, mode="at_command"
    )
    assert isinstance(result, tools.AgyResult)
    assert result.output == "review"
    assert captured["mode"] == "at_command"
    assert captured["files_list"] == ["a.py"]


async def test_agy_consult_with_files_propagates_warnings(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake(*a, **k):
        return _ok("review", warnings=["Skipped missing file: x.txt"])

    monkeypatch.setattr(tools.cli, "execute_antigravity_with_files_outcome_async", fake)
    result = await tools.agy_consult_with_files(
        "Review", str(tmp_path), ["x.txt"], None
    )
    assert result.warnings == ["Skipped missing file: x.txt"]


# ---------------------------------------------------------------------------
# agy_web_search
# ---------------------------------------------------------------------------


async def test_agy_web_search_prepends_instruction(tmp_path, monkeypatch):
    import src.tools as tools

    tools._models_cache = ["gemini-3.5-flash"]
    captured = {}

    async def fake(
        query,
        directory,
        timeout_seconds=None,
        model="",
        add_dirs=(),
        conversation_id="",
        continue_last=False,
        *extra,
        **kwargs,
    ):
        captured.update(
            query=query,
            model=model,
            add_dirs=add_dirs,
            conversation_id=conversation_id,
            continue_last=continue_last,
        )
        return _ok("search result", model=model)

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    result = await tools.agy_web_search(
        "Python version",
        None,
        str(tmp_path),
        model="gemini-3.5-flash",
        add_dirs=["/tmp/extra"],
        conversation_id="conv-123",
        continue_last=True,
    )
    assert result.output == "search result"
    assert (
        "Please use web search to find current information about" in captured["query"]
    )
    assert captured["model"] == "gemini-3.5-flash"
    assert captured["add_dirs"] == ("/tmp/extra",)
    assert captured["conversation_id"] == "conv-123"
    assert captured["continue_last"] is True


# ---------------------------------------------------------------------------
# agy_list_models
# ---------------------------------------------------------------------------

# Captured from a real `agy models` run (agy 1.x, 2026-11-20): a header line,
# then `<slug><TAB><Display Name>` rows. Regression fixture: parsing whole lines
# made every explicit `model=` fail validation.
_MODELS_OUTPUT = (
    "Fetching available models...\n"
    "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
    "gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)\n"
    "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
    "claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n"
    "claude-opus-4-6-thinking\tClaude Opus 4.6 (Thinking)\n"
    "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n"
)
_MODEL_NAMES = [
    "Gemini 3.8 Flash (High)",
    "Gemini 3.8 Flash (Medium)",
    "Gemini 3.8 Flash (Low)",
    "Claude Sonnet 4.6 (Thinking)",
    "Claude Opus 4.6 (Thinking)",
    "GPT-OSS 120B (Medium)",
]


def test_parse_models_real_output_keeps_display_names_and_drops_header():
    import src.tools as tools

    assert tools._parse_models(_MODELS_OUTPUT) == _MODEL_NAMES


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", []),
        ("   \n\n", []),
        ("Error: agy not found", []),
        ("Fetching available models...", []),
        ("plain line without a tab", []),
        ("slug\t", []),
        ("slug\t   \n", []),
        ("slug\tName", ["Name"]),
        ("slug\t  Padded Name  ", ["Padded Name"]),
        ("slug\tName\r\nslug2\tName 2\r\n", ["Name", "Name 2"]),
        ("slug\tName\twith\ttabs", ["Name\twith\ttabs"]),
        ("\tNo slug", []),
        ("Error: failed\tcode 1", []),
        ("has space\tName", []),
    ],
)
def test_parse_models_edge_cases(text, expected):
    import src.tools as tools

    assert tools._parse_models(text) == expected


async def test_validate_model_accepts_every_real_display_name(monkeypatch):
    import src.tools as tools

    async def fake():
        return _ok(_MODELS_OUTPUT)

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    tools._models_cache = None
    for name in _MODEL_NAMES:
        await tools._validate_model(name)


@pytest.mark.parametrize(
    "slug",
    [
        "gemini-3.8-flash-low",
        "claude-sonnet-4-6",
    ],
)
async def test_validate_model_accepts_every_real_slug(monkeypatch, slug):
    import src.tools as tools

    async def fake():
        return _ok(_MODELS_OUTPUT)

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    tools._models_cache = None
    await tools._validate_model(slug)


@pytest.mark.parametrize(
    "bad", ["sonnet", "Gemini 3.8 Flash", "Fetching available models..."]
)
async def test_validate_model_rejects_partials_and_header(monkeypatch, bad):
    import src.tools as tools

    async def fake():
        return _ok(_MODELS_OUTPUT)

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    tools._models_cache = None
    with pytest.raises(tools.ToolError):
        await tools._validate_model(bad)


async def test_consult_with_real_model_list_reaches_agy(tmp_path, monkeypatch):
    """End to end: validation against the real list, then the model reaches the
    outcome call unchanged (regression for 'every model= is rejected')."""
    import src.tools as tools

    async def fake_models():
        return _ok(_MODELS_OUTPUT)

    seen = {}

    async def fake_consult(*args, **kwargs):
        seen["args"] = args
        return _ok("answer")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    monkeypatch.setattr(
        tools.cli, "execute_antigravity_simple_outcome_async", fake_consult
    )
    tools._models_cache = None
    result = await tools.agy_consult(
        "Hi", str(tmp_path), None, model="Gemini 3.8 Flash (Low)"
    )
    assert result.output == "answer"
    assert "Gemini 3.8 Flash (Low)" in seen["args"]


async def test_list_models_header_only_does_not_poison_cache(monkeypatch):
    import src.tools as tools

    async def fake():
        return _ok("Fetching available models...")

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    tools._models_cache = None
    result = await tools.agy_list_models(None)
    assert tools._models_cache is None
    assert result.output == "Fetching available models..."


@pytest.mark.skipif(
    shutil.which("agy") is None
    or os.environ.get("ANTIGRAVITY_BRIDGE_LIVE_TESTS") != "1",
    reason="live test: set ANTIGRAVITY_BRIDGE_LIVE_TESTS=1 with agy installed",
)
async def test_live_agy_models_parse_and_validate():
    """Opt-in contract test against the real agy: the output format must still
    parse, and every listed model must validate."""
    import src.tools as tools

    tools._models_cache = None
    names = await tools._fetch_model_names()
    assert names, "agy models produced no parseable rows: format changed?"
    for name in names:
        await tools._validate_model(name)


async def test_agy_list_models_delegates(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake():
        return _ok(_MODELS_OUTPUT)

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    result = await tools.agy_list_models(None)
    assert isinstance(result, tools.AgyResult)
    expected_lines = [line for line in _MODELS_OUTPUT.splitlines() if "\t" in line]
    assert result.output == "\n".join(expected_lines)
    # Listing also primes the completion cache as a side effect.
    assert tools._models_cache == _MODEL_NAMES


# ---------------------------------------------------------------------------
# tool annotations / titles / instructions
# ---------------------------------------------------------------------------


def test_tools_carry_annotations_and_titles():
    import src.tools as tools

    seen = tools.mcp._tool_manager.list_tools()
    by_name = {t.name: t for t in seen}
    consult = by_name["agy_consult"]
    assert consult.title == "Consult Antigravity (agy)"
    assert consult.annotations is not None
    assert consult.annotations.read_only_hint is False
    assert consult.annotations.open_world_hint is True
    models = by_name["agy_list_models"]
    assert models.annotations.read_only_hint is True


@pytest.mark.parametrize(
    "name", ["agy_consult", "agy_consult_with_files", "agy_web_search"]
)
def test_tools_that_run_agy_are_not_read_only(name):
    """Regression: agy_web_search advertised readOnlyHint=True although it runs
    the same agent (with the same permission flags) as agy_consult, so a client
    could auto-approve it."""
    import src.tools as tools

    tool = {t.name: t for t in tools.mcp._tool_manager.list_tools()}[name]
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.open_world_hint is True


class _BrokenCtx:
    """A context whose client has gone away: every log call raises."""

    async def info(self, message, **extra):
        raise RuntimeError("client disconnected")

    error = warning = debug = info


async def test_client_disconnect_does_not_discard_a_successful_result(
    tmp_path, monkeypatch
):
    """Regression: a failing ctx.info replaced a result agy had already produced."""
    import src.tools as tools

    async def fake(*a, **k):
        return _ok("the answer")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    tools._models_cache = []
    result = await tools.agy_consult("Hi", str(tmp_path), _BrokenCtx())
    assert result.output == "the answer"


async def test_client_disconnect_keeps_the_real_error(tmp_path, monkeypatch):
    """Regression: the failing ctx.error masked the actual ToolError message."""
    import src.tools as tools

    async def fake(*a, **k):
        return _err("Antigravity CLI Error: real failure")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    tools._models_cache = []
    with pytest.raises(tools.ToolError, match="real failure"):
        await tools.agy_consult("Hi", str(tmp_path), _BrokenCtx())


def test_tool_schema_excludes_ctx_and_forbids_extras():
    """Regression: ``ctx`` must be injected, not exposed as a required arg, and
    the input schema must forbid unknown parameters."""
    import src.tools as tools

    for name in (
        "agy_consult",
        "agy_consult_with_files",
        "agy_web_search",
        "agy_list_models",
    ):
        tool = tools.mcp._tool_manager._tools[name]
        schema = tool.parameters
        # ctx is never a user-facing argument
        assert "ctx" not in schema.get("properties", {}), name
        assert "ctx" not in schema.get("required", []), name
        # The tool must be wired to receive the injected context.
        assert tool.context_kwarg == "ctx", name
        # Unknown parameters must be rejected (advertised to clients).
        assert schema.get("additionalProperties") is False, name


async def test_agy_consult_rejects_unknown_argument():
    """Passing a parameter the tool does not declare must raise a ToolError."""
    import src.tools as tools

    tool = tools.mcp._tool_manager._tools["agy_consult"]
    with pytest.raises(tools.ToolError) as exc_info:
        await tool.run(
            {"query": "hi", "directory": "/tmp", "bogus_opt": 123}, context=None
        )
    assert "bogus_opt" in str(exc_info.value)


async def test_agy_consult_run_injects_context(tmp_path, monkeypatch):
    """Regression: FastMCP must auto-inject ``ctx`` on the ``tool.run`` path.

    With postponed annotations (``from __future__ import annotations``) FastMCP
    cannot detect ``ctx`` as the injected context kwarg, exposes it as a
    *required* user argument, and every ``tool.run`` fails with
    ``ctx - Field required``. Driving the tool through its real ``run`` entry
    point with a context object confirms the context is both injected and used.
    """
    import src.tools as tools

    async def fake(*a, **k):
        return _ok("response")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    tool = tools.mcp._tool_manager._tools["agy_consult"]
    ctx = _FakeCtx()
    # If ctx were not auto-injected, this call raises instead of returning.
    await tool.run({"query": "Hi", "directory": str(tmp_path)}, context=ctx)
    assert any(lvl == "info" for lvl, _ in ctx.events)


async def test_agy_consult_with_files_rejects_bad_mode(tmp_path, monkeypatch):
    """An unsupported ``mode`` must fail fast with a ToolError, before any CLI call."""
    import src.tools as tools

    # Ensure no subprocess can run if validation somehow misses.
    async def boom(*a, **k):
        raise AssertionError("executor should not run for a bad mode")

    monkeypatch.setattr(tools.cli, "execute_antigravity_with_files_outcome_async", boom)
    with pytest.raises(tools.ToolError) as exc_info:
        await tools.agy_consult_with_files(
            "Review", str(tmp_path), ["x.py"], None, mode="weird"
        )
    assert "Unsupported files mode" in str(exc_info.value)


def test_server_has_instructions():
    import src.tools as tools

    assert tools.mcp.instructions
    assert "agy_consult" in tools.mcp.instructions
    assert "conversation_id" in tools.mcp.instructions
    assert "usage" in tools.mcp.instructions


# ---------------------------------------------------------------------------
# resource
# ---------------------------------------------------------------------------


def test_settings_resource_includes_version():
    import src
    import src.tools as tools

    payload = json.loads(tools.settings_resource())
    assert payload["version"] == src.__version__
    assert "default_timeout" in payload
    assert "force_tty" in payload
    # No secret fields exist, but ensure no placeholder key leaks.
    assert "api_key" not in payload


def test_settings_resource_complete_and_humanized():
    """The resource exposes every Settings field plus human-readable companions."""
    import src.tools as tools

    payload = json.loads(tools.settings_resource())
    # The two previously-missing truncation-chunk settings are now present.
    assert "inline_chunk_head_bytes" in payload
    assert "inline_chunk_tail_bytes" in payload
    # Dimensional settings carry a ``*_human`` companion.
    assert payload["max_inline_file_bytes_human"] == "512.0 KB"
    assert payload["max_inline_total_bytes_human"] == "1.0 MB"
    assert payload["inline_chunk_head_bytes_human"] == "64.0 KB"
    assert payload["default_timeout_human"] == "600 s"
    assert payload["max_query_length_human"] == "100000 chars"
    # Scalar values remain machine-parseable (backward compatible).
    assert payload["max_inline_file_bytes"] == 524288
    assert isinstance(payload["default_timeout"], int)


# ---------------------------------------------------------------------------
# prompts
# ---------------------------------------------------------------------------


def test_investigate_project_prompt():
    import src.tools as tools

    text = tools.investigate_project("/repo", exclude="web/")
    assert "/repo" in text
    assert "web/" in text


def test_code_review_prompt():
    import src.tools as tools

    text = tools.code_review("/repo", focus="security")
    assert "/repo" in text
    assert "security" in text


def test_consult_prompt_includes_model():
    import src.tools as tools

    assert tools.consult("hello", model="X") == "[model: X] hello"
    assert tools.consult("hello") == "hello"


# ---------------------------------------------------------------------------
# completion
# ---------------------------------------------------------------------------


async def test_fetch_model_names_caches(tmp_path, monkeypatch):
    import src.tools as tools

    calls = []

    async def fake_models():
        calls.append(1)
        return _ok("Fetching available models...\na\tModel A\nb\tModel B")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    first = await tools._fetch_model_names()
    second = await tools._fetch_model_names()
    assert first == ["Model A", "Model B"]
    assert second == first
    assert len(calls) == 1  # cached after first call


async def test_fetch_model_names_no_thundering_herd(tmp_path, monkeypatch):
    """Concurrent cold-start calls must not each spawn ``agy models`` — the
    fetch lock dedupes them (mirrors the health-check lock)."""
    import src.tools as tools

    calls = []

    async def fake_models():
        calls.append(1)
        await asyncio.sleep(0.02)  # widen the race window
        return _ok("a\tModel A\nb\tModel B")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    tools._models_cache = None
    tools._models_lock = asyncio.Lock()  # fresh lock for test isolation
    a, b = await asyncio.gather(tools._fetch_model_names(), tools._fetch_model_names())
    assert a == b == ["Model A", "Model B"]
    assert len(calls) == 1  # only one fetch despite two concurrent callers


async def test_fetch_model_names_rejects_error_output(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake_models():
        # success=True but the body is an error banner — the guard must still
        # reject it rather than parse "Error: ..." as a model name.
        return _ok("Error: Antigravity CLI not found. Install with: ...")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    assert await tools._fetch_model_names() == []


async def test_completion_suggests_models_for_model_arg(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake_models():
        return _ok("a\tModel A\nb\tModel B")

    monkeypatch.setattr(
        tools.cli, "execute_antigravity_models_outcome_async", fake_models
    )
    res = await tools._complete_arguments(None, SimpleNamespace(name="model"), None)
    assert res is not None
    assert "Model A" in res.values


async def test_completion_ignores_other_args(tmp_path, monkeypatch):
    import src.tools as tools

    res = await tools._complete_arguments(None, SimpleNamespace(name="directory"), None)
    assert res is None


# ---------------------------------------------------------------------------
# failure paths (every tool raises ToolError on an unsuccessful outcome)
# ---------------------------------------------------------------------------


async def test_agy_consult_with_files_raises_on_failure(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake(*a, **k):
        return _err("Antigravity CLI Error: timed out")

    monkeypatch.setattr(tools.cli, "execute_antigravity_with_files_outcome_async", fake)
    with pytest.raises(tools.ToolError):
        await tools.agy_consult_with_files("Review", str(tmp_path), ["x.py"], None)


async def test_agy_web_search_raises_on_failure(tmp_path, monkeypatch):
    import src.tools as tools

    tools._models_cache = []  # skip model validation

    async def fake(*a, **k):
        return _err("Antigravity CLI Error: auth")

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    with pytest.raises(tools.ToolError):
        await tools.agy_web_search("anything", None, str(tmp_path))


async def test_agy_list_models_raises_on_failure(monkeypatch):
    import src.tools as tools

    async def fake():
        return _err("Antigravity CLI not found")

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", fake)
    with pytest.raises(tools.ToolError):
        await tools.agy_list_models(None)


# ---------------------------------------------------------------------------
# helper edge cases
# ---------------------------------------------------------------------------


async def test_fetch_model_names_swallows_exception(monkeypatch):
    import src.tools as tools

    async def boom():
        raise RuntimeError("agy exploded")

    monkeypatch.setattr(tools.cli, "execute_antigravity_models_outcome_async", boom)
    assert await tools._fetch_model_names() == []


async def test_notify_skips_missing_handler():
    """A ctx object without the requested level method must not crash."""
    import src.tools as tools

    class _Empty:
        pass

    await tools._notify(_Empty(), "info", "hello")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# server metadata + entry point
# ---------------------------------------------------------------------------


def test_mcp_server_name():
    import src.tools as tools

    assert tools.mcp.name == "antigravity-bridge"


def test_mcp_server_advertises_app_version():
    """The handshake must report the app version, not the mcp SDK version."""
    import src
    import src.tools as tools

    advertised = tools.mcp.version
    assert advertised == src.__version__
    from importlib.metadata import version as pkg_version

    assert advertised != pkg_version("mcp")


def test_mcp_handshake_advertises_app_version():
    """Real initialize handshake returns the app version in serverInfo.version."""
    import subprocess

    import src

    repo_root = Path(__file__).resolve().parents[1]
    req = (
        '{"jsonrpc":"2.0","id":1,"method":"initialize",'
        '"params":{"protocolVersion":"2024-11-05","capabilities":{},'
        '"clientInfo":{"name":"t","version":"1"}}}\n'
    )
    # Generous timeout: a cold interpreter plus the mcp import can take several
    # seconds on a loaded CI runner; it only guards against a hung server.
    proc = subprocess.run(
        [sys.executable, "-m", "src"],
        input=req,
        text=True,
        capture_output=True,
        timeout=60,
        cwd=str(repo_root),
    )
    assert proc.returncode == 0, f"server exited {proc.returncode}: {proc.stderr}"
    line = proc.stdout.splitlines()[0]
    resp = json.loads(line)
    assert resp["result"]["serverInfo"]["version"] == src.__version__


def test_main_function_exists():
    import src.tools as tools

    assert callable(tools.main)


def test_main_sets_up_logging_and_signals(monkeypatch):
    import signal as _signal

    import src.tools as tools

    setup_calls = {}

    def fake_setup(level, fmt):
        setup_calls["args"] = (level, fmt)

    monkeypatch.setattr(tools.observability, "setup_logging", fake_setup)
    monkeypatch.setattr(tools.config, "validate_config", lambda: None)
    monkeypatch.setattr(tools, "mcp", SimpleNamespace(run=lambda: None))

    registered = []
    monkeypatch.setattr(
        tools.signal, "signal", lambda sig, handler: registered.append(sig)
    )

    tools.main()
    assert "args" in setup_calls
    assert _signal.SIGTERM in registered
    assert _signal.SIGINT in registered


def test_main_config_error_exits(monkeypatch):
    import src.tools as tools

    monkeypatch.setattr(tools.observability, "setup_logging", lambda *a, **k: None)

    def bad():
        raise tools.config.ConfigError("bad timeout")

    monkeypatch.setattr(tools.config, "validate_config", bad)
    with pytest.raises(SystemExit) as exc_info:
        tools.main()
    assert exc_info.value.code == 1


def test_main_run_swallows_keyboard_interrupt(monkeypatch):
    """A KeyboardInterrupt from mcp.run() is caught and logged, not propagated."""
    import src.tools as tools

    monkeypatch.setattr(tools.observability, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(tools.config, "validate_config", lambda: None)

    def raise_kbi():
        raise KeyboardInterrupt

    monkeypatch.setattr(tools, "mcp", SimpleNamespace(run=raise_kbi))
    monkeypatch.setattr(tools.signal, "signal", lambda sig, handler: None)
    tools.main()  # must not raise


def test_main_shutdown_handler_exits_cleanly(monkeypatch):
    """The registered signal handler exits with code 0 when invoked."""
    import src.tools as tools

    captured = {}

    def fake_signal(sig, handler):
        captured[sig] = handler

    monkeypatch.setattr(tools.observability, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(tools.config, "validate_config", lambda: None)
    monkeypatch.setattr(tools, "mcp", SimpleNamespace(run=lambda: None))
    monkeypatch.setattr(tools.signal, "signal", fake_signal)

    tools.main()
    with pytest.raises(SystemExit) as exc_info:
        captured[tools.signal.SIGTERM](15, None)
    assert exc_info.value.code == 0


async def test_agy_consult_rejects_bad_effort_and_agy_mode(tmp_path):
    import src.tools as tools

    with pytest.raises(tools.ToolError, match="Unsupported effort"):
        await tools.agy_consult("Hi", str(tmp_path), None, effort="extreme")

    with pytest.raises(tools.ToolError, match="Unsupported agy_mode"):
        await tools.agy_consult("Hi", str(tmp_path), None, agy_mode="yolo")


async def test_agy_consult_propagates_conversation_id_and_usage(tmp_path, monkeypatch):
    import src.tools as tools

    async def fake(*args, **kwargs):
        return tools.cli.AgyOutcome(
            success=True,
            output="done",
            model="Gemini 4 Hydrogen (Low)",
            duration_ms=12.5,
            conversation_id="conv-xyz",
            usage={"total_tokens": 42},
        )

    monkeypatch.setattr(tools.cli, "execute_antigravity_simple_outcome_async", fake)
    res = await tools.agy_consult("Hi", str(tmp_path), None)
    assert res.conversation_id == "conv-xyz"
    assert res.usage == {"total_tokens": 42}
