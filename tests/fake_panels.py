"""Fake Pixoo panels for requests_mock, built from replies recorded on real hardware.

FakeHw96Panel mimics a Pixoo 64 hardware-96 ("Pixoo-64 II") unit on firmware
from late 2026, as observed on a real panel (device ID replaced):

* port 9000 /divoom_api only; replies are wrapped in an envelope with
  DeviceId, PacketFlag, DeviceType, ReturnCode, ReturnMessage and WifiSingal;
* Channel/GetAllConf and Draw/GetHttpGifId succeed but return no fields;
* screen state comes from Channel/GetOnOffScreen, brightness from
  Channel/GetClockInfo, which reports Brightness 0 while the screen is off;
* Channel/SetClockSelectId also switches SelectIndex to 0;
* unknown commands answer ReturnCode 1 "Only accept JSON parameters";
* PacketFlag grows by 2 per request and restarts from the clock on reboot.
"""

DEVICE_ID = 100000001


class FakeHw96Panel:
    def __init__(self):
        self.flag = 1796372200
        self.state = {"OnOff": 1, "Brightness": 30, "ClockId": 284, "SelectIndex": 1}
        self.commands = []
        self.unsupported = set()

    def restart(self, seconds_since_boot=86400):
        """Simulate a firmware restart: settings fall back to defaults."""
        self.flag += seconds_since_boot
        self.state = {"OnOff": 1, "Brightness": 100, "ClockId": 57, "SelectIndex": 1}

    def __call__(self, request, context):
        body = request.json()
        command = body["Command"]
        self.commands.append(body)
        self.flag += 2
        state = self.state

        if command in self.unsupported or command not in _HANDLED:
            return {"ReturnCode": 1, "ReturnMessage": "Only accept JSON parameters"}

        fields = {}
        if command == "Channel/GetOnOffScreen":
            fields = {"OnOff": state["OnOff"]}
        elif command == "Channel/GetClockInfo":
            fields = {"Brightness": state["Brightness"] if state["OnOff"] else 0,
                      "ClockId": state["ClockId"] if state["OnOff"] else 258}
        elif command == "Channel/GetIndex":
            fields = {"SelectIndex": state["SelectIndex"]}
        elif command == "Channel/SetBrightness":
            state["Brightness"] = body["Brightness"]
        elif command == "Channel/OnOffScreen":
            state["OnOff"] = body["OnOff"]
        elif command == "Channel/SetClockSelectId":
            state["ClockId"] = body["ClockId"]
            state["SelectIndex"] = 0
        elif command == "Channel/SetIndex":
            state["SelectIndex"] = body["SelectIndex"]

        return {
            "Command": command,
            "DeviceId": DEVICE_ID,
            "PacketFlag": self.flag,
            "DeviceType": "Divoom",
            "ReturnCode": 0,
            "ReturnMessage": "",
            "WifiSingal": 0,
            **fields,
        }

    def sent(self, command):
        return [body for body in self.commands if body["Command"] == command]

    def names(self):
        return [body["Command"] for body in self.commands]


_HANDLED = {
    "Channel/GetAllConf", "Channel/GetIndex", "Channel/GetOnOffScreen", "Channel/GetClockInfo",
    "Channel/SetBrightness", "Channel/SetIndex", "Channel/SetClockSelectId", "Channel/SetCustomPageIndex",
    "Channel/OnOffScreen", "Channel/SetEqPosition", "Draw/GetHttpGifId", "Draw/ResetHttpGifId",
    "Draw/SendHttpGif", "Draw/SendHttpText", "Draw/ClearHttpText",
    "Tools/SetTimer", "Tools/SetStopWatch", "Tools/SetScoreBoard", "Tools/SetNoiseStatus",
}


class FakeLegacyPanel:
    """Older Pixoo 64 (hardware 90/92): port 80 /post, error_code replies, full GetAllConf."""

    def __init__(self, pic_id=5):
        self.pic_id = pic_id
        self.state = {"LightSwitch": 1, "Brightness": 80}
        self.commands = []

    def __call__(self, request, context):
        body = request.json()
        command = body["Command"]
        self.commands.append(body)
        if command == "Channel/GetAllConf":
            return {"error_code": 0, **self.state, "CurClockId": 182, "RotationFlag": 0}
        if command == "Draw/GetHttpGifId":
            return {"error_code": 0, "PicId": self.pic_id}
        if command == "Channel/OnOffScreen":
            self.state["LightSwitch"] = body["OnOff"]
        if command == "Channel/SetBrightness":
            self.state["Brightness"] = body["Brightness"]
        if command == "Channel/GetIndex":
            return {"error_code": 0, "SelectIndex": 0}
        return {"error_code": 0}

    def sent(self, command):
        return [body for body in self.commands if body["Command"] == command]

    def names(self):
        return [body["Command"] for body in self.commands]
