import logging
from unittest.mock import patch

import cbor2
import pytest
from airthings_ble.atom.request_path import AtomRequestPath
from airthings_ble.atom.response import AtomResponse
from airthings_ble.command_decode import AtomCommandDecode
from airthings_ble.connectivity_mode import AirthingsConnectivityMode

_LOGGER = logging.getLogger(__name__)
logging.basicConfig(level=logging.DEBUG)


@pytest.mark.parametrize("buffer_type", [bytes, bytearray])
def test_atom_response_wave_enhance_latest_values(
    buffer_type: type[bytes | bytearray],
) -> None:
    """Test Wave Enhance latest values."""
    random_bytes = bytes.fromhex("A1B2")

    response = AtomResponse(
        logger=_LOGGER,
        response=buffer_type.fromhex(
            "0345a1b281a2006d32393939392f302f333130313202583ea9634e4f49"
            + "182763544d501972f06348554d190d2f63434f321902dc63564f43190115634c5"
            + "55801635052531a005f364663424154190b346354494d1876"
        ),
        random_bytes=random_bytes,
        path=AtomRequestPath.LATEST_VALUES,
    )

    sensor_data = response.parse()
    assert sensor_data is not None

    assert sensor_data["TMP"] == 29424
    assert sensor_data["HUM"] == 3375
    assert sensor_data["CO2"] == 732
    assert sensor_data["VOC"] == 277
    assert sensor_data["LUX"] == 1
    assert sensor_data["PRS"] == 6239814
    assert sensor_data["BAT"] == 2868
    assert sensor_data["TIM"] == 118
    assert sensor_data["NOI"] == 39


@pytest.mark.parametrize("buffer_type", [bytes, bytearray])
def test_atom_response_corentium_home_2_latest_values(
    buffer_type: type[bytes | bytearray],
) -> None:
    """Test Corentium Home 2 latest values."""
    random_bytes = bytes.fromhex("CCA4")

    response = AtomResponse(
        logger=_LOGGER,
        response=buffer_type.fromhex(
            "0345CCA481A2006D32393939392F302F3331303132025831A863523234"
            + "0363523744076352333007635231591263544D501973D76348554D190D8C63424"
            + "154190B816354494D19061D"
        ),
        random_bytes=random_bytes,
        path=AtomRequestPath.LATEST_VALUES,
    )

    sensor_data = response.parse()
    assert sensor_data is not None

    assert sensor_data["TMP"] == 29655
    assert sensor_data["HUM"] == 3468
    assert sensor_data["BAT"] == 2945
    assert sensor_data["TIM"] == 1565
    assert sensor_data["R24"] == 3
    assert sensor_data["R7D"] == 7
    assert sensor_data["R30"] == 7
    assert sensor_data["R1Y"] == 18


@pytest.mark.parametrize("buffer_type", [bytes, bytearray])
def test_atom_response_corentium_home_2_connectivity_mode(
    buffer_type: type[bytes | bytearray],
) -> None:
    """Test Corentium Home 2 connectivity mode response."""
    random_bytes = bytes.fromhex("5F93")

    response = AtomResponse(
        logger=_LOGGER,
        response=buffer_type.fromhex("03455F9381A2006A31372F302F33313130300204"),
        random_bytes=random_bytes,
        path=AtomRequestPath.CONNECTIVITY_MODE,
    )

    data = response.parse()
    assert data is not None

    assert data == {"connectivity_mode": "Bluetooth"}


def test_empty_response() -> None:
    """Test empty atom request."""
    random_bytes = bytes.fromhex("1234")

    with pytest.raises(ValueError):
        AtomResponse(
            logger=_LOGGER,
            response=None,
            random_bytes=random_bytes,
            path=AtomRequestPath.LATEST_VALUES,
        )


@pytest.mark.parametrize(
    "response,exception",
    [
        (
            bytes.fromhex("03845F9381A2006A31372F302F33313130300204"),
            "Invalid response header",
        ),
        (
            bytes.fromhex("03455F9381A2006A31372F302F33313130300204"),
            "Invalid response checksum",
        ),
        (
            bytes.fromhex("0345123482A2006A31372F302F33313130300204"),
            "Invalid response type",
        ),
        (
            bytes.fromhex("034512348181006A31372F302F33313130300204"),
            "Invalid response array length",
        ),
        (
            bytes.fromhex("03451234"),
            "Response too short",
        ),
        (
            bytes.fromhex("0345123481"),
            "Response too short",
        ),
        (
            bytes.fromhex("0345123481A2006A31372F302F333131"),
            "Invalid CBOR data",
        ),
        (
            bytes.fromhex("0345123481A2006D32393939392F302F33313031320241A1"),
            "Invalid CBOR data",
        ),
        (
            bytes.fromhex(
                "0345123481A2006D32393939392F302F3331303132" "02C8C482028203A1044178"
            ),
            "Invalid CBOR data",
        ),
        (
            bytes.fromhex(
                "0345123481A2006D32393939392F302F3331303132" "024AC8C482028203A1044178"
            ),
            "Invalid CBOR data",
        ),
        (
            bytes.fromhex("0345123481A2006A31372F302F33313130300204"),
            "Response path does not match request path",
        ),
        (
            bytes.fromhex("0345123481A20161780204"),
            "Response path missing",
        ),
        (
            bytes.fromhex("0345123481A2006D32393939392F302F33313031320104"),
            "Response data missing",
        ),
        (
            bytes.fromhex("0345123481A2006D32393939392F302F33313031320204"),
            "Invalid response data type",
        ),
        (
            bytes.fromhex("0345123481A2006D32393939392F302F333130313202428102"),
            "Invalid response data type",
        ),
    ],
)
def test_invalid_responses(
    response: bytes, exception: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Reject invalid responses without logging packet contents."""
    caplog.set_level(logging.DEBUG, logger=_LOGGER.name)
    random_bytes = bytes.fromhex("1234")

    atom_response = AtomResponse(
        logger=_LOGGER,
        response=response,
        random_bytes=random_bytes,
        path=AtomRequestPath.LATEST_VALUES,
    )
    with pytest.raises(ValueError, match=f"^{exception}$"):
        atom_response.parse()
    decoder = AtomCommandDecode(AtomRequestPath.LATEST_VALUES)
    decoder.request.random_bytes = random_bytes
    assert decoder.decode_data(_LOGGER, bytearray(response)) is None
    assert [r.message for r in caplog.records if r.levelno >= logging.ERROR] == [
        f"Failed to decode command response for LATEST_VALUES ({len(response)} bytes): {exception}"
    ]
    assert response.hex() not in caplog.text.lower()
    assert "1234" not in caplog.text
    assert "5f93" not in caplog.text
    assert "17/0/31100" not in caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(
            "00", AirthingsConnectivityMode.NOT_CONFIGURED.value, id="not_configured"
        ),
        pytest.param("01", AirthingsConnectivityMode.SMARTLINK.value, id="smartlink"),
        pytest.param("04", AirthingsConnectivityMode.BLE.value, id="ble"),
        pytest.param("02", None, id="unknown"),
    ],
)
def test_atom_response_connectivity_mode(value: str, expected: str | None) -> None:
    """Test the connectivity mode value maps to a mode, or None when unknown."""
    response = AtomResponse(
        logger=_LOGGER,
        response=bytes.fromhex(f"03455F9381A2006A31372F302F333131303002{value}"),
        random_bytes=bytes.fromhex("5F93"),
        path=AtomRequestPath.CONNECTIVITY_MODE,
    )

    assert response.parse() == {"connectivity_mode": expected}


@pytest.mark.parametrize("payload", [b"", b"\x81"])
def test_atom_command_decode_short_response(payload: bytes) -> None:
    """Test a truncated Atom response decodes to None instead of raising."""
    decoder = AtomCommandDecode(url=AtomRequestPath.LATEST_VALUES)
    raw_data = bytearray.fromhex("0345") + decoder.request.random_bytes + payload

    assert decoder.decode_data(logger=_LOGGER, raw_data=raw_data) is None


def test_atom_response_latest_values_as_map() -> None:
    """Test latest values sent as a CBOR map rather than wrapped bytes."""
    response = AtomResponse(
        logger=_LOGGER,
        response=bytes.fromhex(
            "0345123481A2006D32393939392F302F333130313202A163544D501972F0"
        ),
        random_bytes=bytes.fromhex("1234"),
        path=AtomRequestPath.LATEST_VALUES,
    )

    assert response.parse() == {"TMP": 29424}


@pytest.mark.parametrize("buffer_type", [bytes, bytearray])
def test_atom_response_decodes_from_bytes(
    buffer_type: type[bytes | bytearray],
) -> None:
    """Test the CBOR payload is passed to cbor2 as bytes."""
    loads = cbor2.loads
    received: list[type] = []

    def bytes_only_loads(data: object) -> object:
        received.append(type(data))
        if not isinstance(data, bytes):
            raise TypeError("argument 'data' is not an instance of 'bytes'")
        return loads(data)

    response = AtomResponse(
        logger=_LOGGER,
        response=buffer_type.fromhex(
            "0345123481A2006D32393939392F302F333130313202A163544D501972F0"
        ),
        random_bytes=bytes.fromhex("1234"),
        path=AtomRequestPath.LATEST_VALUES,
    )

    with patch("airthings_ble.atom.response.cbor2.loads", bytes_only_loads):
        assert response.parse() == {"TMP": 29424}
    assert received == [bytes]


def test_atom_response_connectivity_mode_not_an_integer() -> None:
    """Test a connectivity mode that is not an integer is rejected."""
    response = AtomResponse(
        logger=_LOGGER,
        response=bytes.fromhex("03455F9381A2006A31372F302F333131303002617A"),
        random_bytes=bytes.fromhex("5F93"),
        path=AtomRequestPath.CONNECTIVITY_MODE,
    )

    with pytest.raises(ValueError, match="^Invalid response data type$"):
        response.parse()


@pytest.mark.parametrize("value", ["F4", "F5"])
def test_atom_response_connectivity_mode_boolean(value: str) -> None:
    """Test a boolean connectivity mode is rejected instead of read as 0 or 1."""
    response = AtomResponse(
        logger=_LOGGER,
        response=bytes.fromhex(f"03455F9381A2006A31372F302F333131303002{value}"),
        random_bytes=bytes.fromhex("5F93"),
        path=AtomRequestPath.CONNECTIVITY_MODE,
    )

    with pytest.raises(ValueError, match="^Invalid response data type$"):
        response.parse()


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        (b"", "Expected at least 6 bytes, got 4"),
        (bytes.fromhex("82a2"), "Expected CBOR array marker 0x81, got 0x82"),
        (bytes.fromhex("81a1"), "Expected CBOR map marker 0xa2, got 0xa1"),
        (
            cbor2.dumps([{0: "private-path", 2: "private-value"}]),
            "Expected path LATEST_VALUES, got unknown",
        ),
        (
            cbor2.dumps(
                [{0: AtomRequestPath.CONNECTIVITY_MODE.value, 2: "private-value"}]
            ),
            "Expected path LATEST_VALUES, got CONNECTIVITY_MODE",
        ),
        (
            cbor2.dumps([{0: AtomRequestPath.LATEST_VALUES.value, 2: "private-value"}]),
            "Expected dict data, got str",
        ),
    ],
)
def test_atom_debug_details(
    payload: bytes, detail: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Show protocol details without exposing unknown paths or sensor data."""
    decoder = AtomCommandDecode(AtomRequestPath.LATEST_VALUES)
    raw = bytearray.fromhex("0345") + decoder.request.random_bytes + payload
    with caplog.at_level(logging.DEBUG):
        assert decoder.decode_data(_LOGGER, raw) is None
    assert detail in [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert "private-" not in caplog.text
    assert raw.hex() not in caplog.text.lower()


def test_unexpected_value_error_is_private(caplog: pytest.LogCaptureFixture) -> None:
    """Do not forward arbitrary exception text from a decoder."""
    decoder = AtomCommandDecode(AtomRequestPath.LATEST_VALUES)
    with patch.object(AtomResponse, "parse", side_effect=ValueError("private-error")):
        assert decoder.decode_data(_LOGGER, bytearray(b"private")) is None
    assert caplog.messages == [
        "Failed to decode command response for LATEST_VALUES (7 bytes): ValueError"
    ]
