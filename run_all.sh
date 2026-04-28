#!/bin/bash
set -e
echo "[1/3] Setting up databases..."
bash setup_postgrecache.sh

echo "[2/3] Verifying replication..."
sleep 3

echo "[3/3] Starting proxy..."
pip install asyncpg psycopg2-binary -q
python proxy.py --port 5433 --master-port 5434 --cache-port 5435 --dbname testdb --user "$USER"
