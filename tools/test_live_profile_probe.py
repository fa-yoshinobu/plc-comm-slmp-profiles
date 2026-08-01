from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

import live_profile_probe as probe


class _FakeSocket:
    def __init__(self, response: bytes) -> None:
        self.response = bytearray(response)
        self.closed = False
        self.sent = b""

    def gettimeout(self) -> float:
        return 1.0

    def sendall(self, frame: bytes) -> None:
        self.sent = frame

    def recv(self, size: int) -> bytes:
        result = bytes(self.response[:size])
        del self.response[:size]
        return result

    def close(self) -> None:
        self.closed = True


def _profile(frame: str) -> probe.Profile:
    return probe.Profile("test", frame, "iQ-R", {"word": 0x0000, "bit": 0x0001})


def _request(frame: str, *, serial: int = 0x1234) -> bytes:
    return probe.request_frame(
        _profile(frame),
        probe.COMMAND_TYPE_NAME,
        0,
        b"",
        serial=serial,
        monitoring_timer=0x10,
        network=1,
        station=2,
        module_io=0x03FF,
        multidrop=3,
    )


def _response(
    request: bytes, frame: str, *, serial: int | None = None, route: bytes | None = None
) -> bytes:
    payload = b"\x00\x00"
    if frame == "3E":
        target = request[2:7] if route is None else route
        return b"\xd0\x00" + target + len(payload).to_bytes(2, "little") + payload
    response_serial = request[2:4] if serial is None else serial.to_bytes(2, "little")
    target = request[6:11] if route is None else route
    return (
        b"\xd4\x00"
        + response_serial
        + b"\x00\x00"
        + target
        + len(payload).to_bytes(2, "little")
        + payload
    )


class EmitTests(unittest.TestCase):
    def test_emit_is_ascii_safe_on_cp932_stdout(self) -> None:
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="cp932", newline="\n")

        with redirect_stdout(stream):
            probe.emit({"text": "\ufffd"})
            stream.flush()

        encoded = buffer.getvalue()
        self.assertTrue(encoded.isascii())
        self.assertEqual(json.loads(encoded.decode("ascii")), {"text": "\ufffd"})

    def test_emit_records_validated_response_association(self) -> None:
        output = io.StringIO()
        response = probe.Response(
            end_code=0,
            data=b"",
            frame="4E",
            serial=0x1234,
            route_hex="0102ff0303",
        )

        with redirect_stdout(output):
            probe.emit({"operation": "test"}, responses=(response,))

        result = json.loads(output.getvalue())
        self.assertEqual(
            result["response_associations"],
            [{"frame": "4E", "serial": 0x1234, "route_hex": "0102ff0303"}],
        )


class TypeNameTests(unittest.TestCase):
    def test_type_name_fields_separate_binary_type_code(self) -> None:
        data = b"MXR300-32       " + bytes.fromhex("cdab")

        fields = probe.type_name_fields(data)

        self.assertEqual(fields["raw_hex"], data.hex())
        self.assertEqual(fields["text"], "MXR300-32")
        self.assertEqual(fields["type_code_hex"], "cdab")

    def test_type_name_fields_omit_type_code_when_response_is_short(self) -> None:
        fields = probe.type_name_fields(b"MXR300-32")

        self.assertEqual(fields["text"], "MXR300-32")
        self.assertNotIn("type_code_hex", fields)


class ResponseAssociationTests(unittest.TestCase):
    def test_valid_4e_response_records_request_identity(self) -> None:
        request = _request("4E")
        sock = _FakeSocket(_response(request, "4E"))

        response = probe.send_request(sock, _profile("4E"), request)  # type: ignore[arg-type]

        self.assertEqual(response.serial, 0x1234)
        self.assertEqual(response.route_hex, request[6:11].hex())
        self.assertFalse(sock.closed)

    def test_4e_serial_mismatch_retires_socket(self) -> None:
        request = _request("4E")
        sock = _FakeSocket(_response(request, "4E", serial=0x9999))

        with self.assertRaisesRegex(ValueError, "serial mismatch"):
            probe.send_request(sock, _profile("4E"), request)  # type: ignore[arg-type]
        self.assertTrue(sock.closed)

    def test_delayed_4e_response_cannot_be_skipped_for_a_later_match(self) -> None:
        request = _request("4E")
        delayed = _response(request, "4E", serial=0x1111)
        matching = _response(request, "4E")
        sock = _FakeSocket(delayed + matching)

        with self.assertRaisesRegex(ValueError, "serial mismatch"):
            probe.send_request(sock, _profile("4E"), request)  # type: ignore[arg-type]

        self.assertTrue(sock.closed)
        self.assertTrue(bytes(sock.response).endswith(matching))

    def test_3e_and_4e_route_mismatch_retires_socket(self) -> None:
        for frame in ("3E", "4E"):
            with self.subTest(frame=frame):
                request = _request(frame)
                sock = _FakeSocket(
                    _response(request, frame, route=b"\x09\x09\x09\x09\x09")
                )

                with self.assertRaisesRegex(ValueError, "route mismatch"):
                    probe.send_request(sock, _profile(frame), request)  # type: ignore[arg-type]
                self.assertTrue(sock.closed)


if __name__ == "__main__":
    unittest.main()
