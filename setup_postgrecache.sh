#!/bin/bash

# PostgreCache Setup Script
# Automates the setup of Master and Cache PostgreSQL instances

set -e  # Exit on error

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

print_section() {
    echo ""
    echo -e "${BLUE}======================================${NC}"
    echo -e "${BLUE}$1${NC}"
    echo -e "${BLUE}======================================${NC}"
}
print_progress() { echo -e "${YELLOW}➜ $1${NC}"; }
print_success()  { echo -e "${GREEN}✓ $1${NC}"; }
print_error()    { echo -e "${RED}✗ $1${NC}"; }

print_section "PostgreCache Setup Script"
echo "This script will set up Master and Cache PostgreSQL instances"
echo "with logical replication configured."
echo ""

# Detect CPU cores
if command -v nproc &> /dev/null; then
    CORES=$(nproc)
    print_success "Detected $CORES CPU cores for parallel compilation"
else
    CORES=4
    echo -e "${YELLOW}⚠ nproc not found, using 4 cores${NC}"
fi

# ── Step 1: Environment ────────────────────────────────────────────────────────
print_section "Step 1: Environment Setup"

# Fixed source path — no interactive prompt
POSTGRES_SRCDIR="$HOME/postgresql-source"

if [ ! -f ~/.postgrecache_env ]; then
    print_progress "Creating environment file..."
    cat > ~/.postgrecache_env << EOF
# PostgreCache Environment Variables
export POSTGRES_SRCDIR=${POSTGRES_SRCDIR}

# Master Database - port 5434
export MASTER_INSTALLDIR=\${HOME}/postgrecache/master
export MASTER_PGDATA=\${MASTER_INSTALLDIR}/data
export MASTER_PORT=5434

# Cache Database - port 5435
export CACHE_INSTALLDIR=\${HOME}/postgrecache/cache
export CACHE_PGDATA=\${CACHE_INSTALLDIR}/data
export CACHE_PORT=5435

# PATH
export PATH=\${MASTER_INSTALLDIR}/bin:\${PATH}
export LD_LIBRARY_PATH=\${MASTER_INSTALLDIR}/lib:\${LD_LIBRARY_PATH}

# Aliases
alias psql-master='psql -h localhost -p 5434'
alias psql-cache='psql -h localhost -p 5435'
EOF
    print_success "Environment file created at ~/.postgrecache_env"
else
    print_success "Environment file already exists"
fi

source ~/.postgrecache_env

# Create directories
print_progress "Creating directory structure..."
mkdir -p ${MASTER_INSTALLDIR} ${CACHE_INSTALLDIR}
print_success "Directories created"

# ── Step 2: Clone PostgreSQL source ───────────────────────────────────────────
print_section "Step 2: PostgreSQL Source"

if [ ! -d "${POSTGRES_SRCDIR}" ]; then
    print_progress "Cloning PostgreSQL source (shallow clone ~30MB)..."
    git clone --depth=1 https://github.com/postgres/postgres.git "${POSTGRES_SRCDIR}"
    print_success "PostgreSQL source cloned to ${POSTGRES_SRCDIR}"
else
    print_success "PostgreSQL source already present at ${POSTGRES_SRCDIR}"
fi

# ── Step 3: Build once, copy for cache ────────────────────────────────────────
# Both instances run the same binary — no need to compile twice.
print_section "Step 3: Building PostgreSQL"

if [ ! -f "${MASTER_INSTALLDIR}/bin/postgres" ]; then
    cd ${POSTGRES_SRCDIR}

    print_progress "Configuring..."
    if ./configure --prefix=${MASTER_INSTALLDIR} --enable-debug --without-icu \
            > ${MASTER_INSTALLDIR}_configure.log 2>&1; then
        print_success "Configuration successful"
    else
        print_error "Configuration failed — check ${MASTER_INSTALLDIR}_configure.log"
        tail -20 ${MASTER_INSTALLDIR}_configure.log
        exit 1
    fi

    print_progress "Building (using $CORES cores — this takes 5-10 minutes)..."
    echo "  (Compiling thousands of files — please be patient)"
    if make -j$CORES > ${MASTER_INSTALLDIR}_make.log 2>&1; then
        print_success "Build successful"
    else
        print_error "Build failed — check ${MASTER_INSTALLDIR}_make.log"
        tail -20 ${MASTER_INSTALLDIR}_make.log
        exit 1
    fi

    print_progress "Installing..."
    if make install > ${MASTER_INSTALLDIR}_install.log 2>&1; then
        print_success "PostgreSQL installed to ${MASTER_INSTALLDIR}"
    else
        print_error "Installation failed — check ${MASTER_INSTALLDIR}_install.log"
        tail -20 ${MASTER_INSTALLDIR}_install.log
        exit 1
    fi
else
    print_success "PostgreSQL already built (skipping compilation)"
fi

# Copy binaries to cache dir — avoids a second 5-10 min compile for identical binaries
if [ ! -f "${CACHE_INSTALLDIR}/bin/postgres" ]; then
    print_progress "Copying binaries to cache install dir..."
    cp -r ${MASTER_INSTALLDIR}/. ${CACHE_INSTALLDIR}/
    print_success "Cache binaries ready"
else
    print_success "Cache binaries already present"
fi

# ── Step 4: Initialise Master ─────────────────────────────────────────────────
print_section "Step 4: Initialising Master Database"

if [ ! -d "${MASTER_PGDATA}" ]; then
    print_progress "Running initdb for Master..."
    ${MASTER_INSTALLDIR}/bin/initdb -D ${MASTER_PGDATA} > /dev/null 2>&1
    print_success "Master data directory initialised"
else
    print_success "Master data directory already exists"
fi

# Guard: only append config if not already done (prevents duplicate settings on re-run)
if ! grep -q "PostgreCache Configuration" ${MASTER_PGDATA}/postgresql.conf 2>/dev/null; then
    print_progress "Configuring Master for logical replication..."
    cat >> ${MASTER_PGDATA}/postgresql.conf << 'EOF'

# PostgreCache Configuration
listen_addresses = '*'
port = 5434
wal_level = logical
max_wal_senders = 10
max_replication_slots = 10
EOF
    cat >> ${MASTER_PGDATA}/pg_hba.conf << 'EOF'

# PostgreCache Replication
host    replication     all             127.0.0.1/32            trust
host    all             all             127.0.0.1/32            trust
EOF
    print_success "Master configured on port 5434"
else
    print_success "Master already configured (skipping)"
fi

# ── Step 5: Initialise Cache ──────────────────────────────────────────────────
print_section "Step 5: Initialising Cache Database"

if [ ! -d "${CACHE_PGDATA}" ]; then
    print_progress "Running initdb for Cache..."
    ${CACHE_INSTALLDIR}/bin/initdb -D ${CACHE_PGDATA} > /dev/null 2>&1
    print_success "Cache data directory initialised"
else
    print_success "Cache data directory already exists"
fi

if ! grep -q "PostgreCache Configuration" ${CACHE_PGDATA}/postgresql.conf 2>/dev/null; then
    print_progress "Configuring Cache for logical replication..."
    cat >> ${CACHE_PGDATA}/postgresql.conf << 'EOF'

# PostgreCache Configuration
listen_addresses = '*'
port = 5435
wal_level = logical
max_replication_slots = 10
max_logical_replication_workers = 4
max_worker_processes = 8
EOF
    cat >> ${CACHE_PGDATA}/pg_hba.conf << 'EOF'

# PostgreCache Configuration
host    all             all             127.0.0.1/32            trust
EOF
    print_success "Cache configured on port 5435"
else
    print_success "Cache already configured (skipping)"
fi

# ── Step 6: Start databases ───────────────────────────────────────────────────
print_section "Step 6: Starting Databases"

# Master — skip if already running
if ${MASTER_INSTALLDIR}/bin/pg_ctl -D ${MASTER_PGDATA} status > /dev/null 2>&1; then
    print_success "Master already running on port ${MASTER_PORT}"
else
    print_progress "Starting Master on port ${MASTER_PORT}..."
    ${MASTER_INSTALLDIR}/bin/pg_ctl -D ${MASTER_PGDATA} -l ${MASTER_PGDATA}/logfile start > /dev/null 2>&1
    sleep 2
    if ${MASTER_INSTALLDIR}/bin/pg_ctl -D ${MASTER_PGDATA} status > /dev/null 2>&1; then
        print_success "Master started on port ${MASTER_PORT}"
    else
        print_error "Failed to start Master — check ${MASTER_PGDATA}/logfile"
        exit 1
    fi
fi

# Cache — skip if already running
if ${CACHE_INSTALLDIR}/bin/pg_ctl -D ${CACHE_PGDATA} status > /dev/null 2>&1; then
    print_success "Cache already running on port ${CACHE_PORT}"
else
    print_progress "Starting Cache on port ${CACHE_PORT}..."
    ${CACHE_INSTALLDIR}/bin/pg_ctl -D ${CACHE_PGDATA} -l ${CACHE_PGDATA}/logfile start > /dev/null 2>&1
    sleep 2
    if ${CACHE_INSTALLDIR}/bin/pg_ctl -D ${CACHE_PGDATA} status > /dev/null 2>&1; then
        print_success "Cache started on port ${CACHE_PORT}"
    else
        print_error "Failed to start Cache — check ${CACHE_PGDATA}/logfile"
        exit 1
    fi
fi

# ── Step 7: Schema + replication ─────────────────────────────────────────────
print_section "Step 7: Setting Up Schema & Replication"

# testdb on Master
${MASTER_INSTALLDIR}/bin/createdb -p ${MASTER_PORT} testdb 2>/dev/null && \
    print_progress "Created testdb on Master" || \
    print_success "testdb already exists on Master"

print_progress "Creating schema and seed data on Master..."
${MASTER_INSTALLDIR}/bin/psql -p ${MASTER_PORT} -d testdb -q << 'EOF'
CREATE TABLE IF NOT EXISTS users (
    user_id    SERIAL PRIMARY KEY,
    username   VARCHAR(50)  NOT NULL,
    email      VARCHAR(100) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS orders (
    order_id   SERIAL PRIMARY KEY,
    user_id    INTEGER REFERENCES users(user_id),
    amount     DECIMAL(10,2),
    order_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO users (username, email) VALUES
    ('alice',   'alice@example.com'),
    ('bob',     'bob@example.com'),
    ('charlie', 'charlie@example.com')
ON CONFLICT DO NOTHING;
INSERT INTO orders (user_id, amount) VALUES
    (1, 99.99), (2, 149.50), (1, 25.00)
ON CONFLICT DO NOTHING;
EOF
print_success "Schema and seed data ready on Master"

# Publication
${MASTER_INSTALLDIR}/bin/psql -p ${MASTER_PORT} -d testdb -q \
    -c "CREATE PUBLICATION master_pub FOR ALL TABLES;" 2>/dev/null && \
    print_success "Publication 'master_pub' created" || \
    print_success "Publication 'master_pub' already exists"

# testdb on Cache
${CACHE_INSTALLDIR}/bin/createdb -p ${CACHE_PORT} testdb 2>/dev/null && \
    print_progress "Created testdb on Cache" || \
    print_success "testdb already exists on Cache"

print_progress "Creating schema on Cache..."
${CACHE_INSTALLDIR}/bin/psql -p ${CACHE_PORT} -d testdb -q << 'EOF'
CREATE TABLE IF NOT EXISTS users (
    user_id    SERIAL PRIMARY KEY,
    username   VARCHAR(50)  NOT NULL,
    email      VARCHAR(100) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS orders (
    order_id   SERIAL PRIMARY KEY,
    user_id    INTEGER REFERENCES users(user_id),
    amount     DECIMAL(10,2),
    order_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
EOF
print_success "Schema ready on Cache"

# Subscription
${CACHE_INSTALLDIR}/bin/psql -p ${CACHE_PORT} -d testdb -q \
    -c "CREATE SUBSCRIPTION cache_sub CONNECTION 'host=localhost port=${MASTER_PORT} dbname=testdb user=${USER}' PUBLICATION master_pub;" 2>/dev/null && \
    print_success "Subscription 'cache_sub' created" || \
    print_success "Subscription 'cache_sub' already exists"

print_progress "Waiting for initial sync (5 seconds)..."
sleep 5

# ── Step 8: Verify replication ────────────────────────────────────────────────
print_section "Step 8: Verifying Replication"

MASTER_COUNT=$(${MASTER_INSTALLDIR}/bin/psql -p ${MASTER_PORT} -d testdb -t \
    -c "SELECT COUNT(*) FROM users;" 2>/dev/null | tr -d ' \n')
CACHE_COUNT=$(${CACHE_INSTALLDIR}/bin/psql  -p ${CACHE_PORT}  -d testdb -t \
    -c "SELECT COUNT(*) FROM users;" 2>/dev/null | tr -d ' \n')

if [ "$MASTER_COUNT" = "$CACHE_COUNT" ] && [ -n "$MASTER_COUNT" ]; then
    print_success "Replication verified — both databases have $MASTER_COUNT users"
    echo ""
    echo -e "${BLUE}Sample data:${NC}"
    ${MASTER_INSTALLDIR}/bin/psql -p ${CACHE_PORT} -d testdb -c "SELECT * FROM users;"
else
    print_error "Replication mismatch: Master=$MASTER_COUNT  Cache=$CACHE_COUNT"
    echo "Check logs:"
    echo "  tail ${MASTER_PGDATA}/logfile"
    echo "  tail ${CACHE_PGDATA}/logfile"
fi

# ── Done ──────────────────────────────────────────────────────────────────────
print_section "Setup Complete!"
echo ""
echo -e "${GREEN}✓ Master:  localhost:${MASTER_PORT}/testdb${NC}"
echo -e "${GREEN}✓ Cache:   localhost:${CACHE_PORT}/testdb${NC}"
echo ""
echo -e "${BLUE}Connect:${NC}"
echo "  psql -h localhost -p ${MASTER_PORT} -d testdb   # master"
echo "  psql -h localhost -p ${CACHE_PORT}  -d testdb   # cache"
echo ""
echo -e "${BLUE}Source env in future sessions:${NC}"
echo "  source ~/.postgrecache_env"
echo ""
