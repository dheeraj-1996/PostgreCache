#!/usr/bin/env python3
import psycopg2

# Database connections
MASTER_CONN = "host=localhost port=5434 dbname=testdb user=sivaram"
CACHE_CONN = "host=localhost port=5435 dbname=testdb user=sivaram"

def route_query(query):
    """
    Simple routing logic:
    - SELECT queries go to Cache
    - INSERT/UPDATE/DELETE go to Master
    """
    query_upper = query.strip().upper()
    
    if query_upper.startswith('SELECT'):
        return 'cache'
    else:
        return 'master'

def execute_query(query):
    """Execute query on appropriate database"""
    target = route_query(query)
    
    if target == 'cache':
        conn_str = CACHE_CONN
        print(f"[ROUTING] → Cache DB (Read)")
    else:
        conn_str = MASTER_CONN
        print(f"[ROUTING] → Master DB (Write)")
    
    try:
        conn = psycopg2.connect(conn_str)
        cur = conn.cursor()
        cur.execute(query)
        
        # If SELECT, fetch and display results
        if query.strip().upper().startswith('SELECT'):
            results = cur.fetchall()
            for row in results:
                print(row)
        else:
            conn.commit()
            print(f"[SUCCESS] Query executed, {cur.rowcount} rows affected")
        
        cur.close()
        conn.close()
        
    except Exception as e:
        print(f"[ERROR] {e}")

if __name__ == "__main__":
    print("=== PostgreCache Query Router ===\n")
    
    # Test queries
    print("Test 1: SELECT from Cache")
    execute_query("SELECT * FROM users WHERE username = 'alice';")
    
    print("\nTest 2: INSERT to Master")
    execute_query("INSERT INTO users (username, email) VALUES ('router_test', 'router@test.com');")
    
    print("\nTest 3: Verify on Cache (after replication)")
    import time
    time.sleep(1)  
    execute_query("SELECT * FROM users WHERE username = 'router_test';")