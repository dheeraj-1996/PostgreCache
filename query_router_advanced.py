#!/usr/bin/env python3
import psycopg2
import time

# Database connections
MASTER_CONN = "host=localhost port=5434 dbname=testdb user=sivaram"
CACHE_CONN = "host=localhost port=5435 dbname=testdb user=sivaram"

class QueryRouter:
    def __init__(self):
        self.master_conn = None
        self.cache_conn = None
        self.stats = {'cache_hits': 0, 'master_queries': 0}
    
    def connect(self):
        """Establish connections to both databases"""
        try:
            self.master_conn = psycopg2.connect(MASTER_CONN)
            self.cache_conn = psycopg2.connect(CACHE_CONN)
            print("[INIT] Connected to Master and Cache\n")
        except Exception as e:
            print(f"[ERROR] Connection failed: {e}")
            raise
    
    def route_query(self, query):
        """
        Routing logic:
        - SELECT → Cache
        - INSERT/UPDATE/DELETE → Master
        """
        query_type = query.strip().upper().split()[0]
        
        if query_type == 'SELECT':
            return 'cache'
        elif query_type in ['INSERT', 'UPDATE', 'DELETE']:
            return 'master'
        else:
            return 'master'  # Default to master for safety
    
    def execute(self, query):
        """Execute query on appropriate database"""
        target = self.route_query(query)
        query_type = query.strip().upper().split()[0]
        
        # Choose connection
        if target == 'cache':
            conn = self.cache_conn
            self.stats['cache_hits'] += 1
            print(f"[ROUTE] {query_type} → Cache (Read)")
        else:
            conn = self.master_conn
            self.stats['master_queries'] += 1
            print(f"[ROUTE] {query_type} → Master (Write)")
        
        try:
            cur = conn.cursor()
            start_time = time.time()
            cur.execute(query)
            elapsed = (time.time() - start_time) * 1000  # Convert to ms
            
            # Handle SELECT
            if query_type == 'SELECT':
                results = cur.fetchall()
                print(f"[RESULT] {len(results)} rows returned in {elapsed:.2f}ms")
                for row in results:
                    print(f"  {row}")
            else:
                conn.commit()
                print(f"[SUCCESS] {cur.rowcount} rows affected in {elapsed:.2f}ms")
            
            cur.close()
            
        except Exception as e:
            print(f"[ERROR] {e}")
            conn.rollback()
    
    def show_stats(self):
        """Display routing statistics"""
        print("\n" + "="*40)
        print("Query Routing Statistics")
        print("="*40)
        print(f"Cache Hits:     {self.stats['cache_hits']}")
        print(f"Master Queries: {self.stats['master_queries']}")
        total = self.stats['cache_hits'] + self.stats['master_queries']
        if total > 0:
            cache_ratio = (self.stats['cache_hits'] / total) * 100
            print(f"Cache Hit Rate: {cache_ratio:.1f}%")
        print("="*40)
    
    def close(self):
        """Close connections"""
        if self.master_conn:
            self.master_conn.close()
        if self.cache_conn:
            self.cache_conn.close()
        print("\n[CLOSE] Connections closed")

# Demo usage
if __name__ == "__main__":
    router = QueryRouter()
    router.connect()
    
    print("=== PostgreCache Query Router Demo ===\n")
    
    # Test 1: Read from cache
    print("Test 1: Read existing users (from Cache)")
    router.execute("SELECT username, email FROM users LIMIT 3;")
    
    # Test 2: Write to master
    print("\nTest 2: Insert new user (to Master)")
    timestamp = int(time.time())
    router.execute(f"INSERT INTO users (username, email) VALUES ('user_{timestamp}', 'user{timestamp}@iitb.ac.in');")
    
    # Test 3: Wait for replication
    print("\nTest 3: Wait for replication...")
    time.sleep(1)
    
    # Test 4: Read from cache (should see new user)
    print("Test 4: Read new user (from Cache)")
    router.execute(f"SELECT * FROM users WHERE username = 'user_{timestamp}';")
    
    # Test 5: Multiple reads to show cache benefit
    print("\nTest 5: Multiple reads (all from Cache)")
    for i in range(3):
        router.execute("SELECT COUNT(*) FROM users;")
    
    # Show stats
    router.show_stats()
    
    # Cleanup
    router.close()