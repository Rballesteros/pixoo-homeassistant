"""Decode a GIF (or any image Pillow can read) into raw frames for Draw/SendHttpGif.

Hardware-96 panels accept Device/PlayTFGif but show nothing, so animations are
decoded here and uploaded frame by frame instead.
"""
from io import BytesIO

from PIL import Image, ImageOps

# The panel takes fewer than 60 frames per animation; community libraries stay at 40.
MAX_FRAMES = 40
DEFAULT_MAX_FRAMES = 16
# Refuse absurd inputs before decoding thousands of frames.
MAX_SOURCE_FRAMES = 2000


def decode_gif(data: bytes, size: int = 64, max_frames: int = DEFAULT_MAX_FRAMES):
    """Return (frames, speed_ms).

    frames is a list of size*size*3 RGB byte strings. When the source has more
    than max_frames frames, frames are picked evenly across the whole loop and
    the speed is stretched so the loop keeps its length.
    """
    max_frames = max(1, min(int(max_frames), MAX_FRAMES))
    image = Image.open(BytesIO(data))
    count = getattr(image, "n_frames", 1)
    if count > MAX_SOURCE_FRAMES:
        raise ValueError(f"animation has {count} frames, more than {MAX_SOURCE_FRAMES}")

    if count <= max_frames:
        wanted = set(range(count))
    else:
        wanted = {int(index * count / max_frames) for index in range(max_frames)}

    frames = []
    total_ms = 0
    for index in range(count):
        image.seek(index)
        total_ms += image.info.get("duration") or 100
        if index in wanted:
            frames.append(_to_rgb_bytes(image, size))

    speed = round(total_ms / len(frames))
    return frames, max(20, min(speed, 10000))


def _to_rgb_bytes(image, size):
    frame = image.convert("RGBA")
    if frame.size != (size, size):
        # Small pixel art is scaled up with hard edges; larger images are averaged down.
        method = Image.NEAREST if max(frame.size) <= size else Image.BOX
        frame = ImageOps.pad(frame, (size, size), method, color=(0, 0, 0, 0))
    background = Image.new("RGBA", (size, size), (0, 0, 0, 255))
    background.alpha_composite(frame)
    return background.convert("RGB").tobytes()
