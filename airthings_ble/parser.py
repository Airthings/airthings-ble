"""Parser for Airthings BLE devices"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time
from collections import namedtuple
from functools import partial
from logging import Logger

from async_interrupt import interrupt
from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTService
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from airthings_ble.airthings_firmware import (
    AirthingsChip,
    AirthingsFirmwareVersion,
    ble_version_from_revision,
    sub_version_from_revision,
    supports_sub_chip_version,
)
from airthings_ble.atom.request_path import AtomRequestPath
from airthings_ble.command_decode import (
    COMMAND_DECODERS,
    AtomCommandDecode,
    SubChipVersionCommandDecode,
)
from airthings_ble.radon_level import get_radon_level
from airthings_ble.sensor_decoders import SENSOR_DECODERS, validate_value

from .const import (
    ATOM_BAT,
    ATOM_CO2,
    ATOM_HUMIDITY,
    ATOM_LUX,
    ATOM_NOISE,
    ATOM_PRESSURE,
    ATOM_RADON_1DAY_AVG,
    ATOM_RADON_MONTH_AVG,
    ATOM_RADON_WEEK_AVG,
    ATOM_RADON_YEAR_AVG,
    ATOM_TEMPERATURE,
    ATOM_VOC,
    BATTERY,
    BQ_TO_PCI_MULTIPLIER,
    CHAR_UUID_DATETIME,
    CHAR_UUID_DEVICE_NAME,
    CHAR_UUID_FIRMWARE_REV,
    CHAR_UUID_HARDWARE_REV,
    CHAR_UUID_HUMIDITY,
    CHAR_UUID_ILLUMINANCE_ACCELEROMETER,
    CHAR_UUID_MANUFACTURER_NAME,
    CHAR_UUID_MODEL_NUMBER_STRING,
    CHAR_UUID_RADON_1DAYAVG,
    CHAR_UUID_RADON_LONG_TERM_AVG,
    CHAR_UUID_SERIAL_NUMBER_STRING,
    CHAR_UUID_TEMPERATURE,
    CHAR_UUID_WAVE_2_DATA,
    CHAR_UUID_WAVE_PLUS_DATA,
    CHAR_UUID_WAVEMINI_DATA,
    CHIP_VERSION_TIMEOUT,
    CO2,
    COMMAND_TIMEOUT,
    COMMAND_UUID_ATOM,
    COMMAND_UUID_ATOM_NOTIFY,
    COMMAND_UUID_WAVE_2,
    COMMAND_UUID_WAVE_MINI,
    COMMAND_UUID_WAVE_PLUS,
    DEFAULT_MAX_UPDATE_ATTEMPTS,
    HUMIDITY,
    LUX,
    NOISE,
    PRESSURE,
    RADON_1DAY_AVG,
    RADON_1DAY_LEVEL,
    RADON_LONGTERM_AVG,
    RADON_LONGTERM_LEVEL,
    RADON_MONTH_AVG,
    RADON_MONTH_LEVEL,
    RADON_WEEK_AVG,
    RADON_WEEK_LEVEL,
    RADON_YEAR_AVG,
    RADON_YEAR_LEVEL,
    STOP_NOTIFY_TIMEOUT,
    SUB_CHIP_VERSION_MAX_AGE,
    SUB_CHIP_VERSION_MAX_FAILURES,
    TEMPERATURE,
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    UPDATE_TIMEOUT,
    VOC,
)
from .device_type import AirthingsDeviceType

Characteristic = namedtuple("Characteristic", ["uuid", "name", "format"])

wave_gen_1_device_info_characteristics = [
    Characteristic(CHAR_UUID_MANUFACTURER_NAME, "manufacturer", "utf-8"),
    Characteristic(CHAR_UUID_SERIAL_NUMBER_STRING, "serial_nr", "utf-8"),
    Characteristic(CHAR_UUID_DEVICE_NAME, "device_name", "utf-8"),
    Characteristic(CHAR_UUID_FIRMWARE_REV, "firmware_rev", "utf-8"),
]
device_info_characteristics = wave_gen_1_device_info_characteristics + [
    Characteristic(CHAR_UUID_HARDWARE_REV, "hardware_rev", "utf-8"),
]
_CHARS_BY_MODELS = {
    "2900": wave_gen_1_device_info_characteristics,
}

sensors_characteristics_uuid = [
    CHAR_UUID_DATETIME,
    CHAR_UUID_TEMPERATURE,
    CHAR_UUID_HUMIDITY,
    CHAR_UUID_RADON_1DAYAVG,
    CHAR_UUID_RADON_LONG_TERM_AVG,
    CHAR_UUID_ILLUMINANCE_ACCELEROMETER,
    CHAR_UUID_WAVE_PLUS_DATA,
    CHAR_UUID_WAVE_2_DATA,
    CHAR_UUID_WAVEMINI_DATA,
    COMMAND_UUID_WAVE_2,
    COMMAND_UUID_WAVE_PLUS,
    COMMAND_UUID_WAVE_MINI,
]
sensors_characteristics_uuid_str = [str(x) for x in sensors_characteristics_uuid]
_SUB_CHIP_VERSION_COMMAND_UUIDS = {
    str(COMMAND_UUID_WAVE_2),
    str(COMMAND_UUID_WAVE_PLUS),
}


class DisconnectedError(Exception):
    """Disconnected from device."""


class UnsupportedDeviceError(Exception):
    """Unsupported device."""


_ChipVersionsKey = tuple[str | None, str | None]


@dataclasses.dataclass(frozen=True)
class _SubChipVersionRead:
    key: _ChipVersionsKey
    version: str | None
    read_at: float


def _now() -> float:
    return time.monotonic()


def short_address(address: str) -> str:
    """Convert a Bluetooth address to a short address."""
    return address.replace("-", "").replace(":", "")[-6:].upper()


# pylint: disable=too-many-instance-attributes


@dataclasses.dataclass
class AirthingsDeviceInfo:
    """Response data with information about the Airthings device without sensors."""

    manufacturer: str = ""
    hw_version: str = ""
    sw_version: str = ""
    model: AirthingsDeviceType = AirthingsDeviceType.UNKNOWN
    name: str = ""
    identifier: str = ""
    address: str = ""
    did_first_sync: bool = False

    def friendly_name(self) -> str:
        """Generate a name for the device."""

        return f"Airthings {self.model.product_name}"


@dataclasses.dataclass
class AirthingsDevice(AirthingsDeviceInfo):
    """Response data with information about the Airthings device"""

    sensors: dict[str, str | float | None] = dataclasses.field(
        default_factory=lambda: {}
    )
    firmware: AirthingsFirmwareVersion = dataclasses.field(
        default_factory=AirthingsFirmwareVersion, compare=False
    )
    chip_versions: dict[AirthingsChip, str] = dataclasses.field(
        default_factory=lambda: {}, compare=False
    )

    def friendly_name(self) -> str:
        """Generate a name for the device."""

        return f"Airthings {self.model.product_name}"

    @property
    def firmware_version(self) -> str:
        """Return the chip versions as `<chip>-<version>`, else the revision."""
        if not self.chip_versions:
            return self.sw_version
        return ", ".join(
            f"{chip.value}-{self.chip_versions[chip]}"
            for chip in AirthingsChip
            if chip in self.chip_versions
        )


# pylint: disable=too-many-locals
# pylint: disable=too-many-branches
# pylint: disable=too-few-public-methods
class AirthingsBluetoothDeviceData:
    """Data for Airthings BLE sensors."""

    def __init__(
        self,
        logger: Logger,
        is_metric: bool = True,
        max_attempts: int = DEFAULT_MAX_UPDATE_ATTEMPTS,
    ) -> None:
        """Initialize the Airthings BLE sensor data object."""
        self.logger = logger
        self.is_metric = is_metric
        self.device_info = AirthingsDeviceInfo()
        self._self_check_versions: dict[AirthingsChip, str] = {}
        self._sub_chip_version_read: _SubChipVersionRead | None = None
        self._sub_chip_version_failures: tuple[_ChipVersionsKey, int] | None = None
        self.max_attempts = max_attempts
        self._unread_device_info: set[str] = set()
        self._warned_outdated_firmware = False

    def set_max_attempts(self, max_attempts: int) -> None:
        """Set the number of attempts."""
        self.max_attempts = max_attempts

    async def _get_device_characteristics(
        self, client: BleakClient, device: AirthingsDevice
    ) -> None:
        device_info = self.device_info
        device_info.address = client.address
        did_first_sync = device_info.did_first_sync

        device.firmware.update_current_version(device_info.sw_version)

        # We need to fetch model to determ what to fetch.
        if not did_first_sync:
            data = await client.read_gatt_char(CHAR_UUID_MODEL_NUMBER_STRING)
            model_code = data.decode("utf-8")
            model = AirthingsDeviceType.from_raw_value(model_code)
            if model == AirthingsDeviceType.UNKNOWN:
                raise UnsupportedDeviceError(f"Model {model_code} is not supported")
            device_info.model = model

        characteristics = _CHARS_BY_MODELS.get(
            device_info.model.value, device_info_characteristics
        )

        self.logger.debug("Reading %d device characteristics", len(characteristics))

        for characteristic in characteristics:
            if (
                did_first_sync
                and characteristic.name != "firmware_rev"
                and characteristic.name not in self._unread_device_info
            ):
                continue

            try:
                data = await client.read_gatt_char(characteristic.uuid)
            except BleakError as err:
                self.logger.debug(
                    "Failed to read device characteristic %s: %s",
                    characteristic.name,
                    type(err).__name__,
                )
                self._unread_device_info.add(characteristic.name)
                continue
            self._unread_device_info.discard(characteristic.name)
            if characteristic.name == "manufacturer":
                device_info.manufacturer = data.decode(characteristic.format)
            elif characteristic.name == "hardware_rev":
                device_info.hw_version = data.decode(characteristic.format)
            elif characteristic.name == "firmware_rev":
                device_info.sw_version = data.decode(characteristic.format)
            elif characteristic.name == "device_name":
                device_info.name = data.decode(characteristic.format)
            elif characteristic.name == "serial_nr":
                identifier = data.decode(characteristic.format)
                # Some devices return `Serial Number` on Mac instead of
                # the actual serial number.
                if identifier != "Serial Number":
                    device_info.identifier = identifier

        if (
            device_info.model == AirthingsDeviceType.WAVE_GEN_1
            and device_info.name
            and not device_info.identifier
        ):
            # For the Wave gen. 1 we need to fetch the identifier in the device name.
            # Example: From `AT#123456-2900Radon` we need to fetch `123456`.
            wave1_identifier = re.search(r"(?<=\#)[0-9]{1,6}", device_info.name)
            if wave1_identifier is not None and len(wave1_identifier.group()) == 6:
                device_info.identifier = wave1_identifier.group()

        # In some cases the device name will be empty, for example when using a Mac.
        if not device_info.name:
            device_info.name = device_info.friendly_name()

        device_info.did_first_sync = True

        # Copy the cached device_info to device
        for field in dataclasses.fields(device_info):
            name = field.name
            setattr(device, name, getattr(device_info, name))

    def _chip_versions(self) -> dict[AirthingsChip, str]:
        versions = dict(self._self_check_versions)
        cached = self._sub_chip_version_read
        if (
            cached is not None
            and cached.version
            and cached.key == self._sub_chip_version_cache_key()
        ):
            versions[AirthingsChip.SUB] = cached.version
        if ble := ble_version_from_revision(self.device_info.sw_version):
            versions[AirthingsChip.BLE] = ble
        if sub := sub_version_from_revision(self.device_info.sw_version):
            versions[AirthingsChip.SUB] = sub
        return versions

    def _sub_chip_version_cache_key(self) -> _ChipVersionsKey:
        return (
            ble_version_from_revision(self.device_info.sw_version),
            self._self_check_versions.get(AirthingsChip.MSP),
        )

    async def _read_sub_chip_version(
        self, client: BleakClient, characteristic: BleakGATTCharacteristic
    ) -> None:
        """Read the SUB chip version of a Wave Plus or Wave Radon.

        The request takes at most CHIP_VERSION_TIMEOUT, and stopping the
        notifications afterwards at most STOP_NOTIFY_TIMEOUT more.
        """
        if not supports_sub_chip_version(self.device_info.sw_version):
            return
        key = self._sub_chip_version_cache_key()
        cached = self._sub_chip_version_read
        if (
            cached is not None
            and cached.key == key
            and _now() - cached.read_at < SUB_CHIP_VERSION_MAX_AGE
        ):
            return
        decoder = SubChipVersionCommandDecode()
        receiver = decoder.make_data_receiver()
        try:
            async with asyncio.timeout(CHIP_VERSION_TIMEOUT):
                await client.start_notify(characteristic, receiver)
                await client.write_gatt_char(characteristic, bytearray(decoder.cmd))
                await receiver.wait_for_message(CHIP_VERSION_TIMEOUT)
        except (BleakError, TimeoutError) as err:
            self.logger.debug(
                "Failed to read the SUB chip version: %s", type(err).__name__
            )
            self._sub_chip_version_failed(key)
            return
        finally:
            await self._stop_notify_after_error(client, characteristic)
        result = decoder.decode_data(logger=self.logger, raw_data=receiver.message)
        if result is None:
            self._sub_chip_version_failed(key)
            return
        version = result.get(AirthingsChip.SUB)
        self._cache_sub_chip_version(key, version if isinstance(version, str) else None)

    def _sub_chip_version_failed(self, key: _ChipVersionsKey) -> None:
        failures = self._sub_chip_version_failures
        count = failures[1] + 1 if failures is not None and failures[0] == key else 1
        if count < SUB_CHIP_VERSION_MAX_FAILURES:
            self._sub_chip_version_failures = (key, count)
            return
        self.logger.debug("SUB chip version not read after %s attempts", count)
        cached = self._sub_chip_version_read
        self._cache_sub_chip_version(
            key, cached.version if cached is not None and cached.key == key else None
        )

    def _cache_sub_chip_version(
        self, key: _ChipVersionsKey, version: str | None
    ) -> None:
        self._sub_chip_version_read = _SubChipVersionRead(key, version, _now())
        self._sub_chip_version_failures = None

    async def _get_service_characteristics(
        self, client: BleakClient, device: AirthingsDevice
    ) -> None:
        svcs = client.services
        sensors = device.sensors
        for service in svcs:
            atom_write = service.get_characteristic(COMMAND_UUID_ATOM)
            atom_notify = service.get_characteristic(COMMAND_UUID_ATOM_NOTIFY)
            if (
                atom_write is not None
                and atom_notify is not None
                and device.model in AirthingsDeviceType.atom_devices()
            ):
                await self._atom_sensor_data(
                    client, device, sensors, atom_write, atom_notify
                )
            else:
                await self._wave_sensor_data(client, device, sensors, service)

    async def _wave_sensor_data(
        self,
        client: BleakClient,
        device: AirthingsDevice,
        sensors: dict[str, str | float | None],
        service: BleakGATTService,
    ) -> None:
        for characteristic in service.characteristics:
            uuid = characteristic.uuid
            uuid_str = str(uuid)
            if uuid in sensors_characteristics_uuid_str and uuid_str in SENSOR_DECODERS:
                try:
                    data = await client.read_gatt_char(characteristic)
                except BleakError as err:
                    self.logger.debug(
                        "Failed to read service characteristic %s: %s",
                        uuid_str,
                        type(err).__name__,
                    )
                    continue

                sensor_data = SENSOR_DECODERS[uuid_str](data)

                # Skipping for now
                if "date_time" in sensor_data:
                    sensor_data.pop("date_time")

                sensors.update(sensor_data)

                # Manage radon values
                if (d := sensor_data.get(RADON_1DAY_AVG)) is not None:
                    sensors[RADON_1DAY_LEVEL] = get_radon_level(float(d))
                    if not self.is_metric:
                        sensors[RADON_1DAY_AVG] = float(d) * BQ_TO_PCI_MULTIPLIER
                if (d := sensor_data.get(RADON_LONGTERM_AVG)) is not None:
                    sensors[RADON_LONGTERM_LEVEL] = get_radon_level(float(d))
                    if not self.is_metric:
                        sensors[RADON_LONGTERM_AVG] = float(d) * BQ_TO_PCI_MULTIPLIER

            if uuid_str in COMMAND_DECODERS:
                decoder = COMMAND_DECODERS[uuid_str]
                command_data_receiver = decoder.make_data_receiver()

                # Set up the notification handlers
                await client.start_notify(characteristic, command_data_receiver)
                try:
                    # send command to this 'indicate' characteristic
                    await client.write_gatt_char(characteristic, bytearray(decoder.cmd))
                    try:
                        await command_data_receiver.wait_for_message(COMMAND_TIMEOUT)
                    except asyncio.TimeoutError:
                        self.logger.debug(
                            "Timeout getting command data for %s",
                            type(decoder).__name__,
                        )
                except BaseException:
                    await self._stop_notify_after_error(client, characteristic)
                    raise
                await self._stop_notify(client, characteristic)

                if not command_data_receiver.complete:
                    continue

                command_sensor_data = decoder.decode_data(
                    logger=self.logger, raw_data=command_data_receiver.message
                )
                if command_sensor_data is None:
                    continue
                if (bat_data := command_sensor_data.get(BATTERY)) is not None:
                    sensors[BATTERY] = device.model.battery_percentage(float(bat_data))
                self._self_check_versions = {
                    chip: version
                    for chip in AirthingsChip
                    if isinstance(version := command_sensor_data.get(chip), str)
                }
                if uuid_str in _SUB_CHIP_VERSION_COMMAND_UUIDS:
                    await self._read_sub_chip_version(client, characteristic)

    async def _atom_sensor_data(
        self,
        client: BleakClient,
        device: AirthingsDevice,
        sensors: dict[str, str | float | None],
        atom_write: BleakGATTCharacteristic,
        atom_notify: BleakGATTCharacteristic,
    ) -> None:
        """Get sensor data from the device."""
        device.firmware = device.model.need_firmware_upgrade(
            self.device_info.sw_version
        )

        if device.firmware.need_firmware_upgrade and not self._warned_outdated_firmware:
            self._warned_outdated_firmware = True
            self.logger.warning(
                "The firmware for this device is not up to date, "
                "please update to %s or newer using the Airthings app.",
                device.firmware.required_version or "N/A",
            )

        connectivity_data = await self._create_decoder_and_fetch(
            client=client,
            atom_write=atom_write,
            atom_notify=atom_notify,
            url=AtomRequestPath.CONNECTIVITY_MODE,
        )
        if connectivity_data is not None:
            sensors.update(connectivity_data)

        sensor_data = await self._create_decoder_and_fetch(
            client=client,
            atom_write=atom_write,
            atom_notify=atom_notify,
            url=AtomRequestPath.LATEST_VALUES,
        )
        if sensor_data is not None:
            self._parse_sensor_data(
                device=device,
                sensors=sensors,
                sensor_data=sensor_data,
            )

    async def _create_decoder_and_fetch(
        self,
        client: BleakClient,
        atom_write: BleakGATTCharacteristic,
        atom_notify: BleakGATTCharacteristic,
        url: AtomRequestPath,
    ) -> dict[str, float | str | None] | None:
        """Create decoder and fetch data."""
        decoder = AtomCommandDecode(url=url)
        command_data_receiver = decoder.make_data_receiver()

        # Set up the notification handlers
        await client.start_notify(
            char_specifier=atom_notify, callback=command_data_receiver
        )

        try:
            # send command to this 'indicate' characteristic
            await client.write_gatt_char(atom_write, bytearray(decoder.cmd))
            try:
                await command_data_receiver.wait_for_message(COMMAND_TIMEOUT)
            except asyncio.TimeoutError:
                self.logger.debug("Timeout getting command data for %s", url.name)
        except BaseException:
            await self._stop_notify_after_error(client, atom_notify)
            raise
        await self._stop_notify(client, atom_notify)

        if not command_data_receiver.complete:
            return None

        return decoder.decode_data(
            logger=self.logger,
            raw_data=command_data_receiver.message,
        )

    async def _stop_notify(
        self, client: BleakClient, characteristic: BleakGATTCharacteristic
    ) -> None:
        async with asyncio.timeout(STOP_NOTIFY_TIMEOUT):
            await client.stop_notify(characteristic)

    async def _stop_notify_after_error(
        self, client: BleakClient, characteristic: BleakGATTCharacteristic
    ) -> None:
        try:
            await self._stop_notify(client, characteristic)
        except Exception as err:  # pylint: disable=broad-exception-caught
            self.logger.debug("Failed to stop notifications: %s", type(err).__name__)

    def _parse_sensor_data(
        self,
        device: AirthingsDevice,
        sensors: dict[str, str | float | None],
        sensor_data: dict[str, float | str | None],
    ) -> None:
        """Parse sensor data from the device."""
        new_values: dict[str, float | str | None] = {}

        if (bat_data := sensor_data.get(ATOM_BAT)) is not None:
            new_values[BATTERY] = device.model.battery_percentage(
                float(bat_data) / 1000.0
            )

        if (lux := sensor_data.get(ATOM_LUX)) is not None:
            new_values[LUX] = lux

        if (co2 := sensor_data.get(ATOM_CO2)) is not None:
            new_values[CO2] = co2

        if (voc := sensor_data.get(ATOM_VOC)) is not None:
            new_values[VOC] = voc

        if (hum := sensor_data.get(ATOM_HUMIDITY)) is not None:
            new_values[HUMIDITY] = float(hum) / 100.0

        if (temperature := sensor_data.get(ATOM_TEMPERATURE)) is not None:
            # Temperature reported as kelvin
            new_values[TEMPERATURE] = validate_value(
                value=round(float(temperature) / 100.0 - 273.15, 2),
                min_value=TEMPERATURE_MIN,
                max_value=TEMPERATURE_MAX,
            )

        if (noise := sensor_data.get(ATOM_NOISE)) is not None:
            new_values[NOISE] = noise

        if (pressure := sensor_data.get(ATOM_PRESSURE)) is not None:
            new_values[PRESSURE] = float(pressure) / (64 * 100)

        if (radon_1day_avg := sensor_data.get(ATOM_RADON_1DAY_AVG)) is not None:
            new_values[RADON_1DAY_AVG] = (
                float(radon_1day_avg)
                if self.is_metric
                else float(radon_1day_avg) * BQ_TO_PCI_MULTIPLIER
            )
            new_values[RADON_1DAY_LEVEL] = get_radon_level(float(radon_1day_avg))

        if (radon_week_avg := sensor_data.get(ATOM_RADON_WEEK_AVG)) is not None:
            new_values[RADON_WEEK_AVG] = (
                float(radon_week_avg)
                if self.is_metric
                else float(radon_week_avg) * BQ_TO_PCI_MULTIPLIER
            )
            new_values[RADON_WEEK_LEVEL] = get_radon_level(float(radon_week_avg))

        if (radon_month_avg := sensor_data.get(ATOM_RADON_MONTH_AVG)) is not None:
            new_values[RADON_MONTH_AVG] = (
                float(radon_month_avg)
                if self.is_metric
                else float(radon_month_avg) * BQ_TO_PCI_MULTIPLIER
            )
            new_values[RADON_MONTH_LEVEL] = get_radon_level(float(radon_month_avg))

        if (radon_year_avg := sensor_data.get(ATOM_RADON_YEAR_AVG)) is not None:
            new_values[RADON_YEAR_AVG] = (
                float(radon_year_avg)
                if self.is_metric
                else float(radon_year_avg) * BQ_TO_PCI_MULTIPLIER
            )
            new_values[RADON_YEAR_LEVEL] = get_radon_level(float(radon_year_avg))

        self.logger.debug("Decoded sensor field count: %d", len(new_values))

        sensors.update(new_values)

    def _handle_disconnect(
        self, disconnect_future: asyncio.Future[bool], _: BleakClient
    ) -> None:
        """Handle disconnect from device."""
        self.logger.debug("Disconnected from device")
        if not disconnect_future.done():
            disconnect_future.set_result(True)

    async def update_device(self, ble_device: BLEDevice) -> AirthingsDevice:
        """Connects to the device through BLE and retrieves relevant data"""
        # Try to abort early if the device name indicates it is not supported.
        # In some cases we only get the mac address, so we need to connect to
        # the device to get the name.
        if name := ble_device.name:
            if "Renew" in name or "View" in name:
                raise UnsupportedDeviceError(f"Model {name} is not supported")
        timed_out = False
        for attempt in range(self.max_attempts):
            is_final_attempt = attempt == self.max_attempts - 1
            try:
                return await self._update_device(ble_device)
            except DisconnectedError:
                if is_final_attempt:
                    raise
                self.logger.debug(
                    "Unexpected disconnect, retrying (attempt %d of %d)",
                    attempt + 2,
                    self.max_attempts,
                )
            except BleakError as err:
                if is_final_attempt:
                    raise
                self.logger.debug(
                    "BLE error, retrying (attempt %d of %d): %s",
                    attempt + 2,
                    self.max_attempts,
                    type(err).__name__,
                )
            except TimeoutError:
                if is_final_attempt or timed_out:
                    raise
                timed_out = True
                self.logger.debug(
                    "Update timed out, retrying (attempt %d of %d)",
                    attempt + 2,
                    self.max_attempts,
                )
        raise RuntimeError("Should not reach this point")

    async def _update_device(self, ble_device: BLEDevice) -> AirthingsDevice:
        """Connects to the device through BLE and retrieves relevant data"""
        device = AirthingsDevice()
        loop = asyncio.get_running_loop()
        disconnect_future = loop.create_future()
        client: BleakClientWithServiceCache = (
            await establish_connection(  # pylint: disable=line-too-long
                BleakClientWithServiceCache,
                ble_device,
                "Airthings device",
                disconnected_callback=partial(
                    self._handle_disconnect, disconnect_future
                ),
            )
        )
        try:
            async with (
                interrupt(
                    disconnect_future,
                    DisconnectedError,
                    "Disconnected from device",
                ),
                asyncio.timeout(UPDATE_TIMEOUT),
            ):
                await self._get_device_characteristics(client, device)
                await self._get_service_characteristics(client, device)
        except BleakError as err:
            if "not found" in str(err):  # In future bleak this is a named exception
                # Clear the char cache since a char is likely
                # missing from the cache
                await client.clear_cache()
            raise
        except UnsupportedDeviceError:
            await client.disconnect()
            raise
        finally:
            await client.disconnect()

        device.chip_versions = self._chip_versions()
        return device
