"""Unambiguous prefix command resolution for nested argparse CLIs and slash commands.

Resolves partial command prefixes against any ``argparse.ArgumentParser``
subparser tree or flat command mapping without touching ``stdout``:
- Exact matches pass through unchanged.
- Unique prefix matches expand automatically to the canonical command name.
- Ambiguous prefixes raise ``CommandCompletionError`` listing matching candidates.
- Unmatched tokens raise ``CommandCompletionError`` with close suggestions and
  available commands for the active command path.
"""

from __future__ import annotations

import argparse
import difflib
import io
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

CompletionErrorKind = Literal["ambiguous", "unknown"]

_HELP_OR_VERSION_TYPES = (argparse._HelpAction, argparse._VersionAction)
_PRIMITIVE_TARGET_TYPES = (bool, int, float, str, bytes)


@dataclass(frozen=True)
class CommandExpansion:
    """Record of one partial prefix expanded to its canonical command name."""

    command_path: str
    original: str
    resolved: str


@dataclass(frozen=True)
class CommandResolution:
    """Resolved argv tokens together with any automatic prefix expansions."""

    argv: tuple[str, ...]
    expansions: tuple[CommandExpansion, ...]


@dataclass(frozen=True)
class CompletionDiagnostic:
    """Structured diagnostic payload attached to ``CommandCompletionError``."""

    kind: CompletionErrorKind
    entered: str
    command_path: str
    candidates: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    available: tuple[str, ...] = ()

    def format_message(self) -> str:
        if self.kind == "ambiguous":
            joined = ", ".join(self.candidates)
            return (
                f"Ambiguous command {self.entered!r} for {self.command_path!r}: "
                f"matches {joined}. Specify a longer prefix."
            )
        parts = [f"Unknown command {self.entered!r} for {self.command_path!r}."]
        if self.suggestions:
            parts.append(f"Did you mean: {', '.join(self.suggestions)}?")
        if self.available:
            parts.append(f"Available commands: {', '.join(self.available)}.")
        return " ".join(parts)


class CommandCompletionError(ValueError):
    """Raised when a command input is ambiguous or matches no known command."""

    def __init__(self, diagnostic: CompletionDiagnostic) -> None:
        self.diagnostic = diagnostic
        self.kind: CompletionErrorKind = diagnostic.kind
        self.entered = diagnostic.entered
        self.command_path = diagnostic.command_path
        self.candidates = diagnostic.candidates
        self.suggestions = diagnostic.suggestions
        self.available = diagnostic.available
        super().__init__(diagnostic.format_message())


@lru_cache(maxsize=1)
def _argparse_strips_double_dash_before_subparser() -> bool:
    """Detect whether this CPython argparse strips ``--`` directly before a subparser (3.12.7+)."""
    probe = argparse.ArgumentParser(prog="probe")
    sub = probe.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    with redirect_stderr(io.StringIO()):
        try:
            probe.parse_args(["--", "run"])
        except SystemExit:
            return False
    return True


def _object_identity(value: Any) -> Any:
    try:
        hash(value)
    except TypeError:
        return ("id", id(value))
    return ("obj", type(value), value)


def _target_identity(name: str, value: Any) -> Any:
    if value is None or type(value) in _PRIMITIVE_TARGET_TYPES:
        return ("key", name)
    return _object_identity(value)


def _normalize_canonical_overrides(canonical_by_target: Mapping[Any, str] | None) -> dict[Any, str]:
    normalized: dict[Any, str] = {}
    if canonical_by_target is None:
        return normalized
    for raw_key, raw_name in canonical_by_target.items():
        if raw_key is not None and type(raw_key) not in _PRIMITIVE_TARGET_TYPES:
            normalized[_object_identity(raw_key)] = raw_name
            try:
                hash(raw_key)
            except TypeError:
                pass
            else:
                normalized[raw_key] = raw_name
    return normalized


def _build_choice_index(
    choices: Mapping[str, Any] | Sequence[str],
    canonical_by_target: Mapping[Any, str] | None,
) -> tuple[dict[str, Any], dict[Any, str]]:
    if isinstance(choices, str | bytes):
        raise TypeError("choices must be a mapping or sequence of command names, not str/bytes")
    if isinstance(choices, Mapping):
        overrides = _normalize_canonical_overrides(canonical_by_target)
        name_to_target: dict[str, Any] = {}
        canonical: dict[Any, str] = {}
        for name, target in choices.items():
            if not isinstance(name, str):
                raise TypeError(f"Choice key must be a string, got {type(name).__name__}")
            key = _target_identity(name, target)
            name_to_target[name] = key
            if key not in canonical:
                override = overrides.get(key)
                canonical[key] = override if override is not None else name
        return name_to_target, canonical

    name_to_target = {}
    canonical = {}
    for name in choices:
        if not isinstance(name, str):
            raise TypeError(f"Choice name must be a string, got {type(name).__name__}")
        key = ("key", name)
        name_to_target[name] = key
        canonical[key] = name
    return name_to_target, canonical


def _close_suggestions(token: str, canonical_names: Sequence[str]) -> tuple[str, ...]:
    lowered = token.lower()
    if not lowered or lowered == "/":
        return ()
    suggestions: list[str] = []
    for name in canonical_names:
        if name.lower().startswith(lowered) and name not in suggestions:
            suggestions.append(name)
    lower_to_canonical = {name.lower(): name for name in canonical_names}
    for match in difflib.get_close_matches(lowered, list(lower_to_canonical), n=3, cutoff=0.5):
        candidate = lower_to_canonical[match]
        if candidate not in suggestions:
            suggestions.append(candidate)
    return tuple(suggestions[:3])


def resolve_command_token(
    entered: str,
    choices: Mapping[str, Any] | Sequence[str],
    *,
    context: str = "ergora",
    canonical_by_target: Mapping[Any, str] | None = None,
) -> str:
    """Resolve one command token against ``choices`` using unambiguous prefix matching."""
    if not isinstance(entered, str):
        raise TypeError(f"Command token must be a string, got {type(entered).__name__}")
    name_to_target, canonical = _build_choice_index(choices, canonical_by_target)
    all_canonical = tuple(sorted(set(canonical.values())))

    if entered in name_to_target:
        return entered

    if not entered or entered.isspace() or entered == "/":
        raise CommandCompletionError(
            CompletionDiagnostic(kind="unknown", entered=entered, command_path=context, available=all_canonical)
        )

    matched_targets: list[Any] = []
    for name, key in name_to_target.items():
        if name.startswith(entered) and key not in matched_targets:
            matched_targets.append(key)

    if len(matched_targets) == 1:
        return canonical[matched_targets[0]]

    if len(matched_targets) > 1:
        candidates = tuple(sorted(canonical[key] for key in matched_targets))
        raise CommandCompletionError(
            CompletionDiagnostic(
                kind="ambiguous",
                entered=entered,
                command_path=context,
                candidates=candidates,
                available=all_canonical,
            )
        )

    raise CommandCompletionError(
        CompletionDiagnostic(
            kind="unknown",
            entered=entered,
            command_path=context,
            suggestions=_close_suggestions(entered, all_canonical),
            available=all_canonical,
        )
    )


def _find_subparsers_action(current_parser: argparse.ArgumentParser) -> argparse._SubParsersAction[Any] | None:
    for action in current_parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _subparser_canonical_map(subparsers_action: argparse._SubParsersAction[Any]) -> dict[Any, str]:
    choices = subparsers_action.choices
    if not isinstance(choices, Mapping):
        return {}
    canonical: dict[Any, str] = {}
    for choice_action in getattr(subparsers_action, "_choices_actions", ()):
        name = getattr(choice_action, "dest", None)
        if isinstance(name, str) and name in choices:
            canonical.setdefault(_target_identity(name, choices[name]), name)
    for name, target in choices.items():
        canonical.setdefault(_target_identity(name, target), name)
    return canonical


def _option_actions_map(current_parser: argparse.ArgumentParser) -> dict[str, argparse.Action]:
    mapping: dict[str, argparse.Action] = {}
    for action in current_parser._actions:
        for opt in action.option_strings:
            mapping[opt] = action
    return mapping


def _is_option_value(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    arg: str,
) -> bool:
    """Return True when CPython ``argparse._parse_optional`` treats ``arg`` as a value."""
    if not arg or not arg.startswith("-") or arg == "-":
        return True
    if arg == "--":
        return False
    if _match_option_action(current_parser, option_map, arg)[0] is not None:
        return False
    opt_head = arg.partition("=")[0]
    if (
        opt_head.startswith("--")
        and current_parser.allow_abbrev
        and sum(1 for key in option_map if key.startswith(opt_head)) > 1
    ):
        return False
    has_neg_opts = bool(getattr(current_parser, "_has_negative_number_optionals", ()))
    neg_matcher = getattr(current_parser, "_negative_number_matcher", None)
    if not has_neg_opts and neg_matcher is not None and bool(neg_matcher.match(arg)):
        return True
    return " " in arg


def _match_short_cluster(
    option_map: Mapping[str, argparse.Action],
    opt_name: str,
    has_eq: bool,
) -> tuple[argparse.Action | None, bool, bool]:
    last_action: argparse.Action | None = None
    for idx, ch in enumerate(opt_name[1:], start=1):
        action = option_map.get(f"-{ch}")
        if action is None:
            return None, False, False
        if isinstance(action, _HELP_OR_VERSION_TYPES):
            return action, False, True
        is_last = idx == len(opt_name) - 1
        if action.nargs != 0:
            return action, (not is_last) or has_eq, False
        if is_last and has_eq:
            return action, True, False
        last_action = action
    return last_action, False, False


def _match_option_action(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    token: str,
) -> tuple[argparse.Action | None, bool, bool]:
    """Return ``(action, has_inline_value, is_help_or_version)`` for an option token."""
    opt_name, sep, _ = token.partition("=")
    has_eq = bool(sep)
    if opt_name in option_map:
        action = option_map[opt_name]
        return action, has_eq, isinstance(action, _HELP_OR_VERSION_TYPES)

    if opt_name.startswith("--") and current_parser.allow_abbrev:
        matching_keys = [key for key in option_map if key.startswith(opt_name)]
        if len(matching_keys) == 1:
            action = option_map[matching_keys[0]]
            return action, has_eq, isinstance(action, _HELP_OR_VERSION_TYPES)

    if opt_name.startswith("-") and not opt_name.startswith("--") and len(opt_name) > 2:
        return _match_short_cluster(option_map, opt_name, has_eq)

    return None, False, False


def _consume_fixed_option_args(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    tokens: Sequence[str],
    start: int,
    count: int,
) -> tuple[int, bool]:
    if start + count > len(tokens):
        return start - 1, True
    for offset in range(count):
        if not _is_option_value(current_parser, option_map, tokens[start + offset]):
            return start - 1, True
    return start + count, False


def _consume_option_arguments(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    matched: tuple[argparse.Action, bool],
    tokens: Sequence[str],
    index: int,
) -> tuple[int, bool]:
    """Return ``(next_index, stop)`` matching CPython ``argparse`` option argument consumption."""
    action, has_inline_value = matched
    next_index = index + 1
    nargs = action.nargs
    if nargs == 0:
        result = (index, True) if has_inline_value else (next_index, False)
    elif nargs is None or nargs == 1:
        result = (
            (next_index, False)
            if has_inline_value
            else _consume_fixed_option_args(current_parser, option_map, tokens, next_index, 1)
        )
    elif isinstance(nargs, int):
        if has_inline_value:
            result = (index, True)
        else:
            result = _consume_fixed_option_args(current_parser, option_map, tokens, next_index, max(0, nargs))
    elif nargs == "?":
        take = (
            not has_inline_value
            and next_index < len(tokens)
            and _is_option_value(current_parser, option_map, tokens[next_index])
        )
        result = (next_index + 1, False) if take else (next_index, False)
    elif nargs in ("*", "+"):
        if has_inline_value:
            result = (next_index, False)
        else:
            consumed = 0
            while next_index < len(tokens) and _is_option_value(current_parser, option_map, tokens[next_index]):
                next_index += 1
                consumed += 1
            result = (index, True) if (nargs == "+" and consumed == 0) else (next_index, False)
    else:
        result = (len(tokens), True)
    return result


def _pre_subparser_positionals(
    current_parser: argparse.ArgumentParser,
    subparsers_action: argparse._SubParsersAction[Any],
) -> tuple[int, int]:
    required_before = 0
    optional_before = 0
    for action in current_parser._actions:
        if action is subparsers_action:
            break
        if action.option_strings:
            continue
        if action.nargs is None:
            required_before += 1
        elif isinstance(action.nargs, int):
            required_before += max(0, action.nargs)
        elif action.nargs == "?":
            optional_before += 1
    return required_before, optional_before


def _has_immediate_following_positional(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    tokens: Sequence[str],
    next_index: int,
    after_double_dash: bool,
) -> bool:
    """Check whether the immediately following token is positional (never skips across options)."""
    if next_index >= len(tokens):
        return False
    if after_double_dash:
        return True
    tok = tokens[next_index]
    if tok == "--":
        return next_index + 1 < len(tokens)
    return _is_option_value(current_parser, option_map, tok)


def _try_step_option(
    current_parser: argparse.ArgumentParser,
    option_map: Mapping[str, argparse.Action],
    tokens: Sequence[str],
    idx: int,
    has_pre_positional: bool,
) -> tuple[str, int]:
    """Classify a leading dash token: return ``('advance', next_idx)``, ``('positional', idx)``, or ``('stop', idx)``."""
    action, has_inline, is_help_or_ver = _match_option_action(current_parser, option_map, tokens[idx])
    if action is not None:
        if is_help_or_ver:
            return "stop", idx
        next_idx, stop = _consume_option_arguments(current_parser, option_map, (action, has_inline), tokens, idx)
        return ("stop", idx) if stop else ("advance", next_idx)
    if has_pre_positional and _is_option_value(current_parser, option_map, tokens[idx]):
        return "positional", idx
    return "stop", idx


def _advance_to_subcommand(
    current_parser: argparse.ArgumentParser,
    subparsers_action: argparse._SubParsersAction[Any],
    tokens: Sequence[str],
    start_index: int,
) -> tuple[int, bool]:
    """Advance past options and pre-subparser positionals; return ``(idx, stop)``."""
    option_map = _option_actions_map(current_parser)
    req_pos, opt_pos = _pre_subparser_positionals(current_parser, subparsers_action)
    idx = start_index
    after_double_dash = False
    can_strip_dd = (req_pos + opt_pos) > 0

    while idx < len(tokens):
        tok = tokens[idx]
        if not after_double_dash and tok == "--":
            if not can_strip_dd and not _argparse_strips_double_dash_before_subparser():
                return idx, True
            after_double_dash = True
            idx += 1
            continue
        if not after_double_dash and tok.startswith("-") and tok != "-":
            outcome, next_idx = _try_step_option(current_parser, option_map, tokens, idx, (req_pos + opt_pos) > 0)
            if outcome == "stop":
                return idx, True
            if outcome == "advance":
                can_strip_dd = (req_pos + opt_pos) > 0
                idx = next_idx
                continue
        if req_pos > 0:
            req_pos -= 1
            can_strip_dd = True
            idx += 1
            continue
        if opt_pos > 0 and _has_immediate_following_positional(
            current_parser, option_map, tokens, idx + 1, after_double_dash
        ):
            opt_pos -= 1
            can_strip_dd = True
            idx += 1
            continue
        return idx, False

    return idx, True


def command_options(parser: argparse.ArgumentParser, argv: Sequence[str], path: Sequence[str]) -> dict[str, str | None]:
    """Collect the last raw option values for a resolved command, even before argument validation."""
    index = 0
    for command in path:
        subparsers = _find_subparsers_action(parser)
        if subparsers is None:
            return {}
        index, stop = _advance_to_subcommand(parser, subparsers, argv, index)
        if stop or argv[index] != command:
            return {}
        parser = subparsers.choices[command]
        index += 1
    options = _option_actions_map(parser)
    values: dict[str, str | None] = {}
    while index < len(argv) and argv[index] != "--":
        token = argv[index]
        action, inline, _ = _match_option_action(parser, options, token)
        if action is None:
            index += 1
            continue
        end, stop = _consume_option_arguments(parser, options, (action, inline), argv, index)
        if stop:
            index += 1
            continue
        value = argv[index + 1] if end > index + 1 else None
        values[action.dest] = token.partition("=")[2] if inline else value
        index = end
    return values


def resolve_command_argv(
    root_parser: argparse.ArgumentParser,
    argv: Sequence[str],
) -> CommandResolution:
    """Resolve unambiguous command prefixes recursively across ``root_parser`` subparsers."""
    if isinstance(argv, str | bytes):
        raise TypeError("argv must be a sequence of strings, not str/bytes")
    tokens = list(argv)
    for item in tokens:
        if not isinstance(item, str):
            raise TypeError(f"argv elements must be strings, got {type(item).__name__}")

    expansions: list[CommandExpansion] = []
    current_parser = root_parser
    path_parts = [root_parser.prog or "ergora"]
    index = 0

    while index < len(tokens):
        subparsers_action = _find_subparsers_action(current_parser)
        if subparsers_action is None or not isinstance(subparsers_action.choices, Mapping):
            break
        index, stop = _advance_to_subcommand(current_parser, subparsers_action, tokens, index)
        if stop or index >= len(tokens):
            break
        raw_token = tokens[index]
        command_path = " ".join(path_parts)
        canonical_map = _subparser_canonical_map(subparsers_action)
        resolved = resolve_command_token(
            raw_token,
            subparsers_action.choices,
            context=command_path,
            canonical_by_target=canonical_map,
        )
        if resolved != raw_token:
            tokens[index] = resolved
            expansions.append(CommandExpansion(command_path=command_path, original=raw_token, resolved=resolved))
        next_parser = subparsers_action.choices[resolved]
        if not isinstance(next_parser, argparse.ArgumentParser):
            break
        current_parser = next_parser
        path_parts.append(canonical_map.get(_target_identity(resolved, next_parser), resolved))
        index += 1

    return CommandResolution(argv=tuple(tokens), expansions=tuple(expansions))
