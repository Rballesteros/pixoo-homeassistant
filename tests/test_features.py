"""GIF decoding, animation upload and the panel's built-in tools."""
import unittest
from io import BytesIO

import requests_mock
from PIL import Image

from custom_components.divoom_pixoo.pixoo64 import API_DIVOOM, PixooConnectionError
from custom_components.divoom_pixoo.pixoo64._gif import MAX_FRAMES, decode_gif
from custom_components.divoom_pixoo.pixoo64._pixoo import Pixoo
from tests import IP_ADDRESS
from tests.fake_panels import FakeHw96Panel

DIVOOM_URL = f"http://{IP_ADDRESS}:9000/divoom_api"
FRAME_BYTES = 64 * 64 * 3


def make_gif(colors, size=(64, 64), duration=100):
    frames = [Image.new("RGB", size, color) for color in colors]
    out = BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=duration, loop=0)
    return out.getvalue()


def make_pixoo():
    pixoo = Pixoo(IP_ADDRESS, api=API_DIVOOM)
    pixoo.min_request_interval = 0
    return pixoo


class TestDecodeGif(unittest.TestCase):

    def test_frames_and_speed(self):
        frames, speed = decode_gif(make_gif([(255, 0, 0), (0, 255, 0), (0, 0, 255)], duration=200))
        self.assertEqual(3, len(frames))
        self.assertTrue(all(len(frame) == FRAME_BYTES for frame in frames))
        self.assertEqual(200, speed)
        self.assertGreater(frames[0][0], 200)   # first frame is red
        self.assertGreater(frames[2][2], 200)   # third frame is blue

    def test_long_animation_is_thinned_and_keeps_its_length(self):
        colors = [(i * 4, 0, 0) for i in range(60)]
        frames, speed = decode_gif(make_gif(colors, duration=50), max_frames=10)
        self.assertEqual(10, len(frames))
        self.assertEqual(300, speed)             # 60 x 50 ms spread over 10 frames

    def test_frame_limit_is_capped(self):
        frames, _ = decode_gif(make_gif([(i * 2, 0, 0) for i in range(100)]), max_frames=500)
        self.assertEqual(MAX_FRAMES, len(frames))

    def test_other_sizes_are_fitted(self):
        for size in ((16, 16), (200, 100)):
            with self.subTest(size=size):
                frames, _ = decode_gif(make_gif([(255, 255, 255), (9, 9, 9)], size=size))
                self.assertEqual(FRAME_BYTES, len(frames[0]))

    def test_still_image_is_one_frame(self):
        out = BytesIO()
        Image.new("RGB", (64, 64), (0, 0, 255)).save(out, format="PNG")
        frames, _ = decode_gif(out.getvalue())
        self.assertEqual(1, len(frames))

    def test_not_an_image(self):
        with self.assertRaises(OSError):
            decode_gif(b"not an image")


@requests_mock.Mocker()
class TestAnimationAndTools(unittest.TestCase):

    def test_animation_frames_share_one_id(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo()
        pixoo.push_animation([bytes(FRAME_BYTES)] * 3, speed=250)

        self.assertEqual(["Draw/ResetHttpGifId"] + ["Draw/SendHttpGif"] * 3, panel.names())
        sent = panel.sent("Draw/SendHttpGif")
        self.assertEqual([(3, 0, 1, 250), (3, 1, 1, 250), (3, 2, 1, 250)],
                         [(f["PicNum"], f["PicOffset"], f["PicID"], f["PicSpeed"]) for f in sent])

        # The next single frame gets a new ID.
        pixoo.push()
        self.assertEqual(2, panel.sent("Draw/SendHttpGif")[-1]["PicID"])

    def test_animation_frame_count_is_checked(self, m):
        pixoo = make_pixoo()
        for frames in ([], [bytes(FRAME_BYTES)] * 60):
            with self.assertRaises(ValueError):
                pixoo.push_animation(frames)
        self.assertEqual(0, m.call_count)

    def test_restart_during_an_animation_is_reported(self, m):
        panel = FakeHw96Panel()
        calls = []

        def reply(request, context):
            calls.append(request.json()["Command"])
            if calls == ["Draw/ResetHttpGifId", "Draw/SendHttpGif", "Draw/SendHttpGif"]:
                panel.restart()  # The panel restarts while the second frame is sent.
            return panel(request, context)
        m.post(DIVOOM_URL, json=reply)
        pixoo = make_pixoo()
        pixoo.set_brightness(30)
        calls.clear()

        with self.assertLogs("custom_components.divoom_pixoo.pixoo64._pixoo", level="WARNING"):
            with self.assertRaises(PixooConnectionError):
                pixoo.push_animation([bytes(FRAME_BYTES)] * 3)

        # The upload stopped at the restart; the third frame was never sent.
        self.assertEqual(2, len(panel.sent("Draw/SendHttpGif")))
        self.assertEqual(30, panel.state["Brightness"])

    def test_tools_send_typed_commands(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo()

        pixoo.set_noise_meter(True)
        pixoo.set_timer(1, 90)
        pixoo.set_stopwatch("start")
        pixoo.set_scoreboard(3, 2000)

        self.assertEqual([
            {"Command": "Tools/SetNoiseStatus", "NoiseStatus": 1},
            {"Command": "Tools/SetNoiseStatus", "NoiseStatus": 0},            # stopped before the timer
            {"Command": "Tools/SetTimer", "Minute": 2, "Second": 30, "Status": 1},
            {"Command": "Tools/SetTimer", "Minute": 2, "Second": 30, "Status": 0},
            {"Command": "Tools/SetStopWatch", "Status": 1},
            {"Command": "Tools/SetStopWatch", "Status": 0},
            {"Command": "Tools/SetScoreBoard", "BlueScore": 3, "RedScore": 999},
        ], panel.commands)

    def test_running_tool_is_stopped_before_a_page_is_drawn(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo()
        pixoo.set_noise_meter(True)
        panel.commands.clear()

        pixoo.push()
        pixoo.push()

        self.assertEqual({"Command": "Tools/SetNoiseStatus", "NoiseStatus": 0}, panel.commands[0])
        self.assertEqual(1, len(panel.sent("Tools/SetNoiseStatus")))

    def test_unknown_stopwatch_action(self, m):
        with self.assertRaises(ValueError):
            make_pixoo().set_stopwatch("explode")
        self.assertEqual(0, m.call_count)


if __name__ == '__main__':
    unittest.main()


@requests_mock.Mocker()
class TestScrollingText(unittest.TestCase):

    def test_text_is_cleared_before_the_next_frame(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo()
        pixoo.push()
        pixoo.send_text("A long title", (0, 48), (255, 255, 255), 1, 2, 64, 100)
        panel.commands.clear()

        pixoo.push()
        pixoo.push()

        self.assertEqual({"Command": "Draw/ClearHttpText"}, panel.commands[0])
        self.assertEqual(1, len(panel.sent("Draw/ClearHttpText")))

    def test_nothing_to_clear(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        pixoo = make_pixoo()
        pixoo.push()
        pixoo.clear_text()
        self.assertEqual([], panel.sent("Draw/ClearHttpText"))

    def test_text_payload(self, m):
        panel = FakeHw96Panel()
        m.post(DIVOOM_URL, json=panel)
        make_pixoo().send_text("Title", (0, 48), (255, 200, 0), 1, 2, 64, 80)
        self.assertEqual({
            "Command": "Draw/SendHttpText", "TextId": 1, "x": 0, "y": 48, "dir": 0, "font": 2,
            "TextWidth": 64, "speed": 80, "TextString": "Title", "color": "#FFC800",
        }, panel.sent("Draw/SendHttpText")[0])
