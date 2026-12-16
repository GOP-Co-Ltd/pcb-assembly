"""銅板上の線配置（段ずらし・折り返し）と点格子.

HAL 非依存の純粋幾何。各線の始点・終点と各点は基板左上原点の board 座標 [mm] で返す。
"""

from __future__ import annotations

import attrs

from pcbasm.geometry import Point2d

# 「ちょうど収まる」寸法が浮動小数点誤差で 1 行/1 列失われないための微小許容
_GRID_EPSILON = 1e-9


@attrs.frozen
class LineLayout:
    """基板内に n 本の線を段ずらし・折り返しで並べる純粋幾何.

    各線は X 方向に ``line_length`` 伸び、Y 方向へ ``row_pitch`` 間隔で並ぶ。
    描画領域（``margin`` を除いた基板内側）の下端に達したら右隣の列
    （X を ``line_length + row_pitch`` ずらす）へ折り返す。全 ``line_count`` 本が
    描画領域に収まるかは :attr:`fits` / :meth:`validate` で確認する
    （収まらない配置でも構築はできる。呼び出し側が先に検証する）。

    Attributes:
        line_length: 各線の長さ [mm]（X 方向に伸びる）
        line_count: 線の本数（1 以上）
        row_pitch: 隣接する線の Y 方向間隔 [mm]
        board_width: 基板の幅 [mm]（X 方向）
        board_height: 基板の高さ [mm]（Y 方向）
        margin: 基板端から描画領域までのマージン [mm]（全周、既定 0）
    """

    line_length: float = attrs.field(validator=attrs.validators.gt(0.0))
    line_count: int = attrs.field(validator=attrs.validators.ge(1))
    row_pitch: float = attrs.field(validator=attrs.validators.gt(0.0))
    board_width: float = attrs.field(validator=attrs.validators.gt(0.0))
    board_height: float = attrs.field(validator=attrs.validators.gt(0.0))
    margin: float = attrs.field(default=0.0, validator=attrs.validators.ge(0.0))

    @property
    def rows_per_column(self) -> int:
        """1 列に収まる線の本数（描画領域の高さから算出、収まらなければ 0）."""
        usable_height = self.board_height - 2.0 * self.margin
        if usable_height < 0.0:
            return 0
        return int(usable_height / self.row_pitch + _GRID_EPSILON) + 1

    @property
    def column_pitch(self) -> float:
        """隣接する列の X 方向間隔 [mm]（線の長さ + 段ずらし間隔）."""
        return self.line_length + self.row_pitch

    @property
    def max_columns(self) -> int:
        """描画領域に収まる列数（1 本も収まらなければ 0）."""
        usable_width = self.board_width - 2.0 * self.margin
        if usable_width + _GRID_EPSILON < self.line_length:
            return 0
        return (
            int((usable_width - self.line_length) / self.column_pitch + _GRID_EPSILON)
            + 1
        )

    @property
    def capacity(self) -> int:
        """折り返しを使って描画領域に収まる線の最大本数."""
        return self.rows_per_column * self.max_columns

    @property
    def fits(self) -> bool:
        """全 ``line_count`` 本が描画領域に収まるか."""
        return self.line_count <= self.capacity

    def line(self, index: int) -> tuple[Point2d, Point2d]:
        """Index 番目（0 始まり）の線の (始点, 終点) を返す.

        線は列内を上から下（Y+）へ埋め、列が尽きたら右隣の列の先頭へ折り返す。 範囲外の index は IndexError。
        """
        if not 0 <= index < self.line_count:
            raise IndexError(index)
        column, row = divmod(index, self.rows_per_column)
        x = self.margin + column * self.column_pitch
        y = self.margin + row * self.row_pitch
        return Point2d(x, y), Point2d(x + self.line_length, y)

    @property
    def lines(self) -> tuple[tuple[Point2d, Point2d], ...]:
        """全線の (始点, 終点) を段ずらし順に並べたもの."""
        return tuple(self.line(i) for i in range(self.line_count))

    def validate(self) -> str | None:
        """線が描画領域に収まらなければ、ユーザーに調整を促す文言を返す."""
        if self.fits:
            return None
        return (
            f"線 {self.line_count} 本は折り返しても銅板の描画領域に収まりません"
            f"（最大 {self.capacity} 本）。線の本数/分割数・線の長さ・段ずらし間隔を"
            "調整してください"
        )


@attrs.frozen
class DotGrid:
    """銅板の描画領域（``margin`` を除いた内側）に ``pitch`` 間隔で並べる点格子.

    点は行ごとに折り返して並べる（偶数行は X+、奇数行は X- へ進む）。移動を短くするため。

    Attributes:
        board_width: 基板の幅 [mm]
        board_height: 基板の高さ [mm]
        pitch: 点の間隔 [mm]
        margin: 基板端から描画領域までのマージン [mm]
    """

    board_width: float = attrs.field(validator=attrs.validators.gt(0.0))
    board_height: float = attrs.field(validator=attrs.validators.gt(0.0))
    pitch: float = attrs.field(validator=attrs.validators.gt(0.0))
    margin: float = attrs.field(default=0.0, validator=attrs.validators.ge(0.0))

    @property
    def columns(self) -> int:
        """1 行に並ぶ点の数."""
        return self._count(self.board_width)

    @property
    def rows(self) -> int:
        """行の数."""
        return self._count(self.board_height)

    @property
    def capacity(self) -> int:
        """格子に並ぶ点の総数."""
        return self.columns * self.rows

    def point(self, index: int) -> Point2d:
        """Index 番目（0 始まり）の点（board 座標）。範囲外は IndexError."""
        if not 0 <= index < self.capacity:
            raise IndexError(index)
        row, column = divmod(index, self.columns)
        if row % 2 == 1:
            column = self.columns - 1 - column
        return Point2d(
            self.margin + column * self.pitch, self.margin + row * self.pitch
        )

    def _count(self, length: float) -> int:
        usable = length - 2.0 * self.margin
        if usable < 0.0:
            return 0
        return int(usable / self.pitch + _GRID_EPSILON) + 1
