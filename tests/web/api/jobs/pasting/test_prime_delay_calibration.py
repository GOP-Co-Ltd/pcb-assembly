"""出始めの遅れの計測ジョブの定義（フォームの既定値と pcbasm 側の既定値の一致）."""

from __future__ import annotations

from pathlib import Path

import pytest

from pcbasm.pasting.dispense_calibration.prime_delay import PrimeDelayParams
from tests.support.web import standalone_catalog
from web.api.jobs.runtime.catalog import JobDefinition


@pytest.fixture
def definition(tmp_path: Path) -> JobDefinition:
    return standalone_catalog(tmp_path).get("prime_delay_calibration")


class TestPrimeDelayCalibrationDefinition:
    def test_form_defaults_are_pcbasm_defaults(self, definition: JobDefinition):
        defaults = {spec.name: spec.default for spec in definition.params}

        assert PrimeDelayParams.from_mapping(defaults) == PrimeDelayParams()

    def test_every_param_is_persisted(self, definition: JobDefinition):
        assert set(definition.persisted_params) == {
            spec.name for spec in definition.params
        }
