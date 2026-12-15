"""`install.sh` の契約テスト.

unit と sudoers は、設置済みの機体と 1 文字も違わない内容を描く（違えば自己更新が drift を警告する）。
どの段も再実行して同じ状態に落ち着く。

実機の systemd・sudoers・apt・Klipper には触れない。設置先は継ぎ目の env（SYSTEMD_UNIT_DIR、SUDOERS_DIR、HELPER_DIR、SUDO、VISUDO、SERIAL_BY_ID_DIR）と HOME で一時ディレクトリへ向け、systemctl は PATH 先頭のスタブが受ける。
`deploy/packages.sh` の apt-get・apt-mark・dpkg・dpkg-query と同期の記録は、継ぎ目の env（APT_GET、APT_MARK、DPKG、DPKG_QUERY、PACKAGES_STATE）でスタブと一時ファイルへ向ける。
"""

import grp
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

import attrs
import pytest

from pcbasm.paths import PROJECT_ROOT
from web.selfupdate.settings import UpdateSettings

INSTALL = PROJECT_ROOT / "install.sh"
FIRMWARE = PROJECT_ROOT / "deploy" / "firmware.sh"
PACKAGES = PROJECT_ROOT / "deploy" / "packages.sh"
PACKAGE_LISTS = PROJECT_ROOT / "deploy" / "packages"
APT_OPTIONS = (
    "-o DPkg::Lock::Timeout=300"
    " -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"
)
TEMPLATES = PROJECT_ROOT / "deploy" / "templates"

UNIT = """\
[Unit]
Description={description}
Wants=network-online.target
After=network-online.target
# 起動失敗の再試行を打ち切らせない。WebUI からの自己更新はロールバックしないので、
# start-limit-hit で停止すると復旧手段が ssh だけになる。
StartLimitIntervalSec=0

[Service]
Type=simple
User={user}
Group={group}
WorkingDirectory={root}
Environment="HOME={home}"
Environment="PATH={uv_dir}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ExecStart={make} {target}
Restart=on-failure
RestartSec=5
# 停止に手間取っても既定の 90 秒は待たない（自己更新の restart が復帰待ちを食い潰す）
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
"""

DESCRIPTIONS = {"api": "PCB Assembly backend WebAPI", "ui": "PCB Assembly UI frontend"}

# 自己更新が sudo -n で呼ぶ argv（web.selfupdate.steps の restart_command と packages_command）。順序も契約
SUDOERS = """\
# WebUI からのソフトウェア更新が使う特権操作（サービスの再起動と apt パッケージの同期）。
# install.sh services が deploy/sudoers から生成する（手で編集しない）。
# 引数まで固定した argv だけを許可し、ワイルドカードは 1 文字も置かない。
Cmnd_Alias PCBASM_UPDATE_RESTART = \\
    /usr/bin/systemctl restart --no-block pcbasm-api.service, \\
    /usr/bin/systemctl restart --no-block pcbasm-ui.service, \\
    /usr/bin/systemctl restart --no-block pcbasm-api.service pcbasm-ui.service
# "" は引数なしの呼び出しだけを許す（省くと任意の引数を許す）
Cmnd_Alias PCBASM_UPDATE_PACKAGES = /usr/local/sbin/pcbasm-packages ""
{user} ALL=(root:root) NOPASSWD: PCBASM_UPDATE_RESTART, PCBASM_UPDATE_PACKAGES
"""


def expected_unit(target: str) -> str:
    """この利用者とリポジトリで設置済みの機体が持つ unit の内容."""
    uv, make = shutil.which("uv"), shutil.which("make")
    assert uv is not None and make is not None
    return UNIT.format(
        description=DESCRIPTIONS[target],
        user=pwd.getpwuid(os.getuid()).pw_name,
        group=grp.getgrgid(os.getgid()).gr_name,
        root=PROJECT_ROOT,
        home=os.environ["HOME"],
        uv_dir=Path(uv).parent,
        make=make,
        target=target,
    )


def expected_helper(profile: str) -> str:
    """Services 段が設置する同期スクリプト（profile と一覧の場所を埋め込んだ複製）."""
    return (
        PACKAGES.read_text()
        .replace("@PROFILE@", profile)
        .replace("@LISTS_DIR@", str(PACKAGE_LISTS))
    )


def package_list(*names: str) -> list[str]:
    """`deploy/packages/<name>.txt` に並ぶパッケージ名（コメントと空行を除く）."""
    packages: list[str] = []
    for name in names:
        for line in (PACKAGE_LISTS / f"{name}.txt").read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                packages.append(line)
    return packages


def run(
    command: Path, *args: str, env: dict[str, str] | None = None, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(command), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=os.environ | (env or {}),
        timeout=30,
    )


def write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}")
    path.chmod(0o755)
    return path


@attrs.frozen
class Host:
    """設置先を一時ディレクトリへ向けたホスト（systemctl の呼び出しは log に残る）."""

    root: Path

    @property
    def units(self) -> Path:
        return self.root / "systemd"

    @property
    def sudoers(self) -> Path:
        return self.root / "sudoers.d"

    @property
    def helpers(self) -> Path:
        return self.root / "sbin"

    @property
    def log(self) -> Path:
        return self.root / "systemctl.log"

    def env(self, *, visudo_ok: bool = True) -> dict[str, str]:
        bin_dir = self.root / "bin"
        write_script(bin_dir / "systemctl", f'echo "$*" >> "{self.log}"\n')
        # sudo -n -l（設置後の許可の確認）は許可済みとして答え、それ以外はそのまま実行する
        sudo = write_script(
            bin_dir / "sudo", 'if [ "$1" = "-n" ]; then exit 0; fi\nexec "$@"\n'
        )
        visudo = write_script(bin_dir / "visudo", f"exit {0 if visudo_ok else 1}\n")
        self.units.mkdir(exist_ok=True)
        self.sudoers.mkdir(exist_ok=True)
        self.helpers.mkdir(exist_ok=True)
        return {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "SUDO": str(sudo),
            "VISUDO": str(visudo),
            "SYSTEMD_UNIT_DIR": str(self.units),
            "SUDOERS_DIR": str(self.sudoers),
            "HELPER_DIR": str(self.helpers),
        }

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def files(self) -> dict[str, str]:
        return {
            path.name: path.read_text()
            for directory in (self.units, self.sudoers, self.helpers)
            for path in sorted(directory.iterdir())
        }


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


class TestRender:
    """`install.sh render`（systemd に触らない。自己更新の drift 判定が読む）."""

    @pytest.mark.parametrize("target", ["api", "ui"])
    def test_unit_matches_the_installed_units(self, target: str):
        result = run(INSTALL, "render", target)

        assert result.returncode == 0, result.stderr
        assert result.stdout == expected_unit(target)

    def test_sudoers_allows_exactly_the_restart_argv(self):
        result = run(INSTALL, "render", "sudoers")

        assert result.returncode == 0, result.stderr
        assert result.stdout == SUDOERS.format(user=pwd.getpwuid(os.getuid()).pw_name)

    def test_sudoers_has_no_wildcard(self):
        """Sudo の glob は `/` にも一致するので、`*` が 1 つあれば任意のコマンドを root で実行できる."""
        assert "*" not in run(INSTALL, "render", "sudoers").stdout

    @pytest.mark.parametrize("target", ["all", "webui", ""])
    def test_rejects_other_targets(self, target: str):
        assert run(INSTALL, "render", target).returncode != 0


class TestServices:
    """`install.sh services`: unit・同期スクリプト・sudoers を設置して起動する."""

    def test_installs_both_units_and_the_sudoers(self, host: Host):
        result = run(INSTALL, "services", env=host.env())

        assert result.returncode == 0, result.stderr
        assert host.files() == {
            "pcbasm-api.service": expected_unit("api"),
            "pcbasm-ui.service": expected_unit("ui"),
            "pcbasm-update": SUDOERS.format(user=pwd.getpwuid(os.getuid()).pw_name),
            "pcbasm-packages": expected_helper("machine"),
        }
        assert (host.units / "pcbasm-api.service").stat().st_mode & 0o777 == 0o644
        assert (host.sudoers / "pcbasm-update").stat().st_mode & 0o777 == 0o440
        assert (host.helpers / "pcbasm-packages").stat().st_mode & 0o777 == 0o755
        assert host.calls() == [
            "daemon-reload",
            "enable pcbasm-api.service",
            "restart pcbasm-api.service",
            "daemon-reload",
            "enable pcbasm-ui.service",
            "restart pcbasm-ui.service",
        ]

    def test_rerun_keeps_the_files_and_does_not_restart(self, host: Host):
        """実機の sudoers は root 所有の 0440 で読めないので、sudoers だけは毎回置き直す（中身は同じ）."""
        env = host.env()
        run(INSTALL, "services", env=env)
        installed = host.files()
        host.log.unlink()

        result = run(INSTALL, "services", env=env)

        assert result.returncode == 0, result.stderr
        assert host.files() == installed
        assert host.calls() == [
            "enable --now pcbasm-api.service",
            "enable --now pcbasm-ui.service",
        ]

    @pytest.mark.parametrize("args", [("all", "restart"), ("restart",)])
    def test_restart_option_is_gone(self, host: Host, args: tuple[str, ...]):
        """再起動は `make restart` が持つ."""
        result = run(INSTALL, "services", *args, env=host.env())

        assert result.returncode != 0
        assert host.files() == {}
        assert host.calls() == []
        assert host.files() == {}
        assert host.calls() == []

    def test_changed_unit_is_replaced_and_restarted(self, host: Host):
        env = host.env()
        (host.units / "pcbasm-api.service").write_text("[Service]\n")

        run(INSTALL, "services", "api", env=env)

        assert host.files()["pcbasm-api.service"] == expected_unit("api")
        assert "restart pcbasm-api.service" in host.calls()

    def test_ui_only_installs_only_the_frontend(self, host: Host):
        result = run(INSTALL, "--ui-only", "services", env=host.env())

        assert result.returncode == 0, result.stderr
        assert sorted(host.files()) == [
            "pcbasm-packages",
            "pcbasm-ui.service",
            "pcbasm-update",
        ]

    def test_frontend_only_host_syncs_only_the_base_packages(self, host: Host):
        """Frontend 専用機に kicad や picamera2 を入れない."""
        run(INSTALL, "services", "ui", env=host.env())

        assert host.files()["pcbasm-packages"] == expected_helper("base")

    def test_rerunning_the_frontend_keeps_the_machine_packages(self, host: Host):
        """同居機で `services ui` だけを再実行しても、機体のパッケージを片付け対象にしない."""
        env = host.env()
        run(INSTALL, "services", env=env)

        run(INSTALL, "services", "ui", env=env)

        assert host.files()["pcbasm-packages"] == expected_helper("machine")

    def test_sudoers_rejected_by_visudo_is_not_installed(self, host: Host):
        """壊れた sudoers は sudo 全体を止め、復旧の手段まで失う."""
        result = run(INSTALL, "services", env=host.env(visudo_ok=False))

        assert result.returncode != 0
        assert list(host.sudoers.iterdir()) == []

    def test_unknown_target_touches_nothing(self, host: Host):
        result = run(INSTALL, "services", "webui", env=host.env())

        assert result.returncode != 0
        assert host.files() == {}
        assert host.calls() == []


class TestMakeRestart:
    """`make restart`: 設置済みの unit だけを再起動する（作業ツリーの変更を読み込ませる）."""

    def restart(self, host: Host) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "restart"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            env=os.environ | host.env(),
            timeout=30,
        )

    @pytest.mark.parametrize(
        "units",
        [
            ["pcbasm-api.service", "pcbasm-ui.service"],
            ["pcbasm-api.service"],
            ["pcbasm-ui.service"],
        ],
    )
    def test_restarts_the_installed_units(self, host: Host, units: list[str]):
        host.env()
        for unit in units:
            (host.units / unit).write_text("[Service]\n")

        result = self.restart(host)

        assert result.returncode == 0, result.stderr
        assert host.calls() == [f"restart {' '.join(units)}"]

    def test_fails_without_installed_units(self, host: Host):
        result = self.restart(host)

        assert result.returncode != 0
        assert host.calls() == []


@attrs.frozen
class AptHost:
    """Apt を一時ディレクトリのスタブへ向けたホスト（呼び出しは log に残る）.

    dpkg-query は `installed` に並ぶパッケージだけを導入済みと答える。
    """

    root: Path

    @property
    def log(self) -> Path:
        return self.root / "apt.log"

    @property
    def state(self) -> Path:
        return self.root / "var" / "pcbasm" / "packages"

    def env(self, installed: list[str], *, fail_on: str = "never") -> dict[str, str]:
        bin_dir = self.root / "bin"
        listing = self.root / "installed"
        listing.write_text("".join(f"{name}\n" for name in installed))
        apt_get = write_script(
            bin_dir / "apt-get",
            f'echo "apt-get $*" >> "{self.log}"\n'
            f'case " $* " in *" {fail_on} "*) exit 100 ;; esac\n',
        )
        apt_mark = write_script(
            bin_dir / "apt-mark", f'echo "apt-mark $*" >> "{self.log}"\n'
        )
        dpkg = write_script(bin_dir / "dpkg", f'echo "dpkg $*" >> "{self.log}"\n')
        dpkg_query = write_script(
            bin_dir / "dpkg-query",
            f'if grep -qx "${{@: -1}}" "{listing}"; then printf installed; '
            "else exit 1; fi\n",
        )
        return {
            "APT_GET": str(apt_get),
            "APT_MARK": str(apt_mark),
            "DPKG": str(dpkg),
            "DPKG_QUERY": str(dpkg_query),
            "PACKAGES_STATE": str(self.state),
        }

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def recorded(self) -> list[str]:
        return self.state.read_text().splitlines()


@pytest.fixture
def apt_host(tmp_path: Path) -> AptHost:
    return AptHost(tmp_path)


class TestPackages:
    """`deploy/packages.sh`: apt のパッケージを `deploy/packages/` の一覧に揃える.

    install.sh の packages 段と、自己更新（services 段が設置した root 所有の複製）が使う。
    """

    def test_missing_package_is_installed(self, apt_host: AptHost):
        """一覧に足したパッケージは、導入済みの機体にも入る（今回の evdev の事故）.

        導入済みのものは apt-get install に渡さない（upgrade させない）。
        """
        wanted = package_list("base", "machine")
        env = apt_host.env(wanted[:-1])

        result = run(PACKAGES, "machine", str(PACKAGE_LISTS), env=env)

        assert result.returncode == 0, result.stderr
        assert apt_host.calls() == [
            "dpkg --configure -a",
            f"apt-get {APT_OPTIONS} update",
            f"apt-get {APT_OPTIONS} install -y {wanted[-1]}",
        ]
        assert apt_host.recorded() == wanted

    def test_up_to_date_host_does_not_call_apt(self, apt_host: AptHost):
        """差が無ければ apt-get update もしない（通常の更新を遅くしない）."""
        wanted = package_list("base", "machine")
        env = apt_host.env(wanted)

        for _ in range(2):
            result = run(PACKAGES, "machine", str(PACKAGE_LISTS), env=env)
            assert result.returncode == 0, result.stderr

        assert apt_host.calls() == []
        assert apt_host.recorded() == wanted

    def test_base_profile_leaves_out_the_machine_packages(self, apt_host: AptHost):
        env = apt_host.env([])

        result = run(PACKAGES, "base", str(PACKAGE_LISTS), env=env)

        assert result.returncode == 0, result.stderr
        assert apt_host.calls()[-1] == (
            f"apt-get {APT_OPTIONS} install -y {' '.join(package_list('base'))}"
        )

    def test_dropped_package_is_autoremoved(self, apt_host: AptHost, tmp_path: Path):
        """一覧から外したものは auto に戻し、他から依存されていなければ autoremove で消える."""
        lists = tmp_path / "lists"
        lists.mkdir()
        (lists / "base.txt").write_text("# 共通\ngit\n")
        (lists / "machine.txt").write_text("kicad\n")
        apt_host.state.parent.mkdir(parents=True)
        apt_host.state.write_text("git\nkicad\nold-tool\ngone-tool\n")
        env = apt_host.env(["git", "kicad", "old-tool", "unrelated"])

        result = run(PACKAGES, "machine", str(lists), env=env)

        assert result.returncode == 0, result.stderr
        # gone-tool は手で消されていて、unrelated は pcbasm が入れたものではない
        assert apt_host.calls() == [
            "dpkg --configure -a",
            "apt-mark auto old-tool",
            "apt-mark manual git kicad",
            f"apt-get {APT_OPTIONS} autoremove -y",
        ]
        assert apt_host.recorded() == ["git", "kicad"]

    @pytest.mark.parametrize("name", ["./evil.deb", "kicad=9.0", "-oAPT::x=y", "Git"])
    def test_rejects_what_is_not_a_package_name(
        self, apt_host: AptHost, tmp_path: Path, name: str
    ):
        """Root で動くので、.deb のパスや版指定・オプションを apt-get へ渡さない."""
        lists = tmp_path / "lists"
        lists.mkdir()
        (lists / "base.txt").write_text(f"git\n{name}\n")
        env = apt_host.env([])

        result = run(PACKAGES, "base", str(lists), env=env)

        assert result.returncode != 0
        assert f"{lists / 'base.txt'}:2" in result.stderr
        assert apt_host.calls() == []
        assert not apt_host.state.exists()

    def test_does_not_read_through_a_symlink(self, apt_host: AptHost, tmp_path: Path):
        """一覧は利用者が書ける repo にある。root で読むので、差し替えた先の中身を出力に漏らさない."""
        secret = tmp_path / "secret"
        secret.write_text("root:SECRETHASH:20000::\n")
        lists = tmp_path / "lists"
        lists.mkdir()
        (lists / "base.txt").symlink_to(secret)
        env = apt_host.env([])

        result = run(PACKAGES, "base", str(lists), env=env)

        assert result.returncode != 0
        assert "SECRETHASH" not in result.stdout + result.stderr
        assert apt_host.calls() == []

    def test_failed_install_keeps_the_previous_record(self, apt_host: AptHost):
        """記録を進めないので、次の実行で入れ直し、片付けの対象も失わない."""
        apt_host.state.parent.mkdir(parents=True)
        apt_host.state.write_text("git\nold-tool\n")
        env = apt_host.env([], fail_on="install")

        result = run(PACKAGES, "machine", str(PACKAGE_LISTS), env=env)

        assert result.returncode != 0
        assert apt_host.recorded() == ["git", "old-tool"]

    def test_unrendered_copy_refuses_to_run(self, apt_host: AptHost):
        """Profile を埋め込む前の雛形を引数なしで実行しても、何も入れない."""
        result = run(PACKAGES, env=apt_host.env([]))

        assert result.returncode != 0
        assert apt_host.calls() == []


class TestPackagesStage:
    """`install.sh packages`: profile を選んで deploy/packages.sh を sudo で実行する."""

    @pytest.mark.parametrize(
        ("options", "api_unit", "profile"),
        [
            ((), False, "machine"),
            (("--ui-only",), False, "base"),
            # 同居機で --ui-only を流しても、機体のパッケージを片付け対象にしない
            (("--ui-only",), True, "machine"),
        ],
    )
    def test_passes_the_host_profile(
        self, tmp_path: Path, options: tuple[str, ...], api_unit: bool, profile: str
    ):
        log = tmp_path / "sudo.log"
        bin_dir = tmp_path / "bin"
        sudo = write_script(bin_dir / "sudo", f'echo "$*" >> "{log}"\n')
        write_script(bin_dir / "git", "exit 0\n")
        units = tmp_path / "systemd"
        units.mkdir()
        if api_unit:
            (units / "pcbasm-api.service").write_text("[Service]\n")

        result = run(
            INSTALL,
            *options,
            "packages",
            env={
                "HOME": str(tmp_path),
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "SUDO": str(sudo),
                "SYSTEMD_UNIT_DIR": str(units),
            },
        )

        assert result.returncode == 0, result.stderr
        assert log.read_text().splitlines() == [f"{PACKAGES} {profile} {PACKAGE_LISTS}"]


class TestPython:
    """`install.sh python`: 版を固定した uv で venv を用意する."""

    def test_existing_venv_is_synced_not_recreated(self, tmp_path: Path):
        """稼働中のサービスが使う venv を消さず、自己更新と同じ引数で同期だけする."""
        version = re.search(r'^UV_VERSION="(.+)"$', INSTALL.read_text(), re.M)
        assert version is not None and (PROJECT_ROOT / ".venv").is_dir()
        log = tmp_path / "calls.log"
        bin_dir = tmp_path / "bin"
        write_script(
            bin_dir / "uv",
            f'if [ "$1" = --version ]; then echo "uv {version[1]}"; '
            f'else echo "uv $*" >> "{log}"; fi\n',
        )
        write_script(bin_dir / "make", f'echo "make $*" >> "{log}"\n')

        result = run(
            INSTALL,
            "python",
            env={"HOME": str(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )

        assert result.returncode == 0, result.stderr
        assert log.read_text().splitlines() == [
            " ".join(("uv", "sync", *UpdateSettings().uv_sync_args))
        ]


class TestKlipper:
    """`install.sh klipper`: 導入済みの Klipper へ独自 kinematics を symlink する."""

    def test_rerun_keeps_the_kinematics_link(self, tmp_path: Path):
        kinematics = tmp_path / "klipper" / "klippy" / "kinematics"
        kinematics.mkdir(parents=True)
        write_script(tmp_path / "klippy-env" / "bin" / "pip", "exit 0\n")

        for _ in range(2):
            result = run(INSTALL, "klipper", env={"HOME": str(tmp_path)})
            assert result.returncode == 0, result.stderr

        link = kinematics / "inversed_corexy.py"
        assert link.readlink() == PROJECT_ROOT / "klipper" / "inversed_corexy.py"


class TestFirmware:
    """`install.sh firmware [klipper|pnp-motion]`: MCU firmware を選んで書き込む.

    ビルドと書き込みは実機の作業なので、選んだ firmware のビルドへ進むところまでを確かめる。
    """

    def test_unknown_firmware_fails(self, tmp_path: Path):
        result = run(INSTALL, "firmware", "marlin", env={"HOME": str(tmp_path)})

        assert result.returncode != 0
        assert "marlin" in result.stderr
        assert "klipper" in result.stderr and "pnp-motion" in result.stderr

    def test_skip_writes_nothing(self, tmp_path: Path):
        result = run(INSTALL, "firmware", env={"HOME": str(tmp_path)}, stdin="3\n")

        assert result.returncode == 0, result.stderr
        assert "スキップ" in result.stdout

    @pytest.mark.parametrize(
        ("args", "stdin"), [(("klipper",), ""), ((), "1\n")], ids=["arg", "choice"]
    )
    def test_klipper_builds_from_the_kiauh_klipper(
        self, tmp_path: Path, args: tuple[str, ...], stdin: str
    ):
        """Klipper の firmware は KIAUH の ~/klipper（Klippy と同じ版）からビルドする."""
        result = run(
            INSTALL, "firmware", *args, env={"HOME": str(tmp_path)}, stdin=stdin
        )

        assert result.returncode != 0
        assert f"{tmp_path}/klipper がありません" in result.stderr

    @pytest.mark.parametrize(
        ("args", "stdin"), [("pnp-motion", ""), ("", "2\n")], ids=["arg", "choice"]
    )
    def test_pnp_motion_is_chosen(self, args: str, stdin: str):
        """番号でも引数でも pnp-motion を選べる."""
        # install.sh 経由だと build.sh が submodule を取得しに行くので、選択だけを確かめる
        result = subprocess.run(
            ["bash", "-c", f'source "{FIRMWARE}" && choose_firmware "$1"', "-", args],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout == "pnp-motion"


@attrs.frozen
class MachineHost:
    """Klipper 導入直後のホスト（printer.cfg は KIAUH が置く stub）."""

    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config"

    @property
    def printer_cfg(self) -> Path:
        return self.root / "printer_data" / "config" / "printer.cfg"

    @property
    def serial(self) -> Path:
        return self.root / "serial" / "usb-Klipper_rp2040_E66138935F2E2B2C-if00"

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.root),
            "PCBASM_CONFIG_DIR": str(self.config),
            "SERIAL_BY_ID_DIR": str(self.serial.parent),
        }

    def backups(self) -> list[Path]:
        return sorted(self.printer_cfg.parent.glob("printer.cfg.bak.*"))


@pytest.fixture
def machine_host(tmp_path: Path) -> MachineHost:
    machine = MachineHost(tmp_path)
    machine.printer_cfg.parent.mkdir(parents=True)
    machine.printer_cfg.write_text(
        "[mcu]\nserial: /dev/null\n[printer]\nkinematics: none\n"
    )
    machine.serial.parent.mkdir()
    machine.serial.touch()
    return machine


class TestMachine:
    """`install.sh machine`: 機種のテンプレートから設定を置き、置いた設定は再実行で変えない."""

    def test_places_the_chosen_template(self, machine_host: MachineHost):
        # 機種は名前順に並ぶ（1. kurousagi、2. usaremino）
        result = run(INSTALL, "machine", env=machine_host.env(), stdin="2\n")

        assert result.returncode == 0, result.stderr
        template = TEMPLATES / "usaremino"
        assert (machine_host.config / "machine.toml").read_text() == (
            template / "machine.toml"
        ).read_text()
        assert machine_host.printer_cfg.read_text() == (
            template / "printer.cfg"
        ).read_text().replace(
            "serial: /dev/serial/by-id/<your-mcu-id>", f"serial: {machine_host.serial}"
        )
        assert (
            machine_host.config / "printer.cfg"
        ).readlink() == machine_host.printer_cfg
        assert [path.read_text() for path in machine_host.backups()] == [
            "[mcu]\nserial: /dev/null\n[printer]\nkinematics: none\n"
        ]

    def test_places_the_pnp_template(self, machine_host: MachineHost):
        """部品実装機の雛形 kurousagi は、[pnp] を持ち [solder] を持たない."""
        result = run(INSTALL, "machine", env=machine_host.env(), stdin="1\n")

        assert result.returncode == 0, result.stderr
        machine_toml = (machine_host.config / "machine.toml").read_text()
        assert machine_toml == (TEMPLATES / "kurousagi" / "machine.toml").read_text()
        assert "[pnp]" in machine_toml and "[solder" not in machine_toml
        assert (
            "[printer]\nkinematics: inversed_corexy"
            in machine_host.printer_cfg.read_text()
        )

    def test_rerun_changes_nothing(self, machine_host: MachineHost):
        run(INSTALL, "machine", env=machine_host.env(), stdin="2\n")
        machine_toml = (machine_host.config / "machine.toml").read_text()
        printer_cfg = machine_host.printer_cfg.read_text()

        result = run(INSTALL, "machine", env=machine_host.env())

        assert result.returncode == 0, result.stderr
        assert (machine_host.config / "machine.toml").read_text() == machine_toml
        assert machine_host.printer_cfg.read_text() == printer_cfg
        assert len(machine_host.backups()) == 1

    def test_keeps_a_calibrated_printer_cfg(self, machine_host: MachineHost):
        """SAVE_CONFIG の較正値を持つ printer.cfg は、machine.toml が無くても上書きしない."""
        machine_host.printer_cfg.write_text("[printer]\nkinematics: cartesian\n")

        result = run(INSTALL, "machine", env=machine_host.env(), stdin="1\n")

        assert result.returncode == 0, result.stderr
        assert (
            machine_host.printer_cfg.read_text() == "[printer]\nkinematics: cartesian\n"
        )
        assert (machine_host.config / "machine.toml").read_text() == (
            TEMPLATES / "kurousagi" / "machine.toml"
        ).read_text()
        assert machine_host.backups() == []
