"""Systemd unit の観測と再起動の予約.

特権を使うのは `sudo -n <systemctl> restart --no-block <units>` と、apt の同期
`sudo -n <packages_bin>`（`runner` が実行する）の 2 経路だけ。
`systemctl is-active` は非特権で読めるので sudoers に入れない（`sudo systemctl status`
はページャ経由で root シェルを取られる）。
"""

from __future__ import annotations

import os
import signal
import time

from web.selfupdate.settings import UpdateSettings
from web.selfupdate.steps import packages_command, restart_command, run_command

# キー → フル unit 名。sudoers の argv と直結するので、外へ出す値は常にフル unit 名
UNIT_NAMES: dict[str, str] = {
    "api": "pcbasm-api.service",
    "ui": "pcbasm-ui.service",
}

# 同居機の argv は api → ui の 1 通りしか sudoers に無い。順序も契約の一部
CANONICAL_ORDER: tuple[str, ...] = ("api", "ui")

# フル unit 名 → キー（`install.sh render` の対象名）
UNIT_KEYS: dict[str, str] = {name: key for key, name in UNIT_NAMES.items()}

# 表示名（サーバ側で文言を組むため。JS やテンプレートに複製しない）
UNIT_LABELS: dict[str, str] = {
    "pcbasm-api.service": "backend WebAPI",
    "pcbasm-ui.service": "UI frontend",
}


# `systemctl is-active` の答えのうち「更新後に再起動すべき」もの。
# `failed` を必ず含める。起動に失敗したリビジョンを直して更新し直すとき、
# 停止している unit を対象から外すと、修正が永久に適用されない
# （ロールバックが無いので、壊れたリビジョンから抜け出す道はこれしかない）。
# `inactive` / `deactivating` は意図的に止めているので起動しない。
RESTARTABLE_STATES = frozenset({"active", "activating", "reloading", "failed"})

# systemd が unit を止めるときに送るシグナル（`KillSignal` / `FinalKillSignal` の既定）。
# 再起動コマンド自身がこれらのシグナルで終了した場合は、要求どおり再起動が始まった
# 証拠なので失敗として扱わない。`-1`（= `SIGHUP`）は含めない。`run_command` は
# 起動できなかったコマンドを `returncode=-1` で返すので、含めると実行ファイル不在が
# 警告なしで成功扱いになる
STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGKILL})


def active_units(settings: UpdateSettings) -> tuple[str, ...]:
    """このホストで起動中（または復帰させるべき）の pcbasm unit を canonical 順で返す.

    `systemctl is-active` は非特権で読めるので sudoers には入れない。
    """
    running: list[str] = []
    for key in CANONICAL_ORDER:
        unit = UNIT_NAMES[key]
        result = run_command(
            (settings.systemctl_bin, "is-active", unit),
            timeout=settings.systemctl_timeout,
        )
        state = result.output.strip().splitlines()[:1]
        if state and state[0] in RESTARTABLE_STATES:
            running.append(unit)
    return tuple(running)


def _unwrapped(text: str) -> str:
    """折り返しを畳んで空白を 1 個に正規化する.

    実 `sudo -l` は tty が無いと端末幅（既定 80 桁）で単語折り返しし、継続行を 字下げする。許可行は 84〜102
    文字あるので、生のまま substring 照合すると、
    正しく設置した実機でも一致しない。テストのスタブは折り返さないので、この正規化が 無いと、テストは実装の仮定をなぞるだけになる。
    """
    return " ".join(text.replace("\\\n", "\n").split())


def restart_permitted(settings: UpdateSettings, units: tuple[str, ...]) -> str | None:
    """再起動の argv を非対話 sudo で実行できるか下見する（失敗理由を返す）.

    実際に再起動する前に確かめるのは、sudoers 未設置の機体で「git だけ進んで
    再起動できない」状態を作らないため（実行順序 1）。

    Args:
        settings: バイナリのパスを持つ設定
        units: 再起動予定のフル unit 名（canonical 順。空なら再起動しないので許可不要）

    Returns:
        許可されていれば None、そうでなければ理由
    """
    if not units:
        return None
    return _sudo_permitted(
        settings, units, " ".join(restart_command(settings, units)[2:])
    )


def packages_permitted(settings: UpdateSettings, units: tuple[str, ...]) -> str | None:
    """Apt の同期を非対話 sudo で実行できるか下見する（失敗理由を返す）.

    同期スクリプトと許可を足す前の機体で、「git だけ進んで、新しいパッケージが無いまま
    再起動する」状態を作らないため（実行順序 1）。sudoers の `""`（引数なし）が
    `sudo -l` でどう表示されても判定が揺れないよう、スクリプトのパスで照合する。

    Args:
        settings: バイナリのパスを持つ設定
        units: 再起動予定のフル unit 名（空なら systemd で動かしていないので同期しない）

    Returns:
        許可されていれば None、そうでなければ理由
    """
    if not units:
        return None
    return _sudo_permitted(settings, units, packages_command(settings)[2])


def _sudo_permitted(
    settings: UpdateSettings, units: tuple[str, ...], permitted: str
) -> str | None:
    """`sudo -n -l` の一覧に `permitted` が載っているか（失敗理由を返す）.

    折り返し対策を二重にかけるのは、どちらの対策も単独では不十分なため。
    `COLUMNS` は sudo が tty を持たないときだけ参照する env フォールバックなので、
    本番（unit から起動された非対話プロセス）では有効だが、tty のある手元実行では
    実端末幅で折り返される。その折り返しを畳むのが `_unwrapped` の役目で、こちらは
    sudo の折り返し方に依存しない。片方だけでは、正しく設置した機体でも照合に
    失敗し、誤って「許可されていません」と返す経路が残る。

    Args:
        settings: バイナリのパスを持つ設定
        units: 再起動予定のフル unit 名（設置し直すコマンドの案内に使う）
        permitted: 一覧に載っているべきコマンド（`sudo -n` の後ろ）

    Returns:
        許可されていれば None、そうでなければ理由
    """
    listing = run_command(
        (settings.sudo_bin, "-n", "-l"),
        env=os.environ | {"COLUMNS": "1000"},
        timeout=settings.systemctl_timeout,
    )
    hint = (
        f"ssh して '{install_command(units)}' を実行してください"
        "（現在の許可は sudo -n -l で確認できます）。"
    )
    if not listing.ok:
        return f"非対話 sudo の許可を確認できませんでした。{hint}"
    if _unwrapped(permitted) not in _unwrapped(listing.output):
        return f"'{permitted}' が sudoers で許可されていません。{hint}"
    return None


def schedule_restart(settings: UpdateSettings, units: tuple[str, ...]) -> str | None:
    """少し待ってから再起動を 1 回だけ要求する（失敗理由を返す）.

    リクエストスレッドからは呼ばない。呼び出し元は既に 202 を返し終えた
    バックグラウンドの更新スレッド（daemon）。そこで待つ間に応答がフラッシュされ、
    クライアントが 1 回ポーリングして `restarting` を観測できる（生存性のためではない）。

    `--no-block` は job を enqueue した時点で exit するので、要求した側が直後に
    SIGTERM で終了しても restart は PID 1 側で最後まで進む。逆に sudo に拒否された
    場合は自プロセスが終了しないので、その事実を呼び出し元へ返して report に残せる。

    Args:
        settings: バイナリのパスと遅延を持つ設定
        units: 再起動するフル unit 名（空なら何もしない）

    Returns:
        要求できたら None、拒否・タイムアウトなら理由
    """
    if not units:
        return None
    time.sleep(settings.restart_delay)
    result = run_command(
        restart_command(settings, units), timeout=settings.systemctl_timeout
    )
    if result.timed_out:
        return "再起動コマンドが応答しませんでした。"
    if -result.returncode in STOP_SIGNALS:
        # 要求した restart が先に自分の cgroup を止めた。`--no-block` は job を
        # enqueue した時点で exit するが、その job が `pcbasm-api.service` を停止する
        # ほうが先になることがある。その場合 sudo / systemctl が SIGTERM を受けて
        # 終了コードが -15 になる。これを失敗として report に残すと、再起動後の画面に
        # 「再起動コマンドが失敗しました（終了コード -15）」という誤ったエラーが
        # 出る（実際には再起動は成功している）。
        #
        # 負の終了コードをすべて成功扱いにしてはいけない。`run_command` は起動でき
        # なかったコマンドも `returncode=-1` で返す（`steps.run_command`）。その
        # -1 は `-SIGHUP` と同値なので、systemd が実際に使う 2 つだけに絞る。
        return None
    if not result.ok:
        return (
            f"再起動コマンドが失敗しました（終了コード {result.returncode}）: "
            f"{result.output.strip()}"
        )
    return None


def stale_units(settings: UpdateSettings, units: tuple[str, ...]) -> tuple[str, ...]:
    """設置済み unit ファイルが現在の `install.sh render` の出力と食い違うものを返す.

    `install.sh render` の出力が変わった更新を取り込んでも、`/etc/systemd/system` の unit は古いままになる。
    読み取りだけを行い、自動 install はしない（root 権限を増やさない）。
    判定できない場合は「食い違い無し」として扱う。

    Args:
        settings: リポジトリの場所を持つ設定
        units: 調べるフル unit 名

    Returns:
        再 install が要る unit 名
    """
    script = settings.repo_root / "install.sh"
    if not script.is_file():
        return ()
    stale: list[str] = []
    for unit in units:
        target = UNIT_KEYS.get(unit)
        installed = settings.unit_dir / unit
        if target is None or not installed.is_file():
            continue
        # スクリプトを直接 argv で起動する（他の全経路と同じく、`bash -c` の文字列
        # 組み立て、つまり実質的なシェル経由の実行を避ける）。`render` は systemd に
        # 触らない読み取り専用のサブコマンド
        rendered = run_command(
            (str(script), "render", target),
            cwd=settings.repo_root,
            timeout=settings.systemctl_timeout,
        )
        if not rendered.ok:
            continue
        try:
            current = installed.read_text(encoding="utf-8")
        except OSError:
            continue
        if current.strip() != rendered.output.strip():
            stale.append(unit)
    return tuple(stale)


def install_command(units: tuple[str, ...]) -> str:
    """`units` の unit と sudoers を設置し直すコマンド."""
    target = "all" if len(units) == len(UNIT_NAMES) else UNIT_KEYS[units[0]]
    return f"./install.sh services {target}"


def stale_unit_warning(units: tuple[str, ...]) -> str:
    """Unit 定義が古い旨の警告文（表示文字列はサーバが組む）."""
    return (
        f"systemd の unit 定義が現在のソースと食い違っています（{' '.join(units)}）。"
        f"ssh して '{install_command(units)}' を実行し直してください"
        "（更新自体は完了しています）。"
    )


def unit_summary(units: tuple[str, ...]) -> str:
    """再起動対象を「表示名（フル unit 名）」の 1 語にする（表示文言はサーバが組む）."""
    labels = "・".join(UNIT_LABELS.get(unit, unit) for unit in units)
    return f"{labels}（{' '.join(units)}）"


def _screen_drop_warning(units: tuple[str, ...]) -> str:
    """画面を配信している unit も再起動するときの但し書き（含まなければ空）."""
    if UNIT_NAMES["ui"] not in units:
        return ""
    return "この画面を配信しているサービスも含まれるため、一時的に接続が切れます。"


def restart_notice(units: tuple[str, ...]) -> str:
    """再起動範囲を利用者向けの 1 文にする（表示文言はサーバが組む）."""
    if not units:
        return (
            "pcbasm のサービスが systemd で動いていないため、更新後の再起動は行いません"
            "（手元で起動している場合は自分で起動し直してください）。"
        )
    return (
        f"更新後に {unit_summary(units)}を再起動します。{_screen_drop_warning(units)}"
    )


def restart_scheduled_notice(units: tuple[str, ...]) -> str:
    """再起動を予約したことを伝える 1 文（更新を伴わない再起動で使う）."""
    if not units:
        return (
            "pcbasm のサービスが systemd で動いていないため、"
            "WebUI の再起動は行いません。"
        )
    return f"{unit_summary(units)}を再起動します。{_screen_drop_warning(units)}"
