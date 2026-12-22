"""Minimal pure-Python X11 TCP clipboard server for container clipboard passthrough.

GitHub Copilot CLI (`1.0.51+`) uses ``@teddyzhu/clipboard`` (backed by Rust
``clipboard-rs`` / ``x11rb``) on Linux, which speaks the raw X11 wire protocol
rather than shelling out to ``wl-paste`` / ``xclip``.

This module implements only the small subset of core X11 opcodes needed for
selection reads (``TARGETS``, ``image/png``, ``UTF8_STRING``, ``STRING``,
``text/plain``) and writes (``SetSelectionOwner`` -> ``SelectionRequest`` ->
host ``write_text``), authenticated with a per-session ``MIT-MAGIC-COOKIE-1``
secret over loopback TCP (``127.0.0.1:<6000 + display_num>``).
"""

from __future__ import annotations

import contextlib
import hmac
import secrets
import socket
import struct
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from indevcontainer.clipboard import ClipboardBackend

_X11_BASE_PORT = 6000
_DISPLAY_MIN = 10
_DISPLAY_MAX = 199

_ROOT_WINDOW = 0x00000001
_VIRTUAL_OWNER_WINDOW = 0x00000002
_DEFAULT_COLORMAP = 0x00000020
_ROOT_VISUAL = 0x00000021

_ATOM_ATOM = 4
_ATOM_STRING = 31

_AUTH_PROTOCOL_NAME = b"MIT-MAGIC-COOKIE-1"
_MAX_INCR_BYTES = 10 * 1024 * 1024  # 10 MiB cap for INCR clipboard writes
_MAX_X11_CONCURRENCY = 16
_X11_HANDSHAKE_TIMEOUT = 5.0

# Core X11 opcodes that never expect a reply (handled or safely ignored).
# Any other unhandled opcode receives a BadImplementation error (code 17)
# so X11 GUI apps fail fast instead of deadlocking on a missing reply.
_NO_REPLY_OPCODES = frozenset(
    {
        1,  # CreateWindow
        2,  # ChangeWindowAttributes
        4,  # DestroyWindow
        5,  # DestroySubwindows
        6,  # ChangeSaveSet
        7,  # ReparentWindow
        8,  # MapWindow
        9,  # MapSubwindows
        10,  # UnmapWindow
        11,  # UnmapSubwindows
        12,  # ConfigureWindow
        18,  # ChangeProperty
        19,  # DeleteProperty
        22,  # SetSelectionOwner
        24,  # ConvertSelection
        25,  # SendEvent
        42,  # SetInputFocus
        127,  # NoOperation
    }
)

_TEXT_TARGET_NAMES = frozenset(
    {
        "UTF8_STRING",
        "STRING",
        "TEXT",
        "text/plain",
        "text/plain;charset=utf-8",
        "text/plain;charset=UTF-8",
    }
)


def _x11_timestamp_ms() -> int:
    """Return a non-zero 32-bit monotonic millisecond X11 server timestamp."""
    return (int(time.monotonic() * 1000) & 0xFFFFFFFF) or 1


def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + (b"\x00" * (4 - rem))


def _recv_exact(conn: socket.socket, n: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        try:
            chunk = conn.recv(remaining)
        except OSError:
            return None
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def build_xauthority_record(display_num: int, cookie: bytes) -> bytes:
    """Build a binary ``.Xauthority`` entry using ``FamilyWild`` (0xFFFF)."""
    num_bytes = str(display_num).encode("ascii")
    return b"".join(
        [
            struct.pack(">H", 0xFFFF),  # FamilyWild matches any hostname
            struct.pack(">H", 0),  # empty address
            struct.pack(">H", len(num_bytes)),
            num_bytes,
            struct.pack(">H", len(_AUTH_PROTOCOL_NAME)),
            _AUTH_PROTOCOL_NAME,
            struct.pack(">H", len(cookie)),
            cookie,
        ]
    )


def _encode_octal_printf(data: bytes) -> str:
    """Encode *data* as POSIX ``printf`` octal escapes (no external tools needed)."""
    return "".join(f"\\{b:03o}" for b in data)


class _AtomTable:
    """Thread-safe X11 atom registry shared across connections."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._name_to_id: dict[str, int] = {
            "ATOM": _ATOM_ATOM,
            "STRING": _ATOM_STRING,
        }
        self._id_to_name: dict[int, str] = {
            _ATOM_ATOM: "ATOM",
            _ATOM_STRING: "STRING",
        }
        self._next_id = 100
        for name in (
            "CLIPBOARD",
            "TARGETS",
            "UTF8_STRING",
            "TEXT",
            "text/plain",
            "text/plain;charset=utf-8",
            "text/plain;charset=UTF-8",
            "image/png",
            "PROPERTY",
            "INCR",
            "IDC_WRITE_PROP",
        ):
            self.intern(name)

    def intern(self, name: str, *, only_if_exists: bool = False) -> int:
        with self._lock:
            existing = self._name_to_id.get(name)
            if existing is not None:
                return existing
            if only_if_exists:
                return 0
            atom_id = self._next_id
            self._next_id += 1
            self._name_to_id[name] = atom_id
            self._id_to_name[atom_id] = name
            return atom_id

    def name_of(self, atom_id: int) -> str:
        with self._lock:
            return self._id_to_name.get(atom_id, "")


class X11ClipboardServer:
    """Minimal loopback X11 TCP server forwarding clipboard selections to *backend*."""

    def __init__(
        self,
        backend: ClipboardBackend,
        *,
        bind_host: str = "127.0.0.1",
        display_min: int = _DISPLAY_MIN,
        display_max: int = _DISPLAY_MAX,
    ) -> None:
        self._backend = backend
        self._cookie = secrets.token_bytes(16)
        self._atoms = _AtomTable()
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._conn_sem = threading.BoundedSemaphore(_MAX_X11_CONCURRENCY)
        self._selection_owners: dict[int, int] = {}
        self._next_client_id = 1
        self._sock, self._display_num = self._bind_display(
            bind_host, display_min, display_max
        )
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            daemon=True,
            name="idc-x11-clipboard",
        )

    @property
    def display_num(self) -> int:
        return self._display_num

    @property
    def port(self) -> int:
        return _X11_BASE_PORT + self._display_num

    @property
    def cookie(self) -> bytes:
        return self._cookie

    def xauthority_bytes(self) -> bytes:
        return build_xauthority_record(self._display_num, self._cookie)

    def xauthority_octal(self) -> str:
        """Encode the ``.Xauthority`` record as POSIX ``printf`` octal escapes."""
        return _encode_octal_printf(self.xauthority_bytes())

    @staticmethod
    def _bind_display(
        bind_host: str, display_min: int, display_max: int
    ) -> tuple[socket.socket, int]:
        candidates = list(range(display_min, display_max + 1))
        # Start from a random offset so concurrent idc sessions don't collide.
        offset = secrets.randbelow(len(candidates))
        ordered = candidates[offset:] + candidates[:offset]
        last_err: OSError | None = None
        for num in ordered:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((bind_host, _X11_BASE_PORT + num))
                sock.listen(16)
                sock.settimeout(0.25)
                return sock, num
            except OSError as exc:
                last_err = exc
                sock.close()
        raise OSError(f"unable to bind X11 clipboard display port: {last_err}")

    def start(self) -> X11ClipboardServer:
        self._accept_thread.start()
        return self

    def close(self) -> None:
        self._stop_event.set()
        with contextlib.suppress(OSError):
            self._sock.close()

    def __enter__(self) -> X11ClipboardServer:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.close()

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._conn_sem.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    conn.close()
                continue
            conn.settimeout(_X11_HANDSHAKE_TIMEOUT)
            try:
                threading.Thread(
                    target=self._serve_client_guarded,
                    args=(conn,),
                    daemon=True,
                    name="idc-x11-client",
                ).start()
            except Exception:
                self._conn_sem.release()
                with contextlib.suppress(OSError):
                    conn.close()

    def _serve_client_guarded(self, conn: socket.socket) -> None:
        try:
            self._serve_client(conn)
        finally:
            self._conn_sem.release()

    def _alloc_resource_id_base(self) -> int:
        with self._lock:
            cid = self._next_client_id
            self._next_client_id = (cid % 1023) + 1
        return cid << 21

    def _build_setup_success(self, endian: str, resource_id_base: int) -> bytes:
        byte_order = 0 if endian == "<" else 1
        vendor = _pad4(b"idc")
        pixmap_fmt = struct.pack(endian + "BBB5x", 24, 32, 32)
        visual = struct.pack(
            endian + "IBBHIII4x",
            _ROOT_VISUAL,
            4,  # TrueColor
            8,
            256,
            0x00FF0000,
            0x0000FF00,
            0x000000FF,
        )
        depth = struct.pack(endian + "BBH4x", 24, 0, 1) + visual
        screen = (
            struct.pack(
                endian + "IIIIIHHHHHHIBBBB",
                _ROOT_WINDOW,
                _DEFAULT_COLORMAP,
                0x00FFFFFF,
                0x00000000,
                0,
                1920,
                1080,
                508,
                286,
                1,
                1,
                _ROOT_VISUAL,
                0,
                0,
                24,
                1,
            )
            + depth
        )
        body = (
            struct.pack(
                endian + "IIIIHHBBBBBBBB4x",
                1,  # release_number
                resource_id_base,
                0x001FFFFF,  # resource_id_mask
                0,  # motion_buffer_size
                len(b"idc"),
                65535,  # maximum_request_length
                1,  # roots_len
                1,  # pixmap_formats_len
                byte_order,
                byte_order,
                32,  # bitmap_format_scanline_unit
                32,  # bitmap_format_scanline_pad
                8,  # min_keycode
                255,  # max_keycode
            )
            + vendor
            + pixmap_fmt
            + screen
        )
        header = struct.pack(endian + "BBHHH", 1, 0, 11, 0, len(body) // 4)
        return header + body

    @staticmethod
    def _build_setup_failure(endian: str, reason: bytes) -> bytes:
        padded = _pad4(reason)
        header = struct.pack(
            endian + "BBHHH", 0, len(reason), 11, 0, len(padded) // 4
        )
        return header + padded

    def _serve_client(self, conn: socket.socket) -> None:
        properties: dict[tuple[int, int], tuple[int, int, bytes]] = {}
        owned_clipboard_win: int | None = None
        clipboard_atom = self._atoms.intern("CLIPBOARD")
        try:
            init_hdr = _recv_exact(conn, 12)
            if init_hdr is None:
                return
            order_byte = init_hdr[0]
            if order_byte == ord("l"):
                endian = "<"
            elif order_byte == ord("B"):
                endian = ">"
            else:
                return

            _, _, _major, _minor, name_len, data_len = struct.unpack(
                endian + "BBHHHH2x", init_hdr
            )
            name_padded = name_len + ((-name_len) % 4)
            data_padded = data_len + ((-data_len) % 4)
            auth_raw = _recv_exact(conn, name_padded + data_padded)
            if auth_raw is None:
                return
            auth_name = auth_raw[:name_len]
            auth_data = auth_raw[name_padded : name_padded + data_len]

            if auth_name != _AUTH_PROTOCOL_NAME or not hmac.compare_digest(
                auth_data, self._cookie
            ):
                conn.sendall(self._build_setup_failure(endian, b"Authorization required"))
                return

            resource_id_base = self._alloc_resource_id_base()
            conn.sendall(self._build_setup_success(endian, resource_id_base))
            # Handshake authenticated; clear handshake timeout for long-lived
            # clipboard client connections.
            conn.settimeout(None)

            seq = 0
            utf8_atom = self._atoms.intern("UTF8_STRING")
            incr_atom = self._atoms.intern("INCR")
            write_prop_atom = self._atoms.intern("IDC_WRITE_PROP")
            incr_writing = False
            incr_chunks = bytearray()
            incr_overflowed = False

            def _release_clipboard_owner(current_seq: int) -> None:
                nonlocal owned_clipboard_win
                owner_win = owned_clipboard_win
                if owner_win is None:
                    return
                owned_clipboard_win = None
                with self._lock:
                    if self._selection_owners.get(clipboard_atom) == owner_win:
                        self._selection_owners[clipboard_atom] = _VIRTUAL_OWNER_WINDOW
                # Send SelectionClear (event code 29) so tools like xclip -i exit
                # and arboard/clipboard-rs clients stop serving stale local data.
                conn.sendall(
                    struct.pack(
                        endian + "BBHIII16x",
                        29,  # SelectionClear
                        0,
                        current_seq,
                        _x11_timestamp_ms(),
                        owner_win,
                        clipboard_atom,
                    )
                )

            while not self._stop_event.is_set():
                req_hdr = _recv_exact(conn, 4)
                if req_hdr is None:
                    return
                opcode, data_byte, req_len = struct.unpack(endian + "BBH", req_hdr)
                if req_len == 0:
                    return
                payload = _recv_exact(conn, (req_len - 1) * 4)
                if payload is None:
                    return
                seq = (seq + 1) & 0xFFFF

                if opcode == 16:  # InternAtom
                    only_if_exists = bool(data_byte)
                    (nlen,) = struct.unpack_from(endian + "H", payload, 0)
                    name = payload[4 : 4 + nlen].decode("latin1")
                    atom_id = self._atoms.intern(name, only_if_exists=only_if_exists)
                    conn.sendall(
                        struct.pack(endian + "BBHII20x", 1, 0, seq, 0, atom_id)
                    )

                elif opcode == 17:  # GetAtomName
                    (atom_id,) = struct.unpack_from(endian + "I", payload, 0)
                    name_bytes = self._atoms.name_of(atom_id).encode("latin1")
                    padded = _pad4(name_bytes)
                    conn.sendall(
                        struct.pack(
                            endian + "BBHIH22x",
                            1,
                            0,
                            seq,
                            len(padded) // 4,
                            len(name_bytes),
                        )
                        + padded
                    )

                elif opcode == 18:  # ChangeProperty
                    mode = data_byte
                    win, prop, ptype, fmt, dlen = struct.unpack_from(
                        endian + "IIIB3xI", payload, 0
                    )
                    unit = fmt // 8 if fmt in (8, 16, 32) else 1
                    new_data = payload[20 : 20 + dlen * unit]
                    if win == _VIRTUAL_OWNER_WINDOW and prop == write_prop_atom:
                        if not incr_writing and ptype == incr_atom:
                            # Start ICCCM INCR transfer: acknowledge by emitting
                            # PropertyNotify(PropertyDelete) so the client sends chunks.
                            incr_writing = True
                            incr_chunks.clear()
                            incr_overflowed = False
                            conn.sendall(
                                struct.pack(
                                    endian + "BBHIIIB15x",
                                    28,  # PropertyNotify
                                    0,
                                    seq,
                                    win,
                                    prop,
                                    _x11_timestamp_ms(),
                                    1,  # PropertyDelete
                                )
                            )
                        elif incr_writing:
                            if new_data:
                                if len(incr_chunks) + len(new_data) <= _MAX_INCR_BYTES:
                                    incr_chunks.extend(new_data)
                                else:
                                    incr_overflowed = True
                                # Acknowledge each chunk with PropertyDelete.
                                conn.sendall(
                                    struct.pack(
                                        endian + "BBHIIIB15x",
                                        28,  # PropertyNotify
                                        0,
                                        seq,
                                        win,
                                        prop,
                                        _x11_timestamp_ms(),
                                        1,  # PropertyDelete
                                    )
                                )
                            else:
                                # Zero-length chunk signals end of INCR transfer:
                                # finish the host write BEFORE acknowledging so
                                # short-lived clients cannot exit before copy completes.
                                incr_writing = False
                                completed = bytes(incr_chunks)
                                incr_chunks.clear()
                                if not incr_overflowed:
                                    self._backend.write_text(completed)
                                incr_overflowed = False
                                conn.sendall(
                                    struct.pack(
                                        endian + "BBHIIIB15x",
                                        28,  # PropertyNotify
                                        0,
                                        seq,
                                        win,
                                        prop,
                                        _x11_timestamp_ms(),
                                        1,  # PropertyDelete
                                    )
                                )
                                _release_clipboard_owner(seq)
                        else:
                            # Single-shot transfer (including empty string to clear clipboard).
                            self._backend.write_text(new_data)
                            _release_clipboard_owner(seq)
                    else:
                        if mode == 0:  # Replace
                            properties[(win, prop)] = (ptype, fmt, new_data)
                        elif mode == 1:  # Prepend
                            old = properties.get((win, prop), (ptype, fmt, b""))[2]
                            properties[(win, prop)] = (ptype, fmt, new_data + old)
                        elif mode == 2:  # Append
                            old = properties.get((win, prop), (ptype, fmt, b""))[2]
                            properties[(win, prop)] = (ptype, fmt, old + new_data)
                        # Clients like x11-clipboard/arboard issue a zero-length
                        # ChangeProperty to obtain the server timestamp via
                        # PropertyNotify (event code 28).
                        conn.sendall(
                            struct.pack(
                                endian + "BBHIIIB15x",
                                28,  # PropertyNotify
                                0,
                                seq,
                                win,
                                prop,
                                _x11_timestamp_ms(),
                                0,  # PropertyNewValue
                            )
                        )

                elif opcode == 19:  # DeleteProperty
                    win, prop = struct.unpack_from(endian + "II", payload, 0)
                    if properties.pop((win, prop), None) is not None:
                        conn.sendall(
                            struct.pack(
                                endian + "BBHIIIB15x",
                                28,  # PropertyNotify
                                0,
                                seq,
                                win,
                                prop,
                                _x11_timestamp_ms(),
                                1,  # PropertyDelete
                            )
                        )

                elif opcode == 20:  # GetProperty
                    delete = bool(data_byte)
                    win, prop, _req_type, long_offset, long_length = struct.unpack_from(
                        endian + "IIIII", payload, 0
                    )
                    entry = properties.get((win, prop))
                    if entry is None:
                        conn.sendall(
                            struct.pack(endian + "BBHIIII12x", 1, 0, seq, 0, 0, 0, 0)
                        )
                    else:
                        ptype, fmt, raw = entry
                        unit = fmt // 8 if fmt in (8, 16, 32) else 1
                        byte_offset = long_offset * 4
                        if byte_offset >= len(raw):
                            chunk = b""
                            bytes_after = 0
                        else:
                            avail = len(raw) - byte_offset
                            take = min(avail, long_length * 4)
                            chunk = raw[byte_offset : byte_offset + take]
                            bytes_after = avail - len(chunk)
                        if delete and bytes_after == 0:
                            properties.pop((win, prop), None)
                        padded = _pad4(chunk)
                        conn.sendall(
                            struct.pack(
                                endian + "BBHIIII12x",
                                1,
                                fmt,
                                seq,
                                len(padded) // 4,
                                ptype,
                                bytes_after,
                                len(chunk) // unit,
                            )
                            + padded
                        )

                elif opcode == 22:  # SetSelectionOwner
                    owner, selection, ts = struct.unpack_from(endian + "III", payload, 0)
                    with self._lock:
                        self._selection_owners[selection] = owner
                    # Ask the client for its UTF8_STRING text so /copy pushes to host.
                    if selection == clipboard_atom and owner not in (
                        0,
                        _VIRTUAL_OWNER_WINDOW,
                    ):
                        owned_clipboard_win = owner
                        conn.sendall(
                            struct.pack(
                                endian + "BBHIIIIII4x",
                                30,  # SelectionRequest
                                0,
                                seq,
                                ts,
                                owner,
                                _VIRTUAL_OWNER_WINDOW,
                                selection,
                                utf8_atom,
                                write_prop_atom,
                            )
                        )

                elif opcode == 23:  # GetSelectionOwner
                    (selection,) = struct.unpack_from(endian + "I", payload, 0)
                    with self._lock:
                        owner = self._selection_owners.get(
                            selection, _VIRTUAL_OWNER_WINDOW
                        )
                    conn.sendall(struct.pack(endian + "BBHII20x", 1, 0, seq, 0, owner))

                elif opcode == 24:  # ConvertSelection
                    requestor, selection, target, prop, ts = struct.unpack_from(
                        endian + "IIIII", payload, 0
                    )
                    if prop == 0:
                        prop = target
                    notify_prop = self._fulfill_selection(
                        endian, properties, requestor, target, prop
                    )
                    conn.sendall(
                        struct.pack(
                            endian + "BBHIIIII8x",
                            31,  # SelectionNotify
                            0,
                            seq,
                            ts,
                            requestor,
                            selection,
                            target,
                            notify_prop,
                        )
                    )

                elif opcode == 43:  # GetInputFocus
                    conn.sendall(struct.pack(endian + "BBHII20x", 1, 1, seq, 0, 1))

                elif opcode == 98:  # QueryExtension
                    conn.sendall(
                        struct.pack(endian + "BBHIBBBB20x", 1, 0, seq, 0, 0, 0, 0, 0)
                    )

                elif opcode not in _NO_REPLY_OPCODES:
                    # Reply with BadImplementation (code 17) so X11 GUI apps
                    # sending unsupported requests fail fast instead of hanging.
                    conn.sendall(
                        struct.pack(endian + "BBHIHB21x", 0, 17, seq, 0, 0, opcode)
                    )
        except OSError:
            return
        finally:
            if owned_clipboard_win is not None:
                with self._lock:
                    if self._selection_owners.get(clipboard_atom) == owned_clipboard_win:
                        self._selection_owners[clipboard_atom] = _VIRTUAL_OWNER_WINDOW
            with contextlib.suppress(OSError):
                conn.close()

    def _fulfill_selection(
        self,
        endian: str,
        properties: dict[tuple[int, int], tuple[int, int, bytes]],
        requestor: int,
        target: int,
        prop: int,
    ) -> int:
        target_name = self._atoms.name_of(target)
        if target_name == "TARGETS":
            names = self._backend.read_targets()
            atom_ids: list[int] = []
            seen: set[int] = set()
            for name in names:
                aid = self._atoms.intern(name)
                if aid not in seen:
                    seen.add(aid)
                    atom_ids.append(aid)
            if not atom_ids:
                return 0
            packed = struct.pack(endian + f"{len(atom_ids)}I", *atom_ids)
            properties[(requestor, prop)] = (_ATOM_ATOM, 32, packed)
            return prop

        if target_name == "image/png":
            png = self._backend.read_image_png()
            if not png:
                return 0
            properties[(requestor, prop)] = (target, 8, png)
            return prop

        if target_name in _TEXT_TARGET_NAMES:
            text = self._backend.read_text()
            if not text:
                return 0
            properties[(requestor, prop)] = (target, 8, text)
            return prop

        return 0
