"""`pcbasm.machine.labels` の仕様テスト."""

from __future__ import annotations

from pcbasm.geometry import Point3d
from pcbasm.machine.labels import load_label, position_label


class TestPositionLabel:
    def test_formats_xyz_to_three_decimals(self):
        assert position_label(Point3d(1.5, 2.25, -3.0)) == "X1.500 Y2.250 Z-3.000"


class TestLoadLabel:
    """Klipper ロードセルの荷重表示文字列."""

    def test_formats_calibrated_force(self):
        assert load_label(12.34, calibrated=True) == "荷重 12.3 g"

    def test_avoids_negative_zero(self):
        assert load_label(-0.04, calibrated=True) == "荷重 0.0 g"

    def test_uncalibrated_shows_notice(self):
        assert load_label(None, calibrated=False) == "ロードセル: 未校正"

    def test_missing_reading_shows_unavailable(self):
        assert load_label(None, calibrated=True) == "ロードセル: 読取不可"
