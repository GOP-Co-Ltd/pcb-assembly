"""`pcbasm.machine.commands` の仕様テスト."""

from __future__ import annotations

import pytest

from pcbasm.config import load_machine
from pcbasm.hal import KlipperLoadCell, XYZStage
from pcbasm.hal.fake import FAKE_PRINTER_CONFIG, FakeKlipper
from pcbasm.machine.commands import Tare, to_gcode
from tests.support.paths import MINIMAL_MACHINE_TOML


class TestTareCommandOnKlipper:
    """Klipper 機体での Tare コマンドの G-code 生成."""

    def test_generates_load_cell_tare_when_load_cell_probe_exists(self):
        klipper = FakeKlipper()
        commands = to_gcode(
            Tare(),
            XYZStage(klipper),
            lambda: load_machine(MINIMAL_MACHINE_TOML),
            load_cell=KlipperLoadCell(klipper),
        )

        assert commands.to_list() == ["LOAD_CELL_TARE", "M400"]

    def test_raises_without_load_cell_probe(self):
        config = {
            section: values
            for section, values in FAKE_PRINTER_CONFIG.items()
            if section != "load_cell_probe"
        }
        klipper = FakeKlipper(config)

        with pytest.raises(ValueError, match="タール"):
            to_gcode(
                Tare(),
                XYZStage(klipper),
                lambda: load_machine(MINIMAL_MACHINE_TOML),
                load_cell=KlipperLoadCell(klipper),
            )
