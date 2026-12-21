#!/usr/bin/env python3
"""Antigravity PreToolUse hook が危険なコマンドと ~/.ssh へのアクセスを拒否する."""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_SEPARATORS = {";", "&&", "||", "|", "&", "\n", "(", ")"}
_SHELL_PREFIXES = {
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "do",
    "done",
    "while",
    "until",
    "!",
    "time",
    "command",
    "builtin",
    "exec",
    "nohup",
}
_GIT_OPTS_WITH_VALUE = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--super-prefix",
}
_FILE_TOOLS = {"read_file", "edit_file", "write_file"}


def _strip_heredocs(command: str) -> str:
    """Unquoted な heredoc 本文を除き、本文内の文字列をコマンドと誤認しないようにする."""
    lines = command.splitlines()
    out: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        out.append(line)
        match = _HEREDOC_START_RE.search(line)
        if match and not _is_inside_quotes(line, match.start()):
            delim = match.group(1)
            idx += 1
            while idx < len(lines) and lines[idx].strip() != delim:
                idx += 1
            if idx < len(lines):
                idx += 1
            continue
        idx += 1
    return "\n".join(out)


def _is_inside_quotes(line: str, pos: int) -> bool:
    """行内の位置 pos がクォートの内側にいるか判定する."""
    in_single = False
    in_double = False
    escaped = False
    for ch in line[:pos]:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
    return in_single or in_double


def _split_commands(command: str) -> list[list[str]]:
    """シェル文字列を演算子で区切ったコマンド列へ分解する."""
    cleaned = _strip_heredocs(command)
    lexer = shlex.shlex(cleaned, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []

    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _unwrap_prefixes(tokens: list[str]) -> list[str]:
    """先頭の環境変数代入やシェルの前置語・env / timeout ラッパーを取り除く."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in _SHELL_PREFIXES or _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        if tok == "env":
            idx += 1
            while idx < len(tokens) and (
                tokens[idx].startswith("-") or _ENV_ASSIGN_RE.match(tokens[idx])
            ):
                if tokens[idx] in {"-u", "-C", "-S"}:
                    idx += 2
                else:
                    idx += 1
            continue
        if tok == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] in {"-k", "-s", "--kill-after", "--signal"}:
                    idx += 2
                else:
                    idx += 1
            if idx < len(tokens):
                idx += 1
            continue
        break
    return tokens[idx:]


def _check_git(args: list[str]) -> str | None:
    """Git サブコマンドが禁止操作に該当すれば理由を返す."""
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        opt = args[idx]
        idx += 2 if opt in _GIT_OPTS_WITH_VALUE else 1
    if idx >= len(args):
        return None

    subcmd = args[idx]
    rest = args[idx + 1 :]
    before_dd = rest[: rest.index("--")] if "--" in rest else rest

    if subcmd == "push":
        for tok in before_dd:
            if tok in {
                "-f",
                "--force",
                "--force-with-lease",
                "--force-if-includes",
            } or tok.startswith(("--force-with-lease=", "--force-if-includes=")):
                return "git push --force / -f は禁止されています"
            if tok.startswith("-") and not tok.startswith("--") and "f" in tok[1:]:
                return "git push --force / -f は禁止されています"

    if subcmd == "reset" and "--hard" in before_dd:
        return "git reset --hard は禁止されています"

    if subcmd == "clean":
        for tok in before_dd:
            if tok == "--force" or (
                tok.startswith("-") and not tok.startswith("--") and "f" in tok[1:]
            ):
                return "git clean -f は禁止されています"

    if subcmd == "checkout":
        positionals = [tok for tok in rest if tok != "--" and not tok.startswith("-")]
        if "." in positionals:
            return "git checkout . は禁止されています"

    return None


def _check_rm(args: list[str]) -> str | None:
    """Rm に再帰と強制フラグの両方が付いていれば理由を返す."""
    before_dd = args[: args.index("--")] if "--" in args else args
    has_recursive = False
    has_force = False
    for tok in before_dd:
        if not tok.startswith("-") or tok == "-":
            continue
        if tok == "--recursive":
            has_recursive = True
        elif tok == "--force":
            has_force = True
        elif not tok.startswith("--"):
            flags = tok[1:]
            if "r" in flags or "R" in flags:
                has_recursive = True
            if "f" in flags:
                has_force = True
    if has_recursive and has_force:
        return "rm -rf / rm -fr の実行は禁止されています"
    return None


def _check_command(command: str) -> str | None:
    """シェルコマンド文字列に禁止操作が含まれるか検査する."""
    for raw_tokens in _split_commands(command):
        tokens = _unwrap_prefixes(raw_tokens)
        if not tokens:
            continue
        cmd_name = Path(tokens[0]).name
        args = tokens[1:]

        if cmd_name == "sudo":
            return "sudo の実行は禁止されています"
        if cmd_name == "rm":
            reason = _check_rm(args)
            if reason:
                return reason
        elif cmd_name == "git":
            reason = _check_git(args)
            if reason:
                return reason
        elif cmd_name in {"sh", "bash", "zsh"}:
            for i, tok in enumerate(args):
                if (
                    tok == "-c"
                    or (
                        tok.startswith("-")
                        and not tok.startswith("--")
                        and "c" in tok[1:]
                    )
                ) and i + 1 < len(args):
                    reason = _check_command(args[i + 1])
                    if reason:
                        return reason
                    break
    return None


def _check_ssh_path(raw_path: str) -> str | None:
    """対象パスが ~/.ssh 配下であれば理由を返す."""
    ssh_dir = (Path.home() / ".ssh").resolve(strict=False)
    target = Path(raw_path).expanduser().resolve(strict=False)
    if target == ssh_dir or ssh_dir in target.parents:
        return "~/.ssh 配下へのアクセスは禁止されています"
    return None


def evaluate(payload: dict[str, Any]) -> dict[str, str]:
    """PreToolUse ペイロードを検査し、allow または deny を返す."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    name = tool_call.get("name")
    args = tool_call.get("args")
    if not isinstance(name, str) or not isinstance(args, dict):
        return {"decision": "allow"}

    if name == "run_command":
        command = (
            args.get("CommandLine") or args.get("commandLine") or args.get("command")
        )
        if isinstance(command, str):
            reason = _check_command(command)
            if reason:
                return {"decision": "deny", "reason": reason}
    elif name in _FILE_TOOLS:
        raw_path = args.get("Path") or args.get("path")
        if isinstance(raw_path, str):
            reason = _check_ssh_path(raw_path)
            if reason:
                return {"decision": "deny", "reason": reason}

    return {"decision": "allow"}


def main() -> None:
    """Stdin から PreToolUse JSON を読み、判定結果を stdout へ書く."""
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        print(json.dumps({"decision": "allow"}))
        return

    if not isinstance(payload, dict):
        print(json.dumps({"decision": "allow"}))
        return

    print(json.dumps(evaluate(payload), ensure_ascii=False))


if __name__ == "__main__":
    main()
