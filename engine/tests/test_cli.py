"""python -m app.cli hash-password."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from collections.abc import Iterator

import pytest
from argon2 import PasswordHasher
from helpers import ENGINE_DIR

from app import cli

LINE_RE = re.compile(r"^OPERATOR_PASSWORD_HASH='(\$argon2id\$v=19\$m=65536,t=3,p=4\$[^']+)'$")
HINT = "Replace the OPERATOR_PASSWORD_HASH line in .env with this line (keep the single quotes)."


def test_password_stdin_subprocess() -> None:
    password = "a perfectly fine password"
    result = subprocess.run(
        [sys.executable, "-m", "app.cli", "hash-password", "--password-stdin"],
        input=password + "\n",
        capture_output=True,
        text=True,
        cwd=ENGINE_DIR,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    match = LINE_RE.match(lines[0])
    assert match, lines[0]
    assert PasswordHasher().verify(match.group(1), password)
    assert HINT in result.stderr
    assert password not in result.stdout + result.stderr


def test_password_stdin_subprocess_non_ascii_utf8() -> None:
    # A real pipe of UTF-8 bytes (what printf sends from Git Bash) with Python's UTF-8 mode
    # off, so stdin's text layer uses the locale encoding (cp1252 on Windows). The printed
    # hash must still verify against the real password.
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONUTF8", "PYTHONIOENCODING")
    }
    result = subprocess.run(
        [sys.executable, "-m", "app.cli", "hash-password", "--password-stdin"],
        input=(NON_ASCII_PASSWORD + "\n").encode("utf-8"),
        capture_output=True,
        cwd=ENGINE_DIR,
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    stdout = result.stdout.decode("ascii")  # the hash line is pure ASCII
    match = LINE_RE.match(stdout.strip())
    assert match, stdout
    assert PasswordHasher().verify(match.group(1), NON_ASCII_PASSWORD)


def run_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdin: str | bytes
) -> tuple[int, str, str]:
    # A real text stream over BYTES, like a pipe: --password-stdin reads sys.stdin.buffer.
    # The text layer is cp1252 on purpose, the Windows default that used to garble input.
    raw = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))
    code = cli.main(["hash-password", "--password-stdin"])
    out, err = capsys.readouterr()
    return code, out, err


def test_short_password_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_main(monkeypatch, capsys, "elevenchars\n")
    assert code == 2
    assert out == ""
    assert "at least 12 characters" in err


def test_empty_input_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _err = run_main(monkeypatch, capsys, "")
    assert code == 2
    assert out == ""


def test_too_long_password_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run_main(monkeypatch, capsys, "x" * 1025 + "\n")
    assert code == 2
    assert out == ""
    assert "at most 1024" in err


def test_spaces_are_kept_and_crlf_stripped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _err = run_main(monkeypatch, capsys, "  spaced password  \r\n")
    assert code == 0
    match = LINE_RE.match(out.strip())
    assert match
    assert PasswordHasher().verify(match.group(1), "  spaced password  ")


def test_leading_byte_order_mark_is_dropped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Windows PowerShell can prepend a BOM when piping; the hash must match the typed password.
    code, out, _err = run_main(monkeypatch, capsys, b"\xef\xbb\xbfpiped password 1\r\n")
    assert code == 0
    match = LINE_RE.match(out.strip())
    assert match
    assert PasswordHasher().verify(match.group(1), "piped password 1")


# "passwoerd" with a-umlaut and o-umlaut, plus a euro sign: none of these is ASCII.
NON_ASCII_PASSWORD = "p\u00e4ssw\u00f6rd-\u20ac-12345"


def test_non_ascii_password_is_read_as_utf8(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The browser sends the password as UTF-8; the hash must be made from the same text, not
    # from its cp1252 mojibake.
    code, out, _err = run_main(monkeypatch, capsys, NON_ASCII_PASSWORD + "\n")
    assert code == 0
    match = LINE_RE.match(out.strip())
    assert match
    assert PasswordHasher().verify(match.group(1), NON_ASCII_PASSWORD)


@pytest.mark.parametrize(
    "raw",
    [
        NON_ASCII_PASSWORD.encode("cp1252") + b"\n",  # a cp1252 pipe: b"\xe4" is not UTF-8
        b"\xff\xfep\x00w\x00",  # UTF-16 with its byte-order mark
    ],
    ids=["cp1252", "utf16"],
)
def test_stdin_that_is_not_utf8_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: bytes
) -> None:
    code, out, err = run_main(monkeypatch, capsys, raw)
    assert code == 2
    assert out == ""
    assert err.strip() == cli.MSG_STDIN_NOT_UTF8
    assert "Traceback" not in err


def test_stdin_without_a_byte_stream_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No .buffer (an IDE or harness replaced stdin with a plain text object): the bytes
    # cannot be checked, so refuse instead of guessing the encoding.
    monkeypatch.setattr(sys, "stdin", io.StringIO("a perfectly fine password\n"))
    assert cli.main(["hash-password", "--password-stdin"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert cli.MSG_STDIN_NOT_UTF8 in err


def fake_getpass(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> list[str]:
    prompts: list[str] = []
    replies: Iterator[str] = iter(answers)

    def _getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(cli.getpass, "getpass", _getpass)
    return prompts


def test_prompt_mode_success(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = fake_getpass(monkeypatch, ["twelve chars ok", "twelve chars ok"])
    assert cli.main(["hash-password"]) == 0
    assert len(prompts) == 2
    out, err = capsys.readouterr()
    assert LINE_RE.match(out.strip())
    assert HINT in err


def test_prompt_mode_mismatch_exit_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_getpass(monkeypatch, ["twelve chars ok", "twelve chars no"])
    assert cli.main(["hash-password"]) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "do not match" in err


def test_prompt_mode_short_fails_before_repeat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prompts = fake_getpass(monkeypatch, ["short"])
    assert cli.main(["hash-password"]) == 2
    assert len(prompts) == 1
    assert capsys.readouterr().out == ""


def test_no_command_is_usage_error() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2
