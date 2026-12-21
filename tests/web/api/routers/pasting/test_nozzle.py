"""`web.api.routers.pasting.nozzle` の仕様テスト.

契約:

- `POST /api/pasting/nozzle/cap/record`
  - 200: 現在の XY で `solder.nozzle.cap.press_force_g` までロードセルで段階下降して Z を計測し、
    元の Z へ戻してから 3 桁丸めで machine.toml に永続化し `{"x","y","z","label"}` を返す
  - 400: 全軸ホーミング済みでない / ロードセル未校正 / 目標荷重未達
  - 409: machine_lock 取得失敗（detail に owner）
  - 502: Moonraker 不達（テスト用 config の port 7126 への実接続で検証、モック不使用）
- `POST /api/pasting/nozzle/clean/record`
  - 200: 現在の XY で `solder.nozzle.clean.contact_force_g` までロードセルで段階下降して接触 Z を計測し、
    元の Z へ戻してから 3 桁丸めで machine.toml に永続化し `{"x","y","z","label"}` を返す

実機系（記録の永続化・relax 後の 400）は受け入れ試験（docs/acceptance.md の A2）で確かめる。
"""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from pcbasm.hal.fake import FakeKlipper
from web.api.backend import Backend
from web.api.machine_config import MachineConfigFile


@pytest.fixture
def homed_at(mount_klipper: Callable[[FakeKlipper], None]) -> FakeKlipper:
    """全軸ホーミング済みで (10.0, 20.0, -2.5) におり、Z=-3.0 から 100 g/mm の接触面を持つ fake 機体."""
    klipper = FakeKlipper()
    klipper.set_status("toolhead", "homed_axes", "xyz")
    klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.5, 0.0])
    klipper.set_load_cell_surface(z=-3.0, stiffness_g_per_mm=100.0)
    mount_klipper(klipper)
    return klipper


class TestRecordNozzleCap:
    """ノズルキャップ位置の荷重ベース自動計測・記録エンドポイント."""

    def test_probes_press_force_saves_z_and_returns_to_start_z(
        self, client: TestClient, homed_at: FakeKlipper
    ):
        # 既定 press_force_g = 50.0 g → Z = -3.0 - 0.5 = -3.500 mm
        response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 200
        assert response.json() == {
            "x": 10.0,
            "y": 20.0,
            "z": -3.5,
            "label": "X10.000 Y20.000 Z-3.500",
        }
        # 計測後は安全のため元の開始高さ（-2.5）へ戻る
        assert homed_at.get_status("gcode_move", "gcode_position")[2] == pytest.approx(
            -2.5
        )

    def test_uses_configured_press_force_g(
        self,
        client: TestClient,
        homed_at: FakeKlipper,
        machine_config: MachineConfigFile,
    ):
        machine_config.write({"solder.nozzle.cap.press_force_g": 20.0})

        # 20.0 g → Z = -3.0 - 0.2 = -3.200 mm
        response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 200
        assert response.json()["z"] == pytest.approx(-3.2)

    def test_uncalibrated_load_cell_returns_400(
        self, client: TestClient, homed_at: FakeKlipper
    ):
        homed_at.set_status("load_cell_probe", "is_calibrated", False)
        homed_at.set_status("load_cell_probe", "force_g", None)

        response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 400
        assert "未校正" in response.json()["detail"]

    def test_unreached_target_force_returns_400(
        self, client: TestClient, mount_klipper: Callable[[FakeKlipper], None]
    ):
        klipper = FakeKlipper()
        klipper.set_status("toolhead", "homed_axes", "xyz")
        klipper.set_status("gcode_move", "gcode_position", [10.0, 20.0, -2.5, 0.0])
        mount_klipper(klipper)

        response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 400
        assert "目標荷重" in response.json()["detail"]

    @pytest.mark.usefixtures("unreachable_klipper")
    def test_unreachable_moonraker_returns_502(self, client: TestClient):
        """Klipper 不達（port 7126）では書き込み前に 502 で終わる."""
        response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 502

    def test_busy_returns_409_with_owner_in_detail(
        self, client: TestClient, backend: Backend
    ):
        with backend.lock.hold("pytest-job"):
            response = client.post("/api/pasting/nozzle/cap/record")

        assert response.status_code == 409
        assert "pytest-job" in response.text


class TestRecordNozzleClean:
    """ノズルクリーニング位置の荷重ベース自動計測・記録エンドポイント."""

    def test_probes_contact_force_saves_z_and_returns_to_start_z(
        self, client: TestClient, homed_at: FakeKlipper
    ):
        # 既定 contact_force_g = 10.0 g → Z = -3.0 - 0.1 = -3.100 mm
        response = client.post("/api/pasting/nozzle/clean/record")

        assert response.status_code == 200
        assert response.json() == {
            "x": 10.0,
            "y": 20.0,
            "z": -3.1,
            "label": "(10.00, 20.00, -3.10) mm",
        }
        assert homed_at.get_status("gcode_move", "gcode_position")[2] == pytest.approx(
            -2.5
        )

    @pytest.mark.usefixtures("unreachable_klipper")
    def test_unreachable_moonraker_returns_502(self, client: TestClient):
        response = client.post("/api/pasting/nozzle/clean/record")

        assert response.status_code == 502

    def test_busy_returns_409_with_owner_in_detail(
        self, client: TestClient, backend: Backend
    ):
        with backend.lock.hold("pytest-job"):
            response = client.post("/api/pasting/nozzle/clean/record")

        assert response.status_code == 409
        assert "pytest-job" in response.text
