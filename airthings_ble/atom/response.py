from logging import Logger
from typing import Any, cast

import cbor2
from airthings_ble.atom.request import AtomRequestPath
from airthings_ble.connectivity_mode import AirthingsConnectivityMode
from airthings_ble.const import ATOM_RESPONSE_HEADER, CONNECTIVITY_MODE


class AtomResponseError(ValueError):
    """An Atom validation failure with a fixed, log-safe message."""


class AtomResponse:
    """Response for Airthings BLE Atom API"""

    response: bytes | bytearray
    random_bytes: bytes
    path: AtomRequestPath

    def __init__(
        self,
        logger: Logger,
        response: bytes | bytearray | None,
        random_bytes: bytes,
        path: AtomRequestPath,
    ) -> None:
        self.logger = logger
        if response is None:
            raise AtomResponseError("Response cannot be None")
        self.response = response
        self.random_bytes = random_bytes
        self.path = path

    @staticmethod
    def _loads(data: bytes | bytearray) -> object:
        try:
            return cbor2.loads(bytes(data))
        except (cbor2.CBORError, TypeError) as err:
            raise AtomResponseError("Invalid CBOR data") from err

    def parse(self) -> dict[str, float | str | None] | None:
        self.logger.debug(
            "Decoding %s response (%d bytes)", self.path.name, len(self.response)
        )
        if self.response[0:2] != ATOM_RESPONSE_HEADER:
            raise AtomResponseError("Invalid response header")

        if self.response[2:4] != self.random_bytes:
            raise AtomResponseError("Invalid response checksum")

        if len(self.response) < 6:
            self.logger.debug("Expected at least 6 bytes, got %d", len(self.response))
            raise AtomResponseError("Response too short")

        if self.response[4] != 0x81:
            self.logger.debug(
                "Expected CBOR array marker 0x81, got 0x%02x", self.response[4]
            )
            raise AtomResponseError("Invalid response type")

        if self.response[5] != 0xA2:
            self.logger.debug(
                "Expected CBOR map marker 0xa2, got 0x%02x", self.response[5]
            )
            raise AtomResponseError("Invalid response array length")

        data_bytes = self.response[4:]
        decoded_data = cast(list[dict[int, Any]], self._loads(data_bytes))

        if path := decoded_data[0].get(0):
            if path != self.path.value:
                received = next(
                    (item.name for item in AtomRequestPath if path == item.value),
                    "unknown",
                )
                self.logger.debug("Expected path %s, got %s", self.path.name, received)
                raise AtomResponseError("Response path does not match request path")
        else:
            raise AtomResponseError("Response path missing")

        if (data := decoded_data[0].get(2)) is not None:

            if (
                self.path == AtomRequestPath.CONNECTIVITY_MODE
                and isinstance(data, int)
                and not isinstance(data, bool)
            ):
                mode = AirthingsConnectivityMode.from_atom_int(data)
                return {CONNECTIVITY_MODE: mode.value if mode else None}

            if self.path == AtomRequestPath.LATEST_VALUES:
                if isinstance(data, bytes):
                    # Need to use cbor2 to decode the bytes again
                    data = self._loads(data)

                if isinstance(data, dict):
                    return data

            expected = (
                "int" if self.path == AtomRequestPath.CONNECTIVITY_MODE else "dict"
            )
            self.logger.debug("Expected %s data, got %s", expected, type(data).__name__)
            raise AtomResponseError("Invalid response data type")
        raise AtomResponseError("Response data missing")
