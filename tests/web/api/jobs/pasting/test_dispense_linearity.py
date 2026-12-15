"""吐出量の線形性検証ジョブの定義（フォームの既定値と pcbasm 側の既定値の一致）."""

from __future__ import annotations

from pathlib import Path

from pcbasm.pasting.dispense_calibration.linearity import LinearityParams
from tests.support.web import standalone_catalog


class TestDispenseLinearityDefinition:
    def test_form_defaults_are_linearity_params_defaults(self, tmp_path: Path):
        definition = standalone_catalog(tmp_path).get("dispense_linearity")
        defaults = {spec.name: spec.default for spec in definition.params}

        assert LinearityParams.from_mapping(defaults) == LinearityParams()

    def test_every_param_is_persisted(self, tmp_path: Path):
        definition = standalone_catalog(tmp_path).get("dispense_linearity")

        assert set(definition.persisted_params) == {
            spec.name for spec in definition.params
        }
