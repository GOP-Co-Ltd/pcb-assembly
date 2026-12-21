"""ノズル先端のクリーニング（上空へ接近 → ロードセルで接触探索 → パージ → 十字往復でこすり → 退避）.

ノズル先端の外周に残ったペーストは固まると最初の吐出量を乱し、塊のまま pad へ落ちる。
クリーニング位置の上空へ接近してから毎回ロードセルで接触位置（既定 10 g）を実測し、
その場で少量パージしてから十字に往復して外周の付着分を拭き取る。

塗布ジョブでこれを呼ぶのは、初回パージを撮って塗布が写らなかったときだけ（詰まりの
疑い）。判断とパージのやり直しは
:func:`~pcbasm.pasting.purge_check.purge_with_cleaning` が持つ。

位置は :class:`~pcbasm.config.solder.NozzleCleanConfig` の ``position`` がマシン座標で持ち、
基板とは無関係なので board 補正を通さない。接近はノズルキャップへの駐機と同じ
:meth:`~pcbasm.hal.XYZStage.travel_to` で、移動 G-code を組む関数は ``M400`` / ``M84`` を含めない。
ジョブの開始時に :func:`resolve_nozzle_clean` が可動域を確かめ、
実行時の接触探索と送信は :func:`clean_nozzle` が行う。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import attrs

from pcbasm.config import MachineConfig
from pcbasm.config.solder import NozzleCleanConfig
from pcbasm.gcode import GCode
from pcbasm.geometry import Path, Point3d
from pcbasm.hal import KlipperClient, Speed, XYZStage
from pcbasm.hal.stage import TRAVEL_Z
from pcbasm.pasting.applicator import PasteApplicator
from pcbasm.pasting.labels import clean_position_label
from pcbasm.pasting.probe import descend_to_force

logger = logging.getLogger(__name__)

# 記録した接触 Z からロードセル接触探索を始める上空クリアランス [mm]
CLEAN_APPROACH_CLEARANCE_MM = 2.0
# 上空クリアランス（2 mm）を含めた探索の最大下降距離 [mm]（クリーナー未装着時の突っ込み防止）
CLEAN_MAX_TRAVEL_MM = 5.0

# クリーニングを行わない理由（WebUI の「未記録」表示と文言を揃える）
_NOT_RECORDED = "ノズルクリーニング: 位置が未記録のためスキップします"


def approach_start_point(position: Point3d) -> Point3d:
    """ロードセル接触探索を始める上空位置を返す（``TRAVEL_Z`` を超えない）."""
    return Point3d(
        position.x,
        position.y,
        min(TRAVEL_Z, position.z + CLEAN_APPROACH_CLEARANCE_MM),
    )


def wipe_points(position: Point3d, clean: NozzleCleanConfig) -> Path:
    """十字往復の点列を返す（マシン座標、全点が接触 Z）.

    中心から X 方向へ ``±stroke`` 往復し、続いて Y 方向へ ``±stroke`` 往復する。これを
    ``passes`` 回繰り返す。各 pass の末尾の中心が次 pass の始点を兼ねるので中心は重複
    しない。始点と終点はどちらも中心なので、退避は XY を動かさずに済む。

    ``stroke`` か ``passes`` が 0 ならこすらない設定なので、中心 1 点だけを返す。
    """
    center = position
    if clean.stroke <= 0 or clean.passes <= 0:
        return Path((center,))

    stroke = clean.stroke
    points = [center]
    for _ in range(clean.passes):
        points += [
            center + Point3d(stroke, 0.0, 0.0),
            center - Point3d(stroke, 0.0, 0.0),
            center,
            center + Point3d(0.0, stroke, 0.0),
            center - Point3d(0.0, stroke, 0.0),
            center,
        ]
    return Path(points)


def wipe_gcode(stage: XYZStage, position: Point3d, clean: NozzleCleanConfig) -> GCode:
    """実測した接触 Z で十字往復する移動コマンドを生成する.

    こすりは ``wipe_speed`` を stage の ``max_velocity`` で clamp した速度で走る。

    Raises:
        ValueError: 接触 Z かこすり経路が可動域外の場合
    """
    wipe_speed = Speed.absolute(min(clean.wipe_speed, stage.max_velocity))
    return stage.to_gcode(wipe_points(position, clean), speed=wipe_speed)


def depart_gcode(stage: XYZStage) -> GCode:
    """こすり後に退避 Z へ戻す移動コマンドを生成する.

    XY は動かさない。塗布シーケンスは「最初の点の上空」までしか上げないので、接触 Z
    のまま次工程へ渡すと基板の上をその高さで走ってしまう。
    """
    return stage.move(z=TRAVEL_Z, speed=stage.travel_speed)


@attrs.frozen
class NozzleCleanPlan:
    """可動域を検証済みのクリーニング計画.

    Attributes:
        position: 記録されたクリーニング位置
        clean: クリーニング動作の設定
        approach: 探索開始点（記録位置の上空）までの接近
    """

    position: Point3d
    clean: NozzleCleanConfig
    approach: GCode


def plan_nozzle_clean(
    stage: XYZStage, position: Point3d, clean: NozzleCleanConfig
) -> NozzleCleanPlan:
    """接近の G-code を組み、記録位置でのこすり・退避の可動域を事前検証する.

    パージや移動より前に可動域を確かめておく。

    Raises:
        ValueError: クリーニングの経由点が可動域外の場合
        KeyError: printer.cfg に limits 用のセクション・キーが無い場合
    """
    try:
        approach = stage.travel_to(approach_start_point(position))
        wipe_gcode(stage, position, clean)
        depart_gcode(stage)
    except ValueError as exc:
        raise ValueError(f"クリーニング位置が可動域外です（{exc}）") from exc
    return NozzleCleanPlan(position, clean, approach)


def resolve_nozzle_clean(
    machine: MachineConfig,
    stage: XYZStage,
    *,
    log: Callable[[str], None] | None = None,
) -> NozzleCleanPlan | None:
    """ジョブの開始時にクリーニング計画を組んで返す（未教示なら ``None``）.

    位置が未教示なら、クリーニングを飛ばすことをログに残す。これは立ち上げ途中の正常な状態で、
    クリーニングは衛生目的の補助工程なので、塗布ジョブ全体を失敗させない。

    教示済みなら可動域を検証し、届かない設定は例外にする。教示ミスがあればそのまま進めず、
    機械を動かす前に気づかせる。実際に掃除するかどうかは、初回パージが写ったかで後から決まる。

    Raises:
        ValueError: クリーニングの経由点が可動域外の場合
    """
    clean = machine.require_solder().nozzle.clean
    if clean.position is None:
        (log or logger.info)(_NOT_RECORDED)
        return None
    return plan_nozzle_clean(stage, clean.position, clean)


def clean_nozzle(
    klipper: KlipperClient,
    stage: XYZStage,
    applicator: PasteApplicator,
    plan: NozzleCleanPlan,
    *,
    checkpoint: Callable[[], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> None:
    """クリーニング位置で接触探索し、パージ・十字往復こすり・退避を行う（ブロッキング）.

    ディスペンサーが有効な状態（``PasteApplicator`` の ``with`` の内側）で呼ぶ。
    リトラクトはしない。引き戻しは呼び出し側の :meth:`PasteApplicator.retract` が担い、
    ここでも引くと塗布シーケンスのプライム量と収支が合わなくなる。

    Args:
        klipper: G-code の送信先
        stage: XYZ ステージ
        applicator: パージに使うディスペンサー（有効化済み）
        plan: :func:`plan_nozzle_clean` で組んだクリーニング計画
        checkpoint: 接触探索の各ステップで呼ぶ中断確認
        log: 実施内容の 1 行通知先（未指定ならロガーへ）
    """
    clean = plan.clean
    klipper.send_gcode(plan.approach + GCode.wait_for_done())
    try:
        contact = descend_to_force(
            klipper,
            stage,
            clean.contact_force_g,
            max_travel_mm=CLEAN_MAX_TRAVEL_MM,
            checkpoint=checkpoint,
        )
        contact_position = Point3d(plan.position.x, plan.position.y, contact.z)
        # パージ前に実測 Z でのこすり・退避経路の可動域を検証する
        wipe = wipe_gcode(stage, contact_position, clean) + depart_gcode(stage)
        if clean.purge_ul > 0:
            applicator.load(clean.purge_ul)
        # こすりと退避を 1 回で送り、接触状態を跨いで送信が分割されないようにする。
        klipper.send_gcode(wipe + GCode.wait_for_done())
    except Exception:
        try:
            klipper.send_gcode(depart_gcode(stage) + GCode.wait_for_done())
        except Exception:
            logger.warning(
                "ノズルクリーニング中断後の退避に失敗しました", exc_info=True
            )
        raise

    message = (
        f"ノズルクリーニング: {clean_position_label(contact_position)}"
        f"（接触 Z={contact.z:.3f} mm / {contact.force_g:.1f} g）"
        f" / パージ {clean.purge_ul:.3f} uL"
        f" / 十字往復 ±{clean.stroke:g} mm × {clean.passes} 回"
    )
    (log or logger.info)(message)
