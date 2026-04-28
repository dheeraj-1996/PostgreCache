"""PostgreSQL wire-protocol helpers."""
import struct
from asyncio import StreamReader

# SSLRequest / GSSENCRequest pseudo-versions
_SSL_REQUEST  = 80877103
_GSSENC_REQUEST = 80877104


async def read_startup(reader: StreamReader) -> tuple[bytes, bool]:
    """Read one startup-type packet (no tag byte).

    Returns (raw_bytes, is_ssl_request).
    SSLRequest / GSSENCRequest packets are 8 bytes: 4-byte length + 4-byte magic.
    The caller must respond with b'N' to reject SSL, then call read_startup again.
    """
    length_bytes = await reader.readexactly(4)
    length = struct.unpack("!I", length_bytes)[0]
    rest = await reader.readexactly(length - 4)
    raw = length_bytes + rest
    if length == 8:
        version = struct.unpack("!I", rest)[0]
        if version in (_SSL_REQUEST, _GSSENC_REQUEST):
            return raw, True
    return raw, False


async def read_message(reader: StreamReader) -> tuple[bytes, bytes]:
    """Read a tagged message. Returns (tag_byte, full_raw_bytes_including_tag_and_length)."""
    tag = await reader.readexactly(1)
    length_bytes = await reader.readexactly(4)
    length = struct.unpack("!I", length_bytes)[0]
    body = await reader.readexactly(length - 4)
    return tag, tag + length_bytes + body


def parse_simple_query(raw: bytes) -> str:
    """Extract SQL string from a Q message."""
    # raw = b'Q' + 4-byte length + null-terminated SQL
    body = raw[5:]
    return body.rstrip(b"\x00").decode(errors="replace")


def parse_parse_message(raw: bytes) -> str:
    """Extract SQL string from a P (Parse) message."""
    # P + 4-byte length + null-term statement name + null-term query + ...
    body = raw[5:]
    # skip statement name
    name_end = body.index(b"\x00")
    query_start = name_end + 1
    query_end = body.index(b"\x00", query_start)
    return body[query_start:query_end].decode(errors="replace")


def make_error_response(message: str) -> bytes:
    """Build a minimal PostgreSQL ErrorResponse (E) message."""
    body = b"S" + b"ERROR\x00" + b"M" + message.encode() + b"\x00\x00"
    return b"E" + struct.pack("!I", 4 + len(body)) + body


def make_ready_for_query(status: bytes = b"I") -> bytes:
    """Build a ReadyForQuery (Z) message. status: I=idle, T=in transaction."""
    return b"Z" + struct.pack("!I", 5) + status
