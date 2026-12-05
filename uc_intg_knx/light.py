"""KNX light entity (on/off, dimming, color, color temperature, RGBW).

Value mapping: brightness 0-255 both sides; hue 0-360, saturation 0-100 both
sides; UC color_temperature (0-255) is mapped linearly to the Kelvin range.

A light with an ``rgbw_address`` (DPT 251.600) is driven from UC hue, saturation
and brightness through ``uc_intg_knx.rgbw``. Its colour is read back from, in
order: dedicated hue/saturation/brightness feedback addresses, combined RGBW
feedback, or the last commanded values.
"""

import logging
from typing import Any

from ucapi import StatusCodes, light
from ucapi_framework import LightEntity

from uc_intg_knx.config import KnxConfig
from uc_intg_knx.device import DEFAULT_MAX_KELVIN, DEFAULT_MIN_KELVIN, KnxDevice
from uc_intg_knx.knx_import import TYPE_LIGHT
from uc_intg_knx.rgbw import hsv_to_rgbw, rgbw_to_hsv

_LOG = logging.getLogger(__name__)


class KnxLight(LightEntity):
    def __init__(self, device_config: KnxConfig, device: KnxDevice, item: dict) -> None:
        self._device = device
        self._index = item["index"]
        self._has_switch = bool(item.get("address"))
        self._min_kelvin = int(item.get("min_kelvin", DEFAULT_MIN_KELVIN))
        self._max_kelvin = int(item.get("max_kelvin", DEFAULT_MAX_KELVIN))
        self._rgbw = bool(item.get("rgbw_address"))
        self._has_brightness_address = bool(item.get("brightness_address"))
        self._hue = 0.0
        self._sat = 0.0
        self._bri = 255
        self._on: bool | None = None

        features = [light.Features.ON_OFF, light.Features.TOGGLE]
        if item.get("brightness_address") or self._rgbw:
            features.append(light.Features.DIM)
        if (
            (item.get("hue_address") and item.get("saturation_address"))
            or item.get("color_address")
            or self._rgbw
        ):
            features.append(light.Features.COLOR)
        if item.get("color_temperature_address"):
            features.append(light.Features.COLOR_TEMPERATURE)

        entity_id = f"light.{device_config.identifier}.{self._index}"
        super().__init__(
            entity_id,
            item.get("name", f"Light {self._index}"),
            features,
            {light.Attributes.STATE: light.States.UNKNOWN, light.Attributes.BRIGHTNESS: 0},
            cmd_handler=self._handle_command,
        )
        self.subscribe_to_device(device)

    def _k2uc(self, kelvin: int) -> int:
        span = max(1, self._max_kelvin - self._min_kelvin)
        return max(0, min(255, round((kelvin - self._min_kelvin) / span * 255)))

    def _uc2k(self, value: int) -> int:
        return round(self._min_kelvin + max(0, min(255, value)) / 255 * (self._max_kelvin - self._min_kelvin))

    async def sync_state(self) -> None:
        if not self._device.available:
            self.update({light.Attributes.STATE: light.States.UNAVAILABLE})
            return
        xdev = self._device.xknx_device(self._index)
        if xdev is None:
            self.update({light.Attributes.STATE: light.States.UNKNOWN})
            return
        if self._rgbw:
            self._sync_rgbw(xdev)
            return
        on = xdev.state
        if on is None and xdev.current_brightness is not None:
            on = xdev.current_brightness > 0
        if on is None:
            self.update({light.Attributes.STATE: light.States.UNKNOWN})
            return
        attrs: dict[str, Any] = {light.Attributes.STATE: light.States.ON if on else light.States.OFF}
        if xdev.supports_brightness and xdev.current_brightness is not None:
            attrs[light.Attributes.BRIGHTNESS] = xdev.current_brightness
        if xdev.supports_hs_color and xdev.current_hs_color is not None:
            hue, sat = xdev.current_hs_color
            if hue is not None:
                attrs[light.Attributes.HUE] = round(hue)
            if sat is not None:
                attrs[light.Attributes.SATURATION] = round(sat)
        if xdev.supports_color_temperature and xdev.current_color_temperature is not None:
            attrs[light.Attributes.COLOR_TEMPERATURE] = self._k2uc(int(xdev.current_color_temperature))
        self.update(attrs)

    def _effective_on(self, xdev: Any) -> bool | None:
        on = xdev.state
        if on is None and xdev.current_brightness is not None:
            on = xdev.current_brightness > 0
        return self._on if on is None else on

    def _read_feedback(self, xdev: Any) -> int | None:
        """Fold KNX feedback into the retained colour; returns the fed-back brightness."""
        hue, sat, bri = xdev.hue.value, xdev.saturation.value, xdev.current_brightness
        if xdev.rgbw.initialized:
            color, white = xdev.current_color
            if color is not None:
                rgbw_hue, rgbw_sat, rgbw_bri = rgbw_to_hsv(*color, white or 0)
                if rgbw_bri > 0:
                    hue = rgbw_hue if hue is None else hue
                    sat = rgbw_sat if sat is None else sat
                bri = rgbw_bri if bri is None else bri
        if hue is not None:
            self._hue = float(hue)
        if sat is not None:
            self._sat = float(sat)
        if bri:
            self._bri = int(bri)
        return None if bri is None else int(bri)

    def _sync_rgbw(self, xdev: Any) -> None:
        fed_bri = self._read_feedback(xdev)
        on = self._effective_on(xdev)
        if on is None:
            self.update({light.Attributes.STATE: light.States.UNKNOWN})
            return
        if fed_bri is not None:
            brightness = fed_bri
        else:
            brightness = self._bri if on else 0
        self.update({
            light.Attributes.STATE: light.States.ON if on else light.States.OFF,
            light.Attributes.BRIGHTNESS: brightness,
            light.Attributes.HUE: round(self._hue),
            light.Attributes.SATURATION: round(self._sat),
        })

    async def _send_rgbw(self, xdev: Any, hue: float, sat: float, brightness: int) -> None:
        red, green, blue, white = hsv_to_rgbw(hue, sat, brightness)
        await xdev.set_color((red, green, blue), white)

    async def _rgbw_off(self, xdev: Any) -> None:
        if self._has_switch:
            await xdev.set_off()
        else:
            await xdev.set_color((0, 0, 0), 0)
        self._on = False

    async def _rgbw_on(self, xdev: Any, params: dict) -> None:
        if "color_temperature" in params and xdev.supports_color_temperature:
            await xdev.set_color_temperature(self._uc2k(int(params["color_temperature"])))
        self._read_feedback(xdev)
        wants_color = "hue" in params or "saturation" in params
        wants_brightness = "brightness" in params
        if wants_brightness and int(params["brightness"]) <= 0:
            await self._rgbw_off(xdev)
            return
        hue = float(params.get("hue", self._hue))
        sat = float(params.get("saturation", self._sat))
        bri = int(params["brightness"]) if wants_brightness else self._bri
        if not (wants_color or wants_brightness):
            if self._has_switch:
                await xdev.set_on()
            else:
                await self._send_rgbw(xdev, hue, sat, bri)
        else:
            if self._has_switch and self._effective_on(xdev) is not True:
                await xdev.set_on()
            if self._has_brightness_address:
                if wants_color:
                    await self._send_rgbw(xdev, hue, sat, 255)
                if wants_brightness:
                    await xdev.set_brightness(bri)
            else:
                await self._send_rgbw(xdev, hue, sat, bri)
        self._hue, self._sat, self._bri, self._on = hue, sat, bri, True

    async def _handle_rgbw_command(self, xdev: Any, cmd_id: str, params: dict) -> StatusCodes:
        if cmd_id == light.Commands.OFF:
            await self._rgbw_off(xdev)
        elif cmd_id == light.Commands.TOGGLE:
            if self._effective_on(xdev):
                await self._rgbw_off(xdev)
            else:
                await self._rgbw_on(xdev, {})
        elif cmd_id == light.Commands.ON:
            await self._rgbw_on(xdev, params)
        else:
            return StatusCodes.NOT_IMPLEMENTED
        await self.sync_state()
        return StatusCodes.OK

    async def _handle_command(self, entity: Any, cmd_id: str, params: dict | None = None, *_a: Any) -> StatusCodes:
        xdev = self._device.xknx_device(self._index)
        if xdev is None:
            return StatusCodes.SERVER_ERROR
        params = params or {}
        try:
            if self._rgbw:
                return await self._handle_rgbw_command(xdev, cmd_id, params)
            if cmd_id == light.Commands.OFF:
                await (xdev.set_off() if self._has_switch else xdev.set_brightness(0))
                return StatusCodes.OK
            if cmd_id == light.Commands.TOGGLE:
                await (xdev.set_off() if xdev.state else xdev.set_on())
                return StatusCodes.OK
            if cmd_id == light.Commands.ON:
                if "color_temperature" in params and xdev.supports_color_temperature:
                    await xdev.set_color_temperature(self._uc2k(int(params["color_temperature"])))
                if ("hue" in params or "saturation" in params) and xdev.supports_hs_color:
                    await xdev.set_hs_color((float(params.get("hue", 0)), float(params.get("saturation", 100))))
                if "brightness" in params and xdev.supports_brightness:
                    await xdev.set_brightness(int(params["brightness"]))
                elif not any(k in params for k in ("brightness", "hue", "saturation", "color_temperature")):
                    await (xdev.set_on() if self._has_switch else xdev.set_brightness(255))
                return StatusCodes.OK
            return StatusCodes.NOT_IMPLEMENTED
        except Exception as err:  # pylint: disable=broad-exception-caught
            _LOG.error("[%s] Light command error: %s", entity.id, err)
            return StatusCodes.SERVER_ERROR


def create_lights(device_config: KnxConfig, device: KnxDevice) -> list[KnxLight]:
    return [
        KnxLight(device_config, device, item)
        for item in device_config.entities if item.get("type") == TYPE_LIGHT
    ]
