"""`web.selfupdate.steps` と `git_env()` の argv 契約.

`steps.py` は argv を組み立てるだけの純関数。
`uv sync` の落とし穴 2 つ、git のハング対策、sudoers が許す固定 argv（**順序も契約**）を固定する。

`restart_command` の出力は `/etc/sudoers.d/pcbasm-update` が許す argv と 1 文字でも
違えば実機で `sudo: a password is required` になって再起動できない。ここだけは
substring ではなくフル argv で固定する。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from web.selfupdate.repo import git_env
from web.selfupdate.settings import UpdateSettings
from web.selfupdate.steps import (
    packages_command,
    restart_command,
    smoke_command,
    sync_command,
)


@pytest.fixture
def settings(tmp_path: Path) -> UpdateSettings:
    """既定値のままの設定（argv の既定を固定するため上書きしない）."""
    return UpdateSettings(repo_root=tmp_path, state_dir=tmp_path / "state")


class TestSyncCommand:
    """`uv sync` の引数（既定は `--locked --inexact`）."""

    def test_matches_the_expected_invocation(self, settings: UpdateSettings):
        """`--locked` が無いと `uv.lock` が書き換わって tree が dirty になり以後の更新が止まる.

        `--inexact` が無いと、機体ごとに足した group が更新のたびに消える。
        """
        assert sync_command(settings) == (
            settings.uv_bin,
            "sync",
            "--locked",
            "--inexact",
        )

    @pytest.mark.parametrize("forbidden", ("--all-extras", "--frozen"))
    def test_does_not_widen_or_freeze_the_install(
        self, forbidden: str, settings: UpdateSettings
    ):
        assert forbidden not in sync_command(settings)

    def test_reflects_the_per_machine_override(self, tmp_path: Path):
        """機体ごとに env で上書きできる（`uv sync` のフラグ）."""
        settings = UpdateSettings(
            repo_root=tmp_path,
            state_dir=tmp_path / "state",
            uv_sync_args=("--locked", "--inexact", "--group", "dev"),
        )

        assert sync_command(settings)[-2:] == ("--group", "dev")


class TestSmokeCommand:
    """更新後の import smoke（起動失敗で WebUI ごと到達不能になるのを防ぐ）."""

    def test_runs_python_without_resyncing(self, settings: UpdateSettings):
        """`--no-sync` が無いと smoke 自体が依存を書き換えてしまう."""
        command = smoke_command(settings, ("web.ui.app",))

        assert command[0] == settings.uv_bin
        assert command[1:4] == ("run", "--no-sync", "python")
        assert command[4] == "-c"

    def test_imports_the_given_modules_in_one_process(self, settings: UpdateSettings):
        """同居機は両アプリを 1 回の起動で確かめる."""
        modules = ("web.api.app", "web.ui.app")

        assert smoke_command(settings, modules)[5] == "import web.api.app, web.ui.app"


class TestRestartCommand:
    """Sudoers 側で許可した固定 argv と完全一致すること."""

    @pytest.mark.parametrize(
        "units",
        (
            ("pcbasm-api.service",),
            ("pcbasm-ui.service",),
            ("pcbasm-api.service", "pcbasm-ui.service"),
        ),
    )
    def test_matches_the_permitted_invocation(
        self, units: tuple[str, ...], settings: UpdateSettings
    ):
        assert restart_command(settings, units) == (
            settings.sudo_bin,
            "-n",
            settings.systemctl_bin,
            "restart",
            "--no-block",
            *units,
        )


class TestPackagesCommand:
    """Sudoers が引数なしで許す、apt パッケージ同期の argv."""

    def test_matches_the_permitted_invocation(self, settings: UpdateSettings):
        """引数を 1 つでも足すと sudoers の `""`（引数なし）に一致しない."""
        assert packages_command(settings) == (
            settings.sudo_bin,
            "-n",
            "/usr/local/sbin/pcbasm-packages",
        )


class TestGitEnv:
    """Git がハングしないための環境変数."""

    def test_terminal_prompt_is_disabled(self):
        assert git_env()["GIT_TERMINAL_PROMPT"] == "0"

    @pytest.mark.parametrize(
        "option", ("BatchMode=yes", "ConnectTimeout=10", "StrictHostKeyChecking=yes")
    )
    def test_ssh_never_becomes_interactive(self, option: str):
        """鍵やホスト鍵の確認を求められると、ssh-agent が無い環境では無限に待つ."""
        assert option in git_env()["GIT_SSH_COMMAND"]
