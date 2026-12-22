"""Tests for the minimal pure-Python X11 TCP clipboard server."""

from __future__ import annotations

import socket
import struct

from indevcontainer.x11_clipboard import (
    X11ClipboardServer,
    _pad4,
    _recv_exact,
    build_xauthority_record,
)


class _FakeBackend:
    def __init__(
        self,
        *,
        targets: list[str] | None = None,
        png: bytes | None = None,
        text: bytes | None = None,
    ) -> None:
        self.targets = targets if targets is not None else []
        self.png = png
        self.text = text
        self.written: list[bytes] = []

    def read_targets(self) -> list[str]:
        return list(self.targets)

    def read_image_png(self) -> bytes | None:
        return self.png

    def read_text(self) -> bytes | None:
        return self.text

    def write_text(self, data: bytes) -> bool:
        self.written.append(data)
        self.text = data
        return True


def _x11_handshake(port: int, cookie: bytes, proto: bytes = b"MIT-MAGIC-COOKIE-1") -> tuple[socket.socket, int]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    hdr = struct.pack("<BBHHHH2x", ord("l"), 0, 11, 0, len(proto), len(cookie))
    sock.sendall(hdr + _pad4(proto) + _pad4(cookie))
    reply_hdr = _recv_exact(sock, 8)
    assert reply_hdr is not None
    status, _extra, _maj, _min, body_words = struct.unpack("<BBHHH", reply_hdr)
    body = _recv_exact(sock, body_words * 4)
    assert body is not None
    return sock, status


def _intern_atom(sock: socket.socket, name: str) -> int:
    raw = name.encode("latin1")
    padded = _pad4(raw)
    req_len = 2 + len(padded) // 4
    sock.sendall(struct.pack("<BBHH2x", 16, 0, req_len, len(raw)) + padded)
    reply = _recv_exact(sock, 32)
    assert reply is not None
    assert reply[0] == 1
    return struct.unpack_from("<I", reply, 8)[0]


def _get_property(sock: socket.socket, win: int, prop: int) -> tuple[int, int, bytes]:
    sock.sendall(struct.pack("<BBHIIIII", 20, 0, 6, win, prop, 0, 0, 0x100000))
    reply = _recv_exact(sock, 32)
    assert reply is not None
    assert reply[0] == 1
    fmt = reply[1]
    extra_words, prop_type, _bytes_after, value_len = struct.unpack_from("<IIII", reply, 4)
    raw = _recv_exact(sock, extra_words * 4) if extra_words else b""
    assert raw is not None
    unit = fmt // 8 if fmt in (8, 16, 32) else 1
    return prop_type, fmt, raw[: value_len * unit]


class TestX11ClipboardServer:
    def test_rejects_wrong_or_missing_cookie(self):
        backend = _FakeBackend(targets=["image/png"], png=b"\x89PNG")
        with X11ClipboardServer(backend) as srv:
            s1, status1 = _x11_handshake(srv.port, b"\x00" * 16)
            s1.close()
            s2, status2 = _x11_handshake(srv.port, b"", proto=b"")
            s2.close()

        assert status1 == 0
        assert status2 == 0

    def test_change_property_emits_property_notify_timestamp(self):
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            try:
                prop = _intern_atom(sock, "RCLIPBOARD")
                # Zero-length ChangeProperty (opcode 18), as used by arboard/x11-clipboard
                sock.sendall(struct.pack("<BBHIIIB3xI", 18, 0, 6, 0x00200000, prop, 31, 8, 0))
                ev = _recv_exact(sock, 32)
                assert ev is not None
                assert ev[0] == 28  # PropertyNotify
                win, atom, ts, state = struct.unpack_from("<IIIB", ev, 4)
                assert win == 0x00200000
                assert atom == prop
                assert ts > 0
                assert state == 0
            finally:
                sock.close()

    def test_serves_targets_image_png_and_utf8_text(self):
        png_bytes = b"\x89PNG\r\n\x1a\nhello-image-bytes"
        backend = _FakeBackend(
            targets=["TARGETS", "image/png", "UTF8_STRING"],
            png=png_bytes,
            text=b"hello from mac",
        )
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            try:
                win = 0x00200000
                clipboard_atom = _intern_atom(sock, "CLIPBOARD")
                targets_atom = _intern_atom(sock, "TARGETS")
                png_atom = _intern_atom(sock, "image/png")
                utf8_atom = _intern_atom(sock, "UTF8_STRING")
                prop_atom = _intern_atom(sock, "PROPERTY")

                # 1. ConvertSelection(TARGETS) -> SelectionNotify -> GetProperty
                sock.sendall(
                    struct.pack("<BBHIIIII", 24, 0, 6, win, clipboard_atom, targets_atom, prop_atom, 1)
                )
                ev = _recv_exact(sock, 32)
                assert ev is not None and ev[0] == 31  # SelectionNotify
                assert struct.unpack_from("<I", ev, 20)[0] == prop_atom
                ptype, fmt, data = _get_property(sock, win, prop_atom)
                assert ptype == 4  # ATOM
                assert fmt == 32
                atoms_returned = list(struct.unpack(f"<{len(data) // 4}I", data))
                assert png_atom in atoms_returned
                assert utf8_atom in atoms_returned

                # 2. ConvertSelection(image/png) -> PNG bytes
                sock.sendall(
                    struct.pack("<BBHIIIII", 24, 0, 6, win, clipboard_atom, png_atom, prop_atom, 1)
                )
                ev2 = _recv_exact(sock, 32)
                assert ev2 is not None and ev2[0] == 31
                ptype2, fmt2, data2 = _get_property(sock, win, prop_atom)
                assert ptype2 == png_atom
                assert fmt2 == 8
                assert data2 == png_bytes

                # 3. ConvertSelection(UTF8_STRING) -> text bytes
                sock.sendall(
                    struct.pack("<BBHIIIII", 24, 0, 6, win, clipboard_atom, utf8_atom, prop_atom, 1)
                )
                ev3 = _recv_exact(sock, 32)
                assert ev3 is not None and ev3[0] == 31
                ptype3, fmt3, data3 = _get_property(sock, win, prop_atom)
                assert ptype3 == utf8_atom
                assert fmt3 == 8
                assert data3 == b"hello from mac"
            finally:
                sock.close()

    def test_set_selection_owner_pulls_written_text_to_host_backend(self):
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            try:
                win = 0x00200000
                clipboard_atom = _intern_atom(sock, "CLIPBOARD")
                # SetSelectionOwner (opcode 22)
                sock.sendall(struct.pack("<BBHIII", 22, 0, 4, win, clipboard_atom, 1))
                # Server sends SelectionRequest (event code 30) asking for UTF8_STRING
                ev = _recv_exact(sock, 32)
                assert ev is not None and ev[0] == 30
                _ts, owner, requestor, _sel, target, prop = struct.unpack_from("<IIIIII", ev, 4)
                assert owner == win
                # Client replies via ChangeProperty on requestor/prop
                payload = b"copied from copilot"
                padded = _pad4(payload)
                sock.sendall(
                    struct.pack(
                        "<BBHIIIB3xI",
                        18,
                        0,
                        6 + len(padded) // 4,
                        requestor,
                        prop,
                        target,
                        8,
                        len(payload),
                    )
                    + padded
                )
                # Server must emit SelectionClear (code 29) and release ownership
                # so xclip -i exits and arboard reads fresh host data next time.
                clear_ev = _recv_exact(sock, 32)
                assert clear_ev is not None and clear_ev[0] == 29
                _ts2, cleared_owner, cleared_sel = struct.unpack_from("<III", clear_ev, 4)
                assert cleared_owner == win
                assert cleared_sel == clipboard_atom

                # GetSelectionOwner (opcode 23) should now return virtual host owner (2).
                sock.sendall(struct.pack("<BBHI", 23, 0, 2, clipboard_atom))
                owner_reply = _recv_exact(sock, 32)
                assert owner_reply is not None and owner_reply[0] == 1
                assert struct.unpack_from("<I", owner_reply, 8)[0] == 2
            finally:
                sock.close()

        assert backend.written == [b"copied from copilot"]

    def test_empty_selection_write_clears_host_clipboard(self):
        backend = _FakeBackend(text=b"stale")
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            try:
                win = 0x00200000
                clipboard_atom = _intern_atom(sock, "CLIPBOARD")
                sock.sendall(struct.pack("<BBHIII", 22, 0, 4, win, clipboard_atom, 1))
                ev = _recv_exact(sock, 32)
                assert ev is not None and ev[0] == 30
                _ts, _owner, requestor, _sel, target, prop = struct.unpack_from("<IIIIII", ev, 4)
                # Zero-length UTF8_STRING ChangeProperty clears the host clipboard.
                sock.sendall(
                    struct.pack("<BBHIIIB3xI", 18, 0, 6, requestor, prop, target, 8, 0)
                )
                clear_ev = _recv_exact(sock, 32)
                assert clear_ev is not None and clear_ev[0] == 29
            finally:
                sock.close()

        assert backend.written == [b""]
        assert backend.text == b""

    def test_incr_chunked_selection_write_accumulates_before_writing(self):
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            try:
                win = 0x00200000
                clipboard_atom = _intern_atom(sock, "CLIPBOARD")
                incr_atom = _intern_atom(sock, "INCR")
                sock.sendall(struct.pack("<BBHIII", 22, 0, 4, win, clipboard_atom, 1))
                ev = _recv_exact(sock, 32)
                assert ev is not None and ev[0] == 30
                _ts, _owner, requestor, _sel, target, prop = struct.unpack_from("<IIIIII", ev, 4)

                # Step 1: announce INCR with 32-bit size hint (format=32, 1 item).
                sock.sendall(
                    struct.pack("<BBHIIIB3xII", 18, 0, 7, requestor, prop, incr_atom, 32, 1, 12)
                )
                ack1 = _recv_exact(sock, 32)
                assert ack1 is not None and ack1[0] == 28 and ack1[16] == 1  # PropertyDelete
                assert backend.written == []

                # Step 2: send chunk 1 and chunk 2.
                for chunk in (b"hello ", b"world!"):
                    padded = _pad4(chunk)
                    sock.sendall(
                        struct.pack(
                            "<BBHIIIB3xI",
                            18,
                            0,
                            6 + len(padded) // 4,
                            requestor,
                            prop,
                            target,
                            8,
                            len(chunk),
                        )
                        + padded
                    )
                    ack = _recv_exact(sock, 32)
                    assert ack is not None and ack[0] == 28 and ack[16] == 1
                    assert backend.written == []

                # Step 3: send zero-length terminator chunk -> PropertyDelete + SelectionClear.
                sock.sendall(
                    struct.pack("<BBHIIIB3xI", 18, 0, 6, requestor, prop, target, 8, 0)
                )
                ack_end = _recv_exact(sock, 32)
                assert ack_end is not None and ack_end[0] == 28 and ack_end[16] == 1
                clear_ev = _recv_exact(sock, 32)
                assert clear_ev is not None and clear_ev[0] == 29
            finally:
                sock.close()

        assert backend.written == [b"hello world!"]

    def test_unhandled_reply_opcode_returns_bad_implementation_error(self):
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            sock, status = _x11_handshake(srv.port, srv.cookie)
            assert status == 1
            sock.settimeout(2.0)
            try:
                # GetModifierMapping (opcode 119, length 1) expects a reply;
                # server must return an X11 Error instead of letting the client hang.
                sock.sendall(struct.pack("<BBH", 119, 0, 1))
                err = _recv_exact(sock, 32)
                assert err is not None
                assert err[0] == 0  # Error
                assert err[1] == 17  # BadImplementation
                assert err[10] == 119  # major_opcode
            finally:
                sock.close()

    def test_distinct_resource_id_base_per_connection(self):
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            bases = []
            for _ in range(2):
                sock = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
                try:
                    proto = b"MIT-MAGIC-COOKIE-1"
                    hdr = struct.pack("<BBHHHH2x", ord("l"), 0, 11, 0, len(proto), len(srv.cookie))
                    sock.sendall(hdr + _pad4(proto) + _pad4(srv.cookie))
                    rhdr = _recv_exact(sock, 8)
                    assert rhdr is not None
                    status, _, _, _, words = struct.unpack("<BBHHH", rhdr)
                    assert status == 1
                    body = _recv_exact(sock, words * 4)
                    assert body is not None
                    bases.append(struct.unpack_from("<I", body, 4)[0])
                finally:
                    sock.close()
        assert bases[0] != bases[1]

    def test_stalled_unauthenticated_handshake_times_out(self, monkeypatch):
        from indevcontainer import x11_clipboard

        monkeypatch.setattr(x11_clipboard, "_X11_HANDSHAKE_TIMEOUT", 0.15)
        backend = _FakeBackend()
        with X11ClipboardServer(backend) as srv:
            sock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
            sock.settimeout(2.0)
            try:
                # Send no handshake bytes; server should time out and close.
                assert sock.recv(64) == b""
            finally:
                sock.close()

    def test_concurrent_servers_have_distinct_displays_and_xauthority_octal(self):
        b1, b2 = _FakeBackend(), _FakeBackend()
        with X11ClipboardServer(b1) as s1, X11ClipboardServer(b2) as s2:
            assert s1.display_num != s2.display_num
            assert s1.xauthority_octal() != s2.xauthority_octal()

    def test_xauthority_record_uses_family_wild(self):
        cookie = b"\x01\x02" * 8
        rec = build_xauthority_record(42, cookie)
        family, addr_len, num_len = struct.unpack_from(">HHH", rec, 0)
        assert family == 0xFFFF
        assert addr_len == 0
        assert num_len == 2
        assert b"42" in rec
        assert b"MIT-MAGIC-COOKIE-1" in rec
        assert rec.endswith(cookie)
