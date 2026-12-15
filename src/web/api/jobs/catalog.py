"""ジョブの一覧（機体の機能に応じたジョブを登録したカタログ）."""

from collections.abc import Collection
from pathlib import Path

from pcbasm.config import Capability
from web.api.jobs.align import (
    board_tour,
    camera_calibration,
    orthogonality_test,
    reference_point_setup,
)
from web.api.jobs.kicad import (
    extract_pcb,
    generate_grid_pcb,
    generate_rect_pcb,
    make_fill_coverage_pcb,
)
from web.api.jobs.machine import machine_check
from web.api.jobs.pasting import (
    PasteStores,
    dispense_calibration,
    dispense_characterization,
    height_plane,
    loading,
    nozzle_clean_test,
    paste_dataset_finalize,
    paste_solder,
    paste_volume_calibration,
    paste_volume_refit,
    toolhead_offset,
)
from web.api.jobs.pnp import (
    gamepad_control,
    gamepad_motion,
    load_cell_calibrate,
    servo_setup,
)
from web.api.jobs.runtime.catalog import JobCatalog


def default_catalog(
    capabilities: Collection[Capability],
    stores: PasteStores,
    machine_check_file: Path,
    *,
    motion_stage: bool = False,
) -> JobCatalog:
    """機体の機能に応じたジョブを登録したカタログを返す（これがジョブの一覧）.

    位置合わせ・カメラ・基板生成・装置診断はどの機体にも登録し、塗布のジョブは solder 機能の機体にだけ、部品実装のジョブは pnp 機能の機体にだけ登録する。
    コントローラ操作は部品実装機に 1 つだけ登録する。XYZ を新ファームで動かす機体は XYZ とピンセット（gamepad_motion）、
    それ以外はピンセットだけ（gamepad_control）。ロードセルの校正は、XYZ を新ファームで動かす部品実装機にだけ登録する
    （ロードセルは新ファームの MCU につなぐ。ロードセルの無い機体では、校正のジョブは理由を出して失敗する）。

    Args:
        capabilities: 機体の機能
        stores: 塗布のジョブが読み書きする永続データ
        machine_check_file: 装置診断の直近の結果の置き場所
        motion_stage: XYZ を新ファームのステージ（[pnp.motion]）で動かす機体か
    """
    catalog = JobCatalog()
    if "solder" in capabilities:
        paste_solder.register(catalog, stores)
        loading.register(catalog)
        height_plane.register(catalog)
        toolhead_offset.register(catalog)
        nozzle_clean_test.register(catalog)
        dispense_calibration.register(catalog)
        dispense_characterization.register(catalog)
        paste_volume_calibration.register(catalog, stores)
        paste_volume_refit.register(catalog, stores)
        paste_dataset_finalize.register(catalog, stores)
    if "pnp" in capabilities:
        servo_setup.register(catalog)
        if motion_stage:
            gamepad_motion.register(catalog)
            load_cell_calibrate.register(catalog)
        else:
            gamepad_control.register(catalog)
    reference_point_setup.register(catalog)
    camera_calibration.register(catalog)
    board_tour.register(catalog)
    orthogonality_test.register(catalog)
    extract_pcb.register(catalog)
    generate_grid_pcb.register(catalog)
    generate_rect_pcb.register(catalog)
    make_fill_coverage_pcb.register(catalog)
    machine_check.register(catalog, machine_check_file)
    return catalog
