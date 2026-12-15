"""吐出特性の計測ジョブの定義（フォームの既定値と pcbasm 側の既定値の一致）."""

from __future__ import annotations

from pathlib import Path

import pytest

from pcbasm.pasting.dispense_calibration.linearity import LinearityParams
from pcbasm.pasting.dispense_calibration.prime_delay import PrimeDelayParams
from tests.support.web import standalone_catalog
from web.api.jobs.runtime.catalog import JobDefinition


@pytest.fixture
def definition(tmp_path: Path) -> JobDefinition:
    return standalone_catalog(tmp_path).get("dispense_characterization")


class TestDispenseCharacterizationDefinition:
    def test_measurement_chooses_linearity_or_prime_delay(
        self, definition: JobDefinition
    ):
        (spec,) = (spec for spec in definition.params if spec.name == "measurement")

        assert spec.value_type == "choice"
        assert spec.choices == ("linearity", "prime_delay")

    @pytest.mark.parametrize("params_class", [LinearityParams, PrimeDelayParams])
    def test_form_defaults_are_pcbasm_defaults(
        self, definition: JobDefinition, params_class: type
    ):
        defaults = {spec.name: spec.default for spec in definition.params}

        assert params_class.from_mapping(defaults) == params_class()

    def test_every_param_is_persisted(self, definition: JobDefinition):
        assert set(definition.persisted_params) == {
            spec.name for spec in definition.params
        }
