# PostgreCache — Final Implementation Plan
## Temporal Consistency-Aware Query Routing

**Team:** Dheeraj Thammaneni, Sivaram Addagada, Rithvik Bathula, Itthagoni Sathwik
**Course:** CS349 (Database Systems)
**Date:** April 29, 2026

---

## 1. What We Are Building

A PostgreSQL C extension (`pg_router`) that routes queries between a master and cache
server using **temporal semantic analysis** — not keyword matching.

**The core guarantee:**
> A query is routed to the cache if and only if its WHERE clause
> proves the data it needs is older than the current replication lag.
> This makes stale reads mathematically impossible, not just unlikely.

No Python. No external middleware. The router lives inside PostgreSQL as a
planner hook, fires on every query before execution, and makes a provably
correct routing decision in microseconds.

---

## 2. System Architecture

```
Client (psql / any app)
         |
         | connects to port 5435 only
         v
  ┌─────────────────────────────────────────┐
  │     Cache Server (port 5435)            │
  │                                         │
  │  pg_router extension (planner_hook)     │
  │                                         │
  │  Step 1: Write?  ──────────────────────────────► Master (5434)
  │                                         │         via dblink
  │  Step 2: Has temporal predicate?        │
  │    NO  ──► route to Master (5434)       │
  │    YES ──► Step 3                       │
  │                                         │
  │  Step 3: min_data_age > replication_lag?│
  │    YES ──► serve from Cache (fast)      │
  │    NO  ──► route to Master (safe)       │
  └─────────────────────────────────────────┘
         |                      |
         |                      | dblink (writes + unsafe reads)
         v                      v
  Cache DB (5435)         Master DB (5434)
  [logical replica]       [source of truth]
         ^                      |
         └──────────────────────┘
              logical replication
              (auto-syncs writes)
```

The client **never connects to master directly**. The client never knows
two servers exist. Everything happens inside the cache server's planner hook.

---

## 3. The Routing Decision — How It Works

### 3.1 The Core Algorithm

```
FUNCTION decide_route(query):

  1. IF query is a write (INSERT/UPDATE/DELETE/DDL):
       → MASTER  (always, no analysis needed)

  2. Extract temporal predicates from WHERE clause:
       Look for comparisons involving timestamp/date/timestamptz columns:
         - column > now() - interval 'X'
         - column < 'literal date'
         - column BETWEEN t1 AND t2
         - date_trunc('day', column) = today

  3. IF no temporal predicate found:
       → MASTER  (conservative — we cannot bound data age)

  4. Compute min_data_age:
       = smallest interval between now() and any timestamp bound in the predicate
       = "the most recent data this query could possibly touch"

  5. Read current replication lag:
       = now() - latest_end_time FROM pg_stat_subscription
       (cached, refreshed every 500ms to avoid SPI overhead per query)

  6. IF min_data_age > replication_lag:
       → CACHE   (mathematically safe — cache is fresh enough)
     ELSE:
       → MASTER  (cache might be missing data this query needs)
```

### 3.2 Concrete Examples

```
Replication lag = 2 seconds

Query: SELECT * FROM orders WHERE created_at < '2025-01-01'
  temporal predicate: created_at < '2025-01-01'
  min_data_age: now() - '2025-01-01' = ~120 days
  120 days > 2 seconds → CACHE ✓

Query: SELECT * FROM orders WHERE created_at > now() - interval '1 hour'
  temporal predicate: created_at > now() - '1 hour'
  min_data_age: 1 hour
  1 hour > 2 seconds → CACHE ✓

Query: SELECT * FROM orders WHERE created_at > now() - interval '1 second'
  temporal predicate: created_at > now() - '1 second'
  min_data_age: 1 second
  1 second < 2 seconds → MASTER (cache could be missing this data)

Query: SELECT COUNT(*) FROM users
  temporal predicate: NONE
  → MASTER (conservative, cannot bound data age)
```

### 3.3 Routing Decision Table

| Query type | Temporal predicate | min_data_age vs lag | Route |
|---|---|---|---|
| INSERT / UPDATE / DELETE | — | — | Master |
| DDL (CREATE / DROP / ALTER) | — | — | Master |
| SELECT with no time filter | None | — | Master |
| SELECT WHERE date < past literal | Found | >> lag | Cache |
| SELECT WHERE ts > now() - interval | Found | > lag | Cache |
| SELECT WHERE ts > now() - interval | Found | ≤ lag | Master |
| EXPLAIN (no ANALYZE) | — | — | Cache |
| EXPLAIN ANALYZE | — | — | Master |

---

## 4. File Structure

```
DBIS_PROJECT/
├── setup_postgrecache.sh          ← already done, provisions both servers
├── pg_router/
│   ├── pg_router.c                ← main: planner hook, GUC config (extend this)
│   ├── temporal_parser.c          ← NEW: walk parse tree, extract time bounds
│   ├── lag_monitor.c              ← NEW: read pg_stat_subscription, cache lag
│   ├── route_decision.c           ← NEW: decide_route() using parsed context
│   ├── pg_router--1.0.sql         ← extension SQL (add policy table here)
│   ├── pg_router.control          ← already done
│   └── Makefile                   ← extend to compile new .c files
├── benchmark/
│   ├── run_benchmark.sh           ← NEW: vary lag, measure hit rate + latency
│   ├── workload.sql               ← NEW: mixed temporal query workload
│   └── results/                   ← NEW: CSV output for graphs
├── FINAL_PLAN.md                  ← this file
├── DESIGN_DOC.md                  ← architecture reference
└── REPORT.md                      ← update with final results
```

---

## 5. Component Specifications

### 5.1 `pg_router.c` — Main Extension File (extend existing)

**Already done:**
- `_PG_init` / `_PG_fini` with `planner_hook` registration
- GUC settings: `pg_router.enable`, `pg_router.debug`, `pg_router.cost_threshold`

**Add:**
- GUC: `pg_router.lag_threshold_ms` (default: 5000ms — fallback if lag monitor fails)
- GUC: `pg_router.require_temporal_predicate` (default: true — conservative mode)
- Call into `temporal_parser.c`, `lag_monitor.c`, `route_decision.c`
- Log every routing decision when `pg_router.debug = true`

**Log format:**
```
pg_router: route=cache  query_type=SELECT  min_data_age=3600s  lag=800ms  reason=temporal_safe
pg_router: route=master query_type=SELECT  min_data_age=1s     lag=800ms  reason=lag_exceeds_age
pg_router: route=master query_type=INSERT  reason=write
pg_router: route=master query_type=SELECT  reason=no_temporal_predicate
```

---

### 5.2 `temporal_parser.c` — Parse Tree Walker (new)

**What it does:**
Walks the `Query*` parse tree that PostgreSQL already built (available in the
planner hook). Finds `WHERE` clause expressions involving timestamp/date columns
and extracts the minimum data age the query could require.

**PostgreSQL parse tree nodes to handle:**

```
OpExpr     — binary operator: col > value, col < value, col = value
BoolExpr   — AND / OR of sub-expressions (recurse into both sides)
FuncCall   — now(), current_timestamp, date_trunc()
TypeCast   — 'literal'::timestamp, 'literal'::date
Const      — literal timestamp value
Param      — query parameter ($1) → treat as unknown → conservative
```

**Algorithm:**
```
walk_where_clause(Node *node):
  if node is OpExpr:
    left = node->larg, right = node->rarg, op = node->opname
    if left is a timestamp column AND right is a time expression:
      bound = evaluate_time_expression(right)
      update min_data_age = max(min_data_age, now() - bound)
      // "max" because we want the most recent possible bound
    recurse into sub-expressions

  if node is BoolExpr (AND):
    walk each argument — AND tightens bounds, safe to take intersection

  if node is BoolExpr (OR):
    walk each argument — OR loosens bounds, must take union (most conservative)
```

**Output:**
```c
typedef struct {
    bool   has_temporal_predicate;
    double min_data_age_seconds;   /* 0 if unknown, INFINITY if no recent data */
} TemporalBounds;
```

**What counts as a timestamp column:**
- Column type is `TIMESTAMPTZ`, `TIMESTAMP`, `DATE`, `TIME`
- Known column names: `created_at`, `updated_at`, `inserted_at`, `event_time`,
  `order_date`, `timestamp` — plus any column registered in the policy table

---

### 5.3 `lag_monitor.c` — Replication Lag Reader (new)

**What it does:**
Reads current replication lag from `pg_stat_subscription` (on cache server)
via SPI. Caches the result for 500ms to avoid per-query SPI overhead.

**SPI query:**
```sql
SELECT EXTRACT(EPOCH FROM (now() - latest_end_time)) * 1000 AS lag_ms
FROM pg_stat_subscription
WHERE subname = 'cache_sub'
LIMIT 1;
```

**Caching mechanism:**
```c
static double  cached_lag_ms        = 0.0;
static TimestampTz last_lag_refresh  = 0;
#define LAG_CACHE_TTL_MS 500

double get_replication_lag_ms(void) {
    if (now() - last_lag_refresh < LAG_CACHE_TTL_MS)
        return cached_lag_ms;
    /* run SPI query, update cached_lag_ms and last_lag_refresh */
    return cached_lag_ms;
}
```

**Fallback:** If SPI fails or subscription not found, return
`pg_router.lag_threshold_ms` (conservative — assume worst case).

---

### 5.4 `route_decision.c` — Routing Engine (new)

**Data structures:**
```c
typedef enum {
    QTYPE_SELECT,
    QTYPE_INSERT,
    QTYPE_UPDATE,
    QTYPE_DELETE,
    QTYPE_DDL,
    QTYPE_EXPLAIN,
    QTYPE_EXPLAIN_ANALYZE,
    QTYPE_OTHER
} QueryType;

typedef struct {
    QueryType      qtype;
    TemporalBounds temporal;      /* from temporal_parser.c */
    double         lag_ms;        /* from lag_monitor.c */
    double         total_cost;    /* from PlannedStmt (already in hook) */
    const char    *query_string;
} RouteContext;

typedef enum {
    ROUTE_CACHE,
    ROUTE_MASTER
} RouteDecision;

typedef struct {
    RouteDecision  decision;
    const char    *reason;   /* for debug logging */
} RouteResult;
```

**Decision function:**
```c
RouteResult decide_route(RouteContext *ctx) {

    /* Writes always go to master */
    if (ctx->qtype == QTYPE_INSERT ||
        ctx->qtype == QTYPE_UPDATE ||
        ctx->qtype == QTYPE_DELETE ||
        ctx->qtype == QTYPE_DDL)
        return (RouteResult){ROUTE_MASTER, "write"};

    /* EXPLAIN ANALYZE actually executes — treat as query on master */
    if (ctx->qtype == QTYPE_EXPLAIN_ANALYZE)
        return (RouteResult){ROUTE_MASTER, "explain_analyze"};

    /* No temporal predicate — cannot prove freshness */
    if (!ctx->temporal.has_temporal_predicate)
        return (RouteResult){ROUTE_MASTER, "no_temporal_predicate"};

    /* Core temporal safety check */
    double min_age_ms = ctx->temporal.min_data_age_seconds * 1000.0;
    if (min_age_ms > ctx->lag_ms)
        return (RouteResult){ROUTE_CACHE, "temporal_safe"};

    return (RouteResult){ROUTE_MASTER, "lag_exceeds_age"};
}
```

---

### 5.5 Policy Table — Column Registration (in `pg_router--1.0.sql`)

Not all timestamp columns have standard names. Allow teams to register columns:

```sql
CREATE TABLE pg_router_policy (
    table_name   text NOT NULL,
    column_name  text NOT NULL,
    is_temporal  boolean DEFAULT true,
    PRIMARY KEY (table_name, column_name)
);

/* Pre-register common names */
INSERT INTO pg_router_policy VALUES
    ('orders',    'created_at',   true),
    ('orders',    'updated_at',   true),
    ('users',     'created_at',   true),
    ('events',    'event_time',   true);
```

The `temporal_parser.c` does an SPI lookup against this table (cached at
extension load time) to know which columns are temporal in user tables.

---

## 6. Team Assignments

| Member | Component | Deliverable |
|---|---|---|
| **Sathwik (A)** | `pg_router.c` — integrate all modules, GUC additions, debug logging, dblink forwarding for writes | Extension installs, hook fires, writes forwarded to master, routing logged |
| **Dheeraj (B)** | `temporal_parser.c` — parse tree walker, OpExpr/BoolExpr handling, min_data_age computation | Given a `Query*`, correctly extracts temporal bounds for test SQL set |
| **Sivaram (C)** | `lag_monitor.c` — SPI lag reader, 500ms cache, fallback logic | `get_replication_lag_ms()` returns accurate lag, verified against `pg_stat_subscription` |
| **Rithvik (D)** | `route_decision.c` + benchmarks + `workload.sql` | Routing function works, benchmark script produces latency + hit rate tables |

---

## 7. Testing Plan

### Unit Tests (SQL-level, no external framework needed)

```sql
-- Test 1: Historical query → cache
SET pg_router.debug = true;
SELECT * FROM orders WHERE created_at < '2025-01-01';
-- Expect log: route=cache reason=temporal_safe

-- Test 2: Very recent query with high lag → master
-- (simulate lag by pausing replication)
SELECT pg_drop_replication_slot('cache_sub');  -- pause replication
SELECT * FROM orders WHERE created_at > now() - interval '1 second';
-- Expect log: route=master reason=lag_exceeds_age

-- Test 3: No temporal predicate → master
SELECT COUNT(*) FROM users;
-- Expect log: route=master reason=no_temporal_predicate

-- Test 4: Write → always master
INSERT INTO users (username, email) VALUES ('test', 't@t.com');
-- Expect log: route=master reason=write

-- Test 5: EXPLAIN ANALYZE → master
EXPLAIN ANALYZE SELECT * FROM orders WHERE created_at < '2025-01-01';
-- Expect log: route=master reason=explain_analyze

-- Test 6: AND predicate — takes tightest bound
SELECT * FROM orders
WHERE created_at > '2024-01-01' AND created_at < '2025-01-01';
-- Both bounds in past → cache

-- Test 7: OR predicate — takes most conservative (recent) bound
SELECT * FROM orders
WHERE created_at < '2024-01-01' OR created_at > now() - interval '30 seconds';
-- Second branch too recent → master if lag > 30s
```

### Integration Test

Write → replicate → read confirms consistency:
```sql
-- 1. Insert on master directly (bypass router)
psql -p 5434 -c "INSERT INTO orders (...) VALUES (...);"

-- 2. Wait for replication
SELECT pg_sleep(2);

-- 3. Query with temporal bound of 1 hour → should see the new row
psql -p 5435 -c "SELECT * FROM orders WHERE created_at > now() - interval '1 hour';"
-- router routes to cache, row is there (replication synced)
```

---

## 8. Benchmarking Plan

### Experiment 1: Cache Hit Rate vs Replication Lag

**Setup:** Workload of 1000 queries with uniform distribution of temporal bounds
(10 seconds → 1 year). Vary simulated replication lag from 0ms to 60s.

**Measure:** What % of queries are served from cache at each lag level.

**Expected result:**
```
Lag = 0ms    → ~85% cache hits (all temporal queries safe)
Lag = 500ms  → ~78% cache hits
Lag = 2s     → ~65% cache hits
Lag = 10s    → ~40% cache hits
Lag = 60s    → ~15% cache hits (only truly historical queries)
```

This produces the key graph: **cache utilization degrades gracefully with lag**
rather than collapsing unpredictably.

### Experiment 2: Latency Comparison

For the same query set, compare:
- A: No router (direct master) — baseline
- B: Naive routing (SELECT→cache always) — stale reads possible
- C: Temporal routing (our system) — provably correct

**Measure:** p50, p95, p99 latency for reads. Stale read count.

**Expected result:**
- B has lower latency than A (cache is local), but stale reads occur
- C has same latency as B for cache-routed queries, zero stale reads
- C's "master fallback" queries match A's latency exactly

### Experiment 3: Stale Read Elimination Proof

Run workload under high lag (5 seconds). Count stale reads:
- Naive router: X stale reads (some % of reads on cache under 5s lag)
- Temporal router: 0 stale reads (provably)

This is the money result. Zero is a publishable claim.

### How to Simulate Lag

```bash
# Pause replication on cache to create artificial lag
psql -p 5435 -c "ALTER SUBSCRIPTION cache_sub DISABLE;"
sleep 5   # let master accumulate 5 seconds of writes
psql -p 5435 -c "ALTER SUBSCRIPTION cache_sub ENABLE;"
# pg_stat_subscription now shows 5s lag, drains over next few seconds
```

---

## 9. What Already Exists — Don't Rebuild

| File | Status | Action |
|---|---|---|
| `setup_postgrecache.sh` | Done | Use as-is for provisioning |
| `pg_router/pg_router.c` | Scaffold done | Extend with new module calls |
| `pg_router/Makefile` | Done | Add new .c files to `OBJS` list |
| `pg_router/pg_router.control` | Done | No changes needed |
| `pg_router/pg_router--1.0.sql` | Minimal | Add policy table definition |
| `query_router.py` | Legacy | Reference only, do not extend |
| `query_router_advanced.py` | Legacy | Reference only, do not extend |

---

## 10. NOT In Scope

| Item | Why excluded |
|---|---|
| Python proxy or external middleware | Professor requirement: internals only |
| Routing for queries with no temporal predicate to cache | Cannot prove freshness — conservative is correct |
| Clock skew handling between master and cache | Minor, acknowledged as limitation in report |
| SSL termination | Out of scope for course project |
| Connection pooling | Not needed for demo/benchmark scale |
| Multi-master / failover | Out of scope |
| Subquery temporal analysis | Deep nested queries deferred — noted as future work |

---

## 11. Milestones

| # | Milestone | Owner | Done when |
|---|---|---|---|
| 1 | Both servers up, replication working, `pg_router` installs and hook fires with debug logging | A | `CREATE EXTENSION pg_router` works on cache, every query logs a NOTICE |
| 2 | Lag monitor working — `get_replication_lag_ms()` returns accurate values | C | Debug log shows real lag in ms matching `pg_stat_subscription` |
| 3 | Temporal parser working — correctly identifies time bounds from WHERE clause | B | Unit test SQL set: all 7 test cases route correctly |
| 4 | Routing engine integrated — `decide_route()` wired into planner hook | A+D | Full routing pipeline works end-to-end |
| 5 | Write forwarding via dblink works — INSERT on cache appears on master | A | Insert test: row appears on master, replicates back to cache |
| 6 | Benchmark Experiment 1 complete — hit rate vs lag graph | D | CSV + graph produced |
| 7 | Benchmark Experiment 3 complete — stale read proof | D | Zero stale reads confirmed under all lag conditions |

---

## 12. Academic Framing (for the report)

### Problem Statement
External caching systems (Redis, Memcached) require manual cache invalidation,
serialization overhead, and operational complexity. Read replica routing is
trivially correct only if data freshness is ignored. Neither approach provides
formal consistency guarantees without application-level awareness.

### Our Contribution
PostgreCache introduces **temporal consistency-aware routing**: a PostgreSQL
extension that analyzes the temporal predicates of incoming queries to determine
whether the replication lag of a local cache replica is safe for a given read.
The routing decision is provably correct — a query is never routed to the cache
unless its WHERE clause proves it cannot observe data newer than the current
replication lag. This is implemented as a PostgreSQL planner hook in C with
zero external dependencies.

### Key Claims (to validate in benchmarks)
1. Stale read rate = 0% under temporal routing for all lag conditions tested
2. Cache hit rate degrades gracefully and predictably as lag increases
3. Routing overhead per query < 0.1ms (SPI lag read is cached at 500ms TTL)
4. No client-side changes required — transparent to all PostgreSQL clients

### Comparison Baselines
- Direct master (no cache): baseline latency
- Naive read replica routing (SELECT→cache always): latency gain, stale reads
- Temporal routing (our system): latency gain, zero stale reads

---

## 13. Quick Demo Script

```bash
# 1. Provision both servers
bash setup_postgrecache.sh

# 2. Install extension on cache
psql -p 5435 -c "CREATE EXTENSION pg_router;"
psql -p 5435 -c "SET pg_router.debug = true;"

# 3. Connect to cache only — client never touches master
psql -p 5435 -d testdb

# Historical query → cache
SELECT * FROM orders WHERE created_at < '2025-01-01';
-- pg_router: route=cache  min_data_age=120d  lag=800ms  reason=temporal_safe

# Recent safe query → cache
SELECT * FROM orders WHERE created_at > now() - interval '1 hour';
-- pg_router: route=cache  min_data_age=3600s  lag=800ms  reason=temporal_safe

# Too-recent query → master (safe fallback)
SELECT * FROM orders WHERE created_at > now() - interval '500ms';
-- pg_router: route=master min_data_age=0.5s  lag=800ms  reason=lag_exceeds_age

# Write → master, replication syncs cache
INSERT INTO orders (user_id, amount) VALUES (1, 99.99);
-- pg_router: route=master reason=write
```

---

*This document supersedes `DESIGN_DOC.md` as the authoritative project specification.*
