"""Transport rules for the Pixoo local HTTP API.

Divoom ships two generations of the local API, chosen by hardware revision:

* ``legacy``: port 80, ``POST /post``, replies carry ``error_code``.
  Older Pixoo 64 units (Divoom hardware 90/92).
* ``divoom_api``: port 9000, ``POST /divoom_api``, replies carry ``ReturnCode``,
  ``ReturnMessage``, ``DeviceId`` and ``PacketFlag``. Pixoo 64 hardware 96
  (sold as "Pixoo-64 II"); port 80 is closed on these units.

This module keeps everything about talking to either generation in one place:
which URL to use, which payloads are safe to send, and how to read a reply.
"""
import base64
import binascii
import json

import requests

API_LEGACY = "legacy"
API_DIVOOM = "divoom_api"
API_GENERATIONS = (API_LEGACY, API_DIVOOM)

_URL_TEMPLATES = {
    API_LEGACY: "http://{0}/post",
    API_DIVOOM: "http://{0}:9000/divoom_api",
}

# Hardware-96 firmware answers commands it does not know with this message.
UNKNOWN_COMMAND_MESSAGE = "Only accept JSON parameters"

# One 64x64 frame is ~16.5 KB of JSON. Hardware-96 firmware stalled and
# restarted when probed with much larger bodies, so refuse anything bigger.
MAX_BODY_BYTES = 20_000

# Every command this library sends, with the type of each field. Payloads are
# checked against this table before they leave Home Assistant: hardware-96
# firmware restarts when it receives, for example, a number where it expects
# the command string.
COMMAND_SCHEMAS = {
    "Channel/GetAllConf": {},
    "Channel/GetIndex": {},
    "Channel/GetOnOffScreen": {},
    "Channel/GetClockInfo": {},
    "Channel/SetBrightness": {"Brightness": int},
    "Channel/SetIndex": {"SelectIndex": int},
    "Channel/SetClockSelectId": {"ClockId": int},
    "Channel/SetCustomPageIndex": {"CustomPageIndex": int},
    "Channel/OnOffScreen": {"OnOff": int},
    "Channel/SetEqPosition": {"EqPosition": int},
    "Device/PlayTFGif": {"FileType": int, "FileName": str},
    "Device/PlayBuzzer": {"ActiveTimeInCycle": int, "OffTimeInCycle": int, "PlayTotalTime": int},
    "Device/SysReboot": {},
    "Tools/SetTimer": {"Minute": int, "Second": int, "Status": int},
    "Tools/SetStopWatch": {"Status": int},
    "Tools/SetScoreBoard": {"BlueScore": int, "RedScore": int},
    "Tools/SetNoiseStatus": {"NoiseStatus": int},
    "Draw/GetHttpGifId": {},
    "Draw/ResetHttpGifId": {},
    "Draw/SendHttpGif": {
        "PicNum": int, "PicWidth": int, "PicOffset": int, "PicID": int, "PicSpeed": int, "PicData": str,
    },
    "Draw/SendHttpText": {
        "TextId": int, "x": int, "y": int, "dir": int, "font": int, "TextWidth": int, "speed": int,
        "TextString": str, "color": str,
    },
    "Draw/ClearHttpText": {},
}


class PixooError(Exception):
    """Base class for every Pixoo API failure."""


class PixooPayloadError(PixooError, ValueError):
    """A payload failed validation and was not sent."""


class PixooConnectionError(PixooError):
    """The panel could not be reached, timed out, or answered with a non-200 status."""


class PixooProtocolError(PixooError):
    """The panel answered, but not with a well-formed API reply."""


class PixooCommandError(PixooError):
    """The panel rejected a command with a non-zero result code."""

    def __init__(self, command, code, message=""):
        self.command = command
        self.code = code
        self.message = message
        super().__init__(f"Pixoo command {command} failed ({code}): {message or 'no message'}")


class PixooUnsupportedError(PixooCommandError):
    """The firmware does not know this command."""


def api_url(address, api):
    """Return the endpoint URL for an API generation."""
    if api not in _URL_TEMPLATES:
        raise ValueError(f"Unknown Pixoo API generation: {api!r}")
    return _URL_TEMPLATES[api].format(address)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_payload(payload):
    """Check a payload against COMMAND_SCHEMAS and return it as a JSON body.

    Raises PixooPayloadError, before anything is sent, when the command is
    unknown, a field is missing, extra or of the wrong type, or the body is too
    large.
    """
    if not isinstance(payload, dict):
        raise PixooPayloadError("Payload must be a dict")

    command = payload.get("Command")
    if not isinstance(command, str):
        raise PixooPayloadError(f"Command must be a string, got {type(command).__name__}")
    schema = COMMAND_SCHEMAS.get(command)
    if schema is None:
        raise PixooPayloadError(f"Command {command} is not in the allowed command list")

    fields = set(payload) - {"Command"}
    missing = set(schema) - fields
    extra = fields - set(schema)
    if missing or extra:
        raise PixooPayloadError(
            f"{command}: missing fields {sorted(missing)}, unexpected fields {sorted(extra)}"
        )

    clean = {"Command": command}
    for field, expected in schema.items():
        value = payload[field]
        if expected is int:
            if not _is_int(value):
                raise PixooPayloadError(f"{command}.{field} must be an integer, got {value!r}")
            value = int(value)  # IntEnum -> plain int
        elif not isinstance(value, expected):
            raise PixooPayloadError(f"{command}.{field} must be {expected.__name__}, got {type(value).__name__}")
        clean[field] = value

    if command == "Draw/SendHttpGif":
        try:
            frame = base64.b64decode(clean["PicData"], validate=True)
        except (binascii.Error, ValueError) as error:
            raise PixooPayloadError(f"{command}.PicData is not valid base64") from error
        expected_size = clean["PicWidth"] * clean["PicWidth"] * 3
        if len(frame) != expected_size:
            raise PixooPayloadError(
                f"{command}.PicData decodes to {len(frame)} bytes, expected {expected_size}"
            )

    body = json.dumps(clean, separators=(",", ":"))
    if len(body.encode()) > MAX_BODY_BYTES:
        raise PixooPayloadError(f"{command}: body of {len(body.encode())} bytes exceeds {MAX_BODY_BYTES}")
    return body


def parse_response(command, response):
    """Turn an HTTP response into the reply dict, or raise a typed error.

    Both generations are accepted: a reply must carry ``error_code`` and/or
    ``ReturnCode``, every code present must be the integer 0.
    """
    if response.status_code != 200:
        raise PixooConnectionError(f"Pixoo command {command} returned HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as error:
        raise PixooProtocolError(f"Pixoo command {command} returned a non-JSON reply") from error
    if not isinstance(data, dict):
        raise PixooProtocolError(f"Pixoo command {command} returned {type(data).__name__}, expected an object")

    codes = [data[key] for key in ("error_code", "ReturnCode") if key in data]
    if not codes:
        raise PixooProtocolError(f"Pixoo command {command} reply has no result code")
    text_code = next((code for code in codes if isinstance(code, str)), None)
    if text_code is not None:
        # Legacy firmware reports some failures as text, e.g. "Request data illegal json".
        raise PixooCommandError(command, text_code, text_code)
    if not all(_is_int(code) for code in codes):
        raise PixooProtocolError(f"Pixoo command {command} reply has a non-integer result code: {codes}")

    failed = next((code for code in codes if code != 0), None)
    if failed is not None:
        message = data.get("ReturnMessage") or data.get("error_message") or ""
        if message == UNKNOWN_COMMAND_MESSAGE:
            raise PixooUnsupportedError(command, failed, message)
        raise PixooCommandError(command, failed, message)
    return data


def _probe(address, api, timeout):
    """Send a read-only command to one endpoint; return True if it answers like that generation."""
    expected_key = "error_code" if api == API_LEGACY else "ReturnCode"
    try:
        response = requests.post(
            api_url(address, api),
            data=validate_payload({"Command": "Channel/GetIndex"}),
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        data = parse_response("Channel/GetIndex", response)
    except (requests.exceptions.RequestException, PixooError):
        return False
    return expected_key in data


def detect_api(address, timeout=3.0):
    """Find out which API generation a panel speaks, using only a read.

    Returns API_LEGACY or API_DIVOOM. Raises PixooConnectionError when neither
    endpoint answers with a valid reply.
    """
    for api in API_GENERATIONS:
        if _probe(address, api, timeout):
            return api
    raise PixooConnectionError(f"No Pixoo API answered at {address} (tried port 80 /post and port 9000 /divoom_api)")
