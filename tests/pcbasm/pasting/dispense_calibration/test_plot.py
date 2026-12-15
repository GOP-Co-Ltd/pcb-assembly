"""dispense_calibration.plot（指令量 vs 実塗布量の図）のテスト."""

from pathlib import Path

import pytest

from pcbasm.pasting.dispense_calibration.dots import Weighing, fit_dispense
from pcbasm.pasting.dispense_calibration.plot import render_weighing

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class TestRenderWeighing:
    @pytest.fixture
    def weighing(self) -> Weighing:
        return Weighing(
            large_amount=0.3,
            large_dot_count=15,
            small_amount=0.02,
            small_dot_count=60,
            large_mass_mg=15.0,
            total_mass_mg=20.0,
            density_mg_per_ul=3.78,
            rotations_per_ul=45.0,
            dispense_offset_ul=0.0,
        )

    def test_writes_png_with_fit(self, weighing: Weighing, tmp_path: Path):
        fit, _ = fit_dispense(weighing)
        assert fit is not None
        out = tmp_path / "round.png"

        render_weighing(weighing, fit, "Dispense", out)

        assert out.read_bytes().startswith(PNG_SIGNATURE)

    def test_writes_png_without_fit(self, weighing: Weighing, tmp_path: Path):
        out = tmp_path / "round.png"

        render_weighing(weighing, None, "Dispense", out)

        assert out.read_bytes().startswith(PNG_SIGNATURE)
