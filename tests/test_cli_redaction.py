from __future__ import annotations

import io
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from agent_memory.cli import main


def test_redaction_test_scrubs_stdin_and_prints_summary() -> None:
    stdin = io.StringIO("export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE")
    out = io.StringIO()
    err = io.StringIO()

    with patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
        rc = main(["redaction-test"])

    assert rc == 0
    assert "<REDACTED:aws_access_key>" in out.getvalue()
    assert "AKIAIOSFODNN7EXAMPLE" not in out.getvalue()
    summary = err.getvalue()
    assert "# match counts" in summary
    assert "aws_access_key: 1" in summary


def test_redaction_test_clean_input_zero_match_counts() -> None:
    stdin = io.StringIO("nothing sensitive here")
    out = io.StringIO()
    err = io.StringIO()

    with patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
        rc = main(["redaction-test"])

    assert rc == 0
    assert out.getvalue().strip() == "nothing sensitive here"
    # Every default scrubber listed in the summary, all at 0.
    summary = err.getvalue()
    for name in (
        "aws_access_key",
        "github_pat",
        "jwt",
        "slack_token",
        "private_key_header",
        "env_assignment",
    ):
        assert f"{name}: 0" in summary


def test_redaction_test_returns_nonzero_when_scrubber_raises(monkeypatch) -> None:
    import agent_memory.redaction as redaction_pkg
    from agent_memory.redaction import scrubbers as scrubbers_mod

    class _ExplodingPattern:
        def subn(self, _repl, _text):
            raise RuntimeError("scrubber broken")

    bad = scrubbers_mod.Scrubber(
        name="exploder",
        pattern=_ExplodingPattern(),  # type: ignore[arg-type]
        replacement="<REDACTED:exploder>",
    )
    # Patch both bindings — cli.py re-imports `from agent_memory.redaction import
    # DEFAULT_SCRUBBERS`, which resolves through the package re-export.
    monkeypatch.setattr(redaction_pkg, "DEFAULT_SCRUBBERS", [bad])
    monkeypatch.setattr(scrubbers_mod, "DEFAULT_SCRUBBERS", [bad])

    stdin = io.StringIO("anything")
    err = io.StringIO()
    with patch("sys.stdin", stdin), redirect_stderr(err):
        rc = main(["redaction-test"])

    assert rc != 0
    assert "scrubber raised" in err.getvalue()
