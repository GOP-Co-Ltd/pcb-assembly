"""吐出量の校正ジョブのパラメータ（既定値の唯一の出典）."""

from collections.abc import Mapping
from typing import Any, Self

import attrs

from pcbasm.pasting.dispense_calibration.layout import DotGrid

# 点格子の描画領域マージン（銅板端から全周）[mm]
LAYOUT_MARGIN_MM = 5.0

_INT_FIELDS = frozenset({"large_dot_count", "small_dot_count"})


@attrs.frozen
class DispenseCalibrationParams:
    """吐出量の校正ジョブの入力パラメータ.

    大小 2 種の点を銅板に打ち、累計 2 回の計量から ``rotations_per_ul`` と
    ``dispense_offset_ul`` を求める。
    web ジョブの ``ParamSpec`` 既定値はこのクラスの既定値を参照する。
    実行中に変えた値は、:meth:`from_mapping` で各ラウンドの先頭に読み直す。

    Attributes:
        board_width: 銅板幅 [mm]
        board_height: 銅板高さ [mm]
        dot_pitch: 点の間隔 [mm]
        large_amount: 大きい点の 1 点あたりの指令量 [uL]
        large_dot_count: 大きい点の数
        large_paste_height: 大きい点を打つ塗布高さ [mm]
        small_amount: 小さい点の 1 点あたりの指令量 [uL]
        small_dot_count: 小さい点の数
        small_paste_height: 小さい点を打つ塗布高さ [mm]
        removal_z_offset: 計量退避 Z オフセット [mm]（z_max から引く量。0 で全退避）
    """

    board_width: float = 40.0
    board_height: float = 40.0
    dot_pitch: float = 2.5
    large_amount: float = 0.3
    large_dot_count: int = 12
    large_paste_height: float = 0.2
    small_amount: float = 0.05
    small_dot_count: int = 60
    small_paste_height: float = 0.12
    removal_z_offset: float = 0.0

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> Self:
        """ジョブの ``ctx.params`` から読み直す.

        点数は ``max(1, int(v))`` に正規化する。欠落キーは既定値にし、知らないキーは無視する。
        """
        kwargs: dict[str, Any] = {}
        for field in attrs.fields(cls):
            if field.name not in values:
                continue
            value = values[field.name]
            kwargs[field.name] = (
                max(1, int(value)) if field.name in _INT_FIELDS else float(value)
            )
        return cls(**kwargs)

    @property
    def grid(self) -> DotGrid:
        """点を並べる格子."""
        return DotGrid(
            board_width=self.board_width,
            board_height=self.board_height,
            pitch=self.dot_pitch,
            margin=LAYOUT_MARGIN_MM,
        )
