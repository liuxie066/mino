"""Offline consistency tests comparing Skill docs directly against real Mino CLI declarations."""
from __future__ import annotations

import argparse
import contextlib
import io
from pathlib import Path
import re
import shlex
import sys
from typing import Iterable, Sequence

import pytest
import yaml

from scripts import publish_daily_report
from src.cli.main import (
    _CliArgumentError,
    _extract_schema_target,
    build_parser_and_registry,
    get_cli_version,
)
from src.cli.schema import GLOBAL_PARAMETERS
from src.maintenance import release_upgrade


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = REPO_ROOT / "SKILL.md"
OPS_DOC_PATH = REPO_ROOT / "docs" / "skill-operations.md"
NAV_EVIDENCE_DOC_PATH = REPO_ROOT / "docs" / "nav-valuation-evidence-replay.md"

_GLOBAL_FLAGS = {flag for spec in GLOBAL_PARAMETERS for flag in spec.flags} | {
    "-h",
    "--help",
    "--config",
    "--data-dir",
    "--db-path",
}
_FENCED_BLOCK_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_SIGNED_NUMBER_RE = re.compile(r"^-[0-9]+(?:\.[0-9]+)?$")


class _UpgradeParsedSentinel(Exception):
    """Raised before release_upgrade.activate_release executes so we only validate CLI parsing."""


def _is_mino_binary(token: str) -> bool:
    return token in {"./mino", "mino", "~/.mino/current/mino"} or token.endswith("/mino")


def _is_legacy_pm_binary(token: str) -> bool:
    return token in {"./pm", "pm"} or token.endswith("/pm")


def _is_standalone_ellipsis_token(token: str) -> bool:
    """True only for standalone placeholder tokens (never option flags like `--stale=...`)."""
    return not token.startswith("-") and (token.startswith("...") or token.endswith("..."))


def _is_option_like_token(token: str) -> bool:
    return token.startswith("-") and not _SIGNED_NUMBER_RE.match(token)


def _action_takes_value(action: argparse.Action) -> bool:
    return action.nargs != 0 and not isinstance(
        action,
        (
            argparse._StoreTrueAction,
            argparse._StoreFalseAction,
            argparse._StoreConstAction,
            argparse._VersionAction,
            argparse._HelpAction,
            argparse._CountAction,
        ),
    )


def _split_shell_segments(command_line: str) -> list[list[str]]:
    """Split a shell command line on pipes/separators without breaking quoted strings."""
    lexer = shlex.shlex(command_line, posix=True, punctuation_chars="|;&")
    lexer.whitespace_split = True
    tokens = list(lexer)
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in {"|", "||", "&&", ";", "&"}:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _extract_fenced_commands(markdown_text: str) -> list[list[str]]:
    """Extract logical command token lists from fenced shell code blocks."""
    commands: list[list[str]] = []
    for lang, body in _FENCED_BLOCK_RE.findall(markdown_text):
        lang_clean = lang.strip().lower()
        if lang_clean and lang_clean not in {"bash", "sh", "zsh", "shell"}:
            continue
        logical_lines: list[str] = []
        buf = ""
        for raw_line in body.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                if not buf:
                    continue
            if stripped.endswith("\\"):
                buf = f"{buf} {stripped[:-1].strip()}".strip()
                continue
            full_line = f"{buf} {stripped}".strip() if buf else stripped
            buf = ""
            if full_line and not full_line.startswith("#"):
                logical_lines.append(full_line)
        if buf:
            logical_lines.append(buf)
        for line in logical_lines:
            commands.extend(_split_shell_segments(line))
    return commands


def _extract_inline_commands(markdown_text: str) -> list[list[str]]:
    """Extract inline backtick command invocations for mino, legacy pm, or shipped scripts."""
    without_fences = _FENCED_BLOCK_RE.sub("", markdown_text)
    commands: list[list[str]] = []
    for snippet in _INLINE_CODE_RE.findall(without_fences):
        text = snippet.strip()
        if not text:
            continue
        try:
            tokens = shlex.split(text)
        except ValueError:
            continue
        if not tokens:
            continue
        if (
            _is_mino_binary(tokens[0])
            or _is_legacy_pm_binary(tokens[0])
            or (len(tokens) >= 2 and tokens[1] == "scripts/publish_daily_report.py")
            or (tokens[0] == "bash" and len(tokens) >= 2 and tokens[1].startswith("scripts/"))
        ):
            commands.append(tokens)
    return commands


def _walk_subparsers(
    parser: argparse.ArgumentParser,
    argv: Sequence[str],
) -> tuple[tuple[str, ...], argparse.ArgumentParser]:
    """Walk argparse subparsers along argv to locate the resolved command path and parser."""
    path: list[str] = []
    current = parser
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            break
        if _is_option_like_token(token):
            matched_action = None
            flag_name = token.split("=", 1)[0]
            for action in current._actions:
                if flag_name in action.option_strings:
                    matched_action = action
                    break
            if matched_action is not None and "=" not in token and _action_takes_value(matched_action):
                idx += 2
            else:
                idx += 1
            continue
        sub_action = next(
            (a for a in current._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if sub_action is not None and token in sub_action.choices:
            path.append(token)
            current = sub_action.choices[token]
            idx += 1
            continue
        break
    return tuple(path), current


def _extract_parsed_flags_and_values(
    argv: Sequence[str],
    subparser: argparse.ArgumentParser,
) -> tuple[list[str], dict[str, str], bool]:
    """Extract real option flags, their string values (if any), and whether a standalone ellipsis exists."""
    known_flags: dict[str, argparse.Action] = {
        opt: action
        for action in subparser._actions
        for opt in action.option_strings
    }
    flags: list[str] = []
    values: dict[str, str] = {}
    has_standalone_ellipsis = False
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            break
        if _is_option_like_token(token):
            flag_name, has_eq, eq_val = token.partition("=")
            flags.append(flag_name)
            action = known_flags.get(flag_name)
            if action is not None and _action_takes_value(action):
                if has_eq:
                    values[flag_name] = eq_val
                    idx += 1
                    continue
                if idx + 1 < len(argv) and not _is_option_like_token(argv[idx + 1]):
                    values[flag_name] = argv[idx + 1]
                    idx += 2
                    continue
            idx += 1
            continue
        if _is_standalone_ellipsis_token(token):
            has_standalone_ellipsis = True
        idx += 1
    return flags, values, has_standalone_ellipsis


def _extract_parsed_flags(
    argv: Sequence[str],
    subparser: argparse.ArgumentParser,
) -> list[str]:
    """Extract only actual option flags (never option values such as `-1000.25`) using subparser actions."""
    flags, _, _ = _extract_parsed_flags_and_values(argv, subparser)
    return flags


def _get_real_upgrade_parser() -> argparse.ArgumentParser:
    """Capture the exact ArgumentParser instantiated by release_upgrade.cli without running upgrade."""
    captured: list[argparse.ArgumentParser] = []
    orig_parse_args = argparse.ArgumentParser.parse_args

    def _capture_parse_args(self, args=None, namespace=None):
        captured.append(self)
        raise _UpgradeParsedSentinel()

    argparse.ArgumentParser.parse_args = _capture_parse_args  # type: ignore[method-assign]
    try:
        release_upgrade.cli([])
    except _UpgradeParsedSentinel:
        pass
    finally:
        argparse.ArgumentParser.parse_args = orig_parse_args  # type: ignore[method-assign]
    assert captured, "failed to capture real ArgumentParser from release_upgrade.cli"
    return captured[0]


def _validate_upgrade_passthrough(argv: Sequence[str], *, allow_partial: bool = False) -> list[str]:
    """Validate `mino admin service upgrade ...` directly via release_upgrade.cli's real parser."""
    errors: list[str] = []
    real_parser = _get_real_upgrade_parser()
    present_flags_list, flag_values, has_ellipsis = _extract_parsed_flags_and_values(argv, real_parser)
    if allow_partial and (not argv or has_ellipsis):
        errors.extend(
            _validate_subparser_flags_only(real_parser, argv, label="mino admin service upgrade")
        )
        present_flags = set(present_flags_list)
        if "--apply" in present_flags:
            if "--confirm" not in present_flags:
                errors.append("mino admin service upgrade --apply requires --confirm")
            if not str(flag_values.get("--expected-plan-sha256", "")).strip():
                errors.append("mino admin service upgrade --apply requires non-empty --expected-plan-sha256")
        return errors

    stderr_buf = io.StringIO()
    orig_activate = release_upgrade.activate_release
    parsed_kwargs: dict[str, object] = {}

    def _sentinel(**kwargs):
        parsed_kwargs.update(kwargs)
        raise _UpgradeParsedSentinel(kwargs)

    release_upgrade.activate_release = _sentinel
    try:
        with contextlib.redirect_stderr(stderr_buf):
            release_upgrade.cli(list(argv))
    except _UpgradeParsedSentinel:
        # Mirror release_upgrade.activate_release's write confirmation lock (release_upgrade.py:487-488).
        if parsed_kwargs.get("apply"):
            if not parsed_kwargs.get("confirm"):
                errors.append("mino admin service upgrade --apply requires --confirm")
            if not str(parsed_kwargs.get("expected_plan_sha256") or "").strip():
                errors.append("mino admin service upgrade --apply requires non-empty --expected-plan-sha256")
        return errors
    except SystemExit as exc:
        if exc.code != 0:
            errors.append(
                f"admin service upgrade parser rejected args {list(argv)!r}: {stderr_buf.getvalue().strip()}"
            )
    finally:
        release_upgrade.activate_release = orig_activate
    return errors


def _validate_publish_daily_report(argv: Sequence[str]) -> list[str]:
    """Validate `publish_daily_report.py` flags directly via its real ArgumentParser."""
    errors: list[str] = []
    stderr_buf = io.StringIO()
    old_argv = sys.argv
    sys.argv = ["publish_daily_report.py", *argv]
    try:
        with contextlib.redirect_stderr(stderr_buf):
            publish_daily_report.parse_args()
    except SystemExit as exc:
        if exc.code != 0:
            errors.append(
                f"publish_daily_report.py rejected args {list(argv)!r}: {stderr_buf.getvalue().strip()}"
            )
    finally:
        sys.argv = old_argv
    return errors


def _validate_subparser_flags_only(
    subparser: argparse.ArgumentParser,
    flag_tokens: Sequence[str],
    *,
    label: str,
) -> list[str]:
    """Validate every flag and value in abbreviated/ellipsis snippets against the real subparser."""
    errors: list[str] = []
    known_flags: dict[str, argparse.Action] = {
        opt: action
        for action in subparser._actions
        for opt in action.option_strings
    }

    idx = 0
    while idx < len(flag_tokens):
        tok = flag_tokens[idx]
        if _is_standalone_ellipsis_token(tok):
            idx += 1
            continue
        if not _is_option_like_token(tok):
            idx += 1
            continue
        flag_name, has_eq, eq_val = tok.partition("=")
        action = known_flags.get(flag_name)
        if action is None:
            errors.append(f"{label}: unknown flag {flag_name!r}")
            idx += 1
            continue
        if _action_takes_value(action):
            if has_eq:
                val = eq_val
                idx += 1
            else:
                if idx + 1 >= len(flag_tokens):
                    errors.append(f"{label}: flag {flag_name!r} missing value")
                    idx += 1
                    continue
                next_tok = flag_tokens[idx + 1]
                # Never swallow another option flag (e.g. `--expected-digest --bogus`) as a value.
                if _is_option_like_token(next_tok):
                    errors.append(
                        f"{label}: flag {flag_name!r} missing value before option {next_tok!r}"
                    )
                    idx += 1
                    continue
                val = next_tok
                idx += 2
            if (
                action.choices is not None
                and not _is_standalone_ellipsis_token(val)
                and not (val.startswith("<") and val.endswith(">"))
                and val not in action.choices
            ):
                errors.append(
                    f"{label}: invalid value {val!r} for {flag_name!r} (choices={list(action.choices)})"
                )
        else:
            if has_eq:
                errors.append(f"{label}: flag {flag_name!r} does not take a value (got {tok!r})")
            idx += 1
    return errors


def _validate_execution_confirmation_locks(
    *,
    cmd_path: tuple[str, ...],
    subparser: argparse.ArgumentParser,
    registry,
    cli_version: str,
    present_flags: set[str],
    flag_values: dict[str, str],
) -> list[str]:
    """Enforce real schema `requires_confirmation` + handler digest locks on explicit execution examples."""
    errors: list[str] = []
    label = f"mino {' '.join(cmd_path)}"
    resource = cmd_path[0]
    action_parts = cmd_path[1:]
    combined_action = " ".join(action_parts)

    # Resolve real SchemaRegistry entry (including nested admin audit domains).
    cmd_schema = None
    if registry.has_command(resource, combined_action):
        cmd_schema = registry.render_command_schema(resource, combined_action, cli_version=cli_version)
    elif resource == "admin":
        for prefix_len in range(len(action_parts) - 1, 0, -1):
            candidate = " ".join(action_parts[:prefix_len])
            if registry.has_command("admin", candidate):
                cmd_schema = registry.render_command_schema("admin", candidate, cli_version=cli_version)
                break

    subparser_flags = {opt for a in subparser._actions for opt in a.option_strings}
    execution_flags = present_flags & {"--apply", "--write", "--rollback"}
    if (
        cmd_schema is not None
        and cmd_schema.get("requires_confirmation")
        and "--confirm" in subparser_flags
        and execution_flags
        and "--confirm" not in present_flags
    ):
        errors.append(
            f"{label}: explicit execution mode {sorted(execution_flags)} requires --confirm"
        )

    # Mirror admin_ops.cmd_nav_evidence_prepare_historical non-empty digest lock (admin_ops.py:1689-1695).
    if cmd_path == ("admin", "job", "nav-evidence") and "--write" in present_flags:
        if "--confirm" not in present_flags:
            errors.append(f"{label}: --write requires --confirm")
        if not str(flag_values.get("--expected-digest", "")).strip():
            errors.append(f"{label}: --write requires non-empty --expected-digest")
    return errors


def validate_mino_argv(
    argv: Sequence[str],
    *,
    parser: argparse.ArgumentParser,
    registry,
    cli_version: str,
    allow_partial: bool = False,
) -> list[str]:
    """Validate one `mino` argv invocation against the real CLI parser and SchemaRegistry."""
    errors: list[str] = []
    if not argv:
        return errors

    # 1. --version check against real parser
    if list(argv) == ["--version"]:
        has_version = any("--version" in a.option_strings for a in parser._actions)
        if not has_version:
            errors.append("root parser does not declare --version")
        return errors

    # 2. --schema progressive discovery check against real _extract_schema_target + SchemaRegistry
    if "--schema" in argv:
        extra_flags = [f for f in _extract_parsed_flags(argv, parser) if f not in _GLOBAL_FLAGS]
        if extra_flags:
            errors.append(f"--schema invocation has unexpected non-global flags: {extra_flags}")
        target = _extract_schema_target(argv, registry)
        if target is None:
            errors.append(f"failed to resolve --schema target for {list(argv)!r}")
            return errors
        resource, action_parts = target
        if resource is None:
            registry.render_root_schema(cli_version=cli_version)
            return errors
        if not registry.has_resource(resource):
            errors.append(f"unknown resource for --schema: {resource!r}")
            return errors
        if not action_parts:
            registry.render_resource_schema(resource, cli_version=cli_version)
            return errors
        combined = " ".join(action_parts)
        if registry.has_command(resource, combined):
            registry.render_command_schema(resource, combined, cli_version=cli_version)
            return errors
        if registry.has_action_group(resource, combined):
            registry.render_action_group_schema(resource, combined, cli_version=cli_version)
            return errors
        errors.append(f"unknown action for --schema: {resource} {combined}")
        return errors

    # 3. `admin service upgrade` passthrough parser in src/maintenance/release_upgrade.py
    if list(argv[:3]) == ["admin", "service", "upgrade"] and "-h" not in argv and "--help" not in argv:
        if not registry.has_command("admin", "service upgrade"):
            errors.append("SchemaRegistry missing `admin service upgrade`")
        errors.extend(_validate_upgrade_passthrough(argv[3:], allow_partial=allow_partial))
        return errors

    # 4. Partial / abbreviated inline references or standalone-ellipsis snippets
    cmd_path, subparser = _walk_subparsers(parser, argv)
    if not cmd_path:
        errors.append(f"unknown mino resource/command: {list(argv)!r}")
        return errors

    resource = cmd_path[0]
    action_parts = cmd_path[1:]
    if not registry.has_resource(resource):
        errors.append(f"resource {resource!r} not in SchemaRegistry")
        return errors

    tail = argv[len(cmd_path):]
    used_flags, used_flag_values, has_standalone_ellipsis = _extract_parsed_flags_and_values(tail, subparser)
    used_flag_set = set(used_flags)

    if allow_partial and (has_standalone_ellipsis or len(argv) == len(cmd_path)):
        if subparser.get_default("handler") is None:
            combined = " ".join(action_parts)
            if not (combined and registry.has_action_group(resource, combined)):
                errors.append(f"incomplete or unknown command path: {' '.join(cmd_path)!r}")
                return errors
        label = f"mino {' '.join(cmd_path)}"
        errors.extend(_validate_subparser_flags_only(subparser, tail, label=label))
        errors.extend(
            _validate_execution_confirmation_locks(
                cmd_path=cmd_path,
                subparser=subparser,
                registry=registry,
                cli_version=cli_version,
                present_flags=used_flag_set,
                flag_values=used_flag_values,
            )
        )
        return errors

    # 5. Full strict parse against real MinoArgumentParser
    try:
        ns = parser.parse_args(list(argv))
    except _CliArgumentError as exc:
        errors.append(f"MinoArgumentParser rejected {list(argv)!r}: {exc}")
        return errors
    except SystemExit as exc:
        if exc.code != 0:
            errors.append(f"MinoArgumentParser exited {exc.code} for {list(argv)!r}")
        return errors

    if getattr(ns, "handler", None) is None and "-h" not in argv and "--help" not in argv:
        errors.append(f"command resolves to non-executable group without handler: {list(argv)!r}")
        return errors

    # 6. Cross-check command, flags, schema-required flags, and execution confirmation locks
    combined_action = " ".join(action_parts)
    errors.extend(
        _validate_execution_confirmation_locks(
            cmd_path=cmd_path,
            subparser=subparser,
            registry=registry,
            cli_version=cli_version,
            present_flags=used_flag_set,
            flag_values=used_flag_values,
        )
    )

    if resource != "admin":
        if not registry.has_command(resource, combined_action):
            errors.append(f"business command `{resource} {combined_action}` missing from SchemaRegistry")
            return errors
        cmd_schema = registry.render_command_schema(resource, combined_action, cli_version=cli_version)
        schema_flags = {f for p in cmd_schema["parameters"] for f in p["flags"]} | _GLOBAL_FLAGS
        for flag in used_flags:
            if flag not in schema_flags:
                errors.append(
                    f"flag {flag!r} used in `{resource} {combined_action}` is not declared in SchemaRegistry"
                )
        for param in cmd_schema["parameters"]:
            if param.get("required") and not (set(param["flags"]) & used_flag_set):
                errors.append(
                    f"schema-required flag {param['flags']} missing in `{resource} {combined_action}`"
                )
    else:
        matched_admin_action = None
        if registry.has_command("admin", combined_action):
            matched_admin_action = combined_action
        else:
            for prefix_len in range(len(action_parts) - 1, 0, -1):
                candidate = " ".join(action_parts[:prefix_len])
                if registry.has_command("admin", candidate):
                    matched_admin_action = candidate
                    break
        if matched_admin_action is None:
            errors.append(f"admin command `admin {combined_action}` missing from SchemaRegistry")
        else:
            cmd_schema = registry.render_command_schema("admin", matched_admin_action, cli_version=cli_version)
            non_global_params = [
                p for p in cmd_schema["parameters"] if not set(p["flags"]).issubset(_GLOBAL_FLAGS)
            ]
            if non_global_params:
                schema_flags = {f for p in cmd_schema["parameters"] for f in p["flags"]} | _GLOBAL_FLAGS
                for flag in used_flags:
                    if flag not in schema_flags:
                        errors.append(
                            f"flag {flag!r} used in `admin {combined_action}` is not declared in SchemaRegistry"
                        )
                for param in non_global_params:
                    if param.get("required") and not (set(param["flags"]) & used_flag_set):
                        errors.append(
                            f"schema-required flag {param['flags']} missing in `admin {combined_action}`"
                        )

    return errors


def validate_markdown_cli_consistency(
    markdown_text: str,
    *,
    source_name: str,
    allow_fenced_ellipsis: bool = False,
) -> tuple[int, list[str]]:
    """Validate all CLI examples and inline mino/pm commands in markdown against real CLI declarations."""
    parser, registry = build_parser_and_registry()
    cli_version = get_cli_version()
    checked = 0
    errors: list[str] = []

    for tokens in _extract_fenced_commands(markdown_text):
        head = tokens[0]
        if _is_legacy_pm_binary(head):
            checked += 1
            errors.append(f"{source_name}: expired legacy `pm` command in fenced block: {' '.join(tokens)}")
            continue
        if _is_mino_binary(head):
            checked += 1
            errs = validate_mino_argv(
                tokens[1:],
                parser=parser,
                registry=registry,
                cli_version=cli_version,
                allow_partial=allow_fenced_ellipsis,
            )
            errors.extend(f"{source_name}: {e}" for e in errs)
            continue
        if len(tokens) >= 2 and tokens[1] == "scripts/publish_daily_report.py":
            checked += 1
            if not (REPO_ROOT / "scripts/publish_daily_report.py").is_file():
                errors.append(f"{source_name}: missing scripts/publish_daily_report.py")
            errs = _validate_publish_daily_report(tokens[2:])
            errors.extend(f"{source_name}: {e}" for e in errs)
            continue
        if head == "bash" and len(tokens) >= 2 and tokens[1].startswith("scripts/"):
            checked += 1
            script_path = REPO_ROOT / tokens[1]
            if not script_path.is_file():
                errors.append(f"{source_name}: referenced script does not exist: {tokens[1]}")

    for tokens in _extract_inline_commands(markdown_text):
        head = tokens[0]
        if _is_legacy_pm_binary(head):
            checked += 1
            errors.append(f"{source_name}: expired legacy `pm` command in inline code: {' '.join(tokens)}")
            continue
        if _is_mino_binary(head):
            checked += 1
            errs = validate_mino_argv(
                tokens[1:],
                parser=parser,
                registry=registry,
                cli_version=cli_version,
                allow_partial=True,
            )
            errors.extend(f"{source_name}: inline `{' '.join(tokens)}`: {e}" for e in errs)
            continue
        if len(tokens) >= 2 and tokens[1] == "scripts/publish_daily_report.py":
            checked += 1
            if not (REPO_ROOT / "scripts/publish_daily_report.py").is_file():
                errors.append(f"{source_name}: missing scripts/publish_daily_report.py")
            errs = _validate_publish_daily_report(tokens[2:])
            errors.extend(f"{source_name}: inline `{' '.join(tokens)}`: {e}" for e in errs)
            continue
        if head == "bash" and len(tokens) >= 2 and tokens[1].startswith("scripts/"):
            checked += 1
            script_path = REPO_ROOT / tokens[1]
            if not script_path.is_file():
                errors.append(f"{source_name}: inline referenced script does not exist: {tokens[1]}")

    return checked, errors


def _local_markdown_links(markdown_text: str) -> Iterable[str]:
    for raw_target in _MD_LINK_RE.findall(markdown_text):
        target = raw_target.strip()
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        yield target.split("#", 1)[0]


def test_skill_frontmatter_and_progressive_structure():
    raw = SKILL_PATH.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", raw, re.DOTALL)
    assert match is not None, "SKILL.md must start with YAML frontmatter"
    frontmatter = yaml.safe_load(match.group(1))
    assert isinstance(frontmatter, dict)
    assert frontmatter.get("name") == "mino"
    assert isinstance(frontmatter.get("description"), str) and frontmatter["description"].strip()
    assert set(frontmatter) <= {"name", "description", "license", "allowed-tools", "metadata"}

    body = raw[match.end():]
    assert "| 资源 | 动作 |" not in body
    assert not re.search(r"^\|.+\|\s*$", body, re.MULTILINE), "SKILL.md should use --schema discovery instead of static command tables"
    linked = set(_local_markdown_links(body))
    assert {
        "docs/skill-operations.md",
        "docs/cash-flow-effects-runbook.md",
        "docs/nav-valuation-evidence-replay.md",
        "docs/deploy-linux.md",
        "docs/deploy-macos-operations.md",
        "docs/migrations.md",
        "docs/runbook.md",
    } <= linked


def test_skill_and_ops_docs_examples_match_real_cli():
    for path, allow_ellipsis in (
        (SKILL_PATH, False),
        (OPS_DOC_PATH, False),
        (NAV_EVIDENCE_DOC_PATH, True),
    ):
        checked, errors = validate_markdown_cli_consistency(
            path.read_text(encoding="utf-8"),
            source_name=str(path.relative_to(REPO_ROOT)),
            allow_fenced_ellipsis=allow_ellipsis,
        )
        assert checked > 0, f"expected CLI examples to be checked in {path}"
        assert errors == [], "\n".join(errors)


def test_skill_doc_links_exist_and_are_shipped_in_gitattributes():
    gitattributes = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    allowlisted = set(re.findall(r"^/([^\s]+)\s+-export-ignore$", gitattributes, re.MULTILINE))

    visited: set[Path] = set()
    queue: list[Path] = [SKILL_PATH.resolve()]
    while queue:
        current = queue.pop(0)
        if current in visited:
            continue
        visited.add(current)
        for rel_target in _local_markdown_links(current.read_text(encoding="utf-8")):
            resolved = (current.parent / rel_target).resolve()
            rel_repo = resolved.relative_to(REPO_ROOT.resolve()).as_posix()
            assert resolved.is_file(), f"broken link {rel_target!r} in {current.relative_to(REPO_ROOT)}"
            assert rel_repo in allowlisted, f"linked file {rel_repo!r} is not allowlisted in .gitattributes"
            if resolved.suffix.lower() == ".md" and resolved not in visited:
                queue.append(resolved)

    # Confirm transitive second-hop links (e.g. deploy-macos-operations.md -> deploy-macos.md) were actually traversed.
    assert (REPO_ROOT / "docs" / "deploy-macos.md").resolve() in visited


def test_real_cli_invariants_behind_skill_risk_rules():
    """Verify the real CLI/schema facts that SKILL.md's risk and boundary rules rely on."""
    parser, registry = build_parser_and_registry()
    cli_version = get_cli_version()
    root_schema = registry.render_root_schema(cli_version=cli_version)

    # 1. admin namespace is marked admin_only and includes mutating actions without --confirm.
    admin_res = root_schema["resources"]["admin"]
    assert admin_res.get("admin_only") is True
    unconfirmed_mutating = {
        action
        for action, meta in admin_res["actions"].items()
        if meta["mutating"] and not meta["requires_confirmation"]
    }
    assert {
        "storage backup",
        "storage export-readonly",
        "service api start",
        "service web start",
        "job quality-refresh",
        "auth init",
    } <= unconfirmed_mutating

    # 2. cash-flow effect confirm uses --preview-hash + --confirm and does NOT accept --apply.
    eff_schema = registry.render_command_schema("cash-flow", "effect confirm", cli_version=cli_version)
    eff_flags = {flag for p in eff_schema["parameters"] for flag in p["flags"]}
    assert {"--preview-hash", "--confirm"} <= eff_flags
    assert "--apply" not in eff_flags

    # 3. admin storage init uses --confirm and does NOT accept --apply.
    st_init_schema = registry.render_command_schema("admin", "storage init", cli_version=cli_version)
    st_init_flags = {flag for p in st_init_schema["parameters"] for flag in p["flags"]}
    assert "--confirm" in st_init_flags
    assert "--apply" not in st_init_flags

    # 4. admin job nav-evidence is admin_only, mutating, requires_confirmation, and parses write+confirm+expected-digest.
    ne_schema = registry.render_command_schema("admin", "job nav-evidence", cli_version=cli_version)
    assert ne_schema["admin_only"] is True
    assert ne_schema["mutating"] is True
    assert ne_schema["requires_confirmation"] is True
    _, ne_parser = _walk_subparsers(parser, ["admin", "job", "nav-evidence"])
    ne_flags = {flag for a in ne_parser._actions for flag in a.option_strings}
    assert {"--write", "--confirm", "--expected-digest"} <= ne_flags

    # 5. Mino CLI 28-item invariants documented in SKILL.md & docs/skill-operations.md.
    sync_submit_schema = registry.render_command_schema("sync", "submit", cli_version=cli_version)
    sync_submit_params = {p["name"]: p for p in sync_submit_schema["parameters"]}
    assert sync_submit_params["broker"]["required"] is False
    assert sync_submit_params["request_id"]["required"] is True
    assert sync_submit_params["scope"]["enum"] == ["all", "cash-mmf"]

    q_refresh_schema = registry.render_command_schema("quality", "refresh", cli_version=cli_version)
    q_refresh_flags = {flag for p in q_refresh_schema["parameters"] for flag in p["flags"]}
    assert not (q_refresh_flags & {"--account", "--accounts", "--group", "--domain", "--domains", "--all"})

    insp_schema = registry.render_command_schema("admin", "config inspect", cli_version=cli_version)
    insp_flags = {flag for p in insp_schema["parameters"] for flag in p["flags"]}
    assert {"--key", "--all"} <= insp_flags
    assert "--show-secrets" not in insp_flags

    ev_status_schema = registry.render_command_schema("admin", "events status", cli_version=cli_version)
    ev_scope = next(p for p in ev_status_schema["parameters"] if p["name"] == "scope")
    assert ev_scope["required"] is True
    assert ev_scope["enum"] == ["holdings", "holdings-and-cash-flow"]

    _, nc_parser = _walk_subparsers(parser, ["admin", "job", "nav-close"])
    nc_flags = {flag for a in nc_parser._actions for flag in a.option_strings}
    assert {"--account", "--all", "--nav-date", "--overwrite", "--expected-plan-sha256", "--reason", "--allow-non-business-day", "--valuation-ref"} <= nc_flags


def test_negative_withdrawal_amount_passes_while_unknown_flag_fails():
    valid_withdraw = (
        "```bash\n"
        "./mino cash-flow create --account demo --broker 示例证券 --date 2026-07-02 "
        "--amount -1000.25 --currency CNY --operation-id flow-withdraw-01 --json\n"
        "```\n"
    )
    checked, errors = validate_markdown_cli_consistency(valid_withdraw, source_name="withdraw:valid")
    assert checked == 1
    assert errors == []

    invalid_withdraw = (
        "```bash\n"
        "./mino cash-flow create --account demo --broker 示例证券 --date 2026-07-02 "
        "--amount -1000.25 --currency CNY --operation-id flow-withdraw-01 --bogus-flag --json\n"
        "```\n"
    )
    checked_bad, errors_bad = validate_markdown_cli_consistency(invalid_withdraw, source_name="withdraw:invalid")
    assert checked_bad == 1
    assert any("unrecognized arguments: --bogus-flag" in err for err in errors_bad)


def test_mutated_real_docs_dropping_write_locks_are_rejected():
    """Verify removing confirmation/digest locks or injecting invalid lock values into real docs is caught."""
    skill_text = SKILL_PATH.read_text(encoding="utf-8")
    mutated_skill = skill_text.replace(
        "--preview-hash PREVIEW_HASH --confirm --json",
        "--preview-hash PREVIEW_HASH --json",
        1,
    )
    assert mutated_skill != skill_text
    _, skill_errors = validate_markdown_cli_consistency(mutated_skill, source_name="mutated:SKILL.md")
    assert any("schema-required flag ['--confirm'] missing" in err for err in skill_errors), skill_errors

    ops_text = OPS_DOC_PATH.read_text(encoding="utf-8")
    for label, old, new, expected in (
        (
            "upgrade_missing_plan_sha256",
            " --expected-plan-sha256 PLAN_SHA256",
            "",
            "requires non-empty --expected-plan-sha256",
        ),
        (
            "account_create_missing_confirm",
            "--sync-mode manual --apply --confirm --json",
            "--sync-mode manual --apply --json",
            "explicit execution mode ['--apply'] requires --confirm",
        ),
        (
            "nav_record_missing_confirm",
            "--nav-date 2026-07-31 --write --confirm --json",
            "--nav-date 2026-07-31 --write --json",
            "explicit execution mode ['--write'] requires --confirm",
        ),
    ):
        mutated_ops = ops_text.replace(old, new, 1)
        assert mutated_ops != ops_text, label
        _, ops_errors = validate_markdown_cli_consistency(mutated_ops, source_name=f"mutated:{label}")
        assert any(expected in err for err in ops_errors), f"{label}: {ops_errors}"

    nav_text = NAV_EVIDENCE_DOC_PATH.read_text(encoding="utf-8")
    for label, old, new, expected in (
        (
            "nav_evidence_missing_digest",
            "  --expected-digest '<PREVIEW_ARTIFACT_DIGEST>' \\\n",
            "",
            "--write requires non-empty --expected-digest",
        ),
        (
            "nav_evidence_empty_digest",
            "--expected-digest '<PREVIEW_ARTIFACT_DIGEST>'",
            "--expected-digest ''",
            "--write requires non-empty --expected-digest",
        ),
        (
            "nav_evidence_stale_equals_ellipsis",
            "  --write --confirm \\\n",
            "  --write --confirm --stale=... \\\n",
            "unknown flag '--stale'",
        ),
        (
            "nav_evidence_bool_flag_with_value",
            "  --write --confirm \\\n",
            "  --write --confirm=false \\\n",
            "flag '--confirm' does not take a value",
        ),
        (
            "daily_job_replay_missing_confirm",
            "  --write --confirm --json\n```",
            "  --write --json\n```",
            "explicit execution mode ['--write'] requires --confirm",
        ),
        (
            "daily_job_replay_stale_equals_ellipsis",
            "  --write --confirm --json\n```",
            "  --write --confirm --stale=... --json\n```",
            "unrecognized arguments: --stale=...",
        ),
        (
            "daily_job_replay_bool_flag_with_value",
            "  --write --confirm --json\n```",
            "  --write --confirm=false --json\n```",
            "ignored explicit argument 'false'",
        ),
    ):
        mutated_nav = nav_text.replace(old, new, 1)
        assert mutated_nav != nav_text, label
        _, nav_errors = validate_markdown_cli_consistency(
            mutated_nav,
            source_name=f"mutated:{label}",
            allow_fenced_ellipsis=True,
        )
        assert any(expected in err for err in nav_errors), f"{label}: {nav_errors}"


@pytest.mark.parametrize(
    ("case_id", "stale_markdown", "allow_ellipsis", "expected_fragment"),
    [
        (
            "expired_legacy_pm_binary_fenced",
            "```bash\n./pm holding list --account demo --json\n```\n",
            False,
            "expired legacy `pm` command",
        ),
        (
            "expired_legacy_pm_nav_evidence",
            "```bash\n./pm nav evidence prepare-historical --account demo --json\n```\n",
            False,
            "expired legacy `pm` command",
        ),
        (
            "expired_legacy_pm_inline",
            "旧入口 `./pm account list --json` 已下线。\n",
            False,
            "expired legacy `pm` command",
        ),
        (
            "unknown_resource",
            "```bash\n./mino portfolio overview --account demo --json\n```\n",
            False,
            "unknown mino resource/command",
        ),
        (
            "unknown_action",
            "```bash\n./mino account hard-delete --account demo --json\n```\n",
            False,
            "MinoArgumentParser rejected",
        ),
        (
            "unknown_schema_target",
            "```bash\n./mino holding nonexistent-action --schema\n```\n",
            False,
            "unknown action for --schema",
        ),
        (
            "unknown_schema_resource",
            "```bash\n./mino legacy --schema\n```\n",
            False,
            "unknown resource for --schema",
        ),
        (
            "expired_flag_on_holding_update",
            "```bash\n./mino holding update --account demo --record-id r1 --expected-row-version 1 --row-version 1 --json\n```\n",
            False,
            "unrecognized arguments: --row-version",
        ),
        (
            "invalid_int_value_on_expected_row_version",
            "```bash\n./mino holding update --account demo --record-id r1 --expected-row-version v1 --json\n```\n",
            False,
            "invalid int value",
        ),
        (
            "forbidden_apply_on_cash_flow_effect_confirm",
            "```bash\n./mino cash-flow effect confirm --account demo --effect-id e1 --action apply_delta --preview-hash h1 --apply --confirm --json\n```\n",
            False,
            "unrecognized arguments: --apply",
        ),
        (
            "missing_schema_required_confirm_on_cash_flow_effect_confirm",
            "```bash\n./mino cash-flow effect confirm --account demo --effect-id e1 --action apply_delta --preview-hash h1 --json\n```\n",
            False,
            "schema-required flag ['--confirm'] missing",
        ),
        (
            "forbidden_apply_on_admin_storage_init",
            "```bash\n./mino admin storage init --backend sqlite --cutover-date 2026-07-01 --apply --confirm --json\n```\n",
            False,
            "unrecognized arguments: --apply",
        ),
        (
            "invalid_enum_choice",
            "```bash\n./mino admin storage init --backend feishu --cutover-date 2026-07-01 --confirm --json\n```\n",
            False,
            "invalid choice",
        ),
        (
            "expired_flag_on_passthrough_service_upgrade",
            "```bash\n./mino admin service upgrade --current-link /a --release-dir /b --config-dir /c --runtime-dir /d --legacy-flag --json\n```\n",
            False,
            "admin service upgrade parser rejected args",
        ),
        (
            "expired_flag_on_inline_abbreviated_service_upgrade",
            "升级：`./mino admin service upgrade ... --bad`。\n",
            False,
            "unknown flag '--bad'",
        ),
        (
            "empty_plan_sha256_on_inline_abbreviated_service_upgrade",
            "升级：`./mino admin service upgrade ... --apply --confirm --expected-plan-sha256=`。\n",
            False,
            "requires non-empty --expected-plan-sha256",
        ),
        (
            "option_like_token_after_value_flag_in_ellipsis_nav_evidence",
            "```bash\n./mino admin job nav-evidence ... --write --confirm --expected-digest --bogus --json\n```\n",
            True,
            "unknown flag '--bogus'",
        ),
        (
            "incomplete_action_group_without_schema",
            "```bash\n./mino cash-flow effect --json\n```\n",
            False,
            "non-executable group without handler",
        ),
        (
            "missing_required_flag_in_concrete_example",
            "```bash\n./mino holding get --json\n```\n",
            False,
            "the following arguments are required",
        ),
        (
            "expired_flag_on_publish_daily_report",
            "```bash\n./.venv/bin/python scripts/publish_daily_report.py --account demo --publish-public\n```\n",
            False,
            "publish_daily_report.py rejected args",
        ),
        (
            "expired_inline_flag_on_mino_command",
            "执行 `./mino holding delete --account demo --record-id r1 --expected-row-version 1 --hard-delete`。\n",
            False,
            "unrecognized arguments: --hard-delete",
        ),
        (
            "expired_inline_ellipsis_flag_on_mino_command",
            "执行 `./mino admin job nav-evidence ... --bogus-flag --json`。\n",
            False,
            "unknown flag '--bogus-flag'",
        ),
        (
            "expired_inline_publish_daily_report_flag",
            "运行 `./.venv/bin/python scripts/publish_daily_report.py --account demo --publish-public`。\n",
            False,
            "publish_daily_report.py rejected args",
        ),
        (
            "removed_show_secrets_on_config_inspect",
            "```bash\n./mino admin config inspect --key account --show-secrets --json\n```\n",
            False,
            "unrecognized arguments: --show-secrets",
        ),
        (
            "removed_require_csv_on_config_doctor",
            "```bash\n./mino admin config doctor --require futu,quality --json\n```\n",
            False,
            "ambiguous option: --require",
        ),
        (
            "missing_required_scope_on_admin_events",
            "```bash\n./mino admin events status --json\n```\n",
            False,
            "the following arguments are required: --scope",
        ),
    ],
)
def test_stale_commands_and_flags_are_rejected(case_id, stale_markdown, allow_ellipsis, expected_fragment):
    checked, errors = validate_markdown_cli_consistency(
        stale_markdown,
        source_name=f"counterexample:{case_id}",
        allow_fenced_ellipsis=allow_ellipsis,
    )
    assert checked >= 1
    assert errors, f"expected counterexample {case_id} to be rejected"
    assert any(expected_fragment in err for err in errors), f"expected {expected_fragment!r} in {errors!r}"
