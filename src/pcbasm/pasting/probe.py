"""ロードセル（``[load_cell_probe]``）による接触 Z 計測（PROBE と荷重監視の段階下降）."""

from __future__ import annotations

import logging
from collections.abc import Callable

import attrs

from pcbasm.gcode import GCode
from pcbasm.hal import KlipperClient, KlipperLoadCell, Speed, XYZStage
from pcbasm.validators import is_finite_number

_logger = logging.getLogger(__name__)

# 荷重監視の段階下降の既定パラメータ
FORCE_PROBE_COARSE_STEP_MM = 0.2
FORCE_PROBE_FINE_STEP_MM = 0.05
FORCE_PROBE_SPEED_MM_S = 2.0
FORCE_PROBE_SETTLE_SEC = 0.5
FORCE_PROBE_MAX_TRAVEL_MM = 10.0


@attrs.frozen
class ForceDescentResult:
    """ロードセルの荷重監視による段階下降の結果.

    Attributes:
        z: 目標荷重に到達した Z 座標 [mm]
        force_g: 到達時点で観測した荷重 [g]
    """

    z: float
    force_g: float


class ProbeExecutor:
    """PROBE コマンドを実行し、接触 Z 座標を取得するクラス.

    Klipper の [load_cell_probe] セクションを利用する。 PROBE 実行後、接触点から lift_height
    分だけ Z 軸を持ち上げる。
    """

    def __init__(
        self,
        klipper: KlipperClient,
        stage: XYZStage,
        *,
        lift_height: float = 1.0,
        settle_sec: float,
    ) -> None:
        """ProbeExecutor を初期化する.

        Args:
            klipper: Klipper クライアント
            stage: XYZ ステージ
            lift_height: PROBE 実行後に接触点から持ち上げる高さ [mm]
            settle_sec: PROBE 実行後の待ち [sec]（``machine.settle.probe_sec``）

        Raises:
            RuntimeError: printer.cfg に [load_cell_probe] セクションがない場合
        """
        if not KlipperLoadCell(klipper).is_available():
            raise RuntimeError(
                "printer.cfgに[load_cell_probe]セクションを追加してください"
            )
        self._klipper = klipper
        self._stage = stage
        self._lift_height = lift_height
        self._settle_sec = settle_sec

    def probe(self) -> float:
        """PROBE を実行し、接触した Z 座標を返す.

        PROBE 実行後、接触点から lift_height 分だけ Z 軸を持ち上げる。

        Returns:
            接触した Z 座標 (mm)
        """
        self._klipper.send_gcode(
            GCode("PROBE") + GCode.wait(self._settle_sec) + GCode.wait_for_done()
        )
        z = float(self._klipper.get_status("probe", "last_z_result"))
        self._klipper.send_gcode(
            self._stage.move(z=z + self._lift_height) + GCode.wait_for_done()
        )
        return z


def _validate_force_descent_params(
    *,
    target_force_g: float,
    max_travel_mm: float,
    coarse_step_mm: float,
    fine_step_mm: float,
    speed_mm_s: float,
    settle_sec: float,
) -> None:
    for name, value in (
        ("target_force_g", target_force_g),
        ("max_travel_mm", max_travel_mm),
        ("coarse_step_mm", coarse_step_mm),
        ("fine_step_mm", fine_step_mm),
        ("speed_mm_s", speed_mm_s),
    ):
        if not is_finite_number(value) or value <= 0.0:
            raise ValueError(f"{name}は正の有限値である必要があります: {value!r}")
    if fine_step_mm > coarse_step_mm:
        raise ValueError(
            f"fine_step_mmはcoarse_step_mm以下である必要があります: "
            f"{fine_step_mm!r} > {coarse_step_mm!r}"
        )
    if not is_finite_number(settle_sec) or settle_sec < 0.0:
        raise ValueError(
            f"settle_secは0以上の有限値である必要があります: {settle_sec!r}"
        )


def _read_calibrated_force(load_cell: KlipperLoadCell) -> float:
    reading = load_cell.read()
    if not reading.calibrated:
        raise RuntimeError(
            "ロードセルが未校正です。Mainsail コンソールで LOAD_CELL_CALIBRATE を実行してください"
        )
    if reading.force_g is None:
        raise RuntimeError("ロードセルの荷重を読み取れません")
    return reading.force_g


def _retreat_to_z(klipper: KlipperClient, stage: XYZStage, target_z: float) -> None:
    """異常・中断時に押し込み状態から元の高さへ戻す（失敗はログのみで元の例外を優先）."""
    try:
        if stage.get_position().z == target_z:
            return
        klipper.send_gcode(
            stage.move(z=target_z, speed=stage.travel_speed) + GCode.wait_for_done()
        )
    except Exception:
        _logger.warning(
            "荷重探索後の退避（Z=%.3f）に失敗しました", target_z, exc_info=True
        )


def _step_down_until_force(
    klipper: KlipperClient,
    stage: XYZStage,
    load_cell: KlipperLoadCell,
    *,
    start_z: float,
    min_z: float,
    step_mm: float,
    target_force_g: float,
    speed: Speed,
    settle_sec: float,
    checkpoint: Callable[[], None] | None,
) -> tuple[float, float, float, bool]:
    """``start_z`` から ``min_z`` へ向かい ``step_mm`` 刻みで下降する.

    Returns:
        (直前の Z, 到達した Z, 到達時点の荷重 [g], 目標荷重に達したか)
    """
    previous_z = start_z
    current_z = start_z
    force = _read_calibrated_force(load_cell)
    if force >= target_force_g:
        return previous_z, current_z, force, True

    while current_z > min_z:
        if checkpoint is not None:
            checkpoint()
        # round は min_z で下限を切る内側に置き、小数第 5 位以下を持つ実機座標でも
        # 可動域下限割れ・進捗停止（無限ループ）を起こさない
        next_z = max(min_z, round(current_z - step_mm, 4))
        if next_z >= current_z:
            next_z = min_z
            if next_z >= current_z:
                break
        klipper.send_gcode(
            stage.move_settled(z=next_z, settle_sec=settle_sec, speed=speed)
        )
        previous_z = current_z
        current_z = next_z
        force = _read_calibrated_force(load_cell)
        if force >= target_force_g:
            return previous_z, current_z, force, True
    return previous_z, current_z, force, False


def descend_to_force(
    klipper: KlipperClient,
    stage: XYZStage,
    target_force_g: float,
    *,
    max_travel_mm: float = FORCE_PROBE_MAX_TRAVEL_MM,
    coarse_step_mm: float = FORCE_PROBE_COARSE_STEP_MM,
    fine_step_mm: float = FORCE_PROBE_FINE_STEP_MM,
    speed_mm_s: float = FORCE_PROBE_SPEED_MM_S,
    settle_sec: float = FORCE_PROBE_SETTLE_SEC,
    return_to_start: bool = False,
    checkpoint: Callable[[], None] | None = None,
) -> ForceDescentResult:
    """``LOAD_CELL_TARE`` 後に ``force_g`` を監視しながら Z を段階下降し、目標荷重の Z を探す.

    柔らかいシリコンキャップやクリーナーでも ``PROBE`` の tap 解析エラー（bad tap）を
    起こさず、指定グラムの実押し込み位置を確実に得るために使う。
    粗探索（``coarse_step_mm``）で目標荷重を検知したら 1 ステップ戻し、
    精密探索（``fine_step_mm``）で追い込む。

    目標荷重未達・中断（``checkpoint`` 例外）・途中エラーのいずれでも、下降済みであれば
    安全のため開始 Z へ戻してから例外を送出する。``return_to_start=True`` を指定すると、
    計測成功後も開始 Z へ戻してから結果を返す（位置記録用）。

    Raises:
        ValueError: パラメータが範囲外の場合
        RuntimeError: ``[load_cell_probe]`` が無い、未校正・読取不可、または目標荷重に達しない場合
    """
    _validate_force_descent_params(
        target_force_g=target_force_g,
        max_travel_mm=max_travel_mm,
        coarse_step_mm=coarse_step_mm,
        fine_step_mm=fine_step_mm,
        speed_mm_s=speed_mm_s,
        settle_sec=settle_sec,
    )
    load_cell = KlipperLoadCell(klipper)
    _read_calibrated_force(load_cell)

    start_z = stage.get_position().z
    min_z = max(stage.limits.z.min, start_z - max_travel_mm)
    probe_speed = Speed.absolute(min(speed_mm_s, stage.max_velocity))

    # 絶対座標で風袋引きし、タール後の値が反映されるまで待つ
    klipper.send_gcode(
        GCode("G90")
        + load_cell.tare_gcode()
        + GCode.wait(settle_sec)
        + GCode.wait_for_done()
    )

    try:
        previous_z, current_z, force, reached = _step_down_until_force(
            klipper,
            stage,
            load_cell,
            start_z=start_z,
            min_z=min_z,
            step_mm=coarse_step_mm,
            target_force_g=target_force_g,
            speed=probe_speed,
            settle_sec=settle_sec,
            checkpoint=checkpoint,
        )
        if not reached:
            raise RuntimeError(
                f"目標荷重 {target_force_g:g} g に達しませんでした"
                f"（Z={current_z:.3f} mm で {force:.1f} g）"
            )

        if fine_step_mm < coarse_step_mm and previous_z > current_z:
            # 精密探索は粗探索ヒット位置から最大 1 粗ステップ下までにとどめ、長時間の過剰下降を防ぐ
            fine_min_z = max(min_z, current_z - coarse_step_mm)
            klipper.send_gcode(
                stage.move_settled(
                    z=previous_z, settle_sec=settle_sec, speed=probe_speed
                )
            )
            _, fine_z, fine_force, fine_reached = _step_down_until_force(
                klipper,
                stage,
                load_cell,
                start_z=previous_z,
                min_z=fine_min_z,
                step_mm=fine_step_mm,
                target_force_g=target_force_g,
                speed=probe_speed,
                settle_sec=settle_sec,
                checkpoint=checkpoint,
            )
            if not fine_reached:
                raise RuntimeError(
                    f"目標荷重 {target_force_g:g} g に達しませんでした"
                    f"（Z={fine_z:.3f} mm で {fine_force:.1f} g）"
                )
            result = ForceDescentResult(z=fine_z, force_g=fine_force)
        else:
            result = ForceDescentResult(z=current_z, force_g=force)
    except Exception:
        _retreat_to_z(klipper, stage, start_z)
        raise

    if return_to_start:
        klipper.send_gcode(
            stage.move(z=start_z, speed=stage.travel_speed) + GCode.wait_for_done()
        )
    return result
