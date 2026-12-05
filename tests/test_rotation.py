"""The page rotation must keep going whatever a page does."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from custom_components.divoom_pixoo import DOMAIN
from custom_components.divoom_pixoo import sensor as sensor_module
from custom_components.divoom_pixoo.sensor import Pixoo64

ENTRY_ID = "entry"


class FakeTemplate:
    """Stands in for Home Assistant's Template: "renders" to the text it was given."""

    def __init__(self, text, hass=None):
        self.text = text

    def async_render(self, *args, **kwargs):
        return self.text

    render = async_render


def make_sensor(pages, scan_interval=15):
    entry = SimpleNamespace(entry_id=ENTRY_ID, title="Pixoo", options={"pages_data": pages, "scan_interval": scan_interval})
    sensor = Pixoo64(pixoo=Mock(address="panel"), config_entry=entry)
    sensor.hass = Mock()
    sensor.hass.data = {DOMAIN: {ENTRY_ID: {"available": True}}}
    sensor.hass.async_add_executor_job = AsyncMock()
    sensor.schedule_update_ha_state = Mock()
    sensor.scheduled = []

    async def schedule(wait_time):
        sensor.scheduled.append(wait_time)
        sensor._update_task = object()  # A new timer replaces the old one.
    sensor.async_schedule_next_page = schedule
    return sensor


@patch.object(sensor_module, "Template", FakeTemplate)
class TestRotation(unittest.IsolatedAsyncioTestCase):

    async def test_enabled_page_is_rendered_and_next_one_scheduled(self):
        sensor = make_sensor([{"page_type": "clock", "id": 1, "duration": 20}])
        await sensor._async_next_page()
        self.assertEqual([20], sensor.scheduled)
        sensor.hass.async_add_executor_job.assert_awaited_once()

    async def test_all_pages_disabled_still_schedules_a_retry(self):
        sensor = make_sensor([{"page_type": "clock", "id": 1, "enabled": "false"},
                              {"page_type": "clock", "id": 2, "enabled": "off"}])
        await sensor._async_next_page()
        self.assertEqual([15], sensor.scheduled)
        sensor.hass.async_add_executor_job.assert_not_awaited()

    async def test_unreadable_duration_falls_back_to_scan_interval(self):
        sensor = make_sensor([{"page_type": "clock", "id": 1, "duration": "unavailable"}])
        await sensor._async_next_page()
        self.assertEqual([15], sensor.scheduled)

    async def test_broken_page_does_not_stop_the_rotation(self):
        sensor = make_sensor(["not a page"])
        with self.assertLogs("custom_components.divoom_pixoo.sensor", level="ERROR"):
            await sensor._async_next_page()
        self.assertEqual([15], sensor.scheduled)

    async def test_render_error_is_logged_and_rotation_continues(self):
        sensor = make_sensor([{"page_type": "clock", "id": 1}])
        sensor.hass.async_add_executor_job = AsyncMock(side_effect=RuntimeError("panel unreachable"))
        with self.assertLogs("custom_components.divoom_pixoo.sensor", level="ERROR") as logs:
            await sensor._async_next_page()
        self.assertEqual([15], sensor.scheduled)
        self.assertIn("panel unreachable", "".join(logs.output))

    async def test_unavailable_panel_waits_and_retries(self):
        sensor = make_sensor([{"page_type": "clock", "id": 1}])
        sensor.hass.data[DOMAIN][ENTRY_ID]["available"] = False
        await sensor._async_next_page()
        self.assertEqual([15], sensor.scheduled)
        sensor.hass.async_add_executor_job.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()


class TestCropImage(unittest.TestCase):

    def test_fractions_select_a_box(self):
        from PIL import Image
        img = Image.new("RGB", (640, 360))
        self.assertEqual((360, 360), sensor_module.crop_image(img, [0.03125, 0, 0.59375, 1]).size)
        self.assertEqual((640, 360), sensor_module.crop_image(img, [-1, 0, 2, 1]).size)

    def test_empty_crop_is_rejected(self):
        from PIL import Image
        with self.assertRaises(ValueError):
            sensor_module.crop_image(Image.new("RGB", (64, 64)), [0.5, 0, 0.5, 1])
