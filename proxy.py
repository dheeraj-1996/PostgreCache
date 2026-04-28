"""PostgreSQL transparent caching proxy — entry point."""
import asyncio
import argparse
import logging
import socket
import sys
import os
import functools

import registry
from connection import handle_client

logging.basicConfig(level=logging.DEBUG, format="%(message)s")
logger = logging.getLogger("postgrecache")


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


async def main() -> None:
    parser = argparse.ArgumentParser(description="PostgreCache proxy")
    parser.add_argument("--host",        default="127.0.0.1")
    parser.add_argument("--port",        type=int, default=5433)
    parser.add_argument("--master-port", type=int, default=5434)
    parser.add_argument("--cache-port",  type=int, default=5435)
    parser.add_argument("--dbname",      default="testdb")
    parser.add_argument("--user",        default="")
    args = parser.parse_args()

    if not _reachable("localhost", args.master_port):
        print(f"[ERROR] Cannot reach Master DB on localhost:{args.master_port}")
        print("        Run setup first: bash run_all.sh")
        sys.exit(1)

    cache_ok = _reachable("localhost", args.cache_port)
    user     = args.user or os.environ.get("USER", "postgres")

    if cache_ok:
        cache_dsn = f"postgresql://{user}@localhost:{args.cache_port}/{args.dbname}"
        await registry.start_registry(cache_dsn)
    else:
        logger.warning("[WARN] Cache DB unreachable — all queries will go to master")

    tables_str = ", ".join(sorted(registry.REPLICATED_TABLES)) or "(none)"
    print(f"[OK] Master DB      localhost:{args.master_port}")
    print(f"[{'OK' if cache_ok else 'WARN'}] Cache DB       localhost:{args.cache_port}")
    print(f"[OK] Replicated     {tables_str}")
    print(f"[OK] Listening      {args.host}:{args.port}")

    handler = functools.partial(
        handle_client,
        master_port=args.master_port,
        cache_port=args.cache_port,
    )
    server = await asyncio.start_server(handler, args.host, args.port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
