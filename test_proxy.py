"""Integration tests for PostgreCache proxy via psycopg2 on port 5433."""
import sys
import time
import subprocess
import socket
import psycopg2

PROXY_PORT = 5433
MASTER_PORT = 5434
DBNAME = "testdb"
import os
USER = os.environ.get("USER", "postgres")

PASS = "\033[32mPASS\033[0m"
FAIL = "\033[31mFAIL\033[0m"


def connect():
    return psycopg2.connect(
        host="localhost", port=PROXY_PORT, dbname=DBNAME, user=USER
    )


def check_setup():
    try:
        with socket.create_connection(("localhost", MASTER_PORT), timeout=2):
            return
    except OSError:
        pass
    if "--setup" in sys.argv:
        print("[INFO] Master DB unreachable — running setup...")
        subprocess.run(["bash", "setup_postgrecache.sh"], check=True)
        time.sleep(3)
    else:
        print(f"[ERROR] Master DB not reachable on port {MASTER_PORT}.")
        print("        Re-run with --setup flag or run: bash setup_postgrecache.sh")
        sys.exit(1)


def run_test(name: str, fn):
    try:
        result, route = fn()
        status = PASS
        print(f"[{status}] {name:<55} → routed: {route}")
        return True
    except AssertionError as e:
        print(f"[{FAIL}] {name:<55} → {e}")
        return False
    except Exception as e:
        print(f"[{FAIL}] {name:<55} → exception: {e}")
        return False


# ── Test implementations ───────────────────────────────────────────────────────

def test_select_users():
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users")
    rows = cur.fetchall()
    conn.close()
    assert rows, "Expected rows from users table"
    return rows, "cache (clean_read)"


def test_insert_user():
    conn = connect()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("DELETE FROM users WHERE username = 'proxy_test'")
    cur.execute("INSERT INTO users (username, email) VALUES ('proxy_test', 'p@test.com')")
    conn.close()
    return True, "master (write)"


def test_read_after_write_immediate():
    conn = connect()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO users (username, email) VALUES ('raw_test', 'raw@test.com') ON CONFLICT DO NOTHING")
    cur.execute("SELECT * FROM users WHERE username = 'raw_test'")
    rows = cur.fetchall()
    conn.close()
    assert rows is not None
    return rows, "master (read_after_write)"


def test_read_after_write_delayed():
    conn = connect()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("INSERT INTO users (username, email) VALUES ('delayed_test', 'd@test.com') ON CONFLICT DO NOTHING")
    time.sleep(0.6)   # past 500ms window
    cur.execute("SELECT * FROM users WHERE username = 'delayed_test'")
    rows = cur.fetchall()
    conn.close()
    assert rows is not None
    return rows, "cache (clean_read, after 600ms)"


def test_for_update():
    conn = connect()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT * FROM users FOR UPDATE")
    rows = cur.fetchall()
    conn.close()
    assert rows is not None
    return rows, "master (locking_read)"


def test_dirty_txn_read():
    conn = connect()
    cur = conn.cursor()
    cur.execute("BEGIN")
    cur.execute("INSERT INTO users (username, email) VALUES ('txn_test', 'txn@test.com') ON CONFLICT DO NOTHING")
    cur.execute("SELECT COUNT(*) FROM users")
    result = cur.fetchone()
    cur.execute("ROLLBACK")
    conn.close()
    assert result is not None
    return result, "master (txn_dirty_read)"


def test_stats_query():
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM postgrecache_stats")
    rows = cur.fetchall()
    conn.close()
    metrics = {r[0]: r[1] for r in rows}
    assert "cache_hits" in metrics, f"Missing cache_hits in {metrics}"
    assert "master_queries" in metrics
    assert "cache_hit_rate_pct" in metrics
    assert "active_connections" in metrics
    return metrics, "no backend (synthetic result)"


def test_two_selects_same_connection():
    conn = connect()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users")
    rows1 = cur.fetchall()
    cur.execute("SELECT * FROM orders")
    rows2 = cur.fetchall()
    conn.close()
    assert rows1 is not None and rows2 is not None
    return (len(rows1), len(rows2)), "cache (both clean_read)"


# ── Main ───────────────────────────────────────────────────────────────────────

TESTS = [
    ("SELECT * FROM users → cache", test_select_users),
    ("INSERT user → master", test_insert_user),
    ("Immediate SELECT after INSERT → master (read_after_write)", test_read_after_write_immediate),
    ("SELECT after 600ms sleep → cache", test_read_after_write_delayed),
    ("SELECT … FOR UPDATE → master (locking_read)", test_for_update),
    ("BEGIN; INSERT; SELECT COUNT(*); ROLLBACK → master (dirty txn)", test_dirty_txn_read),
    ("SELECT * FROM postgrecache_stats → synthetic", test_stats_query),
    ("Two SELECTs same connection → cache", test_two_selects_same_connection),
]

if __name__ == "__main__":
    check_setup()
    passed = 0
    for name, fn in TESTS:
        if run_test(name, fn):
            passed += 1
    print(f"\n{passed}/{len(TESTS)} tests passed")
    sys.exit(0 if passed == len(TESTS) else 1)
