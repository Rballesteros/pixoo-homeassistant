import base64
import threading
import time
from datetime import timedelta
from enum import IntEnum

import requests
from PIL import Image, ImageOps

from ._api import (
    API_DIVOOM,
    PixooCommandError,
    PixooConnectionError,
    PixooError,
    PixooUnsupportedError,
    api_url,
    detect_api,
    parse_response,
    validate_payload,
)
from ._colors import get_rgb
from ._font import retrieve_glyph, retrieve_glyph_width, FONT_GICKO, FONT_PICO_8, FIVE_PIX, ELEVEN_PIX, CLOCK, PIX24

import logging
_LOGGER = logging.getLogger(__name__)

# Restart detection. PacketFlag starts from the panel's clock when its HTTP
# server starts and then grows by about 2 per request. A restart is assumed
# when it goes backwards, or jumps by more than REBOOT_FLAG_MARGIN plus
# REBOOT_FLAG_RATE packets per second since the previous reply (room for other
# clients). Right after a failed request any jump above
# REBOOT_FLAG_MARGIN_AFTER_FAILURE counts.
REBOOT_FLAG_MARGIN = 200
REBOOT_FLAG_MARGIN_AFTER_FAILURE = 20
REBOOT_FLAG_RATE = 2

# Commands that are not sent a second time when a restart is detected on them.
# Frame pushes are re-sent by the drawing code after the counter is re-synced.
_NO_RESEND = frozenset({
    'Draw/SendHttpGif', 'Draw/GetHttpGifId', 'Draw/ResetHttpGifId', 'Device/SysReboot', 'Device/PlayBuzzer',
})


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)

def clamp(value, minimum=0, maximum=255):
    if value > maximum:
        return maximum
    if value < minimum:
        return minimum

    return value


def clamp_color(rgb):
    return clamp(rgb[0]), clamp(rgb[1]), clamp(rgb[2])


def lerp(start, end, interpolant):
    return start + interpolant * (end - start)


def lerp_location(xy1, xy2, interpolant):
    return lerp(xy1[0], xy2[0], interpolant), lerp(xy1[1], xy2[1], interpolant)


def minimum_amount_of_steps(xy1, xy2):
    return max(abs(xy1[0] - xy2[0]), abs(xy1[1] - xy2[1]))


def rgb_to_hex_color(rgb):
    return f'#{rgb[0]:0>2X}{rgb[1]:0>2X}{rgb[2]:0>2X}'


def round_location(xy):
    return round(xy[0]), round(xy[1])


class Channel(IntEnum):
    FACES = 0
    CLOUD = 1
    VISUALIZER = 2
    CUSTOM = 3


class ImageResampleMode(IntEnum):
    PIXEL_ART = Image.NEAREST


class TextScrollDirection(IntEnum):
    LEFT = 0
    RIGHT = 1


class Pixoo:
    __refresh_counter_limit = 32
    timeout = 9
    # Minimum time between two requests. The panel handles one request at a time.
    min_request_interval = 0.25

    def __init__(self, address, size=64, debug=False, refresh_connection_automatically=True, api=None):
        """Create a Pixoo client.

        api is API_LEGACY or API_DIVOOM. When it is None the generation is
        detected now with a read-only probe; pass the stored value to skip that.
        The chosen endpoint is used for every request: there is no runtime
        fallback, and writes are never retried on another endpoint.
        """
        assert size in [16, 32, 64], \
            'Invalid screen size in pixels given. ' \
            'Valid options are 16, 32, and 64'

        self.refresh_connection_automatically = refresh_connection_automatically
        self.address = address
        self.debug = debug
        self.size = size

        # Total number of pixels
        self.pixel_count = self.size * self.size

        self.api = api if api is not None else detect_api(address)
        self.__url = api_url(address, self.api)
        self.__lock = threading.Lock()
        self.__last_request_at = 0.0
        self.__had_failure = False

        # Held by callers for a whole draw (clear() ... push()), so two pages
        # rendered from different threads don't mix in the shared buffer.
        self.render_lock = threading.RLock()

        # Drawing counter (PicID). Synced lazily before the first push.
        self.__counter = 0
        self.__counter_synced = False
        self.__buffers_send = 0

        # Restart detection: PacketFlag grows by about 2 per request and starts
        # from the panel's clock when its HTTP server starts.
        self.__last_packet_flag = None
        self.__last_packet_flag_at = None
        self.__restoring = False

        # Which status reads this firmware supports ('all_conf' or 'split').
        self.__status_source = None
        self.__unsupported = set()

        # A tool (noise meter, timer or stopwatch) that was started and has to
        # be stopped before something else is shown: (command, stop fields).
        self.__active_tool = None
        self.__text_shown = False

        # Last intended state: what Home Assistant set, or what was last read
        # from the panel. Re-applied after a detected restart.
        self.__known = {}

        # Prefill the buffer
        self.fill()


    def clear(self, rgb: object = get_rgb("black")) -> object:
        self.fill(rgb)

    def clear_rgb(self, r, g, b):
        self.fill_rgb(r, g, b)


    def draw_character_at_location_rgb(self, character, x=0, y=0, r=255, g=255,
                                       b=255):
        self.draw_character(character, (x, y), (r, g, b))

    def draw_filled_rectangle(self, top_left_xy=(0, 0), bottom_right_xy=(1, 1),
                              rgb=get_rgb("black")):
        # Clip to the screen first: off-screen pixels are ignored anyway, and a
        # huge rectangle would otherwise loop over every one of them.
        for y in range(max(top_left_xy[1], 0), min(bottom_right_xy[1], self.size - 1) + 1):
            for x in range(max(top_left_xy[0], 0), min(bottom_right_xy[0], self.size - 1) + 1):
                self.draw_pixel((x, y), rgb)

    def draw_filled_rectangle_from_top_left_to_bottom_right_rgb(self,
                                                                top_left_x=0,
                                                                top_left_y=0,
                                                                bottom_right_x=1,
                                                                bottom_right_y=1,
                                                                r=0, g=0, b=0):
        self.draw_filled_rectangle((top_left_x, top_left_y),
                                   (bottom_right_x, bottom_right_y), (r, g, b))

    def draw_image(self, image_path_or_object, xy=(0, 0),
                   image_resample_mode=ImageResampleMode.PIXEL_ART,
                   pad_resample=False):
        image = image_path_or_object if isinstance(image_path_or_object,
                                                   Image.Image) else Image.open(
            image_path_or_object)
        size = image.size
        width = size[0]
        height = size[1]

        # See if it needs to be scaled/resized to fit the display
        if width > self.size or height > self.size:
            if pad_resample:
                image = ImageOps.pad(image, (self.size, self.size),
                                     image_resample_mode)
            else:
                image.thumbnail((self.size, self.size), image_resample_mode)

            if self.debug:
                print(
                    f'[.] Resized image to fit on screen (saving aspect ratio): "{image_path_or_object}" ({width}, {height}) '
                    f'-> ({image.size[0]}, {image.size[1]})')

        # Convert the loaded image to RGBA
        rgba_image = image.convert('RGBA')

        # Iterate over all pixels in the image that are left and buffer them
        for y in range(image.size[1]):
            for x in range(image.size[0]):
                location = (x, y)
                placed_x = x + xy[0]
                if self.size - 1 < placed_x or placed_x < 0:
                    continue

                placed_y = y + xy[1]
                if self.size - 1 < placed_y or placed_y < 0:
                    continue

                if rgba_image.getpixel(location)[3] != 0:  # If the pixel is transparent, it won't be drawn.
                    self.draw_pixel((placed_x, placed_y),
                                    rgba_image.getpixel(location))

    def draw_image_at_location(self, image_path_or_object, x, y,
                               image_resample_mode=ImageResampleMode.PIXEL_ART):
        self.draw_image(image_path_or_object, (x, y), image_resample_mode)

    def draw_line(self, start_xy, stop_xy, rgb=get_rgb("white")):
        line = set()

        # Keep far-off-screen endpoints within reach so the loop stays small.
        low, high = -self.size, 2 * self.size
        start_xy = (clamp(start_xy[0], low, high), clamp(start_xy[1], low, high))
        stop_xy = (clamp(stop_xy[0], low, high), clamp(stop_xy[1], low, high))

        # Calculate the amount of steps needed between the points to draw a nice line
        amount_of_steps = minimum_amount_of_steps(start_xy, stop_xy)

        # Iterate over them and create a nice set of pixels
        for step in range(amount_of_steps):
            if amount_of_steps == 0:
                interpolant = 0
            else:
                interpolant = step / amount_of_steps

            # Add a pixel as a rounded location
            line.add(
                round_location(lerp_location(start_xy, stop_xy, interpolant)))

        # Draw the actual pixel line
        for pixel in line:
            self.draw_pixel(pixel, rgb)

    def draw_line_from_start_to_stop_rgb(self, start_x, start_y, stop_x, stop_y,
                                         r=255, g=255, b=255):
        self.draw_line((start_x, start_y), (stop_x, stop_y), (r, g, b))

    def draw_pixel(self, xy, rgb):
        # If it's not on the screen, we're not going to bother
        if xy[0] < 0 or xy[0] >= self.size or xy[1] < 0 or xy[1] >= self.size:
            if self.debug:
                limit = self.size - 1
                print(
                    f'[!] Invalid coordinates given: ({xy[0]}, {xy[1]}) (maximum coordinates are ({limit}, {limit})')
            return

        # Calculate the index
        index = xy[0] + (xy[1] * self.size)

        # Color it
        self.draw_pixel_at_index(index, rgb)

    def draw_pixel_at_index(self, index, rgb):
        # Validate the index
        if index < 0 or index >= self.pixel_count:
            if self.debug:
                print(f'[!] Invalid index given: {index} (maximum index is {self.pixel_count - 1})')
            return

        # Clamp the color, just to be safe
        rgb = clamp_color(rgb)

        # Move to place in array
        index = index * 3

        self.__buffer[index] = rgb[0]
        self.__buffer[index + 1] = rgb[1]
        self.__buffer[index + 2] = rgb[2]

    def draw_pixel_at_index_rgb(self, index, r, g, b):
        self.draw_pixel_at_index(index, (r, g, b))

    def draw_pixel_at_location_rgb(self, x, y, r, g, b):
        self.draw_pixel((x, y), (r, g, b))

    def draw_character(self, character, xy=(0, 0), rgb=get_rgb("white"), font=None):
        if font is None:
            font = FONT_PICO_8
        if hasattr(font, 'draw_character'):
            font.draw_character(self, character, xy, rgb)
            return

        matrix = retrieve_glyph(character, font)
        if matrix is not None:
            x_size = matrix[-1]
            for index, bit in enumerate(matrix):
                if bit == 1 and index != len(matrix) - 1:
                    local_x = index % x_size
                    local_y = int(index / x_size) # height of font
                    self.draw_pixel((xy[0] + local_x, xy[1] + local_y), rgb)

    def draw_text(self, text, xy=(0, 0), rgb=get_rgb("white"), font=None, align="left"):
        if font is None:
            font = FONT_PICO_8

        if hasattr(font, 'draw_text'):
            return font.draw_text(self, text, xy, rgb, align)

        y_offset = 0
        for line in text.split("\n"):
            if align == "center":
                x_offset = int(self.get_text_width(line, font) / 2) * -1
            elif align == "right":
                x_offset = self.get_text_width(line, font) * -1
            else:
                x_offset = 0
            
            for index, character in enumerate(line):
                if retrieve_glyph(character, font) is None:
                    _LOGGER.error("Unknown character '" + str(character) + "'.")
                    character = "?"

                self.draw_character(character, (x_offset + xy[0], y_offset + xy[1]), rgb, font)
                x_offset += retrieve_glyph(character, font)[-1] + 1
            
            # Since for now every character is at least smaller than the '0', this works.
            dummy_char = retrieve_glyph("0", font)
            if dummy_char and len(dummy_char) > 1 and dummy_char[-1] > 0:
                height = int((len(dummy_char)-1) / dummy_char[-1])
            else:
                height = 5
            y_offset += height+1

        return y_offset
    
    def get_text_width(self, text, font=None):
        if font is None:
            font = FONT_PICO_8

        if hasattr(font, 'get_text_width'):
            return font.get_text_width(text)

        length = 0
        for index, character in enumerate(text):
            length += retrieve_glyph_width(character, font) + 1

        return max(0, length - 1)

    def draw_text_at_location_rgb(self, text, x, y, r, g, b):
        self.draw_text(text, (x, y), (r, g, b))

    def fill(self, rgb=get_rgb("black")):
        self.__buffer = []
        rgb = clamp_color(rgb)
        for index in range(self.pixel_count):
            self.__buffer.extend(rgb)

    def fill_rgb(self, r, g, b):
        self.fill((r, g, b))

    def push(self):
        self.__send_buffer()

    def send_text(self, text, xy=(0, 0), color=get_rgb("white"), identifier=1,
                  font=2, width=64,
                  movement_speed=0,
                  direction=TextScrollDirection.LEFT):

        # Make sure the identifier is valid
        identifier = clamp(int(identifier), 0, 19)

        self._request({
            'Command': 'Draw/SendHttpText',
            'TextId': identifier,
            'x': int(xy[0]),
            'y': int(xy[1]),
            'dir': int(direction),
            'font': int(font),
            'TextWidth': int(width),
            'speed': int(movement_speed),
            'TextString': str(text),
            'color': rgb_to_hex_color(color)
        })
        # The text stays over whatever is drawn next until it is cleared.
        self.__text_shown = True

    def clear_text(self):
        """Remove text sent with send_text. Does nothing when none is showing."""
        shown, self.__text_shown = self.__text_shown, False
        if shown:
            try:
                self._request({'Command': 'Draw/ClearHttpText'})
            except PixooCommandError as error:
                _LOGGER.debug("Could not clear text on %s: %s", self.address, error)

    def set_brightness(self, brightness):
        brightness = clamp(int(brightness), 0, 100)
        self._request({
            'Command': 'Channel/SetBrightness',
            'Brightness': brightness
        })
        if brightness > 0:
            self.__known['brightness'] = brightness

    def set_channel(self, channel):
        channel = int(channel)
        self._request({
            'Command': 'Channel/SetIndex',
            'SelectIndex': channel
        })
        self.__known['channel'] = channel

    def set_clock(self, clock_id):
        clock_id = int(clock_id)
        self.__stop_tool()
        self._request({
            'Command': 'Channel/SetClockSelectId',
            'ClockId': clock_id
        })
        # Selecting a clock face also switches the panel to the faces channel.
        self.__known['clock'] = clock_id
        self.__known['channel'] = int(Channel.FACES)

    def set_custom_channel(self, index):
        self.set_custom_page(index)
        self.set_channel(3)

    def set_custom_page(self, index):
        self.__stop_tool()
        self._request({
            'Command': 'Channel/SetCustomPageIndex',
            'CustomPageIndex': int(index)
        })
        self.__forget_shown()

    def play_gif(self, gif_url):
        self.__stop_tool()
        self._request({
            'Command': 'Device/PlayTFGif',
            'FileType': 2,
            'FileName': str(gif_url)
        })
        self.__forget_shown()

    def set_face(self, face_id):
        self.set_clock(face_id)

    def set_screen(self, on=True):
        self._request({
            'Command': 'Channel/OnOffScreen',
            'OnOff': 1 if on else 0
        })
        self.__known['screen'] = 1 if on else 0

    def restart_device(self):
        self._request({
            'Command': 'Device/SysReboot'
        })
        self.__counter_synced = False

    def get_status(self):
        """Read the screen state and brightness.

        Returns {'on': bool or None, 'brightness': 0-100 or None}. None means
        the firmware does not report that value. Legacy firmware reports both
        in Channel/GetAllConf. Hardware-96 firmware answers GetAllConf with no
        fields, so the screen state comes from Channel/GetOnOffScreen and the
        brightness from Channel/GetClockInfo instead.
        """
        if self.__status_source != 'split':
            data = self._request({'Command': 'Channel/GetAllConf'})
            _LOGGER.debug("Device Data (%s): %s", self.address, data)
            if 'LightSwitch' in data or 'Brightness' in data:
                self.__status_source = 'all_conf'
                on = data.get('LightSwitch')
                brightness = data.get('Brightness')
                status = {
                    'on': on == 1 if _is_int(on) else None,
                    'brightness': brightness if _is_int(brightness) else None,
                }
                self.__remember_status(status)
                return status
            if self.api != API_DIVOOM:
                # Legacy firmware always has these fields; treat one odd reply as "unknown".
                return {'on': None, 'brightness': None}
            _LOGGER.info(
                "Pixoo at %s reports no status in Channel/GetAllConf; "
                "using Channel/GetOnOffScreen and Channel/GetClockInfo", self.address)
            self.__status_source = 'split'

        on = self.__read_field('Channel/GetOnOffScreen', 'OnOff')
        brightness = self.__read_field('Channel/GetClockInfo', 'Brightness')
        status = {'on': None if on is None else on == 1, 'brightness': brightness}
        if status['on'] is False or brightness == 0:
            # Hardware-96 firmware reports brightness 0 while the screen is
            # off. That is not the brightness setting, so don't report it.
            status['brightness'] = None
        self.__remember_status(status)
        return status

    def get_state(self):
        return self.get_status()['on']

    def get_brightness(self):
        return self.get_status()['brightness']

    def set_screen_off(self):
        self.set_screen(False)

    def set_screen_on(self):
        self.set_screen(True)

    def set_visualizer(self, equalizer_position):
        self.__stop_tool()
        self._request({
            'Command': 'Channel/SetEqPosition',
            'EqPosition': int(equalizer_position)
        })
        self.__forget_shown()

    def set_noise_meter(self, on=True):
        """Show the noise meter, which uses the panel's microphone."""
        self.__start_tool('Tools/SetNoiseStatus', {'NoiseStatus': 1}, {'NoiseStatus': 0}, on)

    def set_timer(self, minutes=0, seconds=0, start=True):
        """Show a countdown timer. The panel beeps when it reaches zero."""
        total = clamp(int(minutes), 0, 99) * 60 + clamp(int(seconds), 0, 5999)
        fields = {'Minute': min(total // 60, 99), 'Second': total % 60}
        self.__start_tool('Tools/SetTimer', {**fields, 'Status': 1}, {**fields, 'Status': 0}, start)

    def set_stopwatch(self, action='start'):
        """Show the stopwatch. action is 'start', 'stop' or 'reset'."""
        action = str(action).strip().lower()
        if action not in ('start', 'stop', 'reset'):
            raise ValueError(f"Unknown stopwatch action {action!r}; use start, stop or reset")
        if action == 'start':
            self.__start_tool('Tools/SetStopWatch', {'Status': 1}, {'Status': 0}, True)
        else:
            self._request({'Command': 'Tools/SetStopWatch', 'Status': 0 if action == 'stop' else 2})
            self.__active_tool = None
            self.__forget_shown()

    def set_scoreboard(self, blue=0, red=0):
        """Show the scoreboard with the given scores (0-999)."""
        self.__stop_tool()
        self._request({
            'Command': 'Tools/SetScoreBoard',
            'BlueScore': clamp(int(blue), 0, 999),
            'RedScore': clamp(int(red), 0, 999)
        })
        self.__forget_shown()

    def push_animation(self, frames, speed=100):
        """Upload an animation: frames is a list of size*size*3 RGB byte strings, speed is ms per frame.

        Each frame is one request and takes about 1.5 s on hardware 96.
        """
        frames = list(frames)
        if not 0 < len(frames) < 60:
            raise ValueError(f"An animation needs 1 to 59 frames, got {len(frames)}")
        self.__stop_tool()
        # Every animation starts a fresh ID; all its frames share it.
        self.__reset_counter()
        self.__counter = 1
        self.__counter_synced = True
        try:
            for offset, frame in enumerate(frames):
                self._request({
                    'Command': 'Draw/SendHttpGif',
                    'PicNum': len(frames),
                    'PicWidth': self.size,
                    'PicOffset': offset,
                    'PicID': self.__counter,
                    'PicSpeed': clamp(int(speed), 20, 10000),
                    'PicData': base64.b64encode(bytes(frame)).decode()
                })
                if not self.__counter_synced:
                    raise PixooConnectionError(f"Pixoo at {self.address} restarted while an animation was uploaded")
        except PixooError:
            self.__counter_synced = False
            raise
        self.__forget_shown()

    def __start_tool(self, command, start_fields, stop_fields, on):
        self.__stop_tool()
        self._request({'Command': command, **(start_fields if on else stop_fields)})
        self.__active_tool = (command, stop_fields) if on else None
        self.__forget_shown()

    def __stop_tool(self):
        """Stop a running noise meter, timer or stopwatch, and clear scrolling text, before showing something else."""
        self.clear_text()
        tool, self.__active_tool = self.__active_tool, None
        if tool is not None:
            try:
                self._request({'Command': tool[0], **tool[1]})
            except PixooCommandError as error:
                _LOGGER.debug("Could not stop %s on %s: %s", tool[0], self.address, error)

    # buzz_time 	Working time of buzzer in one cycle in milliseconds
    # idle_time		Idle time of buzzer in one cycle in milliseconds
    # total_time	Working total time of buzzer in milliseconds
    # This is according to the Divoom Docs.
    def play_buzzer(self, buzz_cycle_time: timedelta, idle_cycle_time: timedelta, total_time: timedelta):
        self._request({
            'Command': 'Device/PlayBuzzer',
            'ActiveTimeInCycle': round(buzz_cycle_time.total_seconds() * 1000),
            'OffTimeInCycle': round(idle_cycle_time.total_seconds() * 1000),
            'PlayTotalTime': round(total_time.total_seconds() * 1000)
        })

    def __clamp_location(self, xy):
        return clamp(xy[0], 0, self.size - 1), clamp(xy[1], 0, self.size - 1)

    def _request(self, payload):
        """Validate, send and check one command; return the reply dict.

        Requests are serialized and spaced by min_request_interval. Raises a
        PixooError subclass on any failure; invalid payloads are never sent.

        If the reply shows the panel restarted, the last known state is
        restored and the command is sent once more, so the caller's command is
        what ends up applied (and a read returns the restored state).
        """
        body = validate_payload(payload)
        command = payload['Command']
        data, restarted = self.__send(command, body)
        if restarted and not self.__restoring:
            self.__handle_restart()
            if command not in _NO_RESEND:
                data, _ = self.__send(command, body)
        return data

    def __send(self, command, body):
        """Send one validated body; return (reply, restart_detected)."""
        with self.__lock:
            wait = self.min_request_interval - (time.monotonic() - self.__last_request_at)
            if wait > 0:
                time.sleep(wait)
            try:
                # A new connection per request: a kept-alive one goes stale when the panel restarts.
                response = requests.post(
                    self.__url, data=body, headers={'Content-Type': 'application/json'}, timeout=self.timeout)
                data = parse_response(command, response)
            except requests.exceptions.RequestException as error:
                self.__had_failure = True
                raise PixooConnectionError(f"Pixoo command {command} to {self.address} failed: {error}") from error
            except PixooConnectionError:
                self.__had_failure = True
                raise
            finally:
                self.__last_request_at = time.monotonic()
            return data, self.__track_packet_flag(data)

    def __track_packet_flag(self, data):
        """Record PacketFlag; return True if the panel looks like it restarted."""
        flag = data.get('PacketFlag')
        if not _is_int(flag):
            return False
        now = time.monotonic()
        last, last_at = self.__last_packet_flag, self.__last_packet_flag_at
        self.__last_packet_flag, self.__last_packet_flag_at = flag, now
        after_failure, self.__had_failure = self.__had_failure, False
        if last is None:
            return False
        if flag < last:
            return True
        if after_failure:
            return flag - last > REBOOT_FLAG_MARGIN_AFTER_FAILURE
        return flag - last > REBOOT_FLAG_MARGIN + REBOOT_FLAG_RATE * (now - last_at)

    def __handle_restart(self):
        """Re-apply the last intended state after the panel restarted."""
        self.__counter_synced = False
        self.__active_tool = None
        known = dict(self.__known)
        _LOGGER.warning("Pixoo at %s restarted; restoring %s", self.address, known or "nothing (no known state)")
        self.__restoring = True
        try:
            if 'clock' in known:
                self._request({'Command': 'Channel/SetClockSelectId', 'ClockId': known['clock']})
            if 'channel' in known:
                self._request({'Command': 'Channel/SetIndex', 'SelectIndex': known['channel']})
            if 'brightness' in known:
                self._request({'Command': 'Channel/SetBrightness', 'Brightness': known['brightness']})
            if 'screen' in known:
                self._request({'Command': 'Channel/OnOffScreen', 'OnOff': known['screen']})
        except PixooError as error:
            _LOGGER.warning("Could not restore Pixoo state after restart: %s", error)
        finally:
            self.__restoring = False

    def __read_field(self, command, field):
        """Read one integer field, or None if the firmware doesn't support it."""
        if command in self.__unsupported:
            return None
        try:
            data = self._request({'Command': command})
        except PixooUnsupportedError:
            _LOGGER.info("Pixoo at %s does not support %s", self.address, command)
            self.__unsupported.add(command)
            return None
        except PixooCommandError as error:
            # One rejected read shouldn't make the whole panel look offline.
            _LOGGER.debug("Pixoo at %s rejected %s: %s", self.address, command, error)
            return None
        value = data.get(field)
        return value if _is_int(value) else None

    def __forget_shown(self):
        """Something other than a clock face is on screen now: don't restore the old face after a restart."""
        self.__known.pop('clock', None)
        self.__known.pop('channel', None)

    def __remember_status(self, status):
        if status['on'] is not None:
            self.__known['screen'] = 1 if status['on'] else 0
        if status['brightness'] and status['on'] is not False:
            self.__known['brightness'] = status['brightness']

    def __sync_counter(self):
        """Start a PicID sequence the panel will accept."""
        data = self._request({'Command': 'Draw/GetHttpGifId'})
        pic_id = data.get('PicId')
        if _is_int(pic_id) and not (self.refresh_connection_automatically and pic_id > self.__refresh_counter_limit):
            self.__counter = pic_id
        else:
            # Hardware-96 firmware acknowledges GetHttpGifId without a PicId,
            # so start a fresh sequence and count locally.
            self.__reset_counter()
        self.__counter_synced = True
        if self.debug:
            print('[.] Counter loaded and stored: ' + str(self.__counter))

    def __send_buffer(self):
        if self.debug:
            self.__counter = self.__counter + 1
            print(f'[.] Counter set to {self.__counter}')
            # Simulate this too I suppose
            self.__buffers_send = self.__buffers_send + 1
            return

        self.__stop_tool()
        picture = str(base64.b64encode(bytearray(self.__buffer)).decode())
        # Two attempts: if the panel turns out to have restarted while the
        # frame was sent, the counter is re-synced and the frame sent again.
        for _attempt in range(2):
            if not self.__counter_synced:
                self.__sync_counter()

            # Add to the internal counter
            self.__counter = self.__counter + 1

            # Check if we've passed the limit and reset the counter for the animation remotely
            if self.refresh_connection_automatically and self.__counter >= self.__refresh_counter_limit:
                self.__reset_counter()
                self.__counter = 1

            try:
                self._request({
                    'Command': 'Draw/SendHttpGif',
                    'PicNum': 1,
                    'PicWidth': self.size,
                    'PicOffset': 0,
                    'PicID': self.__counter,
                    'PicSpeed': 1000,
                    'PicData': picture
                })
            except PixooError:
                # Unknown whether the panel stored this ID; start clean next time.
                self.__counter_synced = False
                raise
            if self.__counter_synced:
                break
        self.__buffers_send = self.__buffers_send + 1
        self.__forget_shown()

    def __reset_counter(self):
        if self.debug:
            print(f'[.] Resetting counter remotely')
        self._request({
            'Command': 'Draw/ResetHttpGifId'
        })
        self.__counter = 0


__all__ = (Channel, ImageResampleMode, Pixoo, TextScrollDirection)
