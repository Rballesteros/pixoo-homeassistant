import base64
import unittest
from enum import IntEnum

import requests
import requests_mock

from custom_components.divoom_pixoo.pixoo64 import (
    API_DIVOOM,
    API_LEGACY,
    PixooCommandError,
    PixooConnectionError,
    PixooPayloadError,
    PixooProtocolError,
    PixooUnsupportedError,
    detect_api,
)
from custom_components.divoom_pixoo.pixoo64._api import MAX_BODY_BYTES, parse_response, validate_payload
from tests import IP_ADDRESS
from tests.fake_panels import FakeHw96Panel, FakeLegacyPanel

LEGACY_URL = f"http://{IP_ADDRESS}/post"
DIVOOM_URL = f"http://{IP_ADDRESS}:9000/divoom_api"


class FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class TestParseResponse(unittest.TestCase):

    def test_accepts_both_generations(self):
        self.assertEqual({"error_code": 0, "PicId": 3}, parse_response("X", FakeResponse({"error_code": 0, "PicId": 3})))
        reply = {"ReturnCode": 0, "ReturnMessage": "", "PacketFlag": 7, "OnOff": 1}
        self.assertEqual(reply, parse_response("X", FakeResponse(reply)))

    def test_unknown_command_is_unsupported(self):
        with self.assertRaises(PixooUnsupportedError):
            parse_response("X", FakeResponse({"ReturnCode": 1, "ReturnMessage": "Only accept JSON parameters"}))

    def test_other_failures_are_command_errors(self):
        for body in ({"ReturnCode": 1, "ReturnMessage": "command timeout"}, {"error_code": 1},
                     {"error_code": 0, "ReturnCode": 2}):
            with self.subTest(body=body):
                with self.assertRaises(PixooCommandError) as caught:
                    parse_response("X", FakeResponse(body))
                self.assertNotIsInstance(caught.exception, PixooUnsupportedError)

    def test_text_error_code_is_a_command_error(self):
        # Legacy firmware answers some bad requests with a text error_code.
        with self.assertRaises(PixooCommandError) as caught:
            parse_response("X", FakeResponse({"error_code": "Request data illegal json"}))
        self.assertIn("illegal json", str(caught.exception))

    def test_malformed_replies_are_protocol_errors(self):
        for body in ({}, {"ReturnCode": True}, {"ReturnCode": 0.5}, [0],
                     ValueError("not json")):
            with self.subTest(body=body):
                with self.assertRaises(PixooProtocolError):
                    parse_response("X", FakeResponse(body))

    def test_http_error_is_connection_error(self):
        with self.assertRaises(PixooConnectionError):
            parse_response("X", FakeResponse({"ReturnCode": 0}, status_code=500))


class TestValidatePayload(unittest.TestCase):

    def test_valid_payload_becomes_compact_json(self):
        class Direction(IntEnum):
            LEFT = 0

        body = validate_payload({
            "Command": "Draw/SendHttpText", "TextId": 1, "x": 0, "y": 0, "dir": Direction.LEFT, "font": 2,
            "TextWidth": 64, "speed": 0, "TextString": "hi", "color": "#FFFFFF",
        })
        self.assertIn('"dir":0', body)

    def test_rejects_bad_payloads(self):
        bad = [
            "not a dict",
            {"Command": 5},
            {"Command": None},
            {"Command": "Device/SetUTC", "Utc": 0},
            {"Command": "Channel/SetBrightness"},
            {"Command": "Channel/SetBrightness", "Brightness": 30, "Extra": 1},
            {"Command": "Channel/SetBrightness", "Brightness": True},
            {"Command": "Channel/SetBrightness", "Brightness": "30"},
            {"Command": "Channel/SetBrightness", "Brightness": 30.0},
            {"Command": "Device/PlayTFGif", "FileType": 2, "FileName": 5},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                with self.assertRaises(PixooPayloadError):
                    validate_payload(payload)

    def test_frame_data_must_match_width(self):
        frame = {"Command": "Draw/SendHttpGif", "PicNum": 1, "PicWidth": 64, "PicOffset": 0, "PicID": 1,
                 "PicSpeed": 1000}
        validate_payload({**frame, "PicData": base64.b64encode(bytes(64 * 64 * 3)).decode()})
        with self.assertRaises(PixooPayloadError):
            validate_payload({**frame, "PicData": base64.b64encode(bytes(10)).decode()})
        with self.assertRaises(PixooPayloadError):
            validate_payload({**frame, "PicData": "not base64!"})

    def test_rejects_oversized_body(self):
        with self.assertRaises(PixooPayloadError):
            validate_payload({
                "Command": "Draw/SendHttpText", "TextId": 1, "x": 0, "y": 0, "dir": 0, "font": 2,
                "TextWidth": 64, "speed": 0, "TextString": "x" * MAX_BODY_BYTES, "color": "#FFFFFF",
            })


@requests_mock.Mocker()
class TestDetectApi(unittest.TestCase):

    def test_legacy_panel(self, m):
        m.post(LEGACY_URL, json=FakeLegacyPanel())
        m.post(DIVOOM_URL, exc=requests.exceptions.ConnectionError)
        self.assertEqual(API_LEGACY, detect_api(IP_ADDRESS))

    def test_hardware_96_panel(self, m):
        m.post(LEGACY_URL, exc=requests.exceptions.ConnectionError)
        m.post(DIVOOM_URL, json=FakeHw96Panel())
        self.assertEqual(API_DIVOOM, detect_api(IP_ADDRESS))

    def test_other_web_server_on_port_80_is_ignored(self, m):
        m.post(LEGACY_URL, status_code=404, text="Not Found")
        m.post(DIVOOM_URL, json=FakeHw96Panel())
        self.assertEqual(API_DIVOOM, detect_api(IP_ADDRESS))

    def test_probe_is_read_only(self, m):
        m.post(LEGACY_URL, exc=requests.exceptions.ConnectionError)
        m.post(DIVOOM_URL, json=FakeHw96Panel())
        detect_api(IP_ADDRESS)
        self.assertEqual({"Channel/GetIndex"}, {r.json()["Command"] for r in m.request_history})

    def test_nothing_answers(self, m):
        m.post(LEGACY_URL, exc=requests.exceptions.ConnectTimeout)
        m.post(DIVOOM_URL, exc=requests.exceptions.ConnectionError)
        with self.assertRaises(PixooConnectionError):
            detect_api(IP_ADDRESS)


if __name__ == '__main__':
    unittest.main()
