import re
import time
from typing import Literal
from session import SessionState


def decide(sql: str, session: SessionState) -> tuple[Literal["master", "cache"], str]:
    """Returns (target, reason). Reason is logged and shown in stats."""
    q = sql.strip()
    first = q.split()[0].upper() if q.split() else ""
    upper = q.upper()

    # 1. DDL — always master
    if first in ("CREATE", "DROP", "ALTER", "TRUNCATE", "VACUUM",
                 "GRANT", "REVOKE", "COMMENT", "REINDEX"):
        return "master", "ddl"

    # 2. Stored procedures / anonymous blocks — always master
    if first in ("CALL", "DO"):
        return "master", "procedure"

    # 3. Transaction control — update session state
    if first == "BEGIN" or upper.startswith("START TRANSACTION"):
        session.in_transaction = True
        session.txn_has_write = False
        return "master", "txn_begin"
    if first in ("COMMIT", "END"):
        session.in_transaction = False
        session.txn_has_write = False
        return "master", "txn_commit"
    if first == "ROLLBACK":
        session.in_transaction = False
        session.txn_has_write = False
        return "master", "txn_rollback"
    if first in ("SAVEPOINT", "RELEASE"):
        return "master", "savepoint"

    # 4. Writes — master, mark session timestamp
    if first in ("INSERT", "UPDATE", "DELETE", "MERGE"):
        session.last_write_ts = time.monotonic()
        if session.in_transaction:
            session.txn_has_write = True
        return "master", "write"

    # 5. Reads — check every cache-eligibility condition
    if first in ("SELECT", "TABLE", "VALUES", "WITH"):

        # 5a. Inside a dirty transaction (has had a write)
        if session.in_transaction and session.txn_has_write:
            return "master", "txn_dirty_read"

        # 5b. Read-after-write window: 500ms after any write, stay on master
        if time.monotonic() - session.last_write_ts < 0.5:
            return "master", "read_after_write"

        # 5c. Locking reads must go to master
        if any(kw in upper for kw in ("FOR UPDATE", "FOR SHARE", "FOR NO KEY UPDATE")):
            return "master", "locking_read"

        # 5d. CTE that contains a write — WITH ... INSERT/UPDATE/DELETE
        if "WITH" in upper and any(
            kw in upper for kw in ("INSERT", "UPDATE", "DELETE", "MERGE")
        ):
            return "master", "write_cte"

        # 5e. Query touches a table not in the replicated set
        tables = _extract_tables(q)
        if tables and not tables.issubset(session.replicated_tables):
            missing = tables - session.replicated_tables
            return "master", f"unreplicated:{missing}"

        # 5f. All checks passed — safe for cache
        return "cache", "clean_read"

    # 6. EXPLAIN — cache unless ANALYZE (which actually executes the query)
    if first == "EXPLAIN":
        return ("master", "explain_analyze") if "ANALYZE" in upper else ("cache", "explain")

    # 7. Session config reads
    if first in ("SET", "SHOW", "RESET"):
        return "cache", "session_config"

    # 8. Unknown — safe default
    return "master", "unknown"


def _extract_tables(sql: str) -> set[str]:
    """Best-effort table extraction for cache eligibility check."""
    pattern = r'\bFROM\s+([a-zA-Z_]\w*)|\bJOIN\s+([a-zA-Z_]\w*)'
    return {m[0] or m[1] for m in re.findall(pattern, sql, re.IGNORECASE)}
