"""dispense_calibration.layout（段ずらしレイアウトと点格子）のテスト."""

from typing import Any

import pytest

from pcbasm.geometry import Point2d
from pcbasm.pasting.dispense_calibration.layout import DotGrid, LineLayout


def _layout(**kwargs: Any) -> LineLayout:
    """既定は銅板 40×40 mm・マージン 5 mm（描画領域 30×30 mm）・線長 10 mm."""
    defaults: dict[str, Any] = dict(
        line_length=10.0,
        line_count=1,
        row_pitch=2.0,
        board_width=40.0,
        board_height=40.0,
        margin=5.0,
    )
    defaults.update(kwargs)
    return LineLayout(**defaults)


class TestLineLayout:
    """段ずらし・折り返し幾何。row_pitch=3 のとき 1 列 11 本 × 2 列 = 容量 22 本."""

    def test_single_line_starts_at_margin(self):
        start, end = _layout(line_count=1).line(0)
        assert start == Point2d(5.0, 5.0)
        assert end == Point2d(15.0, 5.0)

    def test_lines_are_staggered_by_row_pitch_within_column(self):
        lines = _layout(line_count=3).lines
        assert len(lines) == 3
        for i, (start, end) in enumerate(lines):
            assert start == Point2d(5.0, 5.0 + i * 2.0)
            assert end == Point2d(15.0, 5.0 + i * 2.0)

    def test_margin_defaults_to_zero(self):
        layout = LineLayout(
            line_length=10.0,
            line_count=1,
            row_pitch=2.0,
            board_width=10.0,
            board_height=1.0,
        )
        assert layout.line(0) == (Point2d(0.0, 0.0), Point2d(10.0, 0.0))

    def test_rows_per_column_includes_exact_fit_bottom_row(self):
        # 描画領域高さ 30 / pitch 3 → 0,3,…,30 の 11 本（下端ちょうども含む）
        assert _layout(row_pitch=3.0).rows_per_column == 11

    def test_wraps_to_next_column_at_board_bottom(self):
        layout = _layout(line_count=12, row_pitch=3.0)
        # 11 本目は列の下端（y = 40 - 5 = 35）ちょうど
        assert layout.line(10)[0] == Point2d(5.0, 35.0)
        # 12 本目は右隣の列（x += line_length + row_pitch = 13）の先頭へ折り返す
        assert layout.line(11) == (Point2d(18.0, 5.0), Point2d(28.0, 5.0))

    def test_capacity_is_rows_times_columns(self):
        layout = _layout(row_pitch=3.0)
        # 幅 30 に線長 10 の列が column_pitch=13 で 2 列 → 11 × 2 = 22
        assert layout.max_columns == 2
        assert layout.capacity == 22

    def test_full_capacity_layout_stays_within_drawing_area(self):
        layout = _layout(line_count=22, row_pitch=3.0)
        assert layout.fits
        for start, end in layout.lines:
            for point in (start, end):
                assert 5.0 <= point.x <= 35.0
                assert 5.0 <= point.y <= 35.0

    @pytest.mark.parametrize(
        ("kwargs", "capacity"),
        [
            (dict(line_count=23, row_pitch=3.0), 22),
            (dict(line_length=31.0), 0),  # 線長 31 > 描画領域幅 30
            (dict(board_height=8.0), 0),  # 2*margin=10 > 8
        ],
    )
    def test_overflow_does_not_fit_but_still_constructs(self, kwargs, capacity):
        layout = _layout(**kwargs)

        assert layout.fits is False
        assert layout.capacity == capacity

    def test_line_index_out_of_range_raises(self):
        layout = _layout(line_count=2)
        with pytest.raises(IndexError):
            layout.line(2)
        with pytest.raises(IndexError):
            layout.line(-1)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("line_length", 0.0),
            ("line_count", 0),
            ("row_pitch", 0.0),
            ("board_width", 0.0),
            ("board_height", 0.0),
            ("margin", -1.0),
        ],
    )
    def test_invalid_construction_raises(self, field, value):
        with pytest.raises(ValueError):  # noqa: PT011 - attrs の詳細文言は固定しない
            _layout(**{field: value})


class TestLineLayoutValidate:
    def test_fitting_layout_is_valid(self):
        assert _layout(line_count=22, row_pitch=3.0).validate() is None

    def test_overflow_message_names_requested_and_capacity(self):
        message = _layout(line_count=23, row_pitch=3.0).validate()

        assert message is not None
        assert "線 23 本" in message
        assert "最大 22 本" in message
        assert "調整してください" in message


class TestDotGrid:
    """銅板の描画領域に等間隔で並べる点格子（行ごとに折り返す）."""

    def test_capacity_from_usable_area(self):
        grid = DotGrid(board_width=40.0, board_height=20.0, pitch=2.0, margin=5.0)

        assert grid.columns == 16  # (40 - 10) / 2 + 1
        assert grid.rows == 6  # (20 - 10) / 2 + 1
        assert grid.capacity == 96

    def test_points_snake_row_by_row(self):
        grid = DotGrid(board_width=14.0, board_height=14.0, pitch=2.0, margin=5.0)
        # 描画領域 4x4 → 3 列 × 3 行

        assert [grid.point(i) for i in range(6)] == [
            Point2d(5.0, 5.0),
            Point2d(7.0, 5.0),
            Point2d(9.0, 5.0),
            Point2d(9.0, 7.0),
            Point2d(7.0, 7.0),
            Point2d(5.0, 7.0),
        ]

    def test_out_of_range_index_raises(self):
        grid = DotGrid(board_width=14.0, board_height=14.0, pitch=2.0, margin=5.0)
        with pytest.raises(IndexError):
            grid.point(grid.capacity)
