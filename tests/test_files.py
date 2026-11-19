import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.files as files


@pytest.fixture(autouse=True)
def reset_config(monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_MAX_INLINE_FILE_COUNT", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_MAX_INLINE_TOTAL_BYTES", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_MAX_INLINE_FILE_BYTES", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_INLINE_HEAD_BYTES", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_INLINE_TAIL_BYTES", raising=False)


def test_resolve_path_relative():
    abs_path, rel_path = files.resolve_path("/project", "src/main.py")
    assert abs_path == "/project/src/main.py"
    assert rel_path == "src/main.py"


def test_resolve_path_absolute():
    abs_path, rel_path = files.resolve_path("/project", "/other/file.py")
    assert abs_path == "/other/file.py"
    assert rel_path is None


def test_resolve_path_outside_directory():
    _abs_path, rel_path = files.resolve_path("/project", "../secret/key.pem")
    assert rel_path is None


def test_read_file_small(tmp_path):
    f = tmp_path / "small.txt"
    f.write_text("hello world", encoding="utf-8")
    content, truncated, used = files.read_file_for_inline(str(f))
    assert content == "hello world"
    assert truncated is False
    assert used > 0


def test_read_file_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_BYTES", 10)
    monkeypatch.setattr("src.config.INLINE_CHUNK_HEAD_BYTES", 4)
    monkeypatch.setattr("src.config.INLINE_CHUNK_TAIL_BYTES", 4)
    f = tmp_path / "big.txt"
    f.write_text("0123456789abcdefghij", encoding="utf-8")
    content, truncated, _used = files.read_file_for_inline(str(f))
    assert truncated is True
    assert "[... truncated ...]" in content


def test_read_file_strips_nul_bytes_past_the_binary_sniff(tmp_path):
    """Regression: a NUL after the 2 KB sniff window passed the text check and
    later made the spawn raise 'embedded null byte'."""
    f = tmp_path / "late_nul.txt"
    f.write_bytes(b"a" * 3000 + b"\x00" + b"b" * 10)
    content, truncated, _used = files.read_file_for_inline(str(f))
    assert truncated is False
    assert "\x00" not in content
    assert content == "a" * 3000 + "b" * 10


def test_read_file_truncated_strips_nul_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_BYTES", 10)
    monkeypatch.setattr("src.config.INLINE_CHUNK_HEAD_BYTES", 6)
    monkeypatch.setattr("src.config.INLINE_CHUNK_TAIL_BYTES", 6)
    f = tmp_path / "big.txt"
    f.write_bytes(b"ab\x00cdefghijkl\x00mn")
    content, truncated, _used = files.read_file_for_inline(str(f))
    assert truncated is True
    assert "\x00" not in content


def test_prepare_inline_payload_basic(tmp_path):
    f = tmp_path / "test.py"
    f.write_text("print('hello')", encoding="utf-8")
    payload, warnings = files.prepare_inline_payload(str(tmp_path), ["test.py"])
    assert "=== test.py ===" in payload
    assert "print('hello')" in payload
    assert len(warnings) == 0


def test_prepare_inline_payload_missing_file(tmp_path):
    _payload, warnings = files.prepare_inline_payload(str(tmp_path), ["gone.txt"])
    assert "Skipped missing file: gone.txt" in warnings


def test_prepare_inline_payload_total_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_COUNT", 2)
    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f3 = tmp_path / "c.txt"
    f1.write_text("a", encoding="utf-8")
    f2.write_text("b", encoding="utf-8")
    f3.write_text("c", encoding="utf-8")
    _payload, warnings = files.prepare_inline_payload(
        str(tmp_path), ["a.txt", "b.txt", "c.txt"]
    )
    assert "Inline file limit reached" in "\n".join(warnings)


def test_prepare_inline_payload_uses_antigravity_label(tmp_path, monkeypatch):
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_BYTES", 5)
    monkeypatch.setattr("src.config.INLINE_CHUNK_HEAD_BYTES", 2)
    monkeypatch.setattr("src.config.INLINE_CHUNK_TAIL_BYTES", 2)
    f = tmp_path / "big.txt"
    f.write_text("0123456789", encoding="utf-8")
    payload, _warnings = files.prepare_inline_payload(str(tmp_path), ["big.txt"])
    assert "[antigravity-bridge]" in payload


def test_prepare_at_command_prompt_basic(tmp_path):
    f = tmp_path / "src" / "app.py"
    f.parent.mkdir()
    f.write_text("code", encoding="utf-8")
    prompt, warnings = files.prepare_at_command_prompt(str(tmp_path), ["src/app.py"])
    assert "@src/app.py" in prompt
    assert len(warnings) == 0


def test_prepare_at_command_prompt_missing(tmp_path):
    _prompt, warnings = files.prepare_at_command_prompt(str(tmp_path), ["nope.txt"])
    assert "No readable files" in "\n".join(warnings)


def test_prepare_at_command_prompt_outside_directory(tmp_path):
    _prompt, warnings = files.prepare_at_command_prompt(str(tmp_path), ["/etc/passwd"])
    assert "Skipped file outside working directory" in "\n".join(warnings)


def test_prepare_inline_payload_skips_binary(tmp_path):
    b = tmp_path / "x.bin"
    b.write_bytes(b"\x00\x01\x02PNG")
    payload, warnings = files.prepare_inline_payload(str(tmp_path), ["x.bin"])
    assert payload == ""
    assert any("binary" in w.lower() for w in warnings)


def test_prepare_inline_payload_skips_escape(tmp_path):
    # File outside the working directory must NOT be inlined (security hole fix).
    payload, warnings = files.prepare_inline_payload(
        str(tmp_path), ["../../../../etc/hostname"]
    )
    assert payload == ""
    assert any("outside working directory" in w.lower() for w in warnings)


def test_prepare_inline_payload_skips_escape_symlink(tmp_path):
    # A symlink inside the working dir that resolves OUTSIDE must be rejected.
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    target = tmp_path / "secret.txt"  # outside the sandbox working dir
    target.write_text("secret", encoding="utf-8")
    link = sandbox / "link.txt"
    link.symlink_to(target)
    payload, warnings = files.prepare_inline_payload(str(sandbox), ["link.txt"])
    assert payload == ""
    assert any("outside working directory" in w.lower() for w in warnings)


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="mkfifo unavailable on this platform"
)
def test_prepare_inline_payload_skips_fifo(tmp_path):
    # A FIFO (named pipe) is a non-regular special file. Opening it BLOCKS until
    # a writer connects, which would hang the MCP event loop. The guard in
    # prepare_inline_payload must skip it before any open() call, so this test
    # returns in milliseconds rather than hanging.
    fifo = tmp_path / "pipe"
    os.mkfifo(str(fifo))

    payload, warnings = files.prepare_inline_payload(str(tmp_path), ["pipe"])

    assert payload == ""
    assert any("non-regular" in w.lower() for w in warnings)


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="mkfifo unavailable on this platform"
)
def test_prepare_at_command_prompt_skips_fifo(tmp_path):
    # @-command mode applies the same regular-file guard: handing a FIFO to agy
    # (which reads the file itself in this mode) would block the subprocess.
    fifo = tmp_path / "pipe"
    os.mkfifo(str(fifo))
    _prompt, warnings = files.prepare_at_command_prompt(str(tmp_path), ["pipe"])
    assert any("non-regular" in w.lower() for w in warnings)


def test_prepare_at_command_prompt_count_cap(tmp_path, monkeypatch):
    # The count cap applies to @-command mode so agy is never handed an unbounded
    # file list.
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_COUNT", 1)
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    prompt, warnings = files.prepare_at_command_prompt(
        str(tmp_path), ["a.txt", "b.txt"]
    )
    assert "@a.txt" in prompt
    assert "@b.txt" not in prompt
    assert any("File limit reached" in w for w in warnings)


def test_prepare_at_command_prompt_disabled(tmp_path, monkeypatch):
    # MAX_INLINE_FILE_COUNT<=0 disables @-command attachments entirely.
    monkeypatch.setattr("src.config.MAX_INLINE_FILE_COUNT", 0)
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    prompt, warnings = files.prepare_at_command_prompt(str(tmp_path), ["a.txt"])
    assert prompt == ""
    assert any("disabled" in w.lower() for w in warnings)


def test_prepare_inline_payload_total_bytes_exceeded(tmp_path, monkeypatch):
    # The cumulative byte cap skips a file that would push the payload over the
    # configured total (not just the per-file or per-call count limits).
    monkeypatch.setattr("src.config.MAX_INLINE_TOTAL_BYTES", 5)
    (tmp_path / "a.txt").write_text("aaaa", encoding="utf-8")  # 4B, under 5
    (tmp_path / "b.txt").write_text("bb", encoding="utf-8")  # would exceed 5
    payload, warnings = files.prepare_inline_payload(str(tmp_path), ["a.txt", "b.txt"])
    assert "=== a.txt ===" in payload
    assert "=== b.txt ===" not in payload
    assert any("exceeded" in w.lower() for w in warnings)
