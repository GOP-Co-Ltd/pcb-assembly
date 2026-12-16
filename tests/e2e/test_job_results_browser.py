"""校正結果の反映（ジョブを終える前の「反映して終了 / 反映せず終了」）の実ブラウザ検証。"""

from pathlib import Path

import attrs
import pytest
from playwright.sync_api import expect

from tests.support.browser import E2E_MACHINE_ID, LiveServer, LiveUi, acquire_control
from tests.support.paths import CHECKERBOARD_IMAGE
from tests.support.web import make_api_settings
from web.api.env import Env
from web.api.machine_config import MachineConfigFile


@pytest.fixture
def e2e_settings(tmp_path: Path) -> Env:
    settings = make_api_settings(tmp_path / "api", hostname=E2E_MACHINE_ID)
    MachineConfigFile(settings.config_dir).write(
        {"camera.crop.width": 400, "camera.crop.height": 400}
    )
    return attrs.evolve(settings, fake_camera_image=CHECKERBOARD_IMAGE)


def _json_files(config_dir: Path) -> set[str]:
    return {p.name for p in config_dir.glob("*.json")}


class TestApplyConfirmation:
    @pytest.mark.parametrize(
        ("button", "applied"), [("jc-prompt-ok", True), ("jc-prompt-no", False)]
    )
    def test_result_is_applied_or_kept_before_the_job_finishes(
        self,
        live_ui: LiveUi,
        live_server: LiveServer,
        browser_page,
        button: str,
        applied: bool,
    ):
        page = browser_page
        config_dir = live_server.settings.config_dir
        before = _json_files(config_dir)
        page.goto(f"{live_ui.base_url}/camera_calibration")
        acquire_control(page)
        page.get_by_test_id("param-square_size").fill("10")
        page.get_by_test_id("job-run").click()
        page.get_by_test_id("jc-prompt-ok").click()  # 撮影

        expect(page.get_by_test_id("jc-prompt-ok")).to_have_text("反映して終了")
        expect(page.get_by_test_id("jc-prompt-no")).to_have_text("反映せず終了")
        # 答えるまでジョブは終わらず、設定も変わらない
        expect(page.get_by_test_id("jc-status")).to_have_attribute(
            "data-status", "waiting_input"
        )
        assert _json_files(config_dir) == before

        page.get_by_test_id(button).click()
        expect(page.get_by_test_id("jc-status")).to_have_attribute(
            "data-status", "succeeded"
        )
        expect(page.get_by_test_id("jc-summary")).to_contain_text(
            "machine.toml 反映済み" if applied else "反映せず終了"
        )
        assert len(_json_files(config_dir) - before) == (1 if applied else 0)
        assert page.locator("#jc-apply").count() == 0
