"""Tests for unambiguous prefix command resolution across CLI subparsers and slash commands."""

from __future__ import annotations

import argparse
import asyncio
from enum import StrEnum
from typing import Any

import pytest

from ergora.interfaces import cli
from ergora.interfaces.presentation.command_completion import (
    CommandCompletionError,
    CommandExpansion,
    _argparse_strips_double_dash_before_subparser,
    resolve_command_argv,
    resolve_command_token,
)
from ergora.storage.state import State


def test_installed_cli_prefixes_use_the_normal_dispatch(tmp_path, capsys):
    home = str(tmp_path / "control with spaces")
    assert cli.main(["--home", home, "wo", "pres"]) == 0
    abbreviated = capsys.readouterr()
    assert cli.main(["--home", home, "workflow", "presets"]) == 0
    assert capsys.readouterr() == abbreviated

    with pytest.raises(SystemExit) as ambiguous:
        cli.main(["run", "st", "--help"])
    assert ambiguous.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "Ambiguous command" in captured.err and "start" in captured.err and "stop" in captured.err


def test_terminal_dispatch_completes_unique_commands_and_aliases(tmp_path):
    from ergora.interfaces.tui import tui

    session = tui.TuiSession(State(tmp_path), tui.TuiLaunchConfig(), color=False)
    assert session.handle_line("/stat").output == session.handle_line("/status").output
    ambiguous = session.handle_line("/st")
    assert ambiguous.status == "error" and "/status" in ambiguous.output and "/stop" in ambiguous.output
    alias_overlap = session.handle_line("/s")
    assert "/session" in alias_overlap.output and "/status" in alias_overlap.output and "/stop" in alias_overlap.output
    assert session.handle_line("/se").output == session.handle_line("/session").output
    assert session.handle_line("/cl").data == {"clear_screen": True}
    assert session.handle_line("/qu").should_exit


def test_terminal_tab_cycles_and_preserves_arguments(tmp_path):
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.document import Document
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.layout.controls import BufferControl
    from prompt_toolkit.output import DummyOutput

    from ergora.interfaces.tui import tui

    async def until(condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(.01)

    async def exercise():
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = tui.TuiSession(State(tmp_path), tui.TuiLaunchConfig(), color=False)
            app = tui._build_terminal(session, "Previous transcript")
            composer = app.layout.current_buffer
            screen, = [control.buffer for control in app.layout.find_all_controls()
                       if isinstance(control, BufferControl) and control.buffer.text == "Previous transcript"]
            running = asyncio.create_task(app.run_async())
            try:
                await until(lambda: app.is_running)
                pipe.send_text("/st")
                await until(lambda: composer.text == "/st")
                pipe.send_text("\t")
                await until(lambda: composer.text == "/status")
                pipe.send_text("\t")
                await until(lambda: composer.text == "/stop")

                composer.complete_state = None
                composer.set_document(Document("  /do minimal", len("  /do")))
                pipe.send_text("\t")
                await until(lambda: composer.text == "  /doctor minimal")

                composer.complete_state = None
                composer.set_document(Document("/CL"))
                pipe.send_text("\r")
                await until(lambda: "Cleared" in screen.text)
                assert "Previous transcript" not in screen.text
            finally:
                app.exit()
                await running

    asyncio.run(exercise())


def _build_grouped_cli_parser() -> argparse.ArgumentParser:
    """Build a realistic 7-group nested parser (up to 4 levels + aliases + positionals)."""
    root = argparse.ArgumentParser(prog="ergora")
    root.add_argument("--version", action="version", version="0.1.0")
    root.add_argument("--home", type=str)
    root.add_argument("-v", "--verbose", action="store_true")
    root.add_argument("-f", "--file", type=str)
    root.add_argument("-q", "--query", nargs="?", const="default")
    root.add_argument("-m", "--pair", nargs=2)
    root.add_argument("--items", nargs="+")
    root.add_argument("--foo", "--foobar", dest="foo_opt")
    groups = root.add_subparsers(dest="group", required=True)

    groups.add_parser("project")
    groups.add_parser("workflow")

    run = groups.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run_cmds = run.add_subparsers(dest="command", required=True)
    training = run_cmds.add_parser("training", aliases=["train-alias"])
    training_ops = training.add_subparsers(dest="operation", required=True)
    training_ops.add_parser("status")
    training_ops.add_parser("stop-status")
    training_ops.add_parser("prepare")
    run_cmds.add_parser("campaign")
    run_cmds.add_parser("evaluation")

    tools = groups.add_parser("tools")
    tools_cmds = tools.add_subparsers(dest="command", required=True)
    native = tools_cmds.add_parser("native")
    native.add_argument("tool")
    native_ops = native.add_subparsers(dest="operation", required=True)
    native_ops.add_parser("plan")
    native_ops.add_parser("prepare")

    opt_pos = tools_cmds.add_parser("inspect-opt")
    opt_pos.add_argument("--verbose", action="store_true")
    opt_pos.add_argument("label", nargs="?")
    opt_ops = opt_pos.add_subparsers(dest="operation", required=True)
    opt_plan = opt_ops.add_parser("plan")
    opt_plan.add_argument("--verbose", action="store_true")
    opt_plan.add_argument("target", nargs="?")
    opt_ops.add_parser("status")

    groups.add_parser("ui")

    ops = groups.add_parser("ops")
    ops_cmds = ops.add_subparsers(dest="command", required=True)
    gh = ops_cmds.add_parser("github")
    gh_ops = gh.add_subparsers(dest="operation", required=True)
    gh_ops.add_parser("diagnostics")
    gh_ops.add_parser("repo")

    cluster = ops_cmds.add_parser("cluster")
    cluster_ops = cluster.add_subparsers(dest="operation", required=True)
    list_cmd = cluster_ops.add_parser("list")
    list_cmd.add_argument("--enable-plugins", action="store_true")
    cluster_ops.add_parser("job-release")
    ops_cmds.add_parser("gpu-pool")
    ops_cmds.add_parser("state")

    groups.add_parser("doctor")
    return root


class TestResolveCommandArgv:
    def test_expands_unique_prefixes_across_three_and_four_levels(self) -> None:
        root = _build_grouped_cli_parser()
        res = resolve_command_argv(root, ["--home", "/tmp/state", "o", "cl", "l", "--enable-plugins"])
        assert res.argv == ("--home", "/tmp/state", "ops", "cluster", "list", "--enable-plugins")
        assert res.expansions == (
            CommandExpansion("ergora", "o", "ops"),
            CommandExpansion("ergora ops", "cl", "cluster"),
            CommandExpansion("ergora ops cluster", "l", "list"),
        )
        parsed = root.parse_args(list(res.argv))
        assert (parsed.group, parsed.command, parsed.operation, parsed.enable_plugins) == (
            "ops",
            "cluster",
            "list",
            True,
        )

    def test_handles_equals_abbreviated_short_cluster_and_positional_double_dash(self) -> None:
        root = _build_grouped_cli_parser()
        res1 = resolve_command_argv(root, ["--home=/tmp/x", "op", "gi", "di"])
        assert res1.argv == ("--home=/tmp/x", "ops", "github", "diagnostics")

        res2 = resolve_command_argv(root, ["--hom", "/tmp/x", "d"])
        assert res2.argv == ("--hom", "/tmp/x", "doctor")

        # Short cluster with inline = must NOT swallow following subcommand
        res_cluster = resolve_command_argv(root, ["-vf=foo", "o", "gp"])
        assert res_cluster.argv == ("-vf=foo", "ops", "gpu-pool")
        parsed_cluster = root.parse_args(list(res_cluster.argv))
        assert (parsed_cluster.verbose, parsed_cluster.file, parsed_cluster.group, parsed_cluster.command) == (
            True,
            "foo",
            "ops",
            "gpu-pool",
        )

        # Pre-subparser positional with -- and negative number works across Python 3.11 and 3.12+
        res_pos_dd = resolve_command_argv(root, ["to", "n", "--", "-mytool", "pl"])
        assert res_pos_dd.argv == ("tools", "native", "--", "-mytool", "plan")
        parsed_pos_dd = root.parse_args(list(res_pos_dd.argv))
        assert (parsed_pos_dd.tool, parsed_pos_dd.operation) == ("-mytool", "plan")

        res_pos_neg = resolve_command_argv(root, ["to", "n", "-1", "pl"])
        assert res_pos_neg.argv == ("tools", "native", "-1", "plan")
        assert root.parse_args(list(res_pos_neg.argv)).tool == "-1"

        # Pre-subparser positional immediately followed by -- works across Python 3.11/3.12
        res_after_pos_dd = resolve_command_argv(root, ["to", "n", "mytool", "--", "pl"])
        assert res_after_pos_dd.argv == ("tools", "native", "mytool", "--", "plan")
        parsed_after_pos = root.parse_args(list(res_after_pos_dd.argv))
        assert (parsed_after_pos.tool, parsed_after_pos.operation) == ("mytool", "plan")

        # Optional pre-subparser positional (nargs="?") works omitted, present, and with shared parent/child option
        res_opt_omitted = resolve_command_argv(root, ["to", "in", "pl"])
        assert res_opt_omitted.argv == ("tools", "inspect-opt", "plan")
        assert root.parse_args(list(res_opt_omitted.argv)).label is None

        res_opt_shared_flag = resolve_command_argv(root, ["to", "in", "plan", "--verbose", "mytarget"])
        assert res_opt_shared_flag.argv == ("tools", "inspect-opt", "plan", "--verbose", "mytarget")
        parsed_shared = root.parse_args(list(res_opt_shared_flag.argv))
        assert (parsed_shared.label, parsed_shared.operation, parsed_shared.target) == (None, "plan", "mytarget")

        res_opt_shared_prefix = resolve_command_argv(root, ["to", "in", "pl", "--verbose", "mytarget"])
        assert res_opt_shared_prefix.argv == ("tools", "inspect-opt", "plan", "--verbose", "mytarget")

        res_opt_present = resolve_command_argv(root, ["to", "in", "-1", "st"])
        assert res_opt_present.argv == ("tools", "inspect-opt", "-1", "status")
        parsed_opt = root.parse_args(list(res_opt_present.argv))
        assert (parsed_opt.label, parsed_opt.operation) == ("-1", "status")

    def test_plain_double_dash_matches_cpython_argparse_across_311_and_312(self) -> None:
        root = _build_grouped_cli_parser()
        if _argparse_strips_double_dash_before_subparser():
            res = resolve_command_argv(root, ["--", "r", "--dry-run", "tr", "pr"])
            assert res.argv == ("--", "run", "--dry-run", "training", "prepare")
            parsed = root.parse_args(list(res.argv))
            assert (parsed.group, parsed.dry_run, parsed.command, parsed.operation) == (
                "run",
                True,
                "training",
                "prepare",
            )
        else:
            # On CPython < 3.12.7, pass -- verbatim so argparse reports its native invalid choice error
            res = resolve_command_argv(root, ["--", "bogus"])
            assert res.argv == ("--", "bogus")
            assert res.expansions == ()

    def test_option_semantics_do_not_hijack_argparse_errors_and_honor_dash_and_negatives(self) -> None:
        root = _build_grouped_cli_parser()
        # Missing option values, invalid inline =, ambiguous multi-long-opt must hand back to argparse
        for passthrough_argv in (
            ["--home", "--he", "bogus"],
            ["--home", "--", "bogus"],
            ["--home", "-x", "bogus"],
            ["-v=1", "bogus"],
            ["--verbose=1", "bogus"],
            ["-m=a", "b", "o"],
            ["--items", "-v", "--", "bogus"],
            ["--fo", "val", "bogus"],  # ambiguous between --foo and --foobar on the same action
        ):
            res = resolve_command_argv(root, passthrough_argv)
            assert res.argv == tuple(passthrough_argv)
            assert res.expansions == ()

        # Space-containing dash value is treated as option value per CPython _parse_optional
        res_space_dash = resolve_command_argv(root, ["--home", "- my dir", "o", "gp"])
        assert res_space_dash.argv == ("--home", "- my dir", "ops", "gpu-pool")
        assert root.parse_args(list(res_space_dash.argv)).home == "- my dir"

        # nargs="?" accepts stdin "-" and negative numbers
        res_stdin = resolve_command_argv(root, ["-q", "-", "o", "gp"])
        assert res_stdin.argv == ("-q", "-", "ops", "gpu-pool")
        assert root.parse_args(list(res_stdin.argv)).query == "-"

        res_neg = resolve_command_argv(root, ["-q", "-1", "o", "gp"])
        assert res_neg.argv == ("-q", "-1", "ops", "gpu-pool")
        assert root.parse_args(list(res_neg.argv)).query == "-1"

        # nargs="+" consumes negative numbers without stopping early
        res_items = resolve_command_argv(root, ["--items", "a", "-1", "-v", "o", "gp"])
        assert res_items.argv == ("--items", "a", "-1", "-v", "ops", "gpu-pool")
        parsed_items = root.parse_args(list(res_items.argv))
        assert parsed_items.items == ["a", "-1"]
        assert parsed_items.command == "gpu-pool"

    def test_help_version_and_unknown_options_preserve_expected_behavior(self) -> None:
        root = _build_grouped_cli_parser()
        res_help = resolve_command_argv(root, ["r", "tr", "--help"])
        assert res_help.argv == ("run", "training", "--help")
        assert len(res_help.expansions) == 2

        assert resolve_command_argv(root, ["--help", "notacommand"]).argv == ("--help", "notacommand")
        assert resolve_command_argv(root, ["--version"]).argv == ("--version",)
        assert resolve_command_argv(root, ["--home", "--help"]).argv == ("--home", "--help")
        assert resolve_command_argv(root, ["--bogus-flag", "ops"]).argv == ("--bogus-flag", "ops")

    def test_alias_deduplication_ambiguity_unknown_and_empty_inputs(self) -> None:
        root = _build_grouped_cli_parser()
        res = resolve_command_argv(root, ["r", "tr", "pr"])
        assert res.argv == ("run", "training", "prepare")
        assert res.expansions[1] == CommandExpansion("ergora run", "tr", "training")

        res_exact_alias = resolve_command_argv(root, ["r", "train-alias", "pr"])
        assert res_exact_alias.argv == ("run", "train-alias", "prepare")
        assert res_exact_alias.expansions[1] == CommandExpansion("ergora run training", "pr", "prepare")

        with pytest.raises(CommandCompletionError) as amb_info:
            resolve_command_argv(root, ["r", "tr", "st"])
        err = amb_info.value
        assert err.kind == "ambiguous"
        assert err.entered == "st"
        assert err.command_path == "ergora run training"
        assert err.candidates == ("status", "stop-status")
        assert "status, stop-status" in str(err)

        with pytest.raises(CommandCompletionError) as unk_info:
            resolve_command_argv(root, ["r", "traiing"])
        assert unk_info.value.kind == "unknown"
        assert "training" in unk_info.value.suggestions
        assert "Did you mean: training" in str(unk_info.value)

        solo = argparse.ArgumentParser(prog="ergora")
        sp = solo.add_subparsers(dest="cmd", required=True)
        sp.add_parser("only")
        with pytest.raises(CommandCompletionError) as empty_info:
            resolve_command_argv(solo, [""])
        assert empty_info.value.kind == "unknown"
        assert empty_info.value.available == ("only",)

    def test_works_with_real_ergora_cli_parser_tree(self) -> None:
        real_parser = cli.parser()
        # Verify real parser does not hijack missing --home argument errors
        for bad_opt_argv in (["--home", "--he", "bogus"], ["--home", "--", "bogus"], ["--home", "-x", "bogus"]):
            assert resolve_command_argv(real_parser, bad_opt_argv).argv == tuple(bad_opt_argv)

        with pytest.raises(CommandCompletionError) as prefix:
            resolve_command_argv(real_parser, ["r"])
        assert set(prefix.value.candidates) == {"review", "run"}
        result = resolve_command_argv(real_parser, ["wo", "pl", "ev", "l", "demo"])
        assert result.argv == ("workflow", "plumbing", "evaluation", "list", "demo")
        parsed = real_parser.parse_args(list(result.argv))
        assert (parsed.group, parsed.command, parsed.operation, parsed.project) == ("workflow", "evaluation", "list", "demo")
        with pytest.raises(CommandCompletionError) as ambiguous:
            resolve_command_argv(real_parser, ["ru", "sta"])
        assert ambiguous.value.kind == "ambiguous"
        assert set(ambiguous.value.candidates) == {"start", "status"}
        with pytest.raises(CommandCompletionError) as retired:
            resolve_command_argv(real_parser, ["run", "experiment"])
        assert retired.value.kind == "unknown"



class TestResolveCommandTokenEdgeCases:
    def test_slash_commands_bare_slash_primitive_targets_and_type_guards(self) -> None:
        class _DummySession:
            def cmd_keymap(self) -> None:
                pass

            def cmd_status(self) -> None:
                pass

            def cmd_stop(self) -> None:
                pass

            def cmd_compact(self) -> None:
                pass

            def cmd_console(self) -> None:
                pass

        session = _DummySession()
        handlers: dict[str, Any] = {
            "/keymap": session.cmd_keymap,
            "/shortcuts": session.cmd_keymap,
            "/status": session.cmd_status,
            "/stop": session.cmd_stop,
            "/compact": session.cmd_compact,
            "/console": session.cmd_console,
        }
        assert resolve_command_token("/sta", handlers, context="ergora tui") == "/status"
        assert resolve_command_token("/sh", handlers, context="ergora tui") == "/keymap"
        assert resolve_command_token("/shortcuts", handlers, context="ergora tui") == "/shortcuts"

        # External raw-target canonical_by_target overrides dictionary insertion order
        reversed_handlers: dict[str, Any] = {
            "/shortcuts": session.cmd_keymap,
            "/keymap": session.cmd_keymap,
            "/status": session.cmd_status,
        }
        assert (
            resolve_command_token(
                "/sh",
                reversed_handlers,
                context="ergora tui",
                canonical_by_target={session.cmd_keymap: "/keymap"},
            )
            == "/keymap"
        )

        # StrEnum alias values deduplicate while plain str/bool/int stay distinct
        class _Action(StrEnum):
            KEYMAP = "keymap"
            STATUS = "status"

        enum_choices = {"/keymap": _Action.KEYMAP, "/shortcuts": _Action.KEYMAP, "/status": _Action.STATUS}
        assert resolve_command_token("/sh", enum_choices, context="ergora tui") == "/keymap"

        # Bare "/" must NEVER auto-expand even in a single-entry slash table
        with pytest.raises(CommandCompletionError) as bare_err:
            resolve_command_token("/", {"/exit": session.cmd_status}, context="ergora tui")
        assert bare_err.value.kind == "unknown"

        # Primitive/None mapping values must stay distinct targets, never collapsing via True==1 or None==None
        with pytest.raises(CommandCompletionError) as none_amb:
            resolve_command_token("st", dict.fromkeys(["status", "stop"]), context="ergora")
        assert none_amb.value.kind == "ambiguous"
        assert none_amb.value.candidates == ("status", "stop")

        with pytest.raises(CommandCompletionError) as bool_amb:
            resolve_command_token("st", {"status": True, "stop": 1}, context="ergora")
        assert bool_amb.value.kind == "ambiguous"
        assert bool_amb.value.candidates == ("status", "stop")

        # Empty available list omits trailing "Available commands: ."
        with pytest.raises(CommandCompletionError) as empty_avail:
            resolve_command_token("x", [], context="ergora")
        assert "Available commands:" not in str(empty_avail.value)

        # Invalid str/non-str inputs raise TypeError cleanly
        with pytest.raises(TypeError):
            resolve_command_argv(_build_grouped_cli_parser(), "ops")
        with pytest.raises(TypeError):
            resolve_command_token("o", "ops")
