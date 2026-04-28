# PostgreCache

A transparent PostgreSQL query-routing proxy. Applications connect to a single endpoint on port 5433 and have no knowledge of routing — the proxy silently forwards reads to a local cache replica and writes to the authoritative master, speaking the native PostgreSQL wire protocol on both sides.

---

## Table of Contents

1. [Architecture Overview](#architecture-overview)
2. [How It Works — End to End](#how-it-works--end-to-end)
3. [Project Structure](#project-structure)
4. [Module Reference](#module-reference)
5. [Wire Protocol Implementation](#wire-protocol-implementation)
6. [Routing Logic — Full Decision Tree](#routing-logic--full-decision-tree)
7. [Replication Setup](#replication-setup)
8. [Running the Project](#running-the-project)
9. [Test Suite](#test-suite)
10. [Failure Handling](#failure-handling)
11. [Logging](#logging)

---

## Architecture Overview

```
                        ┌─────────────────────────────────────────┐
  psql / psycopg2 /     │           PostgreCache Proxy             │
  any Postgres client   │           python proxy.py                │
  ──────────────────►  :5433       ──────────────┬────────────────┘
  (standard libpq)                               │
                                   route         │  route
                                   writes        │  reads
                                   ▼                  ▼
                          ┌─────────────────┐  ┌─────────────────┐
                          │   Master DB     │  │   Cache DB      │
                          │  localhost:5434 │─►│  localhost:5435 │
                          │  authoritative  │  │  read replica   │
                          └─────────────────┘  └─────────────────┘
                                          logical replication
```

- **Master** (port 5434): receives all writes (INSERT, UPDATE, DELETE), DDL, and transactions. Single source of truth.
- **Cache** (port 5435): a logical replication subscriber. Receives all changes from master automatically. Serves read queries.
- **Proxy** (port 5433): intercepts every query, decides master or cache, forwards the raw bytes, and relays the response back verbatim. The client never knows.

---

## How It Works — End to End

### 1. Connection startup

When a client connects to port 5433:

1. Client may send an `SSLRequest` first (psql always does this). The proxy detects it and immediately responds with `N` (no SSL), without touching either backend.
2. Client sends the real **Startup** message (contains database name, username, application name — no tag byte, just length + protocol version + key-value pairs).
3. Proxy opens **two** backend connections — one to master, one to cache.
4. Proxy forwards the startup to **master** and runs a full bidirectional auth relay. This handles `trust`, `md5`, and `SCRAM-SHA-256` — any challenge/response round-trips the client password message through to master.
5. Once master sends `ReadyForQuery (Z)`, auth is complete. Proxy silently replays the same startup on the **cache** backend and drains its auth messages without involving the client.
6. A `SessionState` object is created for this connection. A snapshot of the current replicated-table registry is attached to it.

### 2. Query routing (per query)

Every query the client sends goes through `router.decide()` which returns `("master" | "cache", reason_string)`. The proxy then forwards the raw bytes to the chosen backend and relays everything back verbatim.

### 3. Simple Query protocol (psql)

psql uses the **Simple Query** protocol:
- Client sends `Q` message: `Q` tag + 4-byte length + null-terminated SQL string.
- Proxy extracts the SQL, calls `router.decide()`, forwards `Q` to the chosen backend.
- Backend responds with a stream: `T` (RowDescription), `D` (DataRow) × N, `C` (CommandComplete), `Z` (ReadyForQuery).
- Proxy relays all of them back verbatim.

### 4. Extended Query protocol (psycopg2 / most drivers)

psycopg2 uses the **Extended Query** protocol (prepared statements):
- `P` (Parse) — SQL + statement name. Proxy reads the SQL here and decides routing. Target is stored on the session.
- `B` (Bind) — bind parameters to the statement. Forwarded to the same backend as P.
- `D` (Describe) — ask for result metadata. Forwarded to same backend.
- `E` (Execute) — execute the bound statement. Forwarded to same backend.
- `S` (Sync) — flush the pipeline. Proxy forwards Sync, then relays all backend responses back to client until `Z`. Resets the pending target.

### 5. Connection teardown

Client sends `X` (Terminate). Proxy forwards it to both backends and closes all sockets cleanly.

---

## Project Structure

```
PostgreCache/
├── proxy.py              # Entry point: CLI, startup checks, asyncio server
├── connection.py         # Per-connection coroutine, auth relay, query loop
├── protocol.py           # Wire protocol: read/parse/build PG messages
├── router.py             # All routing decision logic
├── session.py            # Per-connection state (transaction, write timestamp)
├── registry.py           # Replicated-table registry, 30-second refresh loop
├── stats.py              # In-memory counters, synthetic stats result builder
├── run_all.sh            # One-shot: setup DBs → wait → start proxy
├── setup_postgrecache.sh # Builds PG from source, inits both DBs, sets up replication
├── teardown_postgrecache.sh  # Stops DBs, removes data directories
└── test_proxy.py         # Integration test suite (8 tests via psycopg2 → :5433)
```

---

## Module Reference

### `proxy.py`

Entry point. Kept under 150 lines — all logic lives in other modules.

**Responsibilities:**
- Parse CLI arguments: `--host`, `--port`, `--master-port`, `--cache-port`, `--dbname`, `--user`
- TCP-probe master before accepting any connections. Exit 1 with a helpful message if unreachable.
- TCP-probe cache. If down, log a warning and continue (reads fall back to master).
- Start the replicated-table registry (background asyncio task).
- Print the startup banner and serve.

**Startup output:**
```
[OK] Master DB      localhost:5434
[OK] Cache DB       localhost:5435
[OK] Replicated     orders, users
[OK] Listening      127.0.0.1:5433
```

---

### `connection.py`

The core of the proxy. One coroutine (`handle_client`) runs per client connection.

#### `_auth_phase(client_r, client_w, master_r, master_w, startup)`

Bidirectional auth relay between client and master.

```
client ──startup──► master
client ◄──R(type)── master   # auth challenge (e.g. SCRAM round 1)
client ──p────────► master   # client password/SASL response
client ◄──R(type)── master   # SCRAM round 2 (if needed)
client ──p────────► master
client ◄──R(0)───── master   # auth OK
client ◄──S────────  master  # parameter status messages (multiple)
client ◄──K────────  master  # backend key data
client ◄──Z────────  master  # ReadyForQuery → auth done
```

Auth type `0` in the `R` message means "auth OK, no response needed". Any non-zero type means the client must send a `p` message back, which is forwarded to master. This covers `trust` (type 0 immediately), `md5` (one round), and `SCRAM-SHA-256` (two rounds).

#### `_relay(backend_w, backend_r, client_w, raw_msg)`

Sends one message to a backend, then relays all backend response messages back to the client until `Z` (ReadyForQuery) or `E` (ErrorResponse) is seen.

#### `handle_client(client_r, client_w, master_port, cache_port)`

Main per-connection coroutine. The query loop dispatches on message tag:

| Tag | Message | Action |
|-----|---------|--------|
| `X` | Terminate | Forward to both backends, break loop |
| `Q` | Simple Query | Extract SQL → router → relay to chosen backend. Intercept stats query. |
| `P` | Parse (extended) | Extract SQL → router → store target on session → forward to backend |
| `B` | Bind | Forward to backend stored in session |
| `D` | Describe | Forward to backend stored in session |
| `E` | Execute | Forward to backend stored in session |
| `S` | Sync | Forward to backend stored in session → relay all responses → reset target |
| `*` | Anything else | Forward to master |

---

### `protocol.py`

Low-level wire protocol parsing. Pure I/O functions, no routing logic.

#### `read_startup(reader) → (bytes, bool)`

Reads the startup packet (no tag byte). Returns `(raw_bytes, is_ssl_request)`.

The PostgreSQL wire protocol has a quirk: the very first message from the client has no tag byte. It starts directly with a 4-byte length. The proxy must check if this is a real startup or a pseudo-message:

| Length | Version bytes (hex) | Type |
|--------|---------------------|------|
| 8 | `04D2162F` (80877103) | SSLRequest — respond with `N`, re-read |
| 8 | `04D2162E` (80877104) | GSSENCRequest — respond with `N`, re-read |
| any | `00030000` (196608) | Real startup (protocol 3.0) |

#### `read_message(reader) → (tag, raw)`

Reads one tagged message. All post-startup messages follow: `1-byte tag + 4-byte length (includes itself) + (length-4) bytes body`. Returns the tag byte and the full raw bytes.

#### `parse_simple_query(raw) → str`

Extracts the SQL string from a `Q` message. Format: `Q + length(4) + sql\0`.

#### `parse_parse_message(raw) → str`

Extracts the SQL string from a `P` (Parse) message. Format: `P + length(4) + statement_name\0 + query\0 + num_params(2) + ...`. Skips the statement name to reach the query string.

#### `make_error_response(message) → bytes`

Builds a minimal `E` (ErrorResponse) with severity `ERROR`. Used when master goes down at runtime.

#### `make_ready_for_query(status) → bytes`

Builds a `Z` (ReadyForQuery) message. Status `I` = idle, `T` = in transaction.

---

### `router.py`

All routing logic lives here. Single public function: `decide(sql, session) → (target, reason)`.

The `reason` string is logged at DEBUG level with every routing decision.

**Decision tree:**

```
decide(sql, session)
│
├─ DDL (CREATE/DROP/ALTER/TRUNCATE/VACUUM/GRANT/REVOKE/COMMENT/REINDEX)
│   └─► master  "ddl"
│
├─ Procedure (CALL / DO)
│   └─► master  "procedure"
│
├─ Transaction control
│   ├─ BEGIN / START TRANSACTION  →  master  "txn_begin"   [sets in_transaction=True]
│   ├─ COMMIT / END               →  master  "txn_commit"  [clears in_transaction]
│   ├─ ROLLBACK                   →  master  "txn_rollback"
│   └─ SAVEPOINT / RELEASE        →  master  "savepoint"
│
├─ Writes (INSERT / UPDATE / DELETE / MERGE)
│   └─► master  "write"
│       side-effects: last_write_ts = now
│                     txn_has_write = True (if inside transaction)
│
├─ Reads (SELECT / TABLE / VALUES / WITH)
│   │
│   ├─ [5a] Dirty transaction: in_transaction AND txn_has_write
│   │   └─► master  "txn_dirty_read"
│   │
│   ├─ [5b] Read-after-write window: < 500ms since last_write_ts
│   │   └─► master  "read_after_write"
│   │
│   ├─ [5c] Locking read: FOR UPDATE / FOR SHARE / FOR NO KEY UPDATE
│   │   └─► master  "locking_read"
│   │
│   ├─ [5d] Write CTE: WITH ... INSERT/UPDATE/DELETE/MERGE
│   │   └─► master  "write_cte"
│   │
│   ├─ [5e] Unreplicated table: any FROM/JOIN table not in replicated_tables
│   │   └─► master  "unreplicated:{table_names}"
│   │
│   └─ [5f] All checks passed
│       └─► cache  "clean_read"
│
├─ EXPLAIN
│   ├─ Contains ANALYZE  →  master  "explain_analyze"
│   └─ Plain EXPLAIN     →  cache   "explain"
│
├─ Session config (SET / SHOW / RESET)
│   └─► cache  "session_config"
│
└─ Unknown
    └─► master  "unknown"
```

**Table extraction** (`_extract_tables`): uses a regex on `FROM` and `JOIN` clauses to identify table names. Intentionally simple — unrecognised or schema-qualified names cause fallback to master (safe default).

---

### `session.py`

A `dataclass` holding per-connection mutable state. One instance per client connection, created fresh after auth completes.

```python
@dataclass
class SessionState:
    in_transaction: bool = False    # True between BEGIN and COMMIT/ROLLBACK
    txn_has_write:  bool = False    # True if this txn has issued a write
    last_write_ts:  float = 0.0     # monotonic time of last write (0.0 = never)
    replicated_tables: set = ...    # snapshot of registry.REPLICATED_TABLES at connect time
    client_addr: str = ""           # "ip:port" for logging
```

`last_write_ts` defaults to `0.0` (not `time.monotonic()`). This is intentional: on a fresh connection with no prior writes, `time.monotonic() - 0.0` is a large number (>>0.5), so the read-after-write guard correctly passes and reads go to cache immediately.

---

### `registry.py`

Maintains `REPLICATED_TABLES: set[str]` — the set of table names that are fully synced on the cache DB. New sessions copy this set at connection time.

On startup and every 30 seconds, queries the cache DB:

```sql
SELECT srrelid::regclass::text
FROM   pg_subscription_rel
WHERE  srsubstate = 'r';   -- 'r' = ready (fully synced)
```

`pg_subscription_rel` is a PostgreSQL system catalogue for logical replication. `srsubstate = 'r'` means initial sync is complete and the table is receiving ongoing changes.

Uses `asyncpg` with a small pool (1–2 connections) for polling. The refresh loop runs as a background `asyncio.Task`, never blocking the main event loop. If a refresh fails, the previous table set is retained and a WARNING is logged.

---

### `stats.py`

Module-level counters (CPython's GIL makes integer increments effectively atomic):

| Counter | Meaning |
|---------|---------|
| `cache_hits` | Queries routed to cache |
| `master_queries` | Queries routed to master |
| `active_connections` | Currently open client connections |

#### Synthetic result interception

When the client sends exactly `SELECT * FROM postgrecache_stats`, the query never reaches any backend. `connection.py` calls `stats.build_stats_response()`, which hand-crafts a complete PostgreSQL result set in wire format:

```
T  RowDescription       columns: metric text, value text
D  DataRow              cache_hits         | <n>
D  DataRow              master_queries     | <n>
D  DataRow              cache_hit_rate_pct | <n.n>
D  DataRow              active_connections | <n>
C  CommandComplete       SELECT 4
Z  ReadyForQuery         I
```

All bytes assembled with `struct.pack` in big-endian network byte order (`!`), exactly matching what a real PostgreSQL server would send.

---

## Wire Protocol Implementation

PostgreSQL uses a binary TCP protocol. Every message after the initial startup follows this layout:

```
┌──────┬────────────────────┬──────────────────────────────┐
│ Tag  │  Length (4 bytes)  │  Body (length - 4 bytes)     │
│ (1B) │  includes itself   │                              │
└──────┴────────────────────┴──────────────────────────────┘
```

The startup message is the exception — no tag byte:

```
┌────────────────────┬───────────────────┬─────────────────────────┐
│  Length (4 bytes)  │  Version (4 bytes) │  key=value\0 pairs...\0 │
└────────────────────┴───────────────────┴─────────────────────────┘
```

### Messages the proxy handles

**Frontend (client → proxy → backend):**

| Tag | Name | Notes |
|-----|------|-------|
| *(none)* | Startup | Initial connection, forwarded to master |
| *(none)* | SSLRequest | Intercepted, rejected with `N` before touching backends |
| `Q` | Simple Query | psql, most CLI tools |
| `P` | Parse | psycopg2, JDBC, most drivers |
| `B` | Bind | Extended query protocol |
| `D` | Describe | Extended query protocol |
| `E` | Execute | Extended query protocol |
| `S` | Sync | Extended query flush |
| `X` | Terminate | Clean shutdown |
| `p` | Password/SASL | Relayed to master during auth only |

**Backend (backend → proxy → client), relayed verbatim:**

| Tag | Name |
|-----|------|
| `R` | Authentication |
| `S` | ParameterStatus |
| `K` | BackendKeyData |
| `Z` | ReadyForQuery |
| `T` | RowDescription |
| `D` | DataRow |
| `C` | CommandComplete |
| `E` | ErrorResponse |
| `N` | NoticeResponse |
| `1` | ParseComplete |
| `2` | BindComplete |
| `n` | NoData |
| `s` | PortalSuspended |

The proxy never parses backend response messages — they are relayed byte-for-byte until `Z` or `E` is seen.

---

## Routing Logic — Full Decision Tree

Routing is decided per query, not per connection. The same connection can route some queries to cache and others to master depending on session state.

### The read-after-write window

After any write, the session enters a **500 ms protection window**. All reads during this window go to master. This prevents stale reads caused by replication lag — logical replication is asynchronous, so a write on master may not have arrived at cache yet.

```
t=0ms    INSERT        → master   (write, sets last_write_ts)
t=50ms   SELECT        → master   (read_after_write, within 500ms)
t=400ms  SELECT        → master   (read_after_write, within 500ms)
t=501ms  SELECT        → cache    (clean_read, window expired)
```

### Dirty transaction detection

If a transaction has issued any write, all subsequent reads in that transaction go to master. The uncommitted writes are invisible to the cache replica entirely.

```
BEGIN
  INSERT INTO orders ...    → master  (write, txn_has_write=True)
  SELECT COUNT(*) FROM ...  → master  (txn_dirty_read)
COMMIT                      → master  (txn_commit, txn_has_write=False)
```

### Unreplicated table guard

If `_extract_tables()` finds any table name not in `session.replicated_tables`, the query goes to master. Protects against tables that were recently created and haven't finished initial sync, or tables never added to the publication.

---

## Replication Setup

`setup_postgrecache.sh` configures PostgreSQL logical replication:

**On master (port 5434):**
```sql
CREATE PUBLICATION master_pub FOR ALL TABLES;
```
`wal_level = logical` is set in `postgresql.conf`. This enables the Write-Ahead Log to include enough information for logical decoding.

**On cache (port 5435):**
```sql
CREATE SUBSCRIPTION cache_sub
  CONNECTION 'host=localhost port=5434 dbname=testdb user=<user>'
  PUBLICATION master_pub;
```

After the subscription is created, PostgreSQL automatically:
1. Copies all existing rows from master to cache (initial table sync).
2. Begins streaming ongoing changes (INSERT/UPDATE/DELETE) as they happen on master.

The subscription state is tracked in `pg_subscription_rel`. The proxy's registry polls this view to know which tables are safe to read from cache.

---

## Running the Project

### From scratch (first time)

```bash
# Install OS build dependencies (Debian/Ubuntu)
sudo apt install -y git python3 python3-pip build-essential \
    libreadline-dev zlib1g-dev flex bison

cd ~/PostgreCache
chmod +x run_all.sh setup_postgrecache.sh teardown_postgrecache.sh

bash run_all.sh
```

`run_all.sh` steps:
1. `bash setup_postgrecache.sh` — clones PG source (~30MB shallow), compiles (~5-10 min first time), inits master and cache, seeds `testdb` with `users` and `orders` tables, starts both instances, establishes logical replication.
2. `sleep 3` — waits for initial table sync to complete.
3. `pip install asyncpg psycopg2-binary` — installs Python dependencies.
4. `python proxy.py ...` — starts the proxy.

The script is **fully idempotent** — re-running it skips steps already done.

### After a reboot

DBs don't auto-start. To bring everything back:

```bash
~/postgrecache/master/bin/pg_ctl -D ~/postgrecache/master/data -l /tmp/master.log start
~/postgrecache/cache/bin/pg_ctl  -D ~/postgrecache/cache/data  -l /tmp/cache.log  start

cd ~/PostgreCache
python proxy.py --port 5433 --master-port 5434 --cache-port 5435 --dbname testdb --user "$USER"
```

Or just re-run `bash run_all.sh`.

### Transferring to another machine

```bash
# On source machine
cd ~
zip PostgreCache.zip PostgreCache/*.py PostgreCache/*.sh

# On target machine
unzip PostgreCache.zip
cd PostgreCache
bash run_all.sh
```

### Connect manually

```bash
psql -h localhost -p 5433 -d testdb          # through proxy (what your app uses)
psql -h localhost -p 5434 -d testdb          # direct master
psql -h localhost -p 5435 -d testdb          # direct cache

psql -h localhost -p 5433 -d testdb -c "SELECT * FROM postgrecache_stats"
```

---

## Test Suite

`test_proxy.py` connects to port 5433 (the proxy) via `psycopg2` and runs 8 integration tests.

```bash
python test_proxy.py            # assumes DBs are already running
python test_proxy.py --setup    # runs setup_postgrecache.sh if master unreachable
```

| # | Test | Expected route | What it verifies |
|---|------|---------------|-----------------|
| 1 | `SELECT * FROM users` | cache / clean_read | Basic read routing to cache |
| 2 | `INSERT INTO users ...` | master / write | Writes go to master |
| 3 | Immediate SELECT after INSERT | master / read_after_write | 500ms protection window is active |
| 4 | Same SELECT after 600ms sleep | cache / clean_read | Window expires correctly |
| 5 | `SELECT … FOR UPDATE` | master / locking_read | Locking reads always go to master |
| 6 | `BEGIN; INSERT; SELECT COUNT(*); ROLLBACK` | master / txn_dirty_read | Reads inside dirty txn go to master |
| 7 | `SELECT * FROM postgrecache_stats` | no backend / synthetic | Stats interception works |
| 8 | Two SELECTs on same connection | cache / clean_read (both) | Persistent connection routes correctly |

Sample output:
```
[PASS] SELECT * FROM users → cache                              → routed: cache (clean_read)
[PASS] INSERT user → master                                     → routed: master (write)
[PASS] Immediate SELECT after INSERT → master (read_after_write) → routed: master (read_after_write)
[PASS] SELECT after 600ms sleep → cache                         → routed: cache (clean_read, after 600ms)
[PASS] SELECT … FOR UPDATE → master (locking_read)              → routed: master (locking_read)
[PASS] BEGIN; INSERT; SELECT COUNT(*); ROLLBACK → master         → routed: master (txn_dirty_read)
[PASS] SELECT * FROM postgrecache_stats → synthetic             → routed: no backend (synthetic result)
[PASS] Two SELECTs same connection → cache                      → routed: cache (both clean_read)

8/8 tests passed
```

---

## Failure Handling

| Scenario | Behaviour |
|----------|-----------|
| Master unreachable at startup | Exit 1, print helpful message pointing to `run_all.sh` |
| Cache unreachable at startup | Continue with WARNING, all reads fall back to master |
| Cache connection fails at runtime | Silent fallback to master, log WARNING |
| Master fails at runtime | Send PostgreSQL `E` (ErrorResponse) + `Z` to client |
| Registry refresh fails | Keep previous table set, log WARNING, never crash |
| Client disconnects mid-query | `asyncio.IncompleteReadError` caught, log DEBUG, clean up |

---

## Logging

Every routing decision:
```
[ROUTE] SELECT   → cache  | 127.0.0.1:54231 | clean_read
[ROUTE] INSERT   → master | 127.0.0.1:54231 | write
[ROUTE] SELECT   → master | 127.0.0.1:54231 | read_after_write
[ROUTE] BEGIN    → master | 127.0.0.1:54231 | txn_begin
[ROUTE] SELECT   → master | 127.0.0.1:54231 | txn_dirty_read
```

Connection events:
```
[CONN] new connection from 127.0.0.1:54231
[CONN] client 127.0.0.1:54231 disconnected
```

Warnings and errors:
```
[WARN] Cache unreachable (Connection refused), falling back to master
[WARN] Cache DB unreachable — all queries will go to master
[ERROR] session 127.0.0.1:54231: <exception detail>
[ERROR] Cannot reach Master DB on localhost:5434
        Run setup first: bash run_all.sh
```
