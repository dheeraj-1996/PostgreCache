import struct

cache_hits: int = 0
master_queries: int = 0
active_connections: int = 0

STATS_QUERY = "SELECT * FROM postgrecache_stats"


def record(target: str) -> None:
    global cache_hits, master_queries
    if target == "cache":
        cache_hits += 1
    else:
        master_queries += 1


def is_stats_query(sql: str) -> bool:
    return sql.strip().rstrip(";").upper() == STATS_QUERY.upper()


def build_stats_response() -> bytes:
    """Build a complete PostgreSQL result for postgrecache_stats."""
    total = cache_hits + master_queries
    hit_rate = f"{(cache_hits / total * 100):.1f}" if total > 0 else "0.0"

    rows = [
        ("cache_hits", str(cache_hits)),
        ("master_queries", str(master_queries)),
        ("cache_hit_rate_pct", hit_rate),
        ("active_connections", str(active_connections)),
    ]

    # RowDescription: 'T' tag
    col_names = [b"metric", b"value"]
    fields = b""
    for name in col_names:
        fields += name + b"\x00"          # column name + null terminator
        fields += struct.pack("!IhIhih",
            0,      # table OID
            0,      # column attr number
            25,     # type OID: text
            -1,     # type size
            -1,     # type modifier
            0,      # format: text
        )
    row_desc_body = struct.pack("!h", len(col_names)) + fields
    row_desc = b"T" + struct.pack("!I", 4 + len(row_desc_body)) + row_desc_body

    # DataRow messages
    data_rows = b""
    for metric, value in rows:
        m_bytes = metric.encode()
        v_bytes = value.encode()
        row_body = struct.pack("!h", 2)
        row_body += struct.pack("!I", len(m_bytes)) + m_bytes
        row_body += struct.pack("!I", len(v_bytes)) + v_bytes
        data_rows += b"D" + struct.pack("!I", 4 + len(row_body)) + row_body

    # CommandComplete
    cc_body = b"SELECT 4\x00"
    command_complete = b"C" + struct.pack("!I", 4 + len(cc_body)) + cc_body

    # ReadyForQuery
    ready = b"Z" + struct.pack("!I", 5) + b"I"

    return row_desc + data_rows + command_complete + ready
