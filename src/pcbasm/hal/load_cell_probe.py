"""Klipper の [load_cell_probe] の状態読み取りと G-code 生成.

HAL の他クラスと同じく、G-code は生成するだけで送信しない。
"""

from __future__ import annotations

import attrs

from pcbasm.gcode import GCode

from .klipper import KlipperClient

_SECTION = "load_cell_probe"


@attrs.frozen
class LoadCellReading:
    """``[load_cell_probe]`` の 1 回の読み取り結果.

    Attributes:
        calibrated: ロードセルが校正済みか
        force_g: 現在の荷重 [g]（未校正または未取得なら None）
    """

    calibrated: bool
    force_g: float | None


class KlipperLoadCell:
    """Klipper の ``[load_cell_probe]`` から荷重を読み、タール G-code を生成する."""

    def __init__(self, klipper: KlipperClient) -> None:
        self._klipper = klipper

    def is_available(self) -> bool:
        """printer.cfg に ``[load_cell_probe]`` セクションがあるか."""
        return _SECTION in self._klipper.get_config()

    def is_calibrated(self) -> bool:
        """ロードセルが校正済みか.

        Raises:
            RuntimeError: printer.cfg に ``[load_cell_probe]`` セクションが無い場合
        """
        self._require_section()
        return bool(self._klipper.get_status(_SECTION, "is_calibrated"))

    def read(self) -> LoadCellReading:
        """校正状態と現在の荷重 [g] をまとめて読む.

        Raises:
            RuntimeError: printer.cfg に ``[load_cell_probe]`` セクションが無い場合
        """
        self._require_section()
        calibrated = bool(self._klipper.get_status(_SECTION, "is_calibrated"))
        if not calibrated:
            return LoadCellReading(calibrated=False, force_g=None)
        raw = self._klipper.get_status(_SECTION, "force_g")
        return LoadCellReading(
            calibrated=True, force_g=None if raw is None else float(raw)
        )

    def read_force_g(self) -> float | None:
        """現在の荷重 [g] を返す（未校正または値未取得なら None）.

        Raises:
            RuntimeError: printer.cfg に ``[load_cell_probe]`` セクションが無い場合
        """
        return self.read().force_g

    def tare_gcode(self) -> GCode:
        """風袋引き（``LOAD_CELL_TARE``）の G-code を返す."""
        return GCode.load_cell_tare()

    def _require_section(self) -> None:
        if not self.is_available():
            raise RuntimeError(
                "printer.cfgに[load_cell_probe]セクションを追加してください"
            )
