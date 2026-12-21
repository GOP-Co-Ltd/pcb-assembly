"""`pcbasm.hal.load_cell_probe` と `FakeKlipper` のロードセル模擬の契約."""

from __future__ import annotations

import pytest

from pcbasm.gcode import GCode
from pcbasm.hal import KlipperLoadCell, XYZStage
from pcbasm.hal.fake import FAKE_PRINTER_CONFIG, FakeKlipper


class TestKlipperLoadCell:
    """Klipper の [load_cell_probe] の読み取りとタール G-code 生成."""

    def test_is_available_when_section_exists(self):
        klipper = FakeKlipper()
        load_cell = KlipperLoadCell(klipper)

        assert load_cell.is_available() is True

    def test_is_not_available_without_section(self):
        config = {
            section: values
            for section, values in FAKE_PRINTER_CONFIG.items()
            if section != "load_cell_probe"
        }
        load_cell = KlipperLoadCell(FakeKlipper(config))

        assert load_cell.is_available() is False
        with pytest.raises(RuntimeError, match=r"\[load_cell_probe\]"):
            load_cell.read_force_g()

    def test_reads_force_g_when_calibrated(self):
        klipper = FakeKlipper()
        klipper.set_status("load_cell_probe", "force_g", 12.5)
        load_cell = KlipperLoadCell(klipper)

        reading = load_cell.read()
        assert reading.calibrated is True
        assert reading.force_g == 12.5
        assert load_cell.is_calibrated() is True
        assert load_cell.read_force_g() == 12.5

    def test_returns_none_when_uncalibrated(self):
        klipper = FakeKlipper()
        klipper.set_status("load_cell_probe", "is_calibrated", False)
        klipper.set_status("load_cell_probe", "force_g", None)
        load_cell = KlipperLoadCell(klipper)

        reading = load_cell.read()
        assert reading.calibrated is False
        assert reading.force_g is None
        assert load_cell.is_calibrated() is False
        assert load_cell.read_force_g() is None

    def test_tare_gcode_generates_load_cell_tare(self):
        load_cell = KlipperLoadCell(FakeKlipper())

        assert load_cell.tare_gcode() == GCode("LOAD_CELL_TARE")


class TestFakeKlipperLoadCellSurface:
    """FakeKlipper の仮想接触面と LOAD_CELL_TARE の振る舞い."""

    def test_force_increases_linearly_below_surface_z(self):
        klipper = FakeKlipper()
        klipper.set_load_cell_surface(z=-3.0, stiffness_g_per_mm=100.0)
        stage = XYZStage(klipper)
        load_cell = KlipperLoadCell(klipper)

        klipper.send_gcode(stage.move(z=-2.5))
        assert load_cell.read_force_g() == pytest.approx(0.0)

        klipper.send_gcode(stage.move(z=-3.1))
        assert load_cell.read_force_g() == pytest.approx(10.0)

        klipper.send_gcode(stage.move(z=-3.5))
        assert load_cell.read_force_g() == pytest.approx(50.0)

    def test_load_cell_tare_zeroes_current_force(self):
        klipper = FakeKlipper()
        klipper.set_status("load_cell_probe", "force_g", 15.0)
        load_cell = KlipperLoadCell(klipper)

        klipper.send_gcode(load_cell.tare_gcode())

        assert load_cell.read_force_g() == pytest.approx(0.0)
