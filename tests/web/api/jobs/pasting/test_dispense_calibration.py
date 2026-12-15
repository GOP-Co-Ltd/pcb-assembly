"""吐出量の校正ジョブの定義（フォームの既定値と pcbasm 側の既定値の一致）."""

from __future__ import annotations

from pathlib import Path

import pytest

from pcbasm.pasting.dispense_calibration.params import DispenseCalibrationParams
from tests.support.web import standalone_catalog
from web.api.jobs.runtime.catalog import JobDefinition
from web.api.jobs.steps import LOADING_STAGE


@pytest.fixture
def definition(tmp_path: Path) -> JobDefinition:
    return standalone_catalog(tmp_path).get("dispense_calibration")


class TestDispenseCalibrationDefinition:
    def test_form_defaults_are_pcbasm_defaults(self, definition: JobDefinition):
        defaults = {spec.name: spec.default for spec in definition.params}

        assert (
            DispenseCalibrationParams.from_mapping(defaults)
            == DispenseCalibrationParams()
        )

    def test_every_param_is_persisted(self, definition: JobDefinition):
        assert set(definition.persisted_params) == {
            spec.name for spec in definition.params
        }

    def test_loading_panel_uses_loading_amount_in_the_loading_stage(
        self, definition: JobDefinition
    ):
        assert definition.loading is not None
        assert definition.loading.amount == "loading_amount"
        assert definition.loading.stages == (LOADING_STAGE,)
