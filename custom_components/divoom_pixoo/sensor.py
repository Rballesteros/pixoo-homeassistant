import asyncio
import base64
import logging
from asyncio import Task
from datetime import timedelta
from io import BytesIO

import requests
import voluptuous as vol
from PIL import Image, ImageEnhance
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform, config_validation as cv
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.template import Template, TemplateError
from urllib3.exceptions import NewConnectionError

from . import Pixoo
from .pixoo64._colors import get_rgb, CSS4_COLORS, render_color
from .const import DOMAIN, VERSION
from .pages._pages import special_pages
from .pixoo64 import API_DIVOOM, FontManager, PixooError
from .pixoo64._gif import DEFAULT_MAX_FRAMES, decode_gif
from .pixoo64._font import FONT_PICO_8, FONT_GICKO, FIVE_PIX, ELEVEN_PIX, CLOCK, PIX24



_LOGGER = logging.getLogger(__name__)

# Limits for user-supplied page data (pages can also arrive through the show_message service).
MAX_COMPONENTS = 256
MAX_SCROLLING_TEXTS = 4
MAX_PANEL_FONT = 255  # Divoom documents 0 to 7; its app uses higher numbers
MAX_SCROLLING_TEXT_LENGTH = 200
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_SIDE = 256
GIF_CACHE_SIZE = 4


def crop_image(img: Image.Image, crop) -> Image.Image:
    """Cut out part of an image. crop is [left, top, right, bottom] as fractions (0 to 1) of the original."""
    left, top, right, bottom = (min(max(float(value), 0.0), 1.0) for value in crop)
    if right <= left or bottom <= top:
        raise ValueError(f"crop {list(crop)} leaves nothing of the image")
    width, height = img.size
    box = (int(left * width), int(top * height), max(int(right * width), int(left * width) + 1),
           max(int(bottom * height), int(top * height) + 1))
    return img.crop(box)


def fetch_bytes(source: str, timeout: float) -> bytes:
    """Read an http(s) URL or a local file, refusing anything over MAX_IMAGE_BYTES."""
    if source.lower().startswith(("http://", "https://")):
        with requests.get(source, timeout=timeout, stream=True) as response:
            response.raise_for_status()
            content = response.raw.read(MAX_IMAGE_BYTES + 1, decode_content=True)
    else:
        with open(source, "rb") as file:
            content = file.read(MAX_IMAGE_BYTES + 1)
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError(f"{source} is larger than {MAX_IMAGE_BYTES} bytes")
    return content


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    async_add_entities([ Pixoo64(config_entry=config_entry, pixoo=hass.data[DOMAIN][config_entry.entry_id]["pixoo"]) ], True)


class Pixoo64(Entity):

    def __init__(self, pixoo: Pixoo, config_entry: ConfigEntry):
        # self._ip_address = ip_address
        self._pixoo = pixoo
        self._config_entry = config_entry
        self._pages = self._config_entry.options.get('pages_data', [])
        self._scan_interval = timedelta(seconds=int(self._config_entry.options.get('scan_interval', timedelta(seconds=15))))
        self._current_page_index = -1  # Start at -1 so that the first page is 0.
        self._attr_has_entity_name = True
        self._attr_name = 'Current Page'
        self._attr_extra_state_attributes = {'TotalPages': len(self._pages)}
        _LOGGER.debug("All pages for %s: %s", self._pixoo.address, self._pages)
        self._update_task: None | Task = None

    async def async_added_to_hass(self):
        platform = entity_platform.async_get_current_platform()
        # Register the buzz service
        platform.async_register_entity_service(
            'play_buzzer',
            {
                vol.Optional('buzz_cycle_time_millis'): cv.positive_int,
                vol.Optional('idle_cycle_time_millis'): cv.positive_int,
                vol.Optional('total_time'): cv.positive_int
            },
            "async_play_buzzer"
        )

        # Register the page service
        platform.async_register_entity_service(
            "show_message",
            {
                vol.Required('page_data'): dict,
                vol.Optional('duration'): cv.positive_int,
            },
            "async_show_message"
        )

        # Register the restart service
        platform.async_register_entity_service(
            'restart',
            {},
            "restart_device"
        )

        # # Register the update page service
        platform.async_register_entity_service(
            'update_page',
            {},
            "update_page"
        )

        # Continue with the setup
        if DOMAIN in self.hass.data:
            self.hass.data[DOMAIN].setdefault(self._config_entry.entry_id, {})['sensor'] =  self
        await self._async_next_page()

    async def async_will_remove_from_hass(self):
        """When entity is being removed from hass."""
        self.cancel_update_task()

    async def async_schedule_next_page(self, wait_time: float):
        _LOGGER.debug("Scheduling next page in %s seconds for %s", wait_time, self._pixoo.address)

        wait_time = max(1.0, float(wait_time))  # A zero wait would spin the event loop.

        async def task():
            try:
                await asyncio.sleep(wait_time)
                await self._async_next_page()
            except asyncio.CancelledError:
                _LOGGER.debug('Next page timer cancelled for %s', self._pixoo.address)
        # Using HA's async_create_task instead of asyncio.create_task because it's better for HA.
        # (canceled in the async_will_remove_from_hass method of this file)
        self._update_task = self._config_entry.async_create_background_task(self.hass, task(), "pixoo-next-page-timer")

    async def _async_next_page(self):
        """Show the next page. Whatever happens, make sure the rotation keeps going."""
        timer_before = self._update_task
        try:
            await self._async_show_next_page()
        except Exception:
            _LOGGER.exception("Error showing the next page for %s", self._pixoo.address)
        if self._update_task is timer_before and len(self._pages) > 0:
            # Nothing was scheduled (every page disabled, or an error): try again later.
            await self.async_schedule_next_page(self._scan_interval.total_seconds())

    async def _async_show_next_page(self):
        if self.hass.data[DOMAIN][self._config_entry.entry_id]['available'] is False:
            _LOGGER.debug("Device is not available. Not updating.")
            self.schedule_update_ha_state()
            await self.async_schedule_next_page(self._scan_interval.total_seconds())
            return
        _LOGGER.debug("Loading next page for %s", self._pixoo.address)

        if len(self._pages) == 0:
            return

        is_enabled = None
        iteration_count = 0
        self._current_page_index = (self._current_page_index + 1) % len(self._pages)
        while not is_enabled:
            if iteration_count >= len(self._pages):
                _LOGGER.info("All pages disabled. Not updating.")
                break

            self.page = self._pages[self._current_page_index]

            try:
                is_enabled = str(Template(str(self.page.get('enabled', 'true')), self.hass).async_render())
                is_enabled = is_enabled.lower() in ['true', 'yes', '1', 'on']
            except TemplateError as e:
                _LOGGER.error(f"Error rendering enable template: {e}")
                is_enabled = False

            if is_enabled:
                try:
                    duration = int(Template(str(self.page.get('duration', self._scan_interval.total_seconds())), self.hass).async_render())
                except (TemplateError, ValueError, TypeError) as e:
                    _LOGGER.error("Page duration could not be read, using the scan interval: %s", e)
                    duration = self._scan_interval.total_seconds()

                await self.async_schedule_next_page(duration)
                self.schedule_update_ha_state()
                try:
                    await self.hass.async_add_executor_job(self._render_page, self.page)
                except Exception as err:
                    # The next page is already scheduled, so rotation continues.
                    _LOGGER.error("Error rendering page for %s: %s", self._pixoo.address, err)
            else:
                self._current_page_index = (self._current_page_index + 1) % len(self._pages)
                iteration_count += 1

    def _render_page(self, page: dict):
        # One draw at a time: the rotation and the services share the panel's buffer.
        with self._pixoo.render_lock:
            self._render_page_locked(page)

    def _render_page_locked(self, page: dict):
        pixoo = self._pixoo
        pixoo.clear()

        font_manager = None
        if self.hass and DOMAIN in self.hass.data:
            font_manager = self.hass.data[DOMAIN].get(self._config_entry.entry_id, {}).get('font_manager')
        if font_manager is None:
            font_manager = FontManager.get_instance()

        page_type = page['page_type'].lower()
        if page_type in special_pages:
            special_pages[page_type](pixoo, self.hass, page, font_manager)
            pixoo.push()
        elif page_type == "channel":
            try:
                channel_id = Template(str(page['id']), self.hass).render()
            except TemplateError as e:
                _LOGGER.error(f"Error rendering channel id template: {e}")
                channel_id = page['id']
            pixoo.set_custom_page(channel_id)            
        elif page_type == "visualizer":
            try:
                visualizer_id = Template(str(page['id']), self.hass).render()
            except TemplateError as e:
                _LOGGER.error(f"Error rendering visualizer id template: {e}")
                visualizer_id = page['id']
            pixoo.set_visualizer(visualizer_id)            
        elif page_type == "clock":
            try:
                clock_id = Template(str(page['id']), self.hass).render()
            except TemplateError as e:
                _LOGGER.error(f"Error rendering clock id template: {e}")
                clock_id = page['id']
            pixoo.set_clock(clock_id)
        elif page_type == "gif":
            try:
                gif_url = Template(str(page['gif_url']), self.hass).render()
            except TemplateError as e:
                _LOGGER.error(f"Error rendering gif url template: {e}")
                gif_url = page['gif_url']
            if pixoo.api == API_DIVOOM:
                # Hardware 96 accepts a GIF URL but shows nothing, so decode it here and upload the frames.
                frames, speed = self._load_gif(str(gif_url), page.get('max_frames', DEFAULT_MAX_FRAMES))
                pixoo.push_animation(frames, speed)
            else:
                pixoo.play_gif(gif_url)
        elif page_type == "noise_meter":
            pixoo.set_noise_meter(True)
        elif page_type == "scoreboard":
            blue = Template(str(page.get('blue', 0)), self.hass).render()
            red = Template(str(page.get('red', 0)), self.hass).render()
            pixoo.set_scoreboard(int(float(blue)), int(float(red)))
        elif page_type == "timer":
            minutes = Template(str(page.get('minutes', 0)), self.hass).render()
            seconds = Template(str(page.get('seconds', 0)), self.hass).render()
            pixoo.set_timer(int(float(minutes)), int(float(seconds)))
        elif page_type == "stopwatch":
            pixoo.set_stopwatch(Template(str(page.get('action', 'start')), self.hass).render())
        elif page_type in ["custom", "components"]:
            variables = page.get('variables', {})
            rendered_variables = {}
            for var_name in variables:
                rendered_variables[var_name] = Template(str(variables[var_name]), self.hass).render()

            components: list = page['components'].copy()  # Copy the list so we can add new items to it.
            scrolling_texts = []  # Sent after the frame: the panel draws and scrolls these itself.
            for index, component in enumerate(components):

                if component['type'] == "text":
                    try:
                        rendered_text = str(Template(str(component['content']), self.hass).render(variables=rendered_variables))
                    except TemplateError as e:
                        _LOGGER.error("Template render error: %s", e)
                        rendered_text = "Template Error"

                    font_name = component.get('font', "")
                    font = font_manager.get_font(font_name)

                    rendered_color = render_color(component.get('color'), self.hass, variables=rendered_variables)

                    align = component.get('align', "").lower()

                    pixoo.draw_text(rendered_text, tuple(component['position']), rendered_color, font, align)

                elif component['type'] == "scrolling_text":
                    try:
                        rendered_text = str(Template(str(component['content']), self.hass).render(variables=rendered_variables))
                        rendered_color = render_color(component.get('color'), self.hass, variables=rendered_variables)
                    except TemplateError as e:
                        _LOGGER.error("Template render error: %s", e)
                        continue
                    rendered_text = rendered_text.strip()[:MAX_SCROLLING_TEXT_LENGTH]
                    if rendered_text and len(scrolling_texts) < MAX_SCROLLING_TEXTS:
                        position = component.get('position', [0, 0])
                        scrolling_texts.append({
                            "text": rendered_text,
                            # A slightly negative y lifts a font whose glyphs sit below their origin.
                            "xy": (min(max(int(position[0]), 0), 63), min(max(int(position[1]), -16), 63)),
                            "color": rendered_color,
                            "identifier": len(scrolling_texts) + 1,
                            "font": min(max(int(component.get('font', 2)), 0), MAX_PANEL_FONT),
                            "width": min(max(int(component.get('width', 64)), 16), 64),
                            "movement_speed": min(max(int(component.get('speed', 100)), 1), 1000),
                        })

                elif component['type'] == "image":
                    try:
                        if "image_path" in component:
                            # File
                            rendered_image_path = Template(str(component['image_path']), self.hass).render(variables=rendered_variables)
                            img = Image.open(rendered_image_path)
                        elif "image_url" in component:
                            # URL/Web
                            rendered_image_path = Template(str(component['image_url']), self.hass).render(variables=rendered_variables)
                            img = Image.open(BytesIO(fetch_bytes(str(rendered_image_path), pixoo.timeout)))
                        elif "image_data" in component:
                            # Base64
                            # Use a website like https://base64.guru/converter/encode/image to encode the image.
                            rendered_image_data = Template(str(component['image_data']), self.hass).render(variables=rendered_variables)
                            img = Image.open(BytesIO(base64.b64decode(rendered_image_data)))
                        else:
                            continue

                        # If neither width nor height is set, the image will be displayed in its original size.
                        # (If too big, it's handled in the _pixoo class)

                        # You can "see" the difference here: https://i.stack.imgur.com/bKlzT.png
                        rendered_resample_mode = str(Template(str(component.get('resample_mode', "box")), self.hass).render(variables=rendered_variables)).lower()
                        if rendered_resample_mode == "nearest" or rendered_resample_mode == "pixel_art":
                            resample_mode = Image.NEAREST
                        elif rendered_resample_mode == "bilinear":
                            resample_mode = Image.BILINEAR
                        elif rendered_resample_mode == "hamming":
                            resample_mode = Image.HAMMING
                        elif rendered_resample_mode == "bicubic":
                            resample_mode = Image.BICUBIC
                        elif rendered_resample_mode == "antialias" or rendered_resample_mode == "lanczos":
                            resample_mode = Image.LANCZOS
                        else:
                            resample_mode = Image.BOX

                        if component.get('crop'):
                            img = crop_image(img, component['crop'])

                        width = component.get('width')
                        height = component.get('height')
                        width = min(int(width), MAX_IMAGE_SIDE) if width else width
                        height = min(int(height), MAX_IMAGE_SIDE) if height else height

                        if width and height:
                            img = img.resize((width, height), resample_mode)
                        elif width or height:
                            img.thumbnail((100 if not width else width, 100 if not height else height), resample_mode)

                        sharpen = min(max(float(component.get('sharpen', 1)), 0.0), 3.0)
                        if sharpen != 1:
                            img = ImageEnhance.Sharpness(img.convert('RGB')).enhance(sharpen)

                        pixoo.draw_image(img, tuple(component['position']), image_resample_mode=resample_mode)
                    except TemplateError as e:
                        _LOGGER.error("Template render error: %s", e)
                    except NewConnectionError as e:
                        _LOGGER.error("Connection error: %s", e)
                    except TimeoutError as e:
                        _LOGGER.error("Timeout error: %s", e)
                    except (requests.exceptions.RequestException, OSError, ValueError, TypeError) as e:
                        # Skip this image; the rest of the page is still drawn.
                        _LOGGER.error("Could not load image: %s", e)

                elif component['type'] == "rectangle":
                    try:
                        rendered_color = render_color(component.get('color'), self.hass, variables=rendered_variables)

                        position = [
                            int(Template(str(position), self.hass).render(variables=rendered_variables)) for position in
                            component['position']
                        ]
                        size = [
                            int(Template(str(size), self.hass).render(variables=rendered_variables)) for size in
                            component['size']
                        ]

                        size = (size[0] - 1, size[1] - 1)

                        rendered_fill = bool(Template(str(component.get('filled', True)), self.hass).render(variables=rendered_variables))

                        if rendered_fill:
                            pixoo.draw_filled_rectangle(position, (position[0] + size[0], position[1] + size[1]), rendered_color)
                        else:
                            pixoo.draw_line(position, (position[0] + size[0], position[1]), rendered_color)
                            pixoo.draw_line((position[0] + size[0], position[1]), (position[0] + size[0], position[1] + size[1]), rendered_color)
                            pixoo.draw_line((position[0] + size[0], position[1] + size[1]), (position[0], position[1] + size[1]), rendered_color)
                            pixoo.draw_line((position[0], position[1] + size[1]), position, rendered_color)

                    except TemplateError as e:
                        _LOGGER.error("Template render error: %s", e)
                elif component["type"] == "templatable":
                    try:
                        rendered_list = list(Template(str(component.get("template", [])), self.hass).render(variables=rendered_variables))
                        if len(components) + len(rendered_list) > MAX_COMPONENTS:
                            _LOGGER.error("Page has more than %s components; ignoring the rest of a templatable.", MAX_COMPONENTS)
                            continue
                        for item in rendered_list[::-1]:  # Reverse the list so that the order is correct.
                            components.insert(index + 1, item)

                    except TemplateError as e:
                        _LOGGER.error("Template render error: %s", e)

            pixoo.push()
            for scrolling_text in scrolling_texts:
                pixoo.send_text(**scrolling_text)

    def _load_gif(self, source: str, max_frames) -> tuple:
        """Download and decode a GIF, remembering the last few so a rotation doesn't re-download them."""
        cache = self.__dict__.setdefault('_gif_cache', {})
        key = (source, int(max_frames))
        if key not in cache:
            frames = decode_gif(fetch_bytes(source, self._pixoo.timeout), self._pixoo.size, key[1])
            while len(cache) >= GIF_CACHE_SIZE:
                cache.pop(next(iter(cache)))
            cache[key] = frames
        return cache[key]

    # Service to show a message.
    async def async_show_message(self, page_data: dict, duration: int = -1):
        duration = timedelta(seconds=duration if duration >= 0 else self._scan_interval.total_seconds())

        if not page_data or not page_data.get('page_type'):
            _LOGGER.error("No page to render.")
            return

        def draw():
            self._render_page(page_data)

        # Stop the rotation timer first so the next page can't start while the message is drawn.
        had_timer = self._update_task is not None
        if had_timer:
            self.cancel_update_task()
        try:
            await self.hass.async_add_executor_job(draw)
        except (PixooError, requests.exceptions.RequestException, OSError, ValueError, KeyError) as err:
            # A clear message for the caller instead of a stack trace.
            raise HomeAssistantError(f"Could not show the page: {err!r}") from err
        finally:
            if had_timer:
                await self.async_schedule_next_page(duration.total_seconds())

    # Service to play the buzzer
    async def async_play_buzzer(self, buzz_cycle_time_millis: int = 500, idle_cycle_time_millis: int = 500, total_time: int = 3000):
        def buzz():
            self._pixoo.play_buzzer(timedelta(milliseconds=buzz_cycle_time_millis), timedelta(milliseconds=idle_cycle_time_millis), timedelta(milliseconds=total_time))

        await self.hass.async_add_executor_job(buzz)

    async def restart_device(self):
        def restart():
            self._pixoo.restart_device()

        await self.hass.async_add_executor_job(restart)

    async def update_page(self):
        if getattr(self, 'page', None) is None:
            return  # No page has been shown yet.

        def update_current_page():
            self._render_page(self.page)

        await self.hass.async_add_executor_job(update_current_page)

    def cancel_update_task(self):
        if self._update_task:
            self._update_task.cancel()
            _LOGGER.debug("Successfully canceled update task for %s", self._pixoo.address)

    @property
    def state(self):
        return self._current_page_index+1

    @property
    def available(self) -> bool | None:
        return self.hass.data[DOMAIN][self._config_entry.entry_id]['available']

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, str(self._config_entry.entry_id)) if self._config_entry is not None else (DOMAIN, "divoom")},
            name=self._config_entry.title,
            manufacturer="Divoom",
            model="Pixoo",
            sw_version=VERSION,
        )

    @property
    def unique_id(self):
        return "current_page_" + str(self._config_entry.entry_id)
