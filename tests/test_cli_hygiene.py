"""CLI hygiene regressions for broken pipes, execution-mode flags, and portable subcommands."""

from __future__ import annotations

import argparse
import errno
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ergora.agents.workflows import graphs
from ergora.interfaces import cli
from ergora.operations import tools


def test_subcommands_and_exp_arguments_have_help() -> None:
    def check(parser: argparse.ArgumentParser, *, in_exp: bool = False) -> None:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                described = {entry.dest for entry in action._choices_actions if (entry.help or "").strip()}
                for name, child in action.choices.items():
                    assert name in described, child.prog
                    check(child, in_exp=in_exp or name == "exp")
            elif in_exp:
                assert (action.help or "").strip() and action.help != argparse.SUPPRESS, (parser.prog, action.dest)

    check(cli.parser())


@pytest.mark.parametrize("argv", [["ui", "theme", "keymap"], ["project", "import-reference", "spec", "--revision", "0"]])
def test_removed_duplicate_paths_are_rejected(argv):
    with pytest.raises(SystemExit) as error:
        cli.parser().parse_args(argv)
    assert error.value.code == 2


class _BrokenPipeStream(io.StringIO):
    def write(self, s: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")


def _run_with_closed_stdout_pipe(command: list[str]) -> tuple[int, str]:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "ergora", *command],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            env=dict(os.environ),
        )
    finally:
        os.close(write_fd)
    assert process.stderr is not None
    try:
        stderr = process.stderr.read().decode("utf-8", errors="replace")
        returncode = process.wait(timeout=15)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()
    return returncode, stderr


@pytest.mark.parametrize("command", (["tools", "list"], ["workflow", "presets"]))
def test_cli_piped_stdout_handles_broken_pipe_cleanly(command: list[str]) -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "ergora", *command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(os.environ),
    )
    assert process.stdout is not None and process.stderr is not None
    try:
        lines = [process.stdout.readline() for _ in range(3)]
        assert any(lines)
        process.stdout.close()
        stderr = process.stderr.read().decode("utf-8", errors="replace")
        returncode = process.wait(timeout=15)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stderr.close()

    assert returncode == 0, f"Unexpected exit code {returncode} with stderr={stderr!r}"
    assert stderr == "", f"Broken pipe emitted unexpected stderr: {stderr!r}"


@pytest.mark.parametrize("command", (["--help"], ["workflow", "--help"]))
def test_cli_help_with_closed_stdout_pipe_exits_cleanly(command: list[str]) -> None:
    returncode, stderr = _run_with_closed_stdout_pipe(command)
    assert returncode == 0, f"Unexpected exit code {returncode} with stderr={stderr!r}"
    assert stderr == "", f"Help broken pipe emitted unexpected stderr: {stderr!r}"


@pytest.mark.parametrize("command", (["run", "chat"], ["ui", "terminal"]))
@pytest.mark.parametrize("unbuffered", [False, True])
def test_interactive_closed_stdout_leaves_queued_stop_unread(tmp_path, command, unbuffered):
    argv = [sys.executable, *(["-u"] if unbuffered else []), "-m", "ergora", "--home", str(tmp_path), *command]
    reader, writer = os.pipe()
    os.close(reader)
    source, queue = os.pipe()
    with os.fdopen(writer, "wb") as output, os.fdopen(source, "rb") as commands:
        with os.fdopen(queue, "wb", buffering=0) as pending:
            pending.write(b"stop\n")
            result = subprocess.run(argv, stdin=commands, stdout=output, stderr=subprocess.PIPE, timeout=15, check=False)
        assert (result.returncode, result.stderr) == (0, b"")
        assert commands.read() == b"stop\n"


def test_cli_main_catches_in_process_broken_pipe_without_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = _BrokenPipeStream()
    monkeypatch.setattr(sys, "stdout", broken)
    assert cli.main(["tools", "list"]) == 0
    assert sys.stdout is broken
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("platform", "pipe", "expected_code"),
    [("nt", True, 0), ("nt", False, 2), ("posix", True, 2)],
    ids=("windows-pipe", "windows-file", "posix-pipe"),
)
def test_cli_main_handles_windows_invalid_argument_only_on_stdout_pipes(
    platform: str, pipe: bool, expected_code: int, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        with (tmp_path / "stdout").open("wb") as regular_file:
            class InvalidArgumentOnFlush(io.StringIO):
                def flush(self) -> None:
                    raise OSError(errno.EINVAL, "Invalid argument")

                def fileno(self) -> int:
                    return write_fd if pipe else regular_file.fileno()

            stream = InvalidArgumentOnFlush()
            monkeypatch.setattr(cli, "os", SimpleNamespace(name=platform, fstat=os.fstat))
            monkeypatch.setattr(sys, "stdout", stream)
            assert cli.main(["tools", "list"]) == expected_code
            assert sys.stdout is stream
            diagnostic = capsys.readouterr().err
            assert diagnostic == ("" if expected_code == 0 else "ERROR: [Errno 22] Invalid argument\n")
    finally:
        os.close(write_fd)


def test_cli_main_does_not_swallow_handler_broken_pipe_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    silenced: list[tuple[Any, Any]] = []
    original_stdout = sys.stdout

    def fail_socket() -> dict[str, Any]:
        raise BrokenPipeError("socket peer reset")

    monkeypatch.setattr(tools, "catalog", fail_socket)
    monkeypatch.setattr(cli, "_silence_broken_stream", lambda stream, proc: silenced.append((stream, proc)))

    assert cli.main(["tools", "list"]) == 2
    captured = capsys.readouterr()
    assert "ERROR:" in captured.err and "socket peer reset" in captured.err
    assert silenced == []
    assert sys.stdout is original_stdout


def test_cli_main_handles_broken_stderr_when_reporting_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_command() -> dict[str, Any]:
        raise ValueError("simulated failure")

    monkeypatch.setattr(tools, "catalog", fail_command)
    monkeypatch.setattr(sys, "stderr", _BrokenPipeStream())
    assert cli.main(["tools", "list"]) == 2

    with pytest.raises(SystemExit) as exited:
        cli.main(["run", "st"])
    assert exited.value.code == 2


@pytest.mark.parametrize("operation", ("check-input", "run-input"))
@pytest.mark.parametrize("mode", ("text-only", "task-mcp"))
def test_workflow_leaf_cli_accepts_supported_modes(operation: str, mode: str) -> None:
    command_parser = cli.parser()
    parsed = command_parser.parse_args(["workflow", "plumbing", operation, "demo", "input-dir", "--mode", mode])
    assert parsed.mode == mode

    default_parsed = command_parser.parse_args(["workflow", "plumbing", operation, "demo", "input-dir"])
    assert default_parsed.mode is None


@pytest.mark.parametrize("operation", ("check-input", "run-input"))
@pytest.mark.parametrize("mode", ("invalid-mode", "readonly-tools"))
def test_workflow_leaf_cli_rejects_unknown_mode(operation: str, mode: str) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.parser().parse_args(["workflow", "plumbing", operation, "demo", "input-dir", "--mode", mode])
    assert exited.value.code == 2


def test_workflow_run_cli_accepts_text_only_and_rejects_unsupported() -> None:
    command_parser = cli.parser()
    base = [
        "workflow", "plumbing", "run", "demo", "manifest.json",
        "--manifest-digest", "a" * 64,
        "--inputs", "inputs.json",
        "--directory", "out-dir",
        "--max-prompt-bytes", "1024",
    ]
    assert command_parser.parse_args(base).mode == "text-only"
    assert command_parser.parse_args([*base, "--mode", "text-only"]).mode == "text-only"

    for rejected in ("task-mcp", "readonly-tools"):
        with pytest.raises(SystemExit) as exited:
            command_parser.parse_args([*base, "--mode", rejected])
        assert exited.value.code == 2


def test_workflow_run_forwards_selected_mode_to_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs_file = tmp_path / "inputs.json"
    inputs_file.write_text(json.dumps({"task": "inspect"}), encoding="utf-8")
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text("{}", encoding="utf-8")
    base = [
        "--home", str(tmp_path / "home"), "workflow", "plumbing", "run", "demo", str(manifest_file),
        "--manifest-digest", "a" * 64,
        "--inputs", str(inputs_file),
        "--directory", str(tmp_path / "run-out"),
        "--max-prompt-bytes", "1024",
    ]

    recorded_modes: list[str] = []

    def fake_run_graph_with_mode(*_args: Any, mode: str, **_kwargs: Any) -> dict[str, Any]:
        recorded_modes.append(mode)
        return {"status": "succeeded", "mode": mode}

    monkeypatch.setattr(graphs, "run_graph", fake_run_graph_with_mode)
    assert cli.main(base) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "text-only"
    assert cli.main([*base, "--mode", "text-only"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "text-only"
    assert recorded_modes == ["text-only", "text-only"]


def test_workflow_bundle_export_remains_available() -> None:
    command_parser = cli.parser()
    bundle_export = command_parser.parse_args(["workflow", "export", "wf-id", "1.0.0", "dest"])
    assert bundle_export.command == "workflow"
    assert bundle_export.operation == "export"
