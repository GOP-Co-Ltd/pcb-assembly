"""1 session を計測して校正へ組み立てる経路の公開契約.

実素材 ``tests/data/paste-volume/`` の pre/post を、schema v3 の metadata から
参照する session として組み立てて通す。合成画像では銅板テクスチャと照明ムラが
再現できず、blank ガードの効きを確かめられない。

教師体積は指令量比で配分したラベルなので点ごとの真値ではない。ここで固めるのは
「blank が 0 に落ちること」「検出失敗が出ないこと」「診断の意味」であって、
係数そのものではない。
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from pcbasm.pasting.paste_volume.dataset.reader import DatasetSession
from pcbasm.pasting.paste_volume.detect import DotDetectionSpec
from pcbasm.pasting.paste_volume.fit import fit_session, measure_session
from tests.support.paste_volume import (
    PASTE_VOLUME_DISPENSED,
    PASTE_VOLUME_PIXEL_PER_MM,
    build_paste_volume_session,
)

DISPENSED = PASTE_VOLUME_DISPENSED
PIXEL_PER_MM = PASTE_VOLUME_PIXEL_PER_MM


@pytest.fixture(scope="module")
def readonly_session(tmp_path_factory: pytest.TempPathFactory) -> DatasetSession:
    root = build_paste_volume_session(
        tmp_path_factory.mktemp("paste_volume")
        / "plate-47.5x20-20260909T145923.452+0900"
    )
    loaded, error = DatasetSession.load(root)
    assert error is None, error
    assert loaded is not None
    return loaded


@pytest.fixture
def session(tmp_path: Path) -> DatasetSession:
    root = build_paste_volume_session(
        tmp_path / "plate-47.5x20-20260909T145923.452+0900"
    )
    loaded, error = DatasetSession.load(root)
    assert error is None, error
    assert loaded is not None
    return loaded


@pytest.fixture(scope="module")
def measured_cells(readonly_session: DatasetSession):
    cells, error = measure_session(readonly_session)
    assert error is None, error
    assert cells is not None
    return cells


@pytest.fixture(scope="module")
def default_fit(readonly_session: DatasetSession):
    fit, error = fit_session(readonly_session)
    assert error is None, error
    assert fit is not None
    return fit


class TestMeasureSession:
    """全セルの計測と、その正常系・異常系の境目."""

    def test_measures_every_cell_in_index_order(self, measured_cells):
        assert [cell.index for cell in measured_cells] == [1, 2, 3, 4, 5, 6, 7]

    def test_marks_the_blank_cell(self, measured_cells):
        assert [cell.blank for cell in measured_cells] == [False] * 6 + [True]

    def test_gives_the_blank_cell_a_zero_diameter(self, measured_cells):
        assert measured_cells[-1].diameter.diameter_mm == 0.0

    def test_detects_every_dispensed_cell(self, measured_cells):
        dispensed = [cell for cell in measured_cells if not cell.blank]
        assert all(cell.diameter.detected_view_count == 2 for cell in dispensed)

    def test_orders_diameters_by_commanded_volume(self, measured_cells):
        diameters = [
            cell.diameter.diameter_mm for cell in measured_cells if not cell.blank
        ]
        assert diameters[0] < diameters[2] < diameters[4]

    def test_rejects_an_invalid_detection_spec(self, readonly_session: DatasetSession):
        cells, error = measure_session(
            readonly_session, spec=DotDetectionSpec(contrast_percentile=0.0)
        )

        assert cells is None
        assert error is not None

    def test_names_the_cell_when_an_image_is_missing(self, session: DatasetSession):
        (session.root / "post" / "000001.00.png").unlink()

        cells, error = measure_session(session)

        assert cells is None
        assert error is not None
        assert "セル1" in error


class TestFitSession:
    """校正ファイルの組み立てと診断."""

    def test_builds_a_calibration_that_validates(self, default_fit):
        assert default_fit.calibration.validate() is None

    def test_carries_the_conditions_from_the_metadata(
        self, readonly_session: DatasetSession, default_fit
    ):
        conditions = default_fit.calibration.conditions
        assert conditions.paste_id == readonly_session.metadata.paste.paste_id
        assert (
            conditions.nozzle_diameter_mm
            == readonly_session.metadata.nozzle.diameter_mm
        )
        assert conditions.pixel_per_mm == PIXEL_PER_MM

    def test_records_the_source_session(
        self, readonly_session: DatasetSession, default_fit
    ):
        source = default_fit.calibration.source
        assert source.session == readonly_session.label
        assert source.label_kind == "rotation_allocated"
        assert source.sample_count == len(DISPENSED)
        assert source.blank_count == 1
        assert len(source.metadata_sha256) == 64

    def test_embeds_the_detection_spec_used_for_the_fit(
        self, readonly_session: DatasetSession
    ):
        spec = DotDetectionSpec(min_contrast=25.0)

        fit, error = fit_session(readonly_session, spec=spec)

        assert error is None, error
        assert fit is not None
        assert fit.calibration.detection == spec

    def test_reports_no_blank_false_positive_and_no_detection_failure(
        self, default_fit
    ):
        diagnostics = default_fit.calibration.diagnostics
        assert diagnostics.blank_false_positive_count == 0
        assert diagnostics.detection_failure_count == 0

    def test_keeps_the_model_monotonic_over_the_covered_range(self, default_fit):
        assert default_fit.calibration.diagnostics.monotonic_in_range is True

    def test_predicts_one_volume_per_cell(self, default_fit):
        assert len(default_fit.predicted_volumes_ul) == len(default_fit.cells)

    def test_predicts_zero_for_the_blank_cell(self, default_fit):
        assert default_fit.predicted_volumes_ul[-1] == 0.0

    def test_keeps_the_total_volume_error_small(self, default_fit):
        assert abs(default_fit.calibration.diagnostics.total_relative_error) < 0.05

    def test_uses_the_default_label_built_from_the_conditions(
        self, readonly_session: DatasetSession
    ):
        moment = datetime(2026, 9, 11, 3, 4, 5, tzinfo=UTC)
        fit, _ = fit_session(readonly_session, created_at=moment)
        assert fit is not None

        local = moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        assert fit.calibration.label == f"paste-1 / n0.34 / h0.20 / {local}"

    def test_default_labels_differ_between_runs_on_the_same_session(
        self, readonly_session: DatasetSession
    ):
        """同条件で採り直した校正が選択肢で見分けられるように、時刻を含める."""
        first, _ = fit_session(
            readonly_session, created_at=datetime(2026, 9, 11, 3, 4, 5, tzinfo=UTC)
        )
        second, _ = fit_session(
            readonly_session, created_at=datetime(2026, 9, 11, 4, 5, 6, tzinfo=UTC)
        )
        assert first is not None and second is not None

        assert first.calibration.label != second.calibration.label

    def test_keeps_an_explicit_label(self, readonly_session: DatasetSession):
        fit, _ = fit_session(readonly_session, label="S3X70 / n0.30 / h0.20")
        assert fit is not None

        assert fit.calibration.label == "S3X70 / n0.30 / h0.20"

    def test_rejects_a_blank_false_positive_by_default(self, tmp_path: Path):
        root = build_paste_volume_session(tmp_path / "plate-a", blank_material="large")
        loaded, _ = DatasetSession.load(root)
        assert loaded is not None

        fit, error = fit_session(loaded)

        assert fit is None
        assert error is not None
        assert "blank" in error

    def test_can_continue_past_a_blank_false_positive_on_request(self, tmp_path: Path):
        root = build_paste_volume_session(tmp_path / "plate-a", blank_material="large")
        loaded, _ = DatasetSession.load(root)
        assert loaded is not None

        fit, error = fit_session(loaded, require_blank_zero=False)

        assert error is None, error
        assert fit is not None
        assert fit.calibration.diagnostics.blank_false_positive_count == 1
