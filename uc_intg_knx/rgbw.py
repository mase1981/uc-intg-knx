"""Conversion between UC light values (hue, saturation, brightness) and KNX RGBW (DPT 251.600).

The white channel carries the common (grey) component of the colour, so a
saturation of 0 drives only the white LED and a fully saturated colour drives
only RGB.
"""

import colorsys

Channels = tuple[int, int, int, int]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def hsv_to_rgbw(hue: float, saturation: float, brightness: int) -> Channels:
    """UC hue 0-360, saturation 0-100, brightness 0-255 -> (red, green, blue, white) each 0-255."""
    h = _clamp(float(hue), 0.0, 360.0) % 360.0 / 360.0
    s = _clamp(float(saturation), 0.0, 100.0) / 100.0
    v = _clamp(float(brightness), 0.0, 255.0) / 255.0
    red, green, blue = (round(c * 255.0) for c in colorsys.hsv_to_rgb(h, s, v))
    white = min(red, green, blue)
    return red - white, green - white, blue - white, white


def rgbw_to_hsv(red: int, green: int, blue: int, white: int) -> tuple[float, float, int]:
    """(red, green, blue, white) each 0-255 -> UC (hue 0-360, saturation 0-100, brightness 0-255)."""
    r = _clamp(red + white, 0, 255) / 255.0
    g = _clamp(green + white, 0, 255) / 255.0
    b = _clamp(blue + white, 0, 255) / 255.0
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    return h * 360.0, s * 100.0, round(v * 255.0)
