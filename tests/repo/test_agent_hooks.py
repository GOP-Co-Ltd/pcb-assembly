"""`.agents/hooks.json` の PreToolUse 安全ガードが危険操作を拒否し通常操作を通す."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from pcbasm.paths import PROJECT_ROOT

HOOKS_JSON = PROJECT_ROOT / ".agents" / "hooks.json"
HOOK_SCRIPT = PROJECT_ROOT / ".agents" / "hooks" / "deny_dangerous.py"


def _run_hook(payload: dict[str, object]) -> dict[str, str]:
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _command_payload(command: str) -> dict[str, object]:
    return {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_test",
            "name": "run_command",
            "args": {"CommandLine": command},
        },
    }


def _file_payload(tool_name: str, path: str) -> dict[str, object]:
    return {
        "hookEventName": "PreToolUse",
        "toolCall": {
            "id": "toolu_test",
            "name": tool_name,
            "args": {"Path": path},
        },
    }


class TestDenyDangerousHook:
    def test_hooks_json_exists_and_wires_script(self):
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        entries = config["deny-dangerous"]["PreToolUse"]
        assert len(entries) == 1
        assert "run_command" in entries[0]["matcher"]
        assert "read_file" in entries[0]["matcher"]
        assert "deny_dangerous.py" in entries[0]["hooks"][0]["command"]
        assert HOOK_SCRIPT.is_file()

    @pytest.mark.parametrize(
        "command",
        [
            "git push --force origin main",
            "git push -f origin feat",
            "git push --force-with-lease origin feat",
            "git -C /tmp/repo push --force",
            "git reset --hard HEAD~1",
            "git clean -f",
            "git clean -fd",
            "git clean --force -d",
            "git checkout .",
            "git checkout -- .",
            "rm -rf /tmp/foo",
            "rm -fr /tmp/foo",
            "rm -r -f /tmp/foo",
            "rm --recursive --force /tmp/foo",
            "sudo apt update",
            "echo ok && rm -rf /tmp/foo",
            "FOO=1 sudo systemctl restart pcbasm-api",
            "bash -c 'rm -rf /tmp/foo'",
            "timeout 10 git reset --hard",
        ],
    )
    def test_denies_dangerous_commands(self, command: str):
        result = _run_hook(_command_payload(command))
        assert result["decision"] == "deny"
        assert result.get("reason")

    @pytest.mark.parametrize(
        "command",
        [
            "git status",
            "git push -u origin chore/2026-12-21/migrate",
            "git checkout -b new-branch",
            "git checkout main",
            "git reset HEAD~1",
            "git clean -n",
            "rm /tmp/foo",
            "rm -r /tmp/foo",
            "make check",
            'git commit -m "chore: block rm -rf and sudo"',
            'grep "git push --force" GEMINI.md',
            "cat <<'EOF'\nrm -rf /tmp/foo\nsudo reboot\nEOF",
        ],
    )
    def test_allows_safe_commands(self, command: str):
        result = _run_hook(_command_payload(command))
        assert result["decision"] == "allow"

    @pytest.mark.parametrize("tool_name", ["read_file", "edit_file", "write_file"])
    @pytest.mark.parametrize(
        "raw_path",
        [
            "~/.ssh/id_ed25519",
            str(Path.home() / ".ssh" / "config"),
            str(Path.home() / ".ssh"),
        ],
    )
    def test_denies_ssh_file_access(self, tool_name: str, raw_path: str):
        result = _run_hook(_file_payload(tool_name, raw_path))
        assert result["decision"] == "deny"
        assert "~/.ssh" in result["reason"]

    @pytest.mark.parametrize("tool_name", ["read_file", "edit_file", "write_file"])
    def test_allows_normal_workspace_file(self, tool_name: str):
        result = _run_hook(_file_payload(tool_name, str(PROJECT_ROOT / "GEMINI.md")))
        assert result["decision"] == "allow"

    def test_fails_open_on_invalid_json(self):
        proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input="not valid json",
            text=True,
            capture_output=True,
            check=True,
        )
        assert json.loads(proc.stdout) == {"decision": "allow"}
