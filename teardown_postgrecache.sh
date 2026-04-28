#!/bin/bash

# PostgreCache Teardown Script
# Stops running instances and removes all setup files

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
print_skip()     { echo -e "  (not found, skipping)"; }

print_section "PostgreCache Teardown"
echo "This will stop all running instances and delete:"
echo "  ~/postgrecache/     (master + cache installs and data)"
echo "  ~/postgresql-source/ (cloned source)"
echo "  ~/.postgrecache_env  (environment file)"
echo "  ~/postgrecache_*_*.log (build logs)"
echo ""
read -p "Are you sure? (y/N): " confirm
[[ "$confirm" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }

# ── Step 1: Stop running instances ────────────────────────────────────────────
print_section "Step 1: Stopping PostgreSQL Instances"

MASTER_PGDATA="$HOME/postgrecache/master/data"
CACHE_PGDATA="$HOME/postgrecache/cache/data"
MASTER_BIN="$HOME/postgrecache/master/bin/pg_ctl"
CACHE_BIN="$HOME/postgrecache/cache/bin/pg_ctl"

if [ -f "$MASTER_BIN" ] && [ -d "$MASTER_PGDATA" ]; then
    if $MASTER_BIN -D $MASTER_PGDATA status > /dev/null 2>&1; then
        print_progress "Stopping Master (port 5434)..."
        $MASTER_BIN -D $MASTER_PGDATA stop -m fast > /dev/null 2>&1 && \
            print_success "Master stopped" || \
            echo -e "${RED}  Could not stop Master cleanly — will delete data anyway${NC}"
    else
        print_success "Master not running"
    fi
else
    print_success "Master not found"
fi

if [ -f "$CACHE_BIN" ] && [ -d "$CACHE_PGDATA" ]; then
    if $CACHE_BIN -D $CACHE_PGDATA status > /dev/null 2>&1; then
        print_progress "Stopping Cache (port 5435)..."
        $CACHE_BIN -D $CACHE_PGDATA stop -m fast > /dev/null 2>&1 && \
            print_success "Cache stopped" || \
            echo -e "${RED}  Could not stop Cache cleanly — will delete data anyway${NC}"
    else
        print_success "Cache not running"
    fi
else
    print_success "Cache not found"
fi

# Safety net: kill any stray postgres processes on those ports
for PORT in 5434 5435; do
    PID=$(lsof -ti tcp:$PORT 2>/dev/null)
    if [ -n "$PID" ]; then
        print_progress "Killing stray process on port $PORT (PID $PID)..."
        kill -9 $PID 2>/dev/null && print_success "Killed" || true
    fi
done

# ── Step 2: Remove directories ────────────────────────────────────────────────
print_section "Step 2: Removing Directories"

if [ -d "$HOME/postgrecache" ]; then
    print_progress "Removing ~/postgrecache/ ..."
    rm -rf "$HOME/postgrecache"
    print_success "Removed ~/postgrecache/"
else
    print_success "~/postgrecache/ not found"
    print_skip
fi

if [ -d "$HOME/postgresql-source" ]; then
    print_progress "Removing ~/postgresql-source/ (~30MB clone)..."
    rm -rf "$HOME/postgresql-source"
    print_success "Removed ~/postgresql-source/"
else
    print_success "~/postgresql-source/ not found"
    print_skip
fi

# ── Step 3: Remove env file and build logs ────────────────────────────────────
print_section "Step 3: Removing Config & Logs"

if [ -f "$HOME/.postgrecache_env" ]; then
    rm -f "$HOME/.postgrecache_env"
    print_success "Removed ~/.postgrecache_env"
else
    print_success "~/.postgrecache_env not found"
    print_skip
fi

# Build logs land one level above the install dirs
LOG_COUNT=$(ls $HOME/postgrecache_*.log 2>/dev/null | wc -l)
if [ "$LOG_COUNT" -gt 0 ]; then
    rm -f $HOME/postgrecache_*.log
    print_success "Removed $LOG_COUNT build log(s) from ~/"
else
    print_success "No build logs found"
fi

# ── Done ──────────────────────────────────────────────────────────────────────
print_section "Teardown Complete"
echo ""
echo -e "${GREEN}All PostgreCache files removed.${NC}"
echo "You can now run a clean setup with:"
echo "  bash setup_postgrecache.sh"
echo ""
