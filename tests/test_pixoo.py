import unittest
from unittest import mock

import requests
import requests_mock

from custom_components.divoom_pixoo.pixoo64 import (
    API_DIVOOM,
    API_LEGACY,
    PixooConnectionError,
    PixooPayloadError,
)
from custom_components.divoom_pixoo.pixoo64._pixoo import Pixoo
from tests import IP_ADDRESS
from tests.fake_panels import FakeHw96Panel, FakeLegacyPanel

LEGACY_URL = f"http://{IP_ADDRESS}/post"
DIVOOM_URL = f"http://{IP_ADDRESS}:9000/divoom_api"


def make_pixoo(api, **kwargs):
    pixoo = Pixoo(IP_ADDRESS, api=api, **kwargs)
    pixoo.min_request_interval = 0
    return pixoo


@requests_mock.Mocker()
class TestPixooSetup(unittest.TestCase):

    def test_default_values(self, m):
        pixoo = make_pixoo(API_LEGACY)

        self.assertTrue(pixoo.refresh_connection_automatically)
        self.assertEqual(IP_ADDRESS, pixoo.address)
        self.assertFalse(pixoo.debug)
        self.assertEqual(64, pixoo.size)
        self.assertEqual(API_LEGACY, pixoo.api)
        # A known API means no network traffic at construction.
        self.assertEqual(0, m.call_count)

    def test_detects_api_when_not_given(self, m):
        m.post(LEGACY_URL, exc=requests.exceptions.ConnectionError)
        m.post(DIVOOM_URL, json=FakeHw96Panel())

        pixoo = Pixoo(IP_ADDRESS)

        self.assertEqual(API_DIVOOM, pixoo.api)
        self.assertEqual(["Channel/GetIndex", "Channel/GetIndex"], [r.json()["Command"] for r in m.request_history])

    def test_uses_only_the_stored_endpoint(self, m):
        legacy = m.post(LEGACY_URL, json=FakeLegacyPanel())
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)

        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(42)

        self.assertFalse(legacy.called)
        self.assertEqual([{"Command": "Channel/SetBrightness", "Brightness": 42}], panel.commands)

    def test_never_falls_back_on_connection_error(self, m):
        legacy = m.post(LEGACY_URL, json=FakeLegacyPanel())
        m.post(DIVOOM_URL, exc=requests.exceptions.ConnectTimeout)

        pixoo = make_pixoo(API_DIVOOM)
        with self.assertRaises(PixooConnectionError):
            pixoo.set_brightness(42)

        self.assertFalse(legacy.called)


@requests_mock.Mocker()
class TestPixooStatus(unittest.TestCase):

    def test_hw96_reads_real_state(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)

        self.assertEqual({"on": True, "brightness": 30}, pixoo.get_status())
        self.assertEqual(
            ["Channel/GetAllConf", "Channel/GetOnOffScreen", "Channel/GetClockInfo"], panel.names())

        # GetAllConf returned nothing useful, so later polls skip it.
        panel.commands.clear()
        panel.state["Brightness"] = 55
        self.assertEqual({"on": True, "brightness": 55}, pixoo.get_status())
        self.assertEqual(["Channel/GetOnOffScreen", "Channel/GetClockInfo"], panel.names())

    def test_hw96_brightness_is_not_reported_while_screen_off(self, m):
        panel = FakeHw96Panel()
        panel.state["OnOff"] = 0
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)

        self.assertEqual({"on": False, "brightness": None}, pixoo.get_status())

    def test_unsupported_read_is_skipped_afterwards(self, m):
        panel = FakeHw96Panel()
        panel.unsupported.add("Channel/GetOnOffScreen")
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)

        self.assertEqual({"on": None, "brightness": 30}, pixoo.get_status())
        panel.commands.clear()
        pixoo.get_status()
        self.assertEqual(["Channel/GetClockInfo"], panel.names())

    def test_legacy_reads_all_conf(self, m):
        panel = FakeLegacyPanel()
        m.post(LEGACY_URL, json=panel)
        pixoo = make_pixoo(API_LEGACY)

        self.assertEqual({"on": True, "brightness": 80}, pixoo.get_status())
        self.assertEqual(["Channel/GetAllConf"], panel.names())
        self.assertTrue(pixoo.get_state())
        self.assertEqual(80, pixoo.get_brightness())


@requests_mock.Mocker()
class TestPixooDrawing(unittest.TestCase):

    def test_hw96_resets_counter_and_counts_locally(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)

        pixoo.push()
        pixoo.push()

        self.assertEqual(
            ["Draw/GetHttpGifId", "Draw/ResetHttpGifId", "Draw/SendHttpGif", "Draw/SendHttpGif"], panel.names())
        self.assertEqual([1, 2], [body["PicID"] for body in panel.sent("Draw/SendHttpGif")])

    def test_legacy_continues_from_reported_pic_id(self, m):
        panel = FakeLegacyPanel(pic_id=5)
        m.post(LEGACY_URL, json=panel)
        pixoo = make_pixoo(API_LEGACY)

        pixoo.push()

        self.assertEqual(["Draw/GetHttpGifId", "Draw/SendHttpGif"], panel.names())
        self.assertEqual(6, panel.sent("Draw/SendHttpGif")[0]["PicID"])

    def test_counter_resets_at_limit(self, m):
        panel = FakeLegacyPanel(pic_id=30)
        m.post(LEGACY_URL, json=panel)
        pixoo = make_pixoo(API_LEGACY)

        pixoo.push()  # 31
        pixoo.push()  # would be 32: reset, then 1

        self.assertEqual([31, 1], [body["PicID"] for body in panel.sent("Draw/SendHttpGif")])
        self.assertEqual(1, len(panel.sent("Draw/ResetHttpGifId")))

    def test_failed_push_resyncs_counter(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.push()

        m.post(DIVOOM_URL, exc=requests.exceptions.ReadTimeout)
        with self.assertRaises(PixooConnectionError):
            pixoo.push()

        m.post(DIVOOM_URL, json=panel)
        panel.commands.clear()
        pixoo.push()
        self.assertEqual(["Draw/GetHttpGifId", "Draw/ResetHttpGifId", "Draw/SendHttpGif"], panel.names())
        self.assertEqual(1, panel.sent("Draw/SendHttpGif")[0]["PicID"])


@requests_mock.Mocker()
class TestPixooPayloads(unittest.TestCase):

    def test_invalid_payload_is_never_sent(self, m):
        m.post(DIVOOM_URL, json=FakeHw96Panel())
        pixoo = make_pixoo(API_DIVOOM)

        # This exact payload restarted a real hardware-96 panel.
        with self.assertRaises(PixooPayloadError):
            pixoo._request({"Command": 5})
        with self.assertRaises(PixooPayloadError):
            pixoo._request({"Command": "Channel/SetBrightness", "Brightness": True})
        with self.assertRaises(PixooPayloadError):
            pixoo._request({"Command": "Device/SetUTC", "Utc": 0})

        self.assertEqual(0, m.call_count)

    def test_template_strings_are_sent_as_integers(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)

        # Page ids come from rendered templates, so they arrive as strings.
        pixoo.set_custom_page("2")
        pixoo.set_visualizer("3")
        pixoo.set_clock("284")
        pixoo.set_brightness("40")

        self.assertEqual(
            [{"Command": "Channel/SetCustomPageIndex", "CustomPageIndex": 2},
             {"Command": "Channel/SetEqPosition", "EqPosition": 3},
             {"Command": "Channel/SetClockSelectId", "ClockId": 284},
             {"Command": "Channel/SetBrightness", "Brightness": 40}],
            panel.commands)

    def test_requests_are_spaced_out(self, m):
        m.post(DIVOOM_URL, json=FakeHw96Panel())
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.min_request_interval = 0.25

        with mock.patch("custom_components.divoom_pixoo.pixoo64._pixoo.time.sleep") as sleep:
            pixoo.set_brightness(30)
            pixoo.set_brightness(31)

        sleep.assert_called_once()
        self.assertGreater(sleep.call_args[0][0], 0.2)


@requests_mock.Mocker()
class TestPixooRestart(unittest.TestCase):

    def test_restart_restores_known_state(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.push()
        pixoo.set_clock(284)
        pixoo.set_channel(1)
        pixoo.set_brightness(30)
        pixoo.set_screen(True)

        panel.restart()
        panel.commands.clear()
        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            status = pixoo.get_status()

        self.assertEqual({"on": True, "brightness": 30}, status)
        self.assertEqual({"OnOff": 1, "Brightness": 30, "ClockId": 284, "SelectIndex": 1}, panel.state)
        self.assertEqual(
            ["Channel/GetAllConf",
             "Channel/SetClockSelectId", "Channel/SetIndex", "Channel/SetBrightness", "Channel/OnOffScreen",
             "Channel/GetAllConf", "Channel/GetOnOffScreen", "Channel/GetClockInfo"],
            panel.names())

        # The drawing counter starts over after a restart.
        panel.commands.clear()
        pixoo.push()
        self.assertEqual(["Draw/GetHttpGifId", "Draw/ResetHttpGifId", "Draw/SendHttpGif"], panel.names())

    def test_observed_state_is_what_gets_restored(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        panel.state["Brightness"] = 65  # changed in the Divoom app
        pixoo.get_status()

        panel.restart()
        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            pixoo.get_status()

        self.assertEqual(65, panel.state["Brightness"])

    def test_normal_packet_flag_growth_is_not_a_restart(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(30)

        panel.flag += 100  # other clients used the panel in between
        panel.commands.clear()
        pixoo.get_status()

        self.assertNotIn("Channel/SetBrightness", panel.names())

    def test_restart_detected_on_a_write_keeps_the_new_value(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(30)
        pixoo.set_screen(True)

        panel.restart()
        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            pixoo.set_brightness(80)
        self.assertEqual(80, panel.state["Brightness"])

        panel.restart()
        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            pixoo.set_screen(False)
        self.assertEqual(0, panel.state["OnOff"])
        # The brightness set before the second restart was restored too.
        self.assertEqual(80, panel.state["Brightness"])

    def test_restart_detected_on_a_push_resends_the_frame(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_clock(284)
        pixoo.set_brightness(30)
        pixoo.push()  # A drawn page replaces the clock face.

        panel.restart()
        panel.commands.clear()
        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            pixoo.push()

        names = panel.names()
        # The old clock face is not put back over the frame, and the frame is the last thing sent.
        self.assertNotIn("Channel/SetClockSelectId", names)
        self.assertEqual("Draw/SendHttpGif", names[-1])
        self.assertEqual(["Draw/SendHttpGif", "Channel/SetBrightness", "Draw/GetHttpGifId",
                          "Draw/ResetHttpGifId", "Draw/SendHttpGif"], names)
        self.assertEqual(1, panel.sent("Draw/SendHttpGif")[-1]["PicID"])
        self.assertEqual(30, panel.state["Brightness"])

    def test_restart_after_short_uptime_is_seen_after_a_failed_request(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(30)

        # The panel is down for a moment, then back after only 2 minutes of previous uptime.
        m.post(DIVOOM_URL, exc=requests.exceptions.ConnectionError)
        with self.assertRaises(PixooConnectionError):
            pixoo.get_status()
        panel.restart(seconds_since_boot=120)
        m.post(DIVOOM_URL, json=panel)

        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            status = pixoo.get_status()
        self.assertEqual(30, status["brightness"])
        self.assertEqual(30, panel.state["Brightness"])

    def test_failed_request_alone_is_not_a_restart(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(30)
        m.post(DIVOOM_URL, exc=requests.exceptions.ReadTimeout)
        with self.assertRaises(PixooConnectionError):
            pixoo.get_status()
        m.post(DIVOOM_URL, json=panel)
        panel.commands.clear()

        pixoo.get_status()

        self.assertNotIn("Channel/SetBrightness", panel.names())

    def test_buzzer_and_reboot_are_not_sent_twice(self, m):
        from datetime import timedelta
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo(API_DIVOOM)
        pixoo.set_brightness(30)
        panel.restart()
        from tests import fake_panels
        fake_panels._HANDLED.add("Device/PlayBuzzer")
        try:
            with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
                pixoo.play_buzzer(timedelta(milliseconds=500), timedelta(milliseconds=500), timedelta(seconds=3))
        finally:
            fake_panels._HANDLED.discard("Device/PlayBuzzer")
        self.assertEqual(1, len(panel.sent("Device/PlayBuzzer")))
        self.assertEqual(
            {"Command": "Device/PlayBuzzer", "ActiveTimeInCycle": 500, "OffTimeInCycle": 500, "PlayTotalTime": 3000},
            panel.sent("Device/PlayBuzzer")[0])


@requests_mock.Mocker()
class TestPixooLimits(unittest.TestCase):

    def test_huge_shapes_are_clipped(self, m):
        import time
        pixoo = make_pixoo(API_LEGACY)
        started = time.monotonic()
        pixoo.draw_filled_rectangle((-5, -5), (10 ** 9, 10 ** 9), (255, 0, 0))
        pixoo.draw_line((0, 0), (10 ** 9, 10 ** 9), (0, 255, 0))
        self.assertLess(time.monotonic() - started, 2)
        buffer = pixoo._Pixoo__buffer
        self.assertEqual([0, 255, 0], buffer[0:3])                 # line start
        self.assertEqual([255, 0, 0], buffer[3:6])                 # filled by the rectangle
        self.assertEqual(64 * 64 * 3, len(buffer))

    def test_one_rejected_read_does_not_fail_the_status(self, m):
        panel = FakeHw96Panel()

        def reply(request, context):
            data = panel(request, context)
            if request.json()["Command"] == "Channel/GetClockInfo":
                return {"ReturnCode": 1, "ReturnMessage": "command timeout"}
            return data
        m.post(DIVOOM_URL, json=reply)
        pixoo = make_pixoo(API_DIVOOM)

        self.assertEqual({"on": True, "brightness": None}, pixoo.get_status())

    def test_legacy_reply_without_status_is_unknown_not_split(self, m):
        m.post(LEGACY_URL, json={"error_code": 0})
        pixoo = make_pixoo(API_LEGACY)
        self.assertEqual({"on": None, "brightness": None}, pixoo.get_status())
        m.post(LEGACY_URL, json=FakeLegacyPanel())
        self.assertEqual({"on": True, "brightness": 80}, pixoo.get_status())


if __name__ == '__main__':
    unittest.main()
