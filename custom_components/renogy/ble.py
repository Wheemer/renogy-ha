"""BLE communication module for Renogy devices."""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from types import ModuleType
from typing import Any, cast

from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak_retry_connector import clear_cache, establish_connection
from habluetooth.usage import HaBleakClientWithServiceCache
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from renogy_ble import ble as renogy_ble_module
from renogy_ble.ble import (
    INVERTER_DEVICE_ID,
    RenogyBleClient,
    RenogyBLEDevice,
    clean_device_name,
)

from .const import (
    DEFAULT_DEVICE_TYPE,
    DEFAULT_MAX_FAILURES,
    DEFAULT_NON_SHUNT_CONNECTION_MODE,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SHUNT_CONNECTION_MODE,
    DEFAULT_UNAVAILABLE_RETRY_INTERVAL,
    DeviceType,
    NonShuntConnectionMode,
    ShuntConnectionMode,
)
from .device_name import (
    detect_device_type_from_ble_name,
    detect_device_type_from_model,
    has_real_device_name,
)

# Check if write_register is available in the library.
try:
    renogy_ble_ble: ModuleType | None = importlib.import_module("renogy_ble.ble")
except ImportError:
    renogy_ble_ble = None

if renogy_ble_ble is not None:
    create_modbus_write_request = getattr(
        renogy_ble_ble, "create_modbus_write_request", None
    )
    HAS_WRITE_SUPPORT = create_modbus_write_request is not None
else:
    create_modbus_write_request = None
    HAS_WRITE_SUPPORT = False

try:
    renogy_ble_shunt: ModuleType | None = importlib.import_module("renogy_ble.shunt")
except ImportError:
    renogy_ble_shunt = None

if renogy_ble_shunt is not None:
    shunt_client_class = getattr(renogy_ble_shunt, "ShuntBleClient", None)
    shunt_find_valid_payload_window = getattr(
        renogy_ble_shunt, "_find_valid_payload_window", None
    )
    shunt_expected_payload_length = getattr(
        renogy_ble_shunt, "SHUNT_EXPECTED_PAYLOAD_LENGTH", None
    )
    shunt_notify_char_uuid = getattr(
        renogy_ble_shunt,
        "SHUNT_NOTIFY_CHAR_UUID",
        "0000c411-0000-1000-8000-00805f9b34fb",
    )
else:
    shunt_client_class = None
    shunt_find_valid_payload_window = None
    shunt_expected_payload_length = None
    shunt_notify_char_uuid = "0000c411-0000-1000-8000-00805f9b34fb"

LOAD_CONTROL_REGISTER = getattr(renogy_ble_module, "LOAD_CONTROL_REGISTER", 0x010A)
SHUNT_RECONNECT_DELAY_SECONDS = 10
SHUNT_FORCE_UPDATE_INTERVAL_SECONDS = 300
SHUNT_DISCONNECT_TIMEOUT_SECONDS = 5.0
SHUNT_STARTUP_READY_TIMEOUT_SECONDS = 30.0
BLE_FAILURE_CACHE_CLEAR_TIMEOUT_SECONDS = 5.0
BLE_CLIENT_CLOSE_TIMEOUT_SECONDS = 5.0
BLE_CONNECT_FAILURE_BACKOFF_SECONDS = 120.0
# The BT-TH advertises about every 30 seconds. During recovery, collect one
# complete advertising cycle so HA can choose from every available BLE path.
BLE_RECOVERY_DISCOVERY_WINDOW_SECONDS = 32.0
# The controller "pv" command carries the live telemetry used by HA control.
# Keep separate identity/config commands slower to reduce BLE/GATT load.
CONTROLLER_STATIC_REFRESH_INTERVAL_SECONDS = 120
CONTROLLER_TRANSIENT_ZERO_CONFIRMATIONS = 2
CONTROLLER_FAULT_COMMAND_NAME = "controller_faults"
CONTROLLER_FAULT_COMMAND = (3, 0x0121, 2)
CONTROLLER_FAULT_START_REGISTER = 0x0121
CONTROLLER_FAULT_WORD_COUNT = 2
CONTROLLER_LIVE_COMMAND_NAMES = ("pv",)
CONTROLLER_STATIC_COMMAND_NAMES = ("device_info", "device_id", "battery")
CONTROLLER_IDENTITY_COMMAND_NAME = "controller_identity"
CONTROLLER_IDENTITY_COMMAND = (3, 0x0014, 6)
CONTROLLER_IDENTITY_START_REGISTER = 0x0014
CONTROLLER_IDENTITY_WORD_COUNT = 6
CONTROLLER_STATIC_RESULT_KEYS = (
    "model",
    "device_id",
    "battery_type",
    "sw_version",
    "hw_version",
    "serial_number",
)


CONTROLLER_FAULT_NAMES = (
    "Battery overdischarge",
    "Battery overvoltage",
    "Battery undervoltage warning",
    "Load short circuit",
    "Load overload or overcurrent",
    "Controller temperature too high",
    "External temperature too high",
    "Solar overload",
    "Solar short circuit",
    "Solar overvoltage",
    "Solar reverse current",
    "Solar working point overvoltage",
    "Solar reverse protection",
    "Battery reverse polarity protection",
    "MOS short circuit",
    "Fan alarm",
    "Battery under temperature protection",
    "Battery over temperature protection",
    "Battery short circuit protection",
    "Anti-reverse battery connection protection",
)


def _modbus_crc(data: bytes | bytearray) -> tuple[int, int]:
    """Calculate the Modbus CRC16 bytes in wire order."""
    crc = 0xFFFF
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFF, (crc >> 8) & 0xFF


def _parse_controller_identity_response(raw_data: bytes) -> dict[str, Any] | None:
    """Parse the Rover software, hardware, and serial register block."""
    if len(raw_data) < 5 or raw_data[1] != 3:
        return None

    byte_count = raw_data[2]
    expected_byte_count = CONTROLLER_IDENTITY_WORD_COUNT * 2
    frame_length = 3 + byte_count + 2
    if byte_count != expected_byte_count or len(raw_data) < frame_length:
        return None

    crc_low, crc_high = _modbus_crc(raw_data[: 3 + byte_count])
    if raw_data[3 + byte_count : frame_length] != bytes((crc_low, crc_high)):
        return None

    payload = raw_data[3 : 3 + byte_count]
    words = [
        int.from_bytes(payload[offset : offset + 2], "big")
        for offset in range(0, len(payload), 2)
    ]
    return {
        "sw_version": f"V{words[0]}.{words[1] >> 8}.{words[1] & 0xFF}",
        "hw_version": f"V{words[2] & 0xFF}.{words[3] >> 8}.{words[3] & 0xFF}",
        "serial_number": str(int.from_bytes(payload[8:12], "big")),
    }


def _parse_controller_fault_response(raw_data: bytes) -> dict[str, Any] | None:
    """Parse controller alarm registers 0x0121 and 0x0122."""
    if len(raw_data) < 5 or raw_data[1] != 3:
        return None

    byte_count = raw_data[2]
    expected_byte_count = CONTROLLER_FAULT_WORD_COUNT * 2
    frame_length = 3 + byte_count + 2
    if byte_count != expected_byte_count or len(raw_data) < frame_length:
        return None

    crc_low, crc_high = _modbus_crc(raw_data[: 3 + byte_count])
    if raw_data[3 + byte_count : frame_length] != bytes((crc_low, crc_high)):
        return None

    fault_high = int.from_bytes(raw_data[3:5], "big")
    fault_low = int.from_bytes(raw_data[5:7], "big")
    fault_code = (fault_high << 16) | fault_low
    return {
        "controller_status": "fault" if fault_code else "normal",
        "controller_fault_code": fault_code,
        "controller_fault_high": fault_high,
        "controller_fault_low": fault_low,
        "controller_active_faults": [
            name
            for bit, name in enumerate(CONTROLLER_FAULT_NAMES)
            if fault_code & (1 << bit)
        ],
    }


class RenogyIntegrationBLEDevice(RenogyBLEDevice):
    """Renogy device with integration-owned controller diagnostics."""

    def update_parsed_data(
        self, raw_data: bytes, register: int, cmd_name: str = "unknown"
    ) -> bool:
        """Parse integration-owned diagnostics or defer to renogy-ble."""
        if (
            self.device_type == DeviceType.CONTROLLER.value
            and register == CONTROLLER_IDENTITY_START_REGISTER
            and cmd_name == CONTROLLER_IDENTITY_COMMAND_NAME
        ):
            parsed = _parse_controller_identity_response(raw_data)
            if parsed is None:
                return False
            self.parsed_data.update(parsed)
            return True

        if (
            self.device_type == DeviceType.CONTROLLER.value
            and register == CONTROLLER_FAULT_START_REGISTER
            and cmd_name == CONTROLLER_FAULT_COMMAND_NAME
        ):
            parsed = _parse_controller_fault_response(raw_data)
            if parsed is None:
                return False
            self.parsed_data.update(parsed)
            return True

        return super().update_parsed_data(raw_data, register, cmd_name)


class RenogyActiveBluetoothCoordinator(
    ActiveBluetoothDataUpdateCoordinator[dict[str, Any]]
):
    """Class to manage fetching Renogy BLE data via active connections."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        address: str,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        device_type: str = DEFAULT_DEVICE_TYPE,
        shunt_connection_mode: str = DEFAULT_SHUNT_CONNECTION_MODE,
        non_shunt_connection_mode: str = DEFAULT_NON_SHUNT_CONNECTION_MODE,
        max_failures: int = DEFAULT_MAX_FAILURES,
        unavailable_retry_interval: int = DEFAULT_UNAVAILABLE_RETRY_INTERVAL,
        model_hint: str | None = None,
        device_data_callback: Callable[[RenogyBLEDevice], Awaitable[None]]
        | None = None,
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass=hass,
            logger=logger,
            address=address,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_poll_device,
            mode=BluetoothScanningMode.ACTIVE,
            connectable=True,
        )
        self.device: RenogyBLEDevice | None = None
        self.scan_interval = scan_interval
        self.shunt_connection_mode = shunt_connection_mode
        self.non_shunt_connection_mode = non_shunt_connection_mode
        self.max_failures = max_failures
        self.unavailable_retry_interval = unavailable_retry_interval
        self.device_type = device_type
        self.model_hint = model_hint
        self.last_poll_time: datetime | None = None
        self.device_data_callback = device_data_callback
        self.logger.debug(
            "Initialized coordinator for %s as %s with %ss interval "
            "(%s shunt mode, %s non-shunt mode)",
            address,
            device_type,
            scan_interval,
            shunt_connection_mode,
            non_shunt_connection_mode,
        )
        self._ble_client = self._build_ble_client_for_type(device_type)
        self._shunt_listener_task: asyncio.Task[Any] | None = None
        self._shunt_startup_gate_complete = False
        self._last_sustained_shunt_push = 0.0
        self._last_sustained_shunt_data: dict[str, Any] = {}
        self._shunt_energy_client = (
            shunt_client_class() if shunt_client_class is not None else None
        )

        # Add required properties for Home Assistant CoordinatorEntity compatibility
        self.last_update_success = True
        self._update_listeners: list[Callable[[], None]] = []
        self.update_interval = timedelta(seconds=scan_interval)
        self._unsub_refresh = None
        self._active_bluetooth_unsub: Callable[[], None] | None = None
        self._request_refresh_task = None

        # Add connection lock to prevent multiple concurrent connections
        self._connection_lock = asyncio.Lock()
        self._firmware_update_in_progress = False
        self._connection_in_progress = False
        self._ble_backoff_until = 0.0
        self._recovery_ready_at = 0.0
        self._last_connect_failure_at = 0.0
        self._last_controller_static_attempt = 0.0
        self._last_controller_static_refresh = 0.0
        self._controller_transient_zero_count = 0
        self._last_controller_fault_code: int | None = None

        # Warn only once when the reported model contradicts the configured type
        self._model_mismatch_warned = False

    def _build_ble_client_for_type(self, device_type: str) -> RenogyBleClient:
        """Build a BLE client suitable for the configured device type."""
        scanner = bluetooth.async_get_scanner(self.hass)
        if (
            self._uses_intermittent_shunt_reads(device_type)
            and shunt_client_class is not None
        ):
            return cast(RenogyBleClient, shunt_client_class())

        if self._uses_intermittent_shunt_reads(device_type):
            self.logger.warning(
                "ShuntBleClient not available in installed renogy-ble; "
                "falling back to RenogyBleClient for %s",
                self.address,
            )
        return self._build_generic_ble_client(scanner)

    def _build_generic_ble_client(self, scanner: Any) -> RenogyBleClient:
        """Build the generic library client for the active device mode."""
        # Persistent sessions normally reconnect only once. Multiple connector
        # attempts during a BlueZ/USB failure can keep exercising an adapter
        # that is already being reset by the kernel.
        client_kwargs: dict[str, Any] = {"scanner": scanner, "max_attempts": 1}
        if self.device_type == DeviceType.INVERTER.value:
            client_kwargs["device_id"] = INVERTER_DEVICE_ID
        if self._uses_persistent_non_shunt_session():
            client_kwargs["transport_mode"] = (
                NonShuntConnectionMode.PERSISTENT_SESSION.value
            )

        return RenogyBleClient(**client_kwargs)

    def _client_transport_mode(self) -> str:
        """Return the active transport mode reported by the current BLE client."""
        return getattr(
            self._ble_client,
            "transport_mode",
            getattr(
                self._ble_client,
                "_transport_mode",
                NonShuntConnectionMode.INTERMITTENT.value,
            ),
        )

    def _controller_commands_for_poll(self) -> tuple[dict[str, Any] | None, bool]:
        """Return the controller command subset for this poll."""
        if self.device_type != DeviceType.CONTROLLER.value:
            return None, False

        commands_by_type = getattr(renogy_ble_module, "COMMANDS", {})
        controller_commands = commands_by_type.get(DeviceType.CONTROLLER.value)
        if not controller_commands:
            return None, False

        now = time.monotonic()
        last_static_attempt = self._last_controller_static_attempt
        static_due = (
            not self.data
            or last_static_attempt == 0.0
            or now - last_static_attempt >= CONTROLLER_STATIC_REFRESH_INTERVAL_SECONDS
        )

        command_names = list(CONTROLLER_LIVE_COMMAND_NAMES)
        if static_due:
            command_names.extend(CONTROLLER_STATIC_COMMAND_NAMES)

        commands = {
            name: controller_commands[name]
            for name in command_names
            if name in controller_commands
        }
        commands[CONTROLLER_FAULT_COMMAND_NAME] = CONTROLLER_FAULT_COMMAND
        if static_due:
            commands[CONTROLLER_IDENTITY_COMMAND_NAME] = CONTROLLER_IDENTITY_COMMAND
        return commands or None, static_due

    def _controller_static_data_refreshed(self, parsed_data: dict[str, Any]) -> bool:
        """Return whether this poll actually yielded controller static data."""
        return any(key in parsed_data for key in CONTROLLER_STATIC_RESULT_KEYS)

    def _stabilize_controller_live_data(
        self, parsed_data: dict[str, Any], previous_data: dict[str, Any]
    ) -> None:
        """Suppress one controller-originated open-circuit zero sample."""
        if self.device_type != DeviceType.CONTROLLER.value:
            return

        pv_power = parsed_data.get("pv_power")
        pv_current = parsed_data.get("pv_current")
        battery_current = parsed_data.get("battery_current")
        pv_voltage = parsed_data.get("pv_voltage")
        battery_voltage = parsed_data.get("battery_voltage")
        previous_power = previous_data.get("pv_power")
        values = (
            pv_power,
            pv_current,
            battery_current,
            pv_voltage,
            battery_voltage,
            previous_power,
        )
        if not all(isinstance(value, (int, float)) for value in values):
            self._controller_transient_zero_count = 0
            return

        numeric_pv_voltage = float(cast(int | float, pv_voltage))
        numeric_battery_voltage = float(cast(int | float, battery_voltage))
        numeric_previous_power = float(cast(int | float, previous_power))

        open_circuit_zero = (
            pv_power == 0
            and pv_current == 0
            and battery_current == 0
            and numeric_previous_power > 0
            and numeric_pv_voltage > numeric_battery_voltage + 2
        )
        if not open_circuit_zero:
            self._controller_transient_zero_count = 0
            return

        self._controller_transient_zero_count += 1
        if (
            self._controller_transient_zero_count
            >= CONTROLLER_TRANSIENT_ZERO_CONFIRMATIONS
        ):
            return

        for key in ("pv_power", "pv_current", "battery_current", "charging_status"):
            if key in previous_data:
                parsed_data[key] = previous_data[key]
        self.logger.debug(
            "Held transient controller zero sample %s/%s for %s "
            "(PV %.1fV, battery %.1fV)",
            self._controller_transient_zero_count,
            CONTROLLER_TRANSIENT_ZERO_CONFIRMATIONS,
            self.address,
            numeric_pv_voltage,
            numeric_battery_voltage,
        )

    def _uses_sustained_shunt_listener(self, device_type: str | None = None) -> bool:
        """Return whether this coordinator should keep a sustained shunt listener."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type == DeviceType.SHUNT300.value
            and self.shunt_connection_mode == ShuntConnectionMode.SUSTAINED.value
        )

    def _uses_intermittent_shunt_reads(self, device_type: str | None = None) -> bool:
        """Return whether this coordinator should use intermittent shunt reads."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type == DeviceType.SHUNT300.value
            and self.shunt_connection_mode == ShuntConnectionMode.INTERMITTENT.value
        )

    def _uses_persistent_non_shunt_session(
        self, device_type: str | None = None
    ) -> bool:
        """Return whether persistent mode is enabled for a non-shunt device."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type != DeviceType.SHUNT300.value
            and self.non_shunt_connection_mode
            == NonShuntConnectionMode.PERSISTENT_SESSION.value
        )

    @property
    def device_type(self) -> str:
        """Get the device type from configuration."""
        return self._device_type

    @device_type.setter
    def device_type(self, value: str) -> None:
        """Set the device type."""
        self._device_type = value

    async def async_request_refresh(self) -> None:
        """Request a refresh."""
        self.logger.debug("Manual refresh requested for device %s", self.address)

        if self._uses_sustained_shunt_listener():
            self.logger.debug(
                "Skipping refresh for sustained shunt %s; listener owns updates",
                self.address,
            )
            return

        # If a connection is already in progress, don't start another one
        if self._connection_in_progress:
            self.logger.debug(
                "Connection already in progress, skipping refresh request"
            )
            return

        if time.monotonic() < self._ble_backoff_until:
            self.logger.debug(
                "Skipping Renogy refresh for %s during BLE connection cooldown",
                self.address,
            )
            return

        service_info = self._service_info_for_operation()
        if (
            service_info is None
            and not self._can_use_cached_device_without_service_info()
        ):
            self.logger.debug(
                "No fresh Renogy advertisement for %s; waiting without opening "
                "a BLE connection",
                self.address,
            )
            return
        if service_info is None:
            self.logger.debug(
                "No service info available for %s; using cached device context for "
                "persistent session refresh",
                self.address,
            )
        elif not self._can_use_cached_device_without_service_info():
            advertisement_time = getattr(service_info, "time", 0.0) or 0.0
            if advertisement_time <= self._last_connect_failure_at:
                self.logger.debug(
                    "Waiting for a Renogy advertisement newer than the last "
                    "connection failure for %s",
                    self.address,
                )
                return

            now = time.monotonic()
            if self._recovery_ready_at <= 0.0:
                self._recovery_ready_at = now + BLE_RECOVERY_DISCOVERY_WINDOW_SECONDS
            if now < self._recovery_ready_at:
                self.logger.debug(
                    "Collecting Renogy connection paths for %s (%.0fs remaining)",
                    self.address,
                    self._recovery_ready_at - now,
                )
                return

        try:
            await self._async_poll_device(service_info)
        except Exception as err:
            error_traceback = traceback.format_exc()
            self.logger.debug(
                "Error refreshing device %s: %s\n%s",
                self.address,
                str(err),
                error_traceback,
            )
            self._record_poll_availability(False, err)

        self.async_update_listeners()

    def async_add_listener(
        self, update_callback: Callable[[], None], context: Any = None
    ) -> Callable[[], None]:
        """Listen for data updates."""
        if update_callback not in self._update_listeners:
            self._update_listeners.append(update_callback)

        def remove_listener() -> None:
            """Remove update callback."""
            if update_callback in self._update_listeners:
                self._update_listeners.remove(update_callback)

        return remove_listener

    def async_update_listeners(self) -> None:
        """Update all registered listeners."""
        for update_callback in self._update_listeners:
            update_callback()

    def _record_poll_availability(
        self, success: bool, error: Exception | None = None
    ) -> None:
        """Apply one poll result while honoring the device failure threshold."""
        if self.device is None:
            self.last_update_success = success
            return

        self.device.update_availability(success, error)
        # Keep coordinator success tied to the most recent operation. Entity
        # availability is resolved separately from the device's failure grace.
        self.last_update_success = success

    def _schedule_refresh(self) -> None:
        """Schedule a refresh with the update interval."""
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        # Schedule the next refresh based on our scan interval
        self._unsub_refresh = async_track_time_interval(
            self.hass, self._handle_refresh_interval, self.update_interval
        )
        self.logger.debug("Scheduled next refresh in %s seconds", self.scan_interval)

    async def _handle_refresh_interval(self, _now=None):
        """Handle a refresh interval occurring."""
        self.logger.debug("Regular interval refresh for %s", self.address)
        await self.async_request_refresh()

    def async_start(self) -> Callable[[], None]:
        """Start polling."""
        self.logger.debug("Starting polling for device %s", self.address)

        unsub_started: Callable[[], None] | None = None

        def _unsub() -> None:
            """Unsubscribe from updates."""
            nonlocal unsub_started
            if unsub_started is not None:
                unsub_started()
                unsub_started = None
            if self._unsub_refresh:
                self._unsub_refresh()
                self._unsub_refresh = None
            if self._active_bluetooth_unsub:
                self._active_bluetooth_unsub()
                self._active_bluetooth_unsub = None

        _unsub()  # Cancel any previous subscriptions

        if getattr(self.hass, "state", None) != CoreState.running:
            self.logger.info(
                "Deferring Renogy BLE polling for %s until Home Assistant has started",
                self.address,
            )

            @callback
            def _async_started(_event: Any) -> None:
                nonlocal unsub_started
                unsub_started = None
                self.async_start()

            unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _async_started,
            )
            return _unsub

        if self._uses_sustained_shunt_listener():
            create_task = getattr(self.hass, "async_create_background_task", None)
            if callable(create_task):
                self._shunt_listener_task = create_task(
                    self._shunt_notification_loop(),
                    name=f"renogy_shunt_{self.address}",
                )
            else:
                self._shunt_listener_task = self.hass.async_create_task(
                    self._shunt_notification_loop()
                )
            return _unsub

        # We use the active update coordinator's start method
        # which already handles the bluetooth subscriptions
        self._active_bluetooth_unsub = super().async_start()

        # Schedule regular refreshes at our configured interval
        self._schedule_refresh()

        # Perform an initial refresh to get data as soon as possible
        self.hass.async_create_task(self.async_request_refresh())

        return _unsub

    def _async_cancel_bluetooth_subscription(self) -> None:
        """Cancel the bluetooth subscription."""
        if hasattr(self, "_unsubscribe_bluetooth") and self._unsubscribe_bluetooth:
            self._unsubscribe_bluetooth()
            self._unsubscribe_bluetooth = None

    def _service_info_for_operation(self) -> BluetoothServiceInfoBleak | None:
        """Return the latest Home Assistant Bluetooth service info, if available."""
        return bluetooth.async_last_service_info(self.hass, self.address)

    def _can_use_cached_device_without_service_info(self) -> bool:
        """Return whether a live persistent session can use cached context."""
        if (
            self.device is None
            or self._client_transport_mode()
            != NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            return False

        sessions = getattr(self._ble_client, "_persistent_sessions", {})
        session = sessions.get(self.address) if isinstance(sessions, dict) else None
        client = getattr(session, "client", None)
        return bool(client is not None and getattr(client, "is_connected", False))

    def async_stop(self) -> None:
        """Stop polling."""
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        if self._shunt_listener_task is not None:
            self._shunt_listener_task.cancel()
            self._shunt_listener_task = None

        if self._active_bluetooth_unsub:
            self._active_bluetooth_unsub()
            self._active_bluetooth_unsub = None

        self._async_cancel_bluetooth_subscription()

        # Clean up any other resources that might need to be released
        self._update_listeners = []

    async def async_shutdown(self) -> None:
        """Stop polling and release any persistent BLE sessions."""
        self.async_stop()

        close_client = getattr(self._ble_client, "close", None)
        if callable(close_client):
            try:
                await asyncio.wait_for(
                    close_client(), timeout=BLE_CLIENT_CLOSE_TIMEOUT_SECONDS
                )
            except TimeoutError:
                self.logger.warning(
                    "Timed out closing Renogy BLE sessions during shutdown for %s",
                    self.address,
                )

    @property
    def firmware_update_in_progress(self) -> bool:
        """Return whether an exclusive controller firmware write is active."""
        return self._firmware_update_in_progress

    async def async_install_firmware(
        self,
        firmware: bytes,
        progress_callback: Callable[[float], None] | None = None,
    ) -> None:
        """Install controller firmware using an exclusive BLE connection."""
        from .firmware import RenogyFirmwareError, RenogyOtaProtocol

        if self.device_type != DeviceType.CONTROLLER.value:
            raise RenogyFirmwareError("Firmware updates require a controller entry")

        if self._firmware_update_in_progress:
            raise RenogyFirmwareError("A Renogy firmware update is already in progress")

        self._firmware_update_in_progress = True

        try:
            async with self._connection_lock:
                self._connection_in_progress = True
                ota_client: BleakClient | None = None
                try:
                    close_client = getattr(self._ble_client, "close", None)
                    if callable(close_client):
                        await close_client()

                    service_info = self._service_info_for_operation()
                    if service_info is None:
                        raise RenogyFirmwareError(
                            "Home Assistant has no connectable Bluetooth path "
                            "to the Renogy controller"
                        )
                    ble_device = service_info.device

                    device_name = (
                        self.device.name
                        if self.device is not None
                        else f"Renogy {self.address}"
                    )
                    ota_client = await establish_connection(
                        HaBleakClientWithServiceCache,
                        ble_device,
                        device_name,
                        max_attempts=3,
                    )
                    controller_address = None
                    if isinstance(self.data, dict):
                        raw_address = self.data.get("device_id")
                        if isinstance(raw_address, int):
                            controller_address = raw_address
                    await RenogyOtaProtocol(
                        ota_client, controller_address=controller_address
                    ).async_update(firmware, progress_callback)
                except RenogyFirmwareError:
                    raise
                except (BleakError, TimeoutError) as err:
                    raise RenogyFirmwareError(
                        f"Renogy firmware Bluetooth transfer failed: {err}"
                    ) from err
                finally:
                    if ota_client is not None and ota_client.is_connected:
                        try:
                            await asyncio.wait_for(ota_client.disconnect(), timeout=5)
                        except BleakError, TimeoutError:
                            self.logger.debug(
                                "Could not cleanly disconnect firmware client for %s",
                                self.address,
                            )
                    self._ble_client = self._build_ble_client_for_type(self.device_type)
                    self._connection_in_progress = False
        finally:
            self._firmware_update_in_progress = False

    def _update_device_from_service_info(
        self, service_info: BluetoothServiceInfoBleak
    ) -> RenogyBLEDevice:
        """Ensure the device instance is updated from Bluetooth service info."""
        manufacturer_data = getattr(service_info.advertisement, "manufacturer_data", {})
        if not manufacturer_data and self.device is not None:
            # Some follow-up advertisements omit manufacturer data entirely.
            manufacturer_data = self.device.manufacturer_data
        detected_type = detect_device_type_from_ble_name(
            service_info.name,
            self.device_type,
            manufacturer_data=manufacturer_data,
        )
        if self.device_type != detected_type:
            self.logger.debug(
                "Detected %s device from BLE name: %s",
                detected_type,
                service_info.name,
            )
            self.device_type = detected_type

        if not self.device:
            self.logger.debug(
                "Creating new RenogyBLEDevice for %s as %s",
                service_info.address,
                detected_type,
            )
            device_class = (
                RenogyIntegrationBLEDevice
                if detected_type == DeviceType.CONTROLLER.value
                else RenogyBLEDevice
            )
            self.device = device_class(
                service_info.device,
                service_info.advertisement.rssi,
                device_type=detected_type,
                manufacturer_data=manufacturer_data,
                max_failures=self.max_failures,
                unavailable_retry_interval=self.unavailable_retry_interval,
                model_hint=self.model_hint,
            )
        else:
            old_name = self.device.name
            self.device.ble_device = service_info.device
            self.device.manufacturer_data = dict(manufacturer_data)
            if has_real_device_name(service_info.name):
                cleaned_name = clean_device_name(service_info.name)
                if old_name != cleaned_name:
                    self.device.name = cleaned_name
                    self.logger.debug(
                        "Updated device name from '%s' to '%s'",
                        old_name,
                        cleaned_name,
                    )

            self.device.rssi = (
                service_info.advertisement.rssi
                if service_info.advertisement
                and service_info.advertisement.rssi is not None
                else service_info.device.rssi
            )

            if self.device.device_type != self.device_type:
                self.logger.debug(
                    "Updating device type from '%s' to '%s'",
                    self.device.device_type,
                    self.device_type,
                )
                self.device.device_type = self.device_type

            # Service-info refreshes must not drop the configured register profile.
            self.device.model_hint = self.model_hint

        if (
            self._uses_intermittent_shunt_reads(self.device.device_type)
            and shunt_client_class is not None
            and not isinstance(self._ble_client, shunt_client_class)
        ):
            self.logger.debug(
                "Switching BLE client to Smart Shunt handler for %s",
                service_info.address,
            )
            self._ble_client = cast(RenogyBleClient, shunt_client_class())
        elif self._uses_sustained_shunt_listener(self.device.device_type) and (
            shunt_client_class is None
            or isinstance(self._ble_client, shunt_client_class)
        ):
            self.logger.debug(
                "Switching BLE client to generic handler for sustained shunt %s",
                service_info.address,
            )
            self._ble_client = RenogyBleClient(
                scanner=bluetooth.async_get_scanner(self.hass)
            )
        elif (
            self.device.device_type != DeviceType.SHUNT300.value
            and self._uses_persistent_non_shunt_session(self.device.device_type)
            and self._client_transport_mode()
            != NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            self.logger.debug(
                "Switching BLE client to persistent non-shunt mode for %s",
                service_info.address,
            )
            self._ble_client = self._build_generic_ble_client(
                bluetooth.async_get_scanner(self.hass)
            )
        elif (
            self.device.device_type != DeviceType.SHUNT300.value
            and not self._uses_persistent_non_shunt_session(self.device.device_type)
            and self._client_transport_mode()
            == NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            self.logger.debug(
                "Switching BLE client to intermittent non-shunt mode for %s",
                service_info.address,
            )
            self._ble_client = self._build_generic_ble_client(
                bluetooth.async_get_scanner(self.hass)
            )

        return self.device

    @callback
    def _needs_poll(
        self,
        service_info: BluetoothServiceInfoBleak,
        last_poll: float | None,
    ) -> bool:
        """Leave polling to the integration's single interval scheduler."""
        return False

    def _process_sustained_shunt_notification(self, data: bytes) -> bool:
        """Parse and publish one sustained Smart Shunt notification payload."""
        if (
            shunt_find_valid_payload_window is None
            or shunt_expected_payload_length is None
        ):
            return False

        maybe_payload = shunt_find_valid_payload_window(
            data, shunt_expected_payload_length
        )
        if maybe_payload is None:
            return False

        raw_payload, parsed_data = maybe_payload
        now = time.monotonic()
        if self._shunt_energy_client is not None:
            charged_kwh, discharged_kwh = (
                self._shunt_energy_client._integrate_energy_totals(
                    device_address=self.address,
                    power_w=parsed_data.get("shunt_power"),
                    now_ts=now,
                )
            )
            parsed_data["energy_charged_total"] = round(charged_kwh, 3)
            parsed_data["energy_discharged_total"] = round(discharged_kwh, 3)
        parsed_data["raw_payload"] = raw_payload.hex()
        parsed_data["raw_words"] = [
            int.from_bytes(raw_payload[i : i + 2], "big", signed=False)
            for i in range(0, len(raw_payload), 2)
        ]

        changed = any(
            parsed_data.get(key) != self._last_sustained_shunt_data.get(key)
            for key in (
                "shunt_voltage",
                "shunt_current",
                "shunt_power",
                "shunt_soc",
                "energy_charged_total",
                "energy_discharged_total",
            )
        )
        stale = (
            now - self._last_sustained_shunt_push >= SHUNT_FORCE_UPDATE_INTERVAL_SECONDS
        )
        was_available = self.last_update_success
        self._record_poll_availability(True)
        # Keep the recovery path alive after a transient listener failure even
        # when the first restored payload matches the previous values.
        if not changed and not stale:
            if not was_available and self.last_update_success:
                self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
            return True

        if self.device is not None:
            existing_data = (
                dict(self.device.parsed_data)
                if isinstance(self.device.parsed_data, dict)
                else {}
            )
            existing_data.update(parsed_data)
            self.device.parsed_data = existing_data

        current_data = dict(self.data) if isinstance(self.data, dict) else {}
        current_data.update(parsed_data)
        self.data = current_data
        self.last_update_success = True
        self._last_sustained_shunt_data = dict(parsed_data)
        self._last_sustained_shunt_push = now
        self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
        return True

    async def _async_disconnect_shunt_client(self, client: Any) -> None:
        """Attempt to disconnect a shunt listener client without hanging."""
        disconnect = getattr(client, "disconnect", None)
        if not callable(disconnect):
            return

        try:
            await asyncio.wait_for(
                disconnect(), timeout=SHUNT_DISCONNECT_TIMEOUT_SECONDS
            )
        except Exception:
            pass

    def _schedule_shunt_disconnect(self, client: Any) -> None:
        """Schedule shunt disconnect cleanup without blocking task cancellation."""
        create_task = getattr(self.hass, "async_create_background_task", None)
        if callable(create_task):
            create_task(
                self._async_disconnect_shunt_client(client),
                name=f"renogy_shunt_disconnect_{self.address}",
            )
            return

        self.hass.async_create_task(self._async_disconnect_shunt_client(client))

    def _has_connectable_scanner(self) -> bool:
        """Return whether Home Assistant has a connectable scanner available."""
        async_scanner_count = getattr(bluetooth, "async_scanner_count", None)
        if not callable(async_scanner_count):
            return True

        return async_scanner_count(self.hass, connectable=True) > 0

    def _is_fresh_startup_service_info(
        self,
        service_info: BluetoothServiceInfoBleak | None,
        startup_monotonic: float,
    ) -> bool:
        """Return whether service info was seen after startup completed."""
        if service_info is None:
            return False

        seen_time = getattr(service_info, "time", None)
        if seen_time is None:
            return True

        return seen_time >= startup_monotonic

    async def _async_wait_for_shunt_startup_ready(self) -> None:
        """Delay the first sustained shunt connect until HA bluetooth is ready."""
        if self._shunt_startup_gate_complete:
            return

        if getattr(self.hass, "state", None) == CoreState.running:
            self._shunt_startup_gate_complete = True
            return

        startup_monotonic = time.monotonic()
        ready_event = asyncio.Event()

        @callback
        def _async_is_ready(
            service_info: BluetoothServiceInfoBleak | None = None,
        ) -> bool:
            if getattr(self.hass, "state", None) != CoreState.running:
                return False

            if not self._has_connectable_scanner():
                return False

            latest_service_info = service_info or bluetooth.async_last_service_info(
                self.hass,
                self.address,
            )
            return self._is_fresh_startup_service_info(
                latest_service_info,
                startup_monotonic,
            )

        @callback
        def _async_started(_event: Any) -> None:
            if _async_is_ready():
                ready_event.set()

        @callback
        def _async_bluetooth_event(
            service_info: BluetoothServiceInfoBleak,
            change: BluetoothChange,
        ) -> None:
            if change == BluetoothChange.ADVERTISEMENT and _async_is_ready(
                service_info
            ):
                ready_event.set()

        unsub_started = None
        if hasattr(self.hass, "bus") and hasattr(self.hass.bus, "async_listen_once"):
            unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _async_started,
            )

        unsub_bluetooth = bluetooth.async_register_callback(
            self.hass,
            _async_bluetooth_event,
            {"address": self.address, "connectable": True},
            BluetoothScanningMode.ACTIVE,
        )

        try:
            if not _async_is_ready():
                try:
                    await asyncio.wait_for(
                        ready_event.wait(),
                        timeout=SHUNT_STARTUP_READY_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    self.logger.debug(
                        "Timed out waiting for Smart Shunt startup readiness on %s; "
                        "continuing with reconnect",
                        self.address,
                    )
        finally:
            if callable(unsub_started):
                unsub_started()
            unsub_bluetooth()
            self._shunt_startup_gate_complete = True

    async def _async_prepare_shunt_reconnect(self, existing_device: Any) -> Any | None:
        """Clear BlueZ device state before a sustained shunt reconnect."""
        try:
            cache_cleared = await clear_cache(self.address)
        except Exception as err:  # noqa: BLE001
            self.logger.debug(
                "Failed to clear Smart Shunt BlueZ state for %s before reconnect: %s",
                self.address,
                err,
            )
            return existing_device

        if not cache_cleared:
            return existing_device

        self.logger.debug(
            "Cleared Smart Shunt BlueZ state for %s before reconnect",
            self.address,
        )

        refreshed_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if refreshed_device is None:
            self.logger.debug(
                "Smart Shunt %s has not been rediscovered after clearing BlueZ state",
                self.address,
            )
            return None

        return refreshed_device

    async def _reset_ble_client_after_failure(self, error: Exception | None) -> None:
        """Drop stale BlueZ/client state after an active BLE read failure."""
        close_client = getattr(self._ble_client, "close", None)
        if callable(close_client):
            try:
                await asyncio.wait_for(
                    close_client(), timeout=BLE_CLIENT_CLOSE_TIMEOUT_SECONDS
                )
            except TimeoutError:
                self.logger.warning(
                    "Timed out closing stale Renogy BLE session for %s after %s",
                    self.address,
                    error,
                )
            except Exception as err:  # noqa: BLE001
                self.logger.debug(
                    "Failed to close Renogy BLE client for %s after %s: %s",
                    self.address,
                    error,
                    err,
                )

        if self._should_clear_ble_cache(error):
            try:
                cache_cleared = await asyncio.wait_for(
                    clear_cache(self.address),
                    timeout=BLE_FAILURE_CACHE_CLEAR_TIMEOUT_SECONDS,
                )
            except Exception as err:  # noqa: BLE001
                self.logger.debug(
                    "Failed to clear Renogy BlueZ cache for %s after %s: %s",
                    self.address,
                    error,
                    err,
                )
            else:
                self.logger.debug(
                    "Cleared Renogy BlueZ cache for %s after stale GATT failure: %s",
                    self.address,
                    cache_cleared,
                )
        else:
            self.logger.debug(
                "Keeping Renogy BlueZ cache for %s after ordinary BLE failure: %s",
                self.address,
                error,
            )

        self._ble_client = self._build_ble_client_for_type(self.device_type)

    @staticmethod
    def _should_clear_ble_cache(error: Exception | None) -> bool:
        """Return whether an error explicitly indicates stale GATT state."""
        if error is None:
            return False

        error_text = f"{type(error).__name__}: {error}".lower()
        return any(
            marker in error_text
            for marker in (
                "org.bluez.error.inprogress",
                "servicesresolved",
                "service discovery",
                "service cache",
                "characteristic not found",
                "timeouterror",
                "failed to connect",
                "esp_gatt_error",
                "gatt operation error",
            )
        )

    async def _shunt_notification_loop(self) -> None:
        """Maintain a sustained notification listener for Smart Shunt devices."""
        while True:
            client: Any = None
            got_live_data = False
            disconnect_attempted = False
            try:
                await self._async_wait_for_shunt_startup_ready()
                service_info = bluetooth.async_last_service_info(
                    self.hass, self.address
                )
                if not service_info:
                    self.logger.debug(
                        "No Smart Shunt service info available for %s; retrying in %ss",
                        self.address,
                        SHUNT_RECONNECT_DELAY_SECONDS,
                    )
                    await asyncio.sleep(SHUNT_RECONNECT_DELAY_SECONDS)
                    continue

                self._update_device_from_service_info(service_info)
                if self.device is not None and not self.device.should_retry_connection:
                    self.logger.debug(
                        "Smart Shunt %s is in its unavailable reconnect cooldown",
                        self.address,
                    )
                    await asyncio.sleep(SHUNT_RECONNECT_DELAY_SECONDS)
                    continue
                connect_device = await self._async_prepare_shunt_reconnect(
                    service_info.device
                )
                if connect_device is None:
                    await asyncio.sleep(SHUNT_RECONNECT_DELAY_SECONDS)
                    continue

                if self.device is not None:
                    self.device.ble_device = connect_device

                client = await establish_connection(
                    BleakClient,
                    connect_device,
                    self.device.name if self.device is not None else self.address,
                    max_attempts=3,
                )

                def notification_handler(
                    _sender: BleakGATTCharacteristic | int | str, data: bytearray
                ) -> None:
                    nonlocal got_live_data
                    try:
                        if self._process_sustained_shunt_notification(bytes(data)):
                            got_live_data = True
                    except Exception as err:  # noqa: BLE001
                        self.logger.warning(
                            "Smart Shunt notification handling failed for %s: %s",
                            self.address,
                            err,
                            exc_info=True,
                        )

                await client.start_notify(shunt_notify_char_uuid, notification_handler)
                while getattr(client, "is_connected", True):
                    await asyncio.sleep(5)
            except asyncio.CancelledError:
                if client is not None and getattr(client, "is_connected", False):
                    self._schedule_shunt_disconnect(client)
                return
            except Exception as err:
                self._record_poll_availability(False, err)
                self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
                self.logger.debug(
                    "Smart Shunt listener error for %s: %s",
                    self.address,
                    err,
                )
                if client is not None:
                    await self._async_disconnect_shunt_client(client)
                    disconnect_attempted = True

            if (
                client is not None
                and not disconnect_attempted
                and getattr(client, "is_connected", False)
            ):
                await self._async_disconnect_shunt_client(client)

            if client is not None and not got_live_data:
                self.logger.debug(
                    "Smart Shunt listener for %s disconnected before a live payload",
                    self.address,
                )

            await asyncio.sleep(SHUNT_RECONNECT_DELAY_SECONDS)

    async def _read_device_data(
        self, service_info: BluetoothServiceInfoBleak | None
    ) -> bool:
        """Read data from a Renogy BLE device using active connection."""
        async with self._connection_lock:
            try:
                self._connection_in_progress = True
                success = False
                error: Exception | None = None
                service_info = service_info or self._service_info_for_operation()
                if service_info is not None:
                    device = self._update_device_from_service_info(service_info)
                elif (
                    self.device is not None
                    and self._can_use_cached_device_without_service_info()
                ):
                    device = self.device
                    self.logger.debug(
                        "Using established Renogy BLE session for %s",
                        device.address,
                    )
                else:
                    self.logger.info(
                        "Renogy %s has no connectable Bluetooth path; waiting "
                        "for Home Assistant discovery",
                        self.address,
                    )
                    return False
                self.logger.debug(
                    "Polling %s device: %s (%s)",
                    device.device_type,
                    device.name,
                    device.address,
                )

                previous_data = dict(self.data) if isinstance(self.data, dict) else {}
                original_commands = getattr(self._ble_client, "_commands", None)
                controller_commands, controller_static_due = (
                    self._controller_commands_for_poll()
                )
                if controller_static_due:
                    self._last_controller_static_attempt = time.monotonic()
                try:
                    if controller_commands is not None and isinstance(
                        original_commands, dict
                    ):
                        scoped_commands = dict(original_commands)
                        scoped_commands[DeviceType.CONTROLLER.value] = (
                            controller_commands
                        )
                        self._ble_client._commands = scoped_commands
                        self.logger.debug(
                            "Controller poll for %s using command subset: %s",
                            device.address,
                            ", ".join(controller_commands),
                        )

                    read_result = await self._ble_client.read_device(device)
                except (BleakError, asyncio.TimeoutError) as err:
                    success = False
                    error = err
                    self.logger.debug(
                        "BLE read failed for %s: %s",
                        device.address,
                        err,
                    )
                else:
                    success = read_result.success
                    error = read_result.error
                    if error is not None and not isinstance(error, Exception):
                        error = Exception(str(error))
                finally:
                    if controller_commands is not None and isinstance(
                        original_commands, dict
                    ):
                        self._ble_client._commands = original_commands

                if success and device.parsed_data:
                    self._stabilize_controller_live_data(
                        device.parsed_data, previous_data
                    )

                # Keep entities available until the configured failure threshold.
                self._record_poll_availability(success, error)
                if not success:
                    self._last_connect_failure_at = time.monotonic()
                    self._recovery_ready_at = 0.0
                    await self._reset_ble_client_after_failure(error)
                    self._ble_backoff_until = (
                        time.monotonic() + BLE_CONNECT_FAILURE_BACKOFF_SECONDS
                    )
                    self.logger.info(
                        "Renogy BLE connection failed for %s; delaying another "
                        "active connection for %.0fs",
                        self.address,
                        BLE_CONNECT_FAILURE_BACKOFF_SECONDS,
                    )
                else:
                    self._ble_backoff_until = 0.0
                    self._last_connect_failure_at = 0.0
                    self._recovery_ready_at = 0.0
                if (
                    success
                    and controller_static_due
                    and self._controller_static_data_refreshed(device.parsed_data)
                ):
                    self._last_controller_static_refresh = time.monotonic()

                # Update coordinator data if successful
                if success and device.parsed_data:
                    merged_data = dict(previous_data)
                    merged_data.update(device.parsed_data)
                    device.parsed_data = merged_data
                    self.data = merged_data
                    self.logger.debug("Updated coordinator data: %s", self.data)
                    self._log_controller_fault_transition()
                    self._warn_if_model_mismatch()

                return success
            finally:
                self._connection_in_progress = False

    def _log_controller_fault_transition(self) -> None:
        """Log controller fault changes once instead of on every poll."""
        if self.device_type != DeviceType.CONTROLLER.value or not self.data:
            return

        raw_fault_code = self.data.get("controller_fault_code")
        if raw_fault_code is None:
            return

        fault_code = int(raw_fault_code)
        if fault_code == self._last_controller_fault_code:
            return

        previous_fault_code = self._last_controller_fault_code
        self._last_controller_fault_code = fault_code
        if fault_code:
            active_faults = self.data.get("controller_active_faults", [])
            self.logger.warning(
                "Renogy controller %s reports fault 0x%08X: %s",
                self.address,
                fault_code,
                ", ".join(active_faults) if active_faults else "unknown fault",
            )
        elif previous_fault_code:
            self.logger.info("Renogy controller %s faults cleared", self.address)

    def _warn_if_model_mismatch(self) -> None:
        """Warn once when the reported model implies a different device type.

        A BT-TH module advertises the same BLE name regardless of the device
        behind it, so entries can end up configured as the default type even
        though the model register identifies e.g. a DC-DC charger.
        """
        if self._model_mismatch_warned or not self.data:
            return

        model = self.data.get("model")
        detected_type = detect_device_type_from_model(model)
        if detected_type is None or detected_type == self.device_type:
            return

        self._model_mismatch_warned = True
        self.logger.warning(
            "Device %s reports model %s, which is a '%s' device, but this "
            "entry is configured as '%s'. Reconfigure the integration entry "
            "to switch the device type and unlock the correct entities.",
            self.address,
            model,
            detected_type,
            self.device_type,
        )

    async def async_set_load_state(self, state: bool) -> bool:
        """Set the DC load on/off."""
        if self._connection_in_progress:
            self.logger.debug("Connection already in progress, skipping load write")
            return False

        service_info = self._service_info_for_operation()
        if (
            service_info is None
            and not self._can_use_cached_device_without_service_info()
        ):
            self.logger.error(
                "No service info available for device %s. Ensure device is within "
                "range and powered on.",
                self.address,
            )
            return False
        if service_info is None:
            self.logger.debug(
                "No service info available for %s; using cached device context for "
                "persistent session load write",
                self.address,
            )

        async with self._connection_lock:
            self._connection_in_progress = True
            try:
                if service_info is not None:
                    device = self._update_device_from_service_info(service_info)
                elif self.device is not None:
                    device = self.device
                else:
                    self.logger.error(
                        "Cannot write load state for %s without a cached BLE device",
                        self.address,
                    )
                    self.last_update_success = False
                    return False
                value = 1 if state else 0
                write_single_register = getattr(
                    self._ble_client, "write_single_register", None
                )
                if write_single_register is None:
                    self.logger.error(
                        "Renogy BLE library does not support write_single_register"
                    )
                    device.update_availability(False, None)
                    self.last_update_success = False
                    return False

                write_result = await write_single_register(
                    device, LOAD_CONTROL_REGISTER, value
                )
                device.update_availability(write_result.success, write_result.error)
                self.last_update_success = write_result.success

                if write_result.success:
                    load_state = "on" if state else "off"
                    if device.parsed_data is not None:
                        device.parsed_data["load_status"] = load_state
                    if isinstance(self.data, dict):
                        self.data["load_status"] = load_state
                    else:
                        self.data = {"load_status": load_state}
                    self.async_update_listeners()

                return write_result.success
            finally:
                self._connection_in_progress = False

    async def _async_poll_device(
        self, service_info: BluetoothServiceInfoBleak | None
    ) -> dict[str, Any]:
        """Poll the device and return parsed data."""
        if self._uses_sustained_shunt_listener():
            return self.data if isinstance(self.data, dict) else {}

        # If a connection is already in progress, don't start another one
        if self._connection_in_progress:
            self.logger.debug("Connection already in progress, skipping poll")
            return self.data if isinstance(self.data, dict) else {}

        self.last_poll_time = datetime.now()
        if self.device is not None and not self.device.should_retry_connection:
            self.logger.debug(
                "Skipping poll for %s during unavailable reconnect cooldown",
                self.address,
            )
            return self.data if isinstance(self.data, dict) else {}

        if service_info is not None:
            self.logger.debug(
                "Polling device: %s (%s)", service_info.name, service_info.address
            )
        elif self.device is not None:
            self.logger.debug(
                "Polling device from cached context: %s (%s)",
                self.device.name,
                self.device.address,
            )

        # Read device data using service_info and Home Assistant's Bluetooth API
        success = await self._read_device_data(service_info)

        if success and self.device and self.device.parsed_data:
            # Log the parsed data for debugging
            self.logger.debug("Parsed data: %s", self.device.parsed_data)

            # Call the callback if available
            if self.device_data_callback:
                try:
                    await self.device_data_callback(self.device)
                except Exception as e:
                    self.logger.error("Error in device data callback: %s", str(e))

            # Update all listeners after successful data acquisition
            return dict(self.device.parsed_data)

        else:
            failed_address = (
                service_info.address if service_info is not None else self.address
            )
            self.logger.info("Failed to retrieve data from %s", failed_address)
            return self.data if isinstance(self.data, dict) else {}

    @callback
    def _async_handle_unavailable(
        self, service_info: BluetoothServiceInfoBleak
    ) -> None:
        """Handle the device going unavailable."""
        self.logger.info("Device %s is no longer available", service_info.address)
        self._record_poll_availability(
            False,
            RuntimeError(f"Bluetooth device {service_info.address} is unavailable"),
        )
        self.async_update_listeners()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Handle a Bluetooth event."""
        # Preserve ActiveBluetoothDataUpdateCoordinator bookkeeping. The old
        # override swallowed the event instead of handing it to HA.
        super()._async_handle_bluetooth_event(service_info, change)

        if (
            change == BluetoothChange.ADVERTISEMENT
            and not self._can_use_cached_device_without_service_info()
            and (getattr(service_info, "time", 0.0) or 0.0)
            > self._last_connect_failure_at
            and self._recovery_ready_at <= 0.0
        ):
            self._recovery_ready_at = (
                time.monotonic() + BLE_RECOVERY_DISCOVERY_WINDOW_SECONDS
            )
            self.logger.info(
                "Renogy %s rediscovered; collecting Bluetooth paths for %.0fs "
                "before one recovery connection",
                self.address,
                BLE_RECOVERY_DISCOVERY_WINDOW_SECONDS,
            )

        # Update RSSI if device exists
        if self.device:
            self.device.rssi = service_info.advertisement.rssi
            self.device.last_seen = datetime.now()

    async def async_write_register(self, register: int, value: int) -> bool:
        """Write a single register value to the device.

        Args:
            register: Register address to write (e.g., 0xE004 for battery type)
            value: 16-bit value to write

        Returns:
            True if write was successful, False otherwise
        """
        if not self.device:
            self.logger.error("Cannot write register: no device connected")
            return False

        # Check if write support is available in renogy-ble library
        if not HAS_WRITE_SUPPORT:
            self.logger.error(
                "Write support not available in renogy-ble library. "
                "Please update to a version with write_register support."
            )
            return False

        # Try to use the library's write method if available.
        write_register_fn = getattr(self._ble_client, "write_register", None)
        if callable(write_register_fn):
            write_register = cast(
                Callable[[RenogyBLEDevice, int, int], Awaitable[bool]],
                write_register_fn,
            )
            try:
                success = await write_register(self.device, register, value)
                if success:
                    # Trigger a refresh to update the new value
                    await self.async_request_refresh()
                return success
            except Exception as e:
                self.logger.error("Error writing register %s: %s", hex(register), e)
                return False
        else:
            self.logger.error(
                "write_register method not available in RenogyBleClient. "
                "Please update renogy-ble library."
            )
            return False
