"""ノズル保守位置（キャップ / クリーニング）の記録 API.

記録はどちらも「全軸ホーミング済みの現在の XY で、ロードセルの荷重を監視しながら段階下降し、 目標荷重に達した Z
を計測・保存して元の高さへ戻す」手順で行う。

クリーニングのテスト実行はジョブ nozzle_clean_test が行う。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from pcbasm.geometry import Point3d
from pcbasm.hal import XYZStage
from pcbasm.machine.devices import Devices
from pcbasm.pasting.probe import descend_to_force
from web.api.deps import ControlDep, DevicesDep, LockDep, MachineConfigDep
from web.api.errors import hal_errors_to_502
from web.api.lock import MachineLock
from web.api.machine_config import MachineConfigFile
from web.api.routers.session import nozzle_cap_payload, nozzle_clean_payload
from web.contract.models import NozzlePositionInfo

# ロードセルの段階下降（粗探索 → 精密探索）を含むため長めに取る
RECORD_TIMEOUT = 60.0

router = APIRouter(prefix="/api/pasting/nozzle")


def _record_force_position(
    lock: MachineLock,
    devices: Devices,
    machine_config: MachineConfigFile,
    *,
    owner: str,
    prefix: str,
    target_force_g: float,
) -> Point3d:
    """全軸ホーミングを検査し、現在の XY で ``target_force_g`` に達する Z を計測して保存する.

    M84 後の座標は stale なので、未ホーミングのまま記録すると誤った位置が残る。
    計測後は安全のため開始時の Z へ戻す（:func:`descend_to_force` の ``return_to_start``）。

    Raises:
        HTTPException: 未ホーミング、ロードセル未校正・不在、目標荷重未達の場合（400）
    """
    with lock.hold(owner):
        with hal_errors_to_502():
            klipper = devices.klipper(RECORD_TIMEOUT)
            stage = XYZStage(klipper)
            if not stage.is_homed():
                raise HTTPException(
                    status_code=400, detail="全軸ホーミング後に記録してください"
                )
            start = stage.get_position()
            try:
                result = descend_to_force(
                    klipper, stage, target_force_g, return_to_start=True
                )
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        saved = Point3d(round(start.x, 3), round(start.y, 3), round(result.z, 3))
        machine_config.write({f"{prefix}.position": [saved.x, saved.y, saved.z]})
    return saved


@router.post("/cap/record")
def record_nozzle_cap(
    lock: LockDep,
    devices: DevicesDep,
    machine_config: MachineConfigDep,
    _control: ControlDep,
) -> NozzlePositionInfo:
    """現在の XY で設定押し込み荷重に達する Z を計測し、ノズルキャップ位置として記録する."""
    target_force_g = machine_config.machine().require_solder().nozzle.cap.press_force_g
    saved = _record_force_position(
        lock,
        devices,
        machine_config,
        owner="nozzle-cap-record",
        prefix="solder.nozzle.cap",
        target_force_g=target_force_g,
    )
    return nozzle_cap_payload(saved)


@router.post("/clean/record")
def record_nozzle_clean(
    lock: LockDep,
    devices: DevicesDep,
    machine_config: MachineConfigDep,
    _control: ControlDep,
) -> NozzlePositionInfo:
    """現在の XY で設定接触荷重に達する Z を計測し、ノズルクリーニング位置として記録する."""
    target_force_g = (
        machine_config.machine().require_solder().nozzle.clean.contact_force_g
    )
    saved = _record_force_position(
        lock,
        devices,
        machine_config,
        owner="nozzle-clean-record",
        prefix="solder.nozzle.clean",
        target_force_g=target_force_g,
    )
    return nozzle_clean_payload(saved)
