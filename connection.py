"""Per-connection handler and backend I/O helpers."""
import asyncio
import logging

import registry
import stats
from protocol import (
    read_startup, read_message,
    parse_simple_query, parse_parse_message,
    make_error_response, make_ready_for_query,
)
from router import decide
from session import SessionState

logger = logging.getLogger("postgrecache")


async def _auth_phase(client_r, client_w, master_r, master_w, startup: bytes):
    """Bidirectional auth relay. Handles trust and challenge-response auth."""
    import struct
    master_w.write(startup)
    await master_w.drain()
    while True:
        tag, raw = await read_message(master_r)
        client_w.write(raw)
        await client_w.drain()
        if tag == b"Z" or tag == b"E":
            break
        if tag == b"R":
            auth_type = struct.unpack("!I", raw[5:9])[0]
            if auth_type != 0:
                # Challenge requires a client response (password / SASL message)
                _, client_msg = await read_message(client_r)
                master_w.write(client_msg)
                await master_w.drain()


async def _relay(backend_w, backend_r, client_w, raw_msg: bytes):
    """Send a message to a backend, relay all response messages back to client."""
    backend_w.write(raw_msg)
    await backend_w.drain()
    while True:
        tag, raw = await read_message(backend_r)
        client_w.write(raw)
        await client_w.drain()
        if tag in (b"Z", b"E"):
            break


async def handle_client(client_r, client_w, master_port: int, cache_port: int):
    addr = client_w.get_extra_info("peername")
    addr_str = f"{addr[0]}:{addr[1]}" if addr else "unknown"
    stats.active_connections += 1
    logger.debug("[CONN] new connection from %s", addr_str)

    master_r = master_w = cache_r = cache_w = None
    try:
        master_r, master_w = await asyncio.open_connection("localhost", master_port)
        cache_r,  cache_w  = await asyncio.open_connection("localhost", cache_port)

        # Handle optional SSLRequest / GSSENCRequest — reject SSL, read real startup
        raw, is_ssl = await read_startup(client_r)
        if is_ssl:
            client_w.write(b"N")  # reject SSL
            await client_w.drain()
            raw, _ = await read_startup(client_r)
        startup = raw

        await _auth_phase(client_r, client_w, master_r, master_w, startup)

        # Replay startup on cache backend; drain its auth exchange silently
        cache_w.write(startup)
        await cache_w.drain()
        while True:
            tag, _ = await read_message(cache_r)
            if tag in (b"Z", b"E"):
                break

        session = SessionState(
            replicated_tables=set(registry.REPLICATED_TABLES),
            client_addr=addr_str,
        )

        while True:
            tag, raw = await read_message(client_r)

            match tag:
                case b"X":
                    for w in (master_w, cache_w):
                        if w: w.write(raw); await w.drain()
                    break

                case b"Q":
                    sql = parse_simple_query(raw)
                    if stats.is_stats_query(sql):
                        client_w.write(stats.build_stats_response())
                        await client_w.drain()
                        continue
                    target, reason = decide(sql, session)
                    logger.debug("[ROUTE] %-8s → %-6s | %s | %s",
                                 sql.split()[0].upper() if sql.split() else "?",
                                 target, addr_str, reason)
                    stats.record(target)
                    br, bw = (cache_r, cache_w) if target == "cache" else (master_r, master_w)
                    try:
                        await _relay(bw, br, client_w, raw)
                    except Exception as exc:
                        if target == "cache":
                            logger.warning("[WARN] Cache unreachable (%s), falling back to master", exc)
                            stats.record("master")
                            await _relay(master_w, master_r, client_w, raw)
                        else:
                            client_w.write(make_error_response(f"Master error: {exc}"))
                            client_w.write(make_ready_for_query())
                            await client_w.drain()

                case b"P":
                    sql = parse_parse_message(raw)
                    target, reason = decide(sql, session)
                    logger.debug("[ROUTE] %-8s → %-6s | %s | %s (extended)",
                                 sql.split()[0].upper() if sql.split() else "?",
                                 target, addr_str, reason)
                    stats.record(target)
                    session._pending_target = target
                    bw = cache_w if target == "cache" else master_w
                    bw.write(raw)
                    await bw.drain()

                case b"B" | b"E" | b"D":
                    target = getattr(session, "_pending_target", "master")
                    bw = cache_w if target == "cache" else master_w
                    bw.write(raw)
                    await bw.drain()

                case b"S":
                    target = getattr(session, "_pending_target", "master")
                    br, bw = (cache_r, cache_w) if target == "cache" else (master_r, master_w)
                    await _relay(bw, br, client_w, raw)
                    session._pending_target = "master"

                case _:
                    await _relay(master_w, master_r, client_w, raw)

    except asyncio.IncompleteReadError:
        logger.debug("[CONN] client %s disconnected", addr_str)
    except Exception as exc:
        logger.error("[ERROR] session %s: %s", addr_str, exc)
    finally:
        stats.active_connections -= 1
        for w in (client_w, master_w, cache_w):
            if w:
                try: w.close()
                except Exception: pass
