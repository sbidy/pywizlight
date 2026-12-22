"""pywizlight integration."""

import asyncio
import contextlib
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union, cast

from pywizlight._version import __version__ as pywizlight_version
from pywizlight.bulblibrary import BulbType
from pywizlight.exceptions import (
    WizLightConnectionError,
    WizLightMethodNotFound,
    WizLightTimeOutError,
)
from pywizlight.models import DiscoveredBulb
from pywizlight.protocol import WizProtocol
from pywizlight.push_manager import PushManager
from pywizlight.rgbcw import hs2rgbcw, rgb2rgbcw
from pywizlight.scenes import SCENES, SCENES_BY_CLASS, SYNC_SCENES
from pywizlight.segments import (
    SEGMENT_SCENE_ID,
    SegmentStep,
    build_elm,
    steps_from_colors,
)
from pywizlight.utils import (
    get_source_ip,
    hex_to_percent,
    percent_to_hex,
    sign_request,
    to_wiz_json,
)
from pywizlight.vec import Vector

_LOGGER = logging.getLogger(__name__)


BulbResponse = Dict[str, Any]


PORT = 38899

# Progressive backoff config
# ===============================================================
# We send datagrams at 0, 0.75, 2.25, 5.25, 8.25, 11.25
# We wait up to 11s for the last response before declaring failure
# ================================================================
TIMEOUT = 13  # How long we will wait total
MAX_SEND_DATAGRAMS = 6  # The maximum datagrams we send
FIRST_SEND_INTERVAL = 0.75  # This is the first wait time
MAX_BACKOFF = 3  # This is how far we will backoff

PUSH_KEEP_ALIVE_INTERVAL = 20
MAX_TIME_BETWEEN_PUSH = PUSH_KEEP_ALIVE_INTERVAL + TIMEOUT


NEVER_TIME = -120.0

# Minimum dimming for bulbs that don't report minDimLevel in getModelConfig
DEFAULT_MIN_DIMMING = 10


RGB_ORDER = ["r", "g", "b"]
RGB_COLORS = set(RGB_ORDER)
RGBW_ORDER = ["r", "g", "b", "w"]
RGBW_COLORS = set(RGBW_ORDER)
RGBWW_ORDER = ["r", "g", "b", "c", "w"]
RGBWW_COLORS = set(RGBWW_ORDER)

_IGNORE_STATE_KEYS = {"mqttCd", "ts", "rssi"}
PIR_SOURCE = "pir"

WIZMOTE_BUTTON_MAP = {
    "wfa1": "on",
    "wfa2": "off",
    "wfa3": "night",
    "wfa8": "decrease_brightness",
    "wfa9": "increase_brightness",
    "wfa16": "1",
    "wfa17": "2",
    "wfa18": "3",
    "wfa19": "4",
}

ALWAYS_SEND_SRCS = set([PIR_SOURCE, *WIZMOTE_BUTTON_MAP])

HISTORY_RECIEVE = "receive"
HISTORY_SEND = "send"
HISTORY_PUSH = "push"
HISTORY_MSG_TYPES = (HISTORY_RECIEVE, HISTORY_SEND, HISTORY_PUSH)


def states_match(old: Dict[str, Any], new: Dict[str, Any]) -> bool:
    """Check if states match except for keys we do not want to callback on."""
    old_src = old.get("src")
    new_src = new.get("src")
    # Always send the update when there is a PIR change or button press.
    if new_src != old_src and (
        new_src in ALWAYS_SEND_SRCS or old_src in ALWAYS_SEND_SRCS
    ):
        return False
    for key, val in new.items():
        if key != "src" and old.get(key) != val and key not in _IGNORE_STATE_KEYS:
            return False
    return True


def _dual_head_state_index(device: Any) -> Optional[int]:
    """Convert a WiZ dual-head device number to a state list index."""
    if isinstance(device, int) and not isinstance(device, bool) and 1 <= device <= 2:
        return device - 1
    return None


def _rgb_in_range_or_raise(rgb: Tuple[Union[float, int], ...]) -> None:
    if not (0 <= rgb[0] < 256):
        raise ValueError("Red is not in range between 0-255.")
    if not (0 <= rgb[1] < 256):
        raise ValueError("Green is not in range between 0-255.")
    if not (0 <= rgb[2] < 256):
        raise ValueError("Blue is not in range between 0-255.")


def _validate_speed_or_raise(speed: int) -> None:
    if not 10 <= speed <= 200:
        raise ValueError("Value must be between 10 and 200")


def _validate_ratio_or_raise(ratio: int) -> None:
    if not 0 <= ratio <= 100:
        raise ValueError("Value must be between 0 and 100")


def _validate_fan_state_or_raise(state: int) -> None:
    if not 0 <= state <= 1:
        raise ValueError("Value must be between 0 and 1")


def _validate_fan_mode_or_raise(mode: int) -> None:
    if not 1 <= mode <= 2:
        raise ValueError("Value must be between 1 and 2")


def _validate_fan_speed_or_raise(speed: int, speed_range: Optional[int]) -> None:
    speed_range = speed_range if speed_range is not None else 6
    if not 1 <= speed <= speed_range:
        raise ValueError(f"Value must be between 1 and {speed_range}")


def _validate_fan_reverse_or_raise(reverse: int) -> None:
    if not 0 <= reverse <= 1:
        raise ValueError("Value must be between 0 and 1")


class PilotBuilder:
    """Set information for the bulb."""

    def __init__(
        self,
        warm_white: Optional[int] = None,
        cold_white: Optional[int] = None,
        speed: Optional[int] = None,
        scene: Optional[int] = None,
        rgb: Optional[Tuple[float, float, float]] = None,
        rgbw: Optional[Tuple[int, int, int, int]] = None,
        rgbww: Optional[Tuple[int, int, int, int, int]] = None,
        hucolor: Optional[Tuple[float, float]] = None,
        brightness: Optional[int] = None,
        colortemp: Optional[int] = None,
        state: Optional[bool] = None,
        ratio: Optional[int] = None,
        device: Optional[int] = None,
        segments: Optional[Sequence[SegmentStep]] = None,
        segment_colors: Optional[Sequence[Tuple[int, int, int]]] = None,
    ) -> None:
        """Set the parameter."""
        self.pilot_params: Dict[str, Any] = {}
        if segment_colors is not None:
            if segments is not None:
                raise ValueError("segments and segment_colors cannot be combined")
            segments = steps_from_colors(segment_colors)
        if segments is not None:
            colors = (rgb, rgbw, rgbww, hucolor, colortemp, warm_white, cold_white)
            if scene is not None or any(value is not None for value in colors):
                raise ValueError(
                    "segments cannot be combined with a scene, color or color temperature"
                )
            self._set_segments(segments)
        if state is not None:
            self.pilot_params["state"] = state
        if speed is not None:
            self._set_speed(speed)
        if ratio is not None:
            self._set_ratio(ratio)
        if scene is not None:
            self._set_scene(scene)
        if brightness is not None:
            self._set_brightness(brightness)
        if rgb is not None:
            self._set_rgb(rgb)
        elif rgbw is not None:
            self._set_rgbw(rgbw)
        elif rgbww is not None:
            self._set_rgbww(rgbww)
        elif colortemp is not None:
            self._set_colortemp(colortemp)
        elif hucolor is not None:
            self._set_hs_color(hucolor)
        if warm_white is not None:
            self._set_warm_white(warm_white)
        if cold_white is not None:
            self._set_cold_white(cold_white)
        if device is not None:
            self._set_device(device)

    def set_pilot_message(self, state: Optional[bool] = None) -> Dict:
        """Return the pilot message."""
        if state is not None:
            self.pilot_params["state"] = state
        return {"method": "setPilot", "params": self.pilot_params}

    def set_state_message(self, state: Optional[bool] = None) -> Dict:
        """Return the setState message"""
        if state is not None:
            self.pilot_params["state"] = state
        return {"method": "setState", "params": self.pilot_params}

    def _set_segments(self, segments: Sequence[SegmentStep]) -> None:
        """Set the segment color steps."""
        self.pilot_params["sceneId"] = SEGMENT_SCENE_ID
        self.pilot_params["elm"] = build_elm(segments)

    def _set_device(self, value: int) -> None:
        """Set the device id of the command."""
        if not 1 <= value < 4:
            raise ValueError("Device id must be 1 or 10")
        self.pilot_params["devices"] = value

    def _set_warm_white(self, value: int) -> None:
        """Set the value of the warm white led."""
        if not 0 <= value < 256:
            raise ValueError("Value must be between 0 and 255")
        self.pilot_params["w"] = value

    def _set_cold_white(self, value: int) -> None:
        """Set the value of the cold white led."""
        if not 0 <= value < 256:
            raise ValueError("Value must be between 0 and 255")
        self.pilot_params["c"] = value

    def _set_speed(self, value: int) -> None:
        """Set the effect changing speed (10-200)."""
        # This applies only to changing effects.
        _validate_speed_or_raise(value)
        self.pilot_params["speed"] = value

    def _set_ratio(self, value: int) -> None:
        """Set the ratio between the up and down light (1-100)."""
        _validate_ratio_or_raise(value)
        self.pilot_params["ratio"] = value

    def _set_scene(self, scene_id: int) -> None:
        """Set the scene by id."""
        if scene_id not in SCENES:
            # id not in SCENES !
            raise ValueError("Scene is not available.")
        self.pilot_params["sceneId"] = scene_id

    def _set_rgbw(self, rgbw: Tuple[int, int, int, int]) -> None:
        """Set the RGBW color state of the bulb."""
        _rgb_in_range_or_raise(rgbw)
        self.pilot_params.update({key: rgbw[idx] for idx, key in enumerate(RGB_ORDER)})
        self._set_warm_white(rgbw[3])

    def _set_rgbww(self, rgbww: Tuple[int, int, int, int, int]) -> None:
        """Set the RGBWW color state of the bulb."""
        _rgb_in_range_or_raise(rgbww)
        params = self.pilot_params
        params.update({key: rgbww[idx] for idx, key in enumerate(RGB_ORDER)})
        self._set_cold_white(rgbww[3])
        self._set_warm_white(rgbww[4])

    def _set_rgb(self, values: Tuple[float, float, float]) -> None:
        """Set the RGB color state of the bulb."""
        # Setup the tuples for the RGB values
        red, green, blue = values
        _rgb_in_range_or_raise(values)
        # Get the RGB+CW values
        rgb_out, cw = rgb2rgbcw(values)
        # Extract the RGB values
        params = self.pilot_params
        params.update({key: rgb_out[idx] for idx, key in enumerate(RGB_ORDER)})
        # No CW because of full RGB color
        if cw is not None:
            # Use the existing set_warm_white function to set the CW values
            self._set_warm_white(cw)

    def _set_hs_color(self, values: Tuple[float, float]) -> None:
        """Set the HS color state of the bulb."""
        # Transform the HS values to RGB+CW values
        rgb, cw = hs2rgbcw(values)
        _rgb_in_range_or_raise(rgb)
        # Set the RGB values
        params = self.pilot_params
        params.update({key: rgb[idx] for idx, key in enumerate(RGB_ORDER)})
        if cw is not None:
            # Use the existing set_warm_white function to set the CW values
            self._set_warm_white(cw)

    def _set_brightness(self, value: int) -> None:
        """Set the value of the brightness 0-255."""
        percent = hex_to_percent(value)
        if percent > 101:
            raise ValueError("Max value can be 100% with 255.")
        self.pilot_params["dimming"] = max(1, percent)

    def _set_colortemp(self, kelvin: int) -> None:
        """Set the color temperature for the white led in the bulb."""
        # normalize the kelvin values - should be removed
        self.pilot_params["temp"] = min(10000, max(1000, kelvin))


class PilotBuilderEx(PilotBuilder):
    """Set information for the bulb (extended)."""

    def __init__(
        self,
        light: "wizlight",
        /,
        *,
        warm_white: Optional[int] = None,
        cold_white: Optional[int] = None,
        speed: Optional[int] = None,
        scene: Optional[int] = None,
        rgb: Optional[Tuple[float, float, float]] = None,
        rgbw: Optional[Tuple[int, int, int, int]] = None,
        rgbww: Optional[Tuple[int, int, int, int, int]] = None,
        hucolor: Optional[Tuple[float, float]] = None,
        brightness: Optional[int] = None,
        colortemp: Optional[int] = None,
        state: Optional[bool] = None,
        ratio: Optional[int] = None,
        fan_state: Optional[int] = None,
        fan_mode: Optional[int] = None,
        fan_speed: Optional[int] = None,
        fan_reverse: Optional[int] = None,
    ) -> None:
        """Set the parameter."""
        super().__init__(
            warm_white=warm_white,
            cold_white=cold_white,
            speed=speed,
            scene=scene,
            rgb=rgb,
            rgbw=rgbw,
            rgbww=rgbww,
            hucolor=hucolor,
            brightness=brightness,
            colortemp=colortemp,
            state=state,
            ratio=ratio,
        )
        self._light = light
        if fan_state is not None:
            self._set_fan_state(fan_state)
        if fan_mode is not None:
            self._set_fan_mode(fan_mode)
        if fan_reverse is not None:
            self._set_fan_reverse(fan_reverse)
        if fan_speed is not None:
            self._set_fan_speed(fan_speed)

    def _set_fan_state(self, fan_state: int) -> None:
        """Set the fan state to on or off."""
        _validate_fan_state_or_raise(fan_state)
        self.pilot_params["fanState"] = fan_state

    def _set_fan_mode(self, fan_mode: int) -> None:
        """Set the fan mode to normal or breeze."""
        _validate_fan_mode_or_raise(fan_mode)
        self.pilot_params["fanMode"] = fan_mode

    def _set_fan_speed(self, fan_speed: int) -> None:
        """Set the fan speed."""
        _validate_fan_speed_or_raise(fan_speed, self._light.fanSpeedRange)
        self.pilot_params["fanSpeed"] = fan_speed

    def _set_fan_reverse(self, fan_reverse: int) -> None:
        """Set the fan to rotate normally (summer) or reverse (winter)."""
        _validate_fan_reverse_or_raise(fan_reverse)
        self.pilot_params["fanRevrs"] = fan_reverse


def _extract_bool(response: BulbResponse, key: str) -> Optional[bool]:
    return bool(response[key]) if key in response else None


def _extract_str(response: BulbResponse, key: str) -> Optional[str]:
    return str(response[key]) if key in response else None


def _extract_int(response: BulbResponse, key: str) -> Optional[int]:
    return int(response[key]) if key in response else None


class PilotParser:
    """Interpret the message from the bulb."""

    def __init__(self, pilotResult: BulbResponse) -> None:
        """Init the class."""
        self.pilotResult = pilotResult

    def get_state(self) -> Optional[bool]:
        """Return the state of the bulb."""
        return _extract_bool(self.pilotResult, "state")

    def get_source(self) -> Optional[str]:
        """Return the source of the state change."""
        return _extract_str(self.pilotResult, "src")

    def get_mac(self) -> Optional[str]:
        """Return MAC from the bulb."""
        return _extract_str(self.pilotResult, "mac")

    def get_power(self) -> Optional[float]:
        """Return power data from the bulb in watts."""
        milli_watts = _extract_int(self.pilotResult, "pc")
        return None if milli_watts is None else milli_watts / 1000

    def get_warm_white(self) -> Optional[int]:
        """Get the value of the warm white led."""
        return _extract_int(self.pilotResult, "w")

    def get_white_range(self) -> Optional[List[float]]:
        """Get the value of the whiteRange property."""
        if "whiteRange" in self.pilotResult:
            return [float(x) for x in self.pilotResult["whiteRange"]]
        return None

    def get_extended_white_range(self) -> Optional[List[float]]:
        """Get the value of the extended whiteRange property."""
        if "extRange" in self.pilotResult:
            return [float(x) for x in self.pilotResult["extRange"]]
        # New after v1.22 FW - "cctRange":[2200,2700,6500,6500]
        elif "cctRange" in self.pilotResult:
            return [float(x) for x in self.pilotResult["cctRange"]]
        return None

    def get_speed(self) -> Optional[int]:
        """Get the color changing speed."""
        return _extract_int(self.pilotResult, "speed")

    def get_ratio(self) -> Optional[int]:
        """Get the ratio between the up and down light."""
        return _extract_int(self.pilotResult, "ratio")

    def get_scene_id(self) -> Optional[int]:
        if "schdPsetId" in self.pilotResult:  # rhythm
            return 1000
        return self.pilotResult.get("sceneId")

    def get_scene(self) -> Optional[str]:
        """Get the current scene name."""
        scene_id = self.get_scene_id()
        if scene_id is None:
            return None
        return SCENES.get(scene_id)

    def get_cold_white(self) -> Optional[int]:
        """Get the value of the cold white led."""
        return _extract_int(self.pilotResult, "c")

    def get_rgb(self) -> Union[Tuple[None, None, None], Vector]:
        """Get the RGB color state of the bulb and turns it on."""
        state = self.pilotResult
        if RGB_COLORS.issubset(state):
            return tuple(int(state[val]) for val in RGB_ORDER)
        # no RGB color value was set
        return None, None, None

    def get_rgbw(self) -> Optional[Tuple[int, int, int, int]]:
        """Get the RGBW color of the device."""
        state = self.pilotResult
        if not RGBW_COLORS.issubset(state):
            return None
        return cast(
            Tuple[int, int, int, int], tuple(int(state[val]) for val in RGBW_ORDER)
        )

    def get_rgbww(self) -> Optional[Tuple[int, int, int, int, int]]:
        """Get the RGBWW color of the device."""
        state = self.pilotResult
        if not RGBWW_COLORS.issubset(state):
            return None
        return cast(
            Tuple[int, int, int, int, int],
            tuple(int(state[val]) for val in RGBWW_ORDER),
        )

    def get_brightness(self) -> Optional[int]:
        """Get the value of the brightness 0-255."""
        if "dimming" in self.pilotResult:
            return percent_to_hex(self.pilotResult["dimming"])
        return None

    def get_colortemp(self) -> Optional[int]:
        """Get the color temperature from the bulb."""
        return _extract_int(self.pilotResult, "temp")

    def get_fan_state(self) -> Optional[int]:
        """Get the the fan state."""
        return _extract_int(self.pilotResult, "fanState")

    def get_fan_mode(self) -> Optional[int]:
        """Get the the fan mode."""
        return _extract_int(self.pilotResult, "fanMode")

    def get_fan_speed(self) -> Optional[int]:
        """Get the the fan speed."""
        return _extract_int(self.pilotResult, "fanSpeed")

    def get_fan_reverse(self) -> Optional[int]:
        """Get the the fan rotation."""
        return _extract_int(self.pilotResult, "fanRevrs")

    def get_fan_speed_range(self) -> Optional[int]:
        """Get the value of the fanSpeed range property."""
        return _extract_int(self.pilotResult, "fanSpeed")


async def _send_udp_message_with_retry(
    message: str,
    transport: asyncio.DatagramTransport,
    response_future: asyncio.Future,
    ip: str,
    port: int,
) -> None:
    """Send a UDP message multiple times until we reach the maximum or a response is recieved."""
    data = message.encode("utf-8")
    send_wait = FIRST_SEND_INTERVAL
    total_waited = 0.0
    for send in range(MAX_SEND_DATAGRAMS):
        if transport is None or transport.is_closing() or response_future.done():
            return
        attempt = send + 1
        _LOGGER.debug(
            "%s: >> %s (%s/%s) backoff=%s",
            ip,
            data,
            attempt,
            MAX_SEND_DATAGRAMS,
            total_waited,
        )
        transport.sendto(data, (ip, port))
        await asyncio.sleep(send_wait)
        total_waited += send_wait
        send_wait = min(send_wait * 2, MAX_BACKOFF)


class WizHistory:
    """Create a history instance for diagnostics."""

    def __init__(self) -> None:
        """Init the diagnostics instance."""
        self._history: Dict[str, Dict] = {
            msg_type: {} for msg_type in HISTORY_MSG_TYPES
        }
        self._last_error: Optional[str] = None

    def get(self) -> Dict[str, Any]:
        return {**self._history, "last_error": self._last_error}

    def error(self, msg: str) -> None:
        self._last_error = msg

    def message(self, msg_type: str, decoded: Dict) -> None:
        if "method" in decoded:
            self._history[msg_type][decoded["method"]] = decoded


class wizlight:
    """Create an instance of a WiZ Light Bulb."""

    # default port for WiZ lights - 38899
    def __init__(
        self,
        ip: str,
        port: int = PORT,
        mac: Optional[str] = None,
        signing_key: Optional[str] = None,
    ) -> None:
        """Create instance with the IP address of the bulb.

        signing_key is the udp_signing_key from the WiZ app's local
        integration export. Newer firmware rejects unsigned setPilot
        requests without it.
        """
        self.ip = ip
        self.port = port
        self.signing_key = bytes.fromhex(signing_key) if signing_key else None
        self.state: List[Optional[PilotParser]] = []
        self.mac = mac
        self.bulbtype: Optional[BulbType] = None
        self.modelConfig: Optional[Dict] = None
        self.model_config_supported: Optional[bool] = None
        self.whiteRange: Optional[List[float]] = None
        self.extwhiteRange: Optional[List[float]] = None
        self.fanSpeedRange: Optional[int] = None
        self.transport: Optional[asyncio.DatagramTransport] = None
        self.protocol: Optional[WizProtocol] = None
        self.history = WizHistory()

        self.lock = asyncio.Lock()
        self.loop = asyncio.get_event_loop()
        self.push_callback: Optional[Callable[[List[Optional[PilotParser]]], None]] = (
            None
        )
        self.response_method: Optional[str] = None
        self.response_future: Optional[asyncio.Future] = None
        self.push_cancel: Optional[Callable] = None
        self.last_push: float = NEVER_TIME
        self.push_running: bool = False
        self.power_monitoring: Optional[bool] = None
        # Check connection removed as it did blocking I/O in the event loop

    @property
    def diagnostics(self) -> dict:
        """Get diagnostics for the device."""
        return {
            "state": [s.pilotResult if s else None for s in self.state],
            "white_range": self.whiteRange,
            "extended_white_range": self.extwhiteRange,
            "fan_speed_range": self.fanSpeedRange,
            "bulb_type": self.bulbtype.as_dict() if self.bulbtype else None,
            "last_push": self.last_push,
            "push_running": self.push_running,
            "version": pywizlight_version,
            "history": self.history.get(),
            "push_manager": PushManager().get().diagnostics,
        }

    @property
    def status(self, device: int = 0) -> Optional[bool]:
        """Return the status of the bulb: true = on, false = off."""
        if len(self.state) <= device or (state := self.state[device]) is None:
            return None
        return cast(PilotParser, state).get_state()

    # ------------------ Non properties -------------- #

    async def _ensure_connection(self) -> None:
        """Ensure we are connected over the current route."""
        if self.transport:
            if not self.transport.is_closing():
                source_ip = get_source_ip(self.ip)
                if (
                    source_ip is None
                    or self.transport.get_extra_info("sockname")[0] == source_ip
                ):
                    return
                _LOGGER.debug(
                    "%s: Source address changed to %s, reconnecting", self.ip, source_ip
                )
            self._close_connection()
        transport_proto = await self.loop.create_datagram_endpoint(
            lambda: WizProtocol(on_response=self._on_response, on_error=self._on_error),
            remote_addr=(self.ip, self.port),
        )
        self.transport = cast(asyncio.DatagramTransport, transport_proto[0])
        self.protocol = cast(WizProtocol, transport_proto[1])

        ip, port = self.transport.get_extra_info("peername")
        if (self.ip, self.port) != (ip, port):
            _LOGGER.debug("Resolved %s:%s to %s:%s", self.ip, self.port, ip, port)
            self.ip, self.port = ip, port

    def _close_connection(self) -> None:
        """Close the transport so the next request reconnects."""
        if self.transport:
            self.transport.close()
        self.transport = None
        self.protocol = None

    def register(self) -> None:
        """Call register to keep alive push updates."""
        if self.push_running:
            push_manager = PushManager().get()
            asyncio.create_task(self._async_send_register(push_manager.register_msg))
            self.loop.call_later(PUSH_KEEP_ALIVE_INTERVAL, self.register)

    async def _async_send_register(self, message: dict) -> None:
        """Send the registration message."""
        if source_ip := get_source_ip(self.ip):
            message = {**message, "params": {**message["params"], "phoneIp": source_ip}}
        try:
            await self.send(message)
        except (WizLightTimeOutError, WizLightConnectionError) as ex:
            _LOGGER.debug("%s: Registration for push updates failed: %s", self.ip, ex)

    async def start_push(
        self, callback: Optional[Callable[[List[Optional[PilotParser]]], None]]
    ) -> bool:
        """Start periodic register calls to get push updates via syncPilot."""
        _LOGGER.debug("Enabling push updates for %s", self.mac)
        self.push_callback = callback
        push_manager = PushManager().get()
        self.push_cancel = push_manager.register(self.mac, self._on_push)
        if not await push_manager.start(self.ip):
            return False
        self.push_running = True
        self.register()
        return True

    def set_discovery_callback(
        self, callback: Optional[Callable[[DiscoveredBulb], None]]
    ) -> None:
        """Set the callback for when a new device is discovered."""
        PushManager().get().set_discovery_callback(callback)

    def _on_push(self, resp: dict, addr: Tuple[str, int]) -> None:
        """Handle a syncPilot from the device."""
        self.history.message(HISTORY_PUSH, resp)
        new_state = resp["params"]
        if self.bulbtype and self.bulbtype.features.dual_head:
            state_index = _dual_head_state_index(new_state.get("devices"))
            is_zoned = len(self.state) > 1
            current_state = self.state[0] if self.state else None
            is_ratio = not is_zoned and (
                new_state.get("ratio") is not None
                or (current_state is not None and current_state.get_ratio() is not None)
            )
            if is_ratio:
                self.last_push = time.monotonic()
                old_state = current_state.pilotResult if current_state else None
                if old_state and states_match(old_state, new_state):
                    return
                self.state = [PilotParser(new_state)]
                if self.push_callback:
                    self.push_callback(self.state)
                return
            if state_index is not None:
                self.last_push = time.monotonic()
                while len(self.state) < 2:
                    self.state.append(None)
                old_head_state = self.state[state_index]
                old_state = old_head_state.pilotResult if old_head_state else None
                if old_state and states_match(old_state, new_state):
                    return
                self.state[state_index] = PilotParser(new_state)
                if self.push_callback:
                    self.push_callback(self.state)
                return
            if is_zoned:
                _LOGGER.debug(
                    "%s: Ignoring dual-head push without a valid devices index",
                    self.ip,
                )
                return

        self.last_push = time.monotonic()
        old_state = self.state[0].pilotResult if self.state and self.state[0] else None
        if old_state and states_match(old_state, new_state):
            return
        self.state = [PilotParser(new_state)]
        if self.push_callback:
            self.push_callback(self.state)

    def _on_response(self, message: bytes, addr: Tuple[str, int]) -> None:
        """Handle a response from the device."""
        _LOGGER.debug("%s: << %s", self.ip, message)
        if not self.response_future or self.response_future.done():
            return
        decoded_message = message.decode()
        try:
            decoded = json.loads(decoded_message)
        except json.JSONDecodeError as ex:
            _LOGGER.warning("%s: Failed to decode message: %s", self.ip, message)
            self.response_future.set_exception(
                WizLightConnectionError(
                    f"{self.ip}: Failed to decode json: {decoded_message}: {ex}"
                )
            )
            return
        if decoded.get("method") != self.response_method:
            # This may be a late arriving answer to a request
            # we retried since the device did not respond the first time
            _LOGGER.debug("%s: Ignoring unsolicted response: %s", self.ip, decoded)
            return
        self.response_future.set_result(decoded)

    def _on_error(self, exception: Optional[Exception]) -> None:
        """Handle a protocol error."""
        self.history.error(str(exception))
        if exception and self.response_future and not self.response_future.done():
            self.response_future.set_exception(exception)

    async def get_bulbtype(self) -> BulbType:
        """Return the bulb type as BulbType object."""
        if self.bulbtype is not None:
            return self.bulbtype

        bulb_config = await self.getBulbConfig()
        result = bulb_config["result"]
        white_range = await self.getExtendedWhiteRange()
        fan_speed_range = await self.getFanSpeedRange()
        white_to_color_ratio = None
        white_channels = None
        if "drvConf" in result:
            # For old FW < 1.22
            white_to_color_ratio, white_channels = result["drvConf"]
        module_name = result.get("moduleName")  # Not present in 1.8.0 firmware!
        fw_version = result.get("fwVersion")
        type_id = result.get("typeId")
        model_result = self.modelConfig["result"] if self.modelConfig else {}
        white_channels = model_result.get("nowc", white_channels)
        white_to_color_ratio = model_result.get("wcr", white_to_color_ratio)
        self.bulbtype = BulbType.from_data(
            module_name,
            white_range,
            fw_version,
            white_channels,
            white_to_color_ratio,
            fan_speed_range,
            type_id,
            sw_head=model_result.get("swHead"),
        )
        return self.bulbtype

    async def getWhiteRange(self) -> Optional[List[float]]:
        """Read the white range from the bulb."""
        if self.whiteRange is not None:
            return self.whiteRange

        resp = await self.getUserConfig()
        if resp is not None and "result" in resp:
            self.whiteRange = PilotParser(resp["result"]).get_white_range()

        return self.whiteRange

    async def getExtendedWhiteRange(self) -> Optional[List[float]]:
        """Read extended withe range from the RGB bulb."""
        if self.extwhiteRange is not None:
            return self.extwhiteRange

        # First for FW > 1.22
        resp = await self.getModelConfig()
        if resp is None or "result" not in resp:
            # For old FW < 1.22
            resp = await self.getUserConfig()

        if "result" in resp:
            self.extwhiteRange = PilotParser(resp["result"]).get_extended_white_range()

        return self.extwhiteRange

    async def getFanSpeedRange(self) -> Optional[int]:
        """Read fan speed range from the bulb."""
        if self.fanSpeedRange is not None:
            return self.fanSpeedRange

        # First for FW > 1.22
        resp = await self.getModelConfig()
        if resp is None or "result" not in resp:
            # For old FW < 1.22
            resp = await self.getUserConfig()

        if "result" in resp:
            self.fanSpeedRange = PilotParser(resp["result"]).get_fan_speed_range()

        return self.fanSpeedRange

    async def getSupportedScenes(self) -> List[str]:
        """Return the supported scenes based on type.

        Lookup: https://docs.pro.wizconnected.com
        """
        if self.bulbtype is None:
            await self.get_bulbtype()
        assert self.bulbtype  # Should have gotten set by get_bulbtype
        scenes = SCENES_BY_CLASS.get(self.bulbtype.bulb_type, [])
        model_result = self.modelConfig.get("result", {}) if self.modelConfig else {}
        if isinstance(algorithms := model_result.get("syncboxAlgos"), dict):
            return scenes + [
                name
                for scene_id, name in SYNC_SCENES.items()
                if str(scene_id) in algorithms
            ]
        # Older sync-box firmware does not advertise individual algorithms.
        if "syncboxIfaces" in model_result or "syncboxTvSize" in model_result:
            return scenes + list(SYNC_SCENES.values())
        return scenes

    async def turn_off(self, device: Optional[int] = None) -> None:
        """Turn the light off."""
        if device is None:
            await self.send({"method": "setPilot", "params": {"state": False}})
        else:
            await self.send(
                {"method": "setPilot", "params": {"devices": device, "state": False}}
            )

    async def reboot(self) -> None:
        """Reboot the bulb."""
        await self.send({"method": "reboot", "params": {}})

    async def reset(self) -> None:
        """Reset the bulb to factory defaults."""
        await self.send({"method": "reset", "params": {}})

    async def set_speed(self, speed: int) -> None:
        """Set the effect speed."""
        # If we have state: True in the setPilot, the speed does not change
        _validate_speed_or_raise(speed)
        await self.send({"method": "setPilot", "params": {"speed": speed}})

    async def set_ratio(self, ratio: int) -> None:
        """Set the ratio between the up and down light."""
        _validate_ratio_or_raise(ratio)
        await self.send({"method": "setPilot", "params": {"ratio": ratio}})

    async def turn_on(
        self, pilot_builder: PilotBuilder = PilotBuilder(), device: Optional[int] = None
    ) -> None:
        """Turn the light on with defined message.

        :param pilot_builder: PilotBuilder object to set the turn on state, defaults to PilotBuilder()
        :type pilot_builder: [type], optional
        :param device: The device index to control (for dual head), defaults to None
        :type device: int, optional
        """
        msg = pilot_builder.set_pilot_message(state=True)
        if device is not None:
            msg["params"]["devices"] = device
        await self.send(await self._clamp_dimming(msg))

    async def set_state(self, pilot_builder: PilotBuilder = PilotBuilder()) -> None:
        """Set the state of the bulb with defined message. Doesn't turn on the light.

        :param pilot_builder: PilotBuilder object to set the state, defaults to PilotBuilder()
        :type pilot_builder: [type], optional
        """
        # TODO: self.status could be None, in which case casting it to a bool might not be what we really want
        await self.send(
            await self._clamp_dimming(
                pilot_builder.set_state_message(bool(self.status))
            )
        )

    async def get_min_dimming(self) -> int:
        """Return the lowest dimming percentage the bulb supports."""
        model_config = await self.getModelConfig()
        model_result = model_config.get("result", {}) if model_config else {}
        return int(model_result.get("minDimLevel", DEFAULT_MIN_DIMMING))

    async def _clamp_dimming(self, msg: Dict) -> Dict:
        """Raise dimming in a pilot message to the bulb's minimum."""
        params = msg["params"]
        if "dimming" not in params:
            return msg
        min_dimming = await self.get_min_dimming()
        if params["dimming"] >= min_dimming:
            return msg
        return {**msg, "params": {**params, "dimming": min_dimming}}

    async def get_power(self) -> Optional[float]:
        """Get watts from the device."""
        if self.last_push + MAX_TIME_BETWEEN_PUSH < time.monotonic():
            if self.power_monitoring is not False:
                try:
                    resp = await self.send({"method": "getPower"})
                except WizLightMethodNotFound:
                    self.power_monitoring = False
                    return None
                if resp is not None and "result" in resp:
                    return resp["result"]["power"] / 1000
        return self.state[0].get_power() if self.state and self.state[0] else None

    # ---------- Fan Functions ------------
    async def fan_set_state(
        self,
        state: Optional[int] = None,
        mode: Optional[int] = None,
        speed: Optional[int] = None,
        reverse: Optional[int] = None,
    ) -> None:
        """Set the fan state.

        :param state: turn the fan on or off
        :param mode: set the fan mode to breeze or normal
        :param speed: set the fan speed
        :param reverse: set the fan rotation to reverse (winter mode) or normal
        """
        pilot_builder = PilotBuilderEx(
            self,
            fan_state=state,
            fan_speed=speed,
            fan_mode=mode,
            fan_reverse=reverse,
        )
        await self.send(pilot_builder.set_pilot_message())

    async def fan_turn_on(
        self,
        mode: Optional[int] = None,
        speed: Optional[int] = None,
    ) -> None:
        """Turn the fan on."""
        await self.fan_set_state(state=1, mode=mode, speed=speed)

    async def fan_turn_off(self) -> None:
        """Turn the fan off."""
        await self.fan_set_state(state=0)

    # ---------- Helper Functions ------------
    async def updateState(
        self, device: int = 0
    ) -> Optional[List[Optional[PilotParser]]]:
        """Update the bulb state.

        Note: Call this method before getting any other property.
        Also, call this method to update the current value for any property.
        getPilot - gets the current bulb state - no parameters need to be included
        {"method": "getPilot", "id": 24}
        """

        if self.last_push + MAX_TIME_BETWEEN_PUSH < time.monotonic():
            last_push_before_poll = self.last_push
            if self.bulbtype is None:
                await self.get_bulbtype()
                if self.last_push != last_push_before_poll:
                    return self.state

            resp = await self.send({"method": "getPilot", "params": {}})
            if self.last_push != last_push_before_poll:
                return self.state
            if resp is not None and "result" in resp:
                state = PilotParser(resp["result"])
            else:
                state = None

            if not self.bulbtype or not self.bulbtype.features.dual_head:
                self.state = [state]
                return self.state

            is_zoned = len(self.state) > 1
            current_state = self.state[0] if len(self.state) == 1 else None
            current_state_is_ratio = (
                current_state is not None and current_state.get_ratio() is not None
            )
            if not is_zoned and (
                (state is not None and state.get_ratio() is not None)
                or (state is None and current_state_is_ratio)
            ):
                self.state = [state]
                return self.state

            new_state: List[Optional[PilotParser]] = (
                self.state[:2] if is_zoned else [None, None]
            )
            while len(new_state) < 2:
                new_state.append(None)
            existing_first_index = (
                _dual_head_state_index(new_state[0].pilotResult.get("devices"))
                if new_state[0]
                else None
            )
            if state is not None and existing_first_index is None:
                new_state[0] = state

            for state_index in range(2):
                try:
                    indexed_resp = await self.send(
                        {"method": "getPilot", "params": {"devices": state_index}}
                    )
                except (WizLightConnectionError, WizLightTimeOutError):
                    if self.last_push != last_push_before_poll:
                        return self.state
                    break
                if self.last_push != last_push_before_poll:
                    return self.state
                indexed_result = (
                    indexed_resp.get("result") if indexed_resp is not None else None
                )
                if not isinstance(indexed_result, dict):
                    continue
                indexed_state = PilotParser(indexed_result)
                if _dual_head_state_index(indexed_result.get("devices")) == state_index:
                    new_state[state_index] = indexed_state
            self.state = new_state
        return self.state

    def _cache_mac_from_bulb_config(self, resp: BulbResponse) -> None:
        """Cache the mac when we fetch bulb config to avoid fetching it again."""
        if resp is not None and "result" in resp and self.mac is None:
            self.mac = PilotParser(resp["result"]).get_mac()

    async def getMac(self) -> Optional[str]:
        """Read the MAC from the bulb."""
        if not self.mac:
            await self.getBulbConfig()
        return self.mac

    async def getBulbConfig(self) -> BulbResponse:
        """Return the configuration from the bulb."""
        resp = await self.send({"method": "getSystemConfig", "params": {}})
        self._cache_mac_from_bulb_config(resp)
        return resp

    async def getModelConfig(self) -> Optional[BulbResponse]:
        """Return the new model capabilities from the bulb.
        Only available in bulb FW >1.22!
        """
        if self.modelConfig is None and self.model_config_supported is not False:
            try:
                self.modelConfig = await self.send(
                    {"method": "getModelConfig", "params": {}}
                )
            except WizLightMethodNotFound:
                self.model_config_supported = False
        return self.modelConfig

    async def getUserConfig(self) -> BulbResponse:
        """Return the user configuration from the bulb."""
        return await self.send({"method": "getUserConfig", "params": {}})

    async def lightSwitch(self) -> None:
        """Turn the light bulb on or off like a switch."""
        # first get the status
        states = await self.updateState()
        if not states or not states[0]:  # Did not get state, nothing to do
            return
        if states[0].get_state():
            # if the light is on - switch off
            await self.turn_off()
        else:
            # if the light is off - turn on
            await self.turn_on()

    async def fanSwitch(self) -> None:
        """Turn the fan on or off like a switch."""
        # first get the status
        states = await self.updateState()
        if not states or not states[0]:  # Did not get state, nothing to do
            return
        if states[0].get_fan_state():
            # if the light is on - switch off
            await self.fan_turn_off()
        else:
            # if the light is off - turn on
            await self.fan_turn_on()

    async def send(self, msg_dict: Dict) -> BulbResponse:
        """Serialize a dict to json and send it to device over UDP."""
        self.history.message(HISTORY_SEND, msg_dict)
        if self.signing_key:
            msg_dict = sign_request(msg_dict, self.signing_key)
        message = to_wiz_json(msg_dict)
        async with self.lock:
            await self._ensure_connection()
            assert self.transport is not None
            connection_failed = False
            self.response_method = msg_dict["method"]
            self.response_future = asyncio.Future()
            send_task = asyncio.create_task(
                _send_udp_message_with_retry(
                    message, self.transport, self.response_future, self.ip, self.port
                )
            )
            try:
                resp = await asyncio.wait_for(
                    asyncio.shield(self.response_future), timeout=TIMEOUT
                )
            except OSError as ex:
                connection_failed = True
                raise WizLightConnectionError(str(ex)) from ex
            except asyncio.TimeoutError:
                connection_failed = True
                _LOGGER.debug(
                    "%s: Timed out waiting for response to %s after %s tries.",
                    self.ip,
                    message,
                    MAX_SEND_DATAGRAMS,
                )
                raise WizLightTimeOutError("The request to the bulb timed out")
            finally:
                await asyncio.sleep(0)  # Try to let the task finish without cancelation
                if not send_task.done():
                    send_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await send_task
                if connection_failed:
                    self._close_connection()
        self.history.message(HISTORY_RECIEVE, resp)
        if "error" in resp:
            if resp["error"]["code"] == -32601:
                raise WizLightMethodNotFound("Method not found; maybe older bulb FW?")
            raise WizLightConnectionError(f"Error recieved: {resp['error']}")
        return resp

    async def async_close(self):
        """Close the transport."""
        self._async_close()

    def _async_close(self):
        self.push_running = False
        self._close_connection()
        if self.push_cancel:
            self.push_cancel()
            self.push_cancel = None

    def __del__(self):
        """Close the connection when the object is destroyed."""
        try:
            if (
                self.transport
                and not self.transport.is_closing()
                and self.loop
                and not self.loop.is_closed()
            ):
                self.loop.call_soon_threadsafe(self._async_close)
        except RuntimeError:
            pass

    def __repr__(self):
        """Return the representation of the bulb."""
        return f'{self.__class__.__name__}(ip="{self.ip}", port={self.port}, mac="{self.mac}")'
