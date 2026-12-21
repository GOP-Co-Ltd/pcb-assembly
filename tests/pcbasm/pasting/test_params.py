"""pcbasm.pasting.params のテスト."""

import attrs
import pytest

from pcbasm.pasting.params import (
    DISPENSE_MODES,
    PASTE_PARAM_FIELDS,
    PASTE_PARAM_NAMES,
    DispenseMotion,
    PasteParams,
    PasteParamsPatch,
    validate_field_names,
    validate_param_values,
)


def _params(**overrides: object) -> PasteParams:
    values: dict = {
        "dispense_mode": "auto",
        "line_direction": "unconstrained",
        "ul_per_mm2": 0.1,
        "paste_height": 0.05,
        "prime_extra_delay": 0.8,
        "bead_width_factor": 1.0,
        "overlap": 0.0,
        "boundary_margin": 0.0,
        "micro_line_z_start": 0.07,
        "micro_line_z_end": 0.07,
    }
    values.update(overrides)
    return PasteParams(**values)


class TestPasteParamFields:
    def test_field_names_and_metadata_follow_attrs_fields_in_order(self):
        """項目名は基板ごとの override（board_settings）の鍵なので変えない."""
        expected_names = (
            "paste_order",
            "dispense_mode",
            "line_direction",
            "ul_per_mm2",
            "paste_height",
            "prime_extra_delay",
            "bead_width_factor",
            "overlap",
            "boundary_margin",
            "micro_line_z_start",
            "micro_line_z_end",
        )
        assert PASTE_PARAM_NAMES == expected_names
        assert tuple(field.name for field in PASTE_PARAM_FIELDS) == tuple(
            f.name for f in attrs.fields(PasteParams)
        )
        # WebUI の widget 種別も field メタデータが単一ソース
        by_name = {field.name: field for field in PASTE_PARAM_FIELDS}
        assert by_name["paste_height"].kind == "height"
        assert by_name["ul_per_mm2"].kind == "number"
        assert by_name["paste_order"].kind == "number"

    def test_labels_are_shared_with_the_settings_page(self):
        """表示名・単位・選択肢は attrs の metadata 1 か所から引き、設定ページと pad 編集表で同じになる."""
        by_name = {field.name: field for field in PASTE_PARAM_FIELDS}
        assert by_name["paste_height"].label == "塗布高さ"
        assert [choice.value for choice in by_name["dispense_mode"].choices] == list(
            DISPENSE_MODES
        )

    def test_micro_line_heights_are_drawn_in_paste_height_column(self):
        # 始点高・終点高は独立した列にせず、塗布高さの列に描く
        columns = {field.name: field.column for field in PASTE_PARAM_FIELDS}

        assert columns["micro_line_z_start"] == "paste_height"
        assert columns["micro_line_z_end"] == "paste_height"
        # 塗布高さと同じく数値または auto
        kinds = {field.name: field.kind for field in PASTE_PARAM_FIELDS}
        assert kinds["micro_line_z_start"] == kinds["micro_line_z_end"] == "height"
        # 数値以外の値は選択肢で渡す（終点高だけ「始点に従う」を持つ）
        keywords = {
            field.name: [choice.value for choice in field.choices]
            for field in PASTE_PARAM_FIELDS
            if field.kind == "height"
        }
        assert keywords == {
            "paste_height": ["auto"],
            "micro_line_z_start": ["auto"],
            "micro_line_z_end": ["start", "auto"],
        }
        assert [name for name, column in columns.items() if column is not None] == [
            "micro_line_z_start",
            "micro_line_z_end",
        ]


class TestPasteParams:
    def test_patched_overrides_only_non_none_fields(self):
        params = _params()

        patched = params.patched(PasteParamsPatch(ul_per_mm2=0.5, paste_height="auto"))

        assert patched.ul_per_mm2 == pytest.approx(0.5)
        assert patched.paste_height == "auto"
        assert patched.prime_extra_delay == pytest.approx(0.8)
        assert params.ul_per_mm2 == pytest.approx(0.1)  # 元は不変

    @pytest.mark.parametrize(
        ("dispense_mode", "expected"),
        [
            ("micro_line", ("micro_line_z_start", "micro_line_z_end")),
            ("auto", ("paste_height",)),
            ("line", ("paste_height",)),
        ],
    )
    def test_height_fields_follow_dispense_mode(self, dispense_mode, expected):
        assert _params(dispense_mode=dispense_mode).height_fields == expected


class TestPasteParamsPatch:
    def test_to_dict_keeps_only_the_written_values_in_field_order(self):
        patch = PasteParamsPatch(ul_per_mm2=0.5, dispense_mode="line")

        assert patch.to_dict() == {"dispense_mode": "line", "ul_per_mm2": 0.5}
        assert patch.is_empty is False

    def test_unknown_field_is_rejected(self):
        with pytest.raises(TypeError, match="bogus"):
            PasteParamsPatch(bogus=1.0)

    def test_updated_applies_values_then_clears(self):
        patch = PasteParamsPatch(ul_per_mm2=0.5, overlap=0.2)

        updated = patch.updated({"paste_height": "auto"}, clear=["ul_per_mm2"])

        assert updated.to_dict() == {"paste_height": "auto", "overlap": 0.2}

    def test_empty_patch(self):
        assert PasteParamsPatch().is_empty is True
        assert PasteParamsPatch().to_dict() == {}


class TestValidateParamValues:
    def test_valid_values_return_none(self):
        assert (
            validate_param_values(
                {"ul_per_mm2": 0.5, "dispense_mode": "line", "paste_height": "auto"}
            )
            is None
        )

    def test_negative_boundary_margin_is_accepted(self):
        assert validate_param_values({"boundary_margin": -0.2}) is None

    def test_micro_line_values_are_accepted(self):
        values = {
            "dispense_mode": "micro_line",
            "micro_line_z_start": 0.08,
            "micro_line_z_end": "auto",
        }

        assert validate_param_values(values) is None

    @pytest.mark.parametrize("order", [0, 3, -2, 2.0])
    def test_paste_order_accepts_any_integer(self, order: float):
        # JSON と JS は整数と小数を区別しないので、整数値の 2.0 も受ける
        assert validate_param_values({"paste_order": order}) is None

    def test_micro_line_end_may_follow_the_start(self):
        assert validate_param_values({"micro_line_z_end": "start"}) is None

    def test_an_invalid_micro_line_end_names_the_accepted_values(self):
        message = validate_param_values({"micro_line_z_end": -0.05})

        assert message is not None
        assert "start" in message

    def test_unknown_field_is_rejected(self):
        message = validate_param_values({"bogus": 1.0})

        assert message is not None
        assert "bogus" in message

    @pytest.mark.parametrize(
        "values",
        [
            {"dispense_mode": "spray"},
            {"line_direction": "sideways"},
            {"paste_height": 0.0},
            {"paste_height": -1.0},
            {"paste_height": float("nan")},
            {"ul_per_mm2": True},
            {"prime_extra_delay": "fast"},
            {"overlap": float("inf")},
            {"overlap": 1.0},
            {"overlap": -0.1},
            {"ul_per_mm2": 0.0},
            {"bead_width_factor": 0.0},
            {"prime_extra_delay": -1.0},
            {"boundary_margin": float("nan")},
            {"paste_order": 1.5},
            {"paste_order": True},
            {"paste_order": "1"},
            {"micro_line_z_start": 0.0},
            {"micro_line_z_end": -0.05},
            # 始点に従うのは終点高だけ
            {"micro_line_z_start": "start"},
            {"paste_height": "start"},
            # 装置設定。pad では上書きできない
            {"micro_line_settle_seconds": 0.5},
            {"nozzle_outer_diameter": 0.4},
        ],
    )
    def test_invalid_values_are_rejected(self, values: dict):
        assert validate_param_values(values) is not None

    def test_validate_field_names_separates_unknown(self):
        assert validate_field_names(["bogus"]) is not None
        assert validate_field_names(["ul_per_mm2", "prime_extra_delay"]) is None


class TestPasteParamsValidators:
    def test_integral_paste_order_is_stored_as_int(self):
        params = _params(paste_order=2.0)

        assert params.paste_order == 2
        assert type(params.paste_order) is int

    def test_defaults_fill_optional_fields(self):
        params = PasteParams(ul_per_mm2=0.1, paste_height="auto")

        assert params == _params(
            paste_order=0,
            prime_extra_delay=0.0,
            paste_height="auto",
            micro_line_z_start="auto",
            micro_line_z_end="start",
        )

    @pytest.mark.parametrize(
        "values",
        [{"overlap": 1.0}, {"paste_height": 0.0}, {"dispense_mode": "spray"}],
    )
    def test_invalid_values_are_rejected(self, values: dict):
        with pytest.raises(ValueError):
            _params(**values)


class TestDispenseMotion:
    def test_retract_accel(self):
        motion = DispenseMotion(
            max_fill_speed=2.0,
            max_dispense_rate=10.0,
            dispense_accel=8.0,
            retract_amount=10.0,
            retract_rate=5.0,
            retract_accel_factor=4.0,
            lift_height=2.0,
            micro_line_settle_seconds=0.1,
            post_dispense_settle_seconds=0.1,
        )

        # factor * rate^2 / amount = 4.0 * 25 / 10
        assert motion.retract_accel == pytest.approx(10.0)
