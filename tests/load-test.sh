#!/bin/bash

# Load Test Script for PgBouncer Multi-Tenant Setup
# Tests connection pooling performance with configurable concurrent connections
# Usage: ./load-test.sh [connections] [duration] [ramp-up]

set -e

# Configuration
CONNECTIONS=${1:-1000}
DURATION=${2:-60}
RAMP_UP=${3:-10}
PGHOST=${PGHOST:-localhost}
PGPORT=${PGPORT:-6432}
PGDATABASE=${PGDATABASE:-production}
PGUSER=${PGUSER:-postgres}
RESULTS_DIR="./results/$(date +%Y%m%d_%H%M%S)"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${GREEN}==================================================${NC}"
echo -e "${GREEN}  PgBouncer Load Test - Multi-Tenant Scale${NC}"
echo -e "${GREEN}==================================================${NC}"
echo ""
echo "Configuration:"
echo "  Target: $PGHOST:$PGPORT/$PGDATABASE"
echo "  Connections: $CONNECTIONS"
echo "  Duration: ${DURATION}s"
echo "  Ramp-up: ${RAMP_UP}s"
echo "  Results: $RESULTS_DIR"
echo ""

# Create results directory
mkdir -p "$RESULTS_DIR"

# Function to get current timestamp
timestamp() {
    date +"%Y-%m-%d %H:%M:%S"
}

# Function to get PgBouncer stats
get_pgbouncer_stats() {
    PGPASSWORD=$PGPASSWORD psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d pgbouncer -t -c "SHOW POOLS;" > "$RESULTS_DIR/pgbouncer_pools_$1.txt"
    PGPASSWORD=$PGPASSWORD psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d pgbouncer -t -c "SHOW STATS;" > "$RESULTS_DIR/pgbouncer_stats_$1.txt"
}

# Function to get PostgreSQL stats
get_postgres_stats() {
    PGPASSWORD=$PGPASSWORD psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -t -c "
        SELECT 
            count(*) as total_connections,
            count(*) FILTER (WHERE state = 'active') as active,
            count(*) FILTER (WHERE state = 'idle') as idle,
            count(*) FILTER (WHERE state = 'idle in transaction') as idle_in_transaction,
            count(*) FILTER (WHERE wait_event_type = 'Lock') as waiting_for_lock
        FROM pg_stat_activity
        WHERE pid != pg_backend_pid();
    " > "$RESULTS_DIR/postgres_stats_$1.txt"
}

echo -e "${YELLOW}[$(timestamp)] Pre-test checks...${NC}"

# Check PgBouncer connectivity
if ! PGPASSWORD=$PGPASSWORD psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d pgbouncer -c "SHOW VERSION;" > /dev/null 2>&1; then
    echo -e "${RED}ERROR: Cannot connect to PgBouncer${NC}"
    exit 1
fi

# Check PostgreSQL connectivity
if ! PGPASSWORD=$PGPASSWORD psql -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -c "SELECT 1;" > /dev/null 2>&1; then
    echo -e "${RED}ERROR: Cannot connect to PostgreSQL${NC}"
    exit 1
fi

echo -e "${GREEN}✓ Pre-test checks passed${NC}"
echo ""

# Capture baseline stats
echo -e "${YELLOW}[$(timestamp)] Capturing baseline stats...${NC}"
get_pgbouncer_stats "baseline"
get_postgres_stats "baseline"

# Generate test workload SQL
cat > "$RESULTS_DIR/workload.sql" << 'EOF'
-- Read-heavy workload with multi-tenant queries
\set tenant_id random(1, 500)
\set user_id random(1, 10000)

BEGIN;
SET LOCAL search_path TO tenant_:tenant_id, public;

-- Simulate typical API queries
SELECT id, email, created_at FROM users WHERE id = :user_id LIMIT 1;
SELECT COUNT(*) FROM orders WHERE user_id = :user_id AND created_at > NOW() - INTERVAL '30 days';
SELECT p.name, oi.quantity FROM order_items oi JOIN products p ON oi.product_id = p.id WHERE oi.order_id IN (SELECT id FROM orders WHERE user_id = :user_id LIMIT 10);

COMMIT;
EOF

echo -e "${GREEN}✓ Workload generated${NC}"
echo ""

# Start monitoring in background
echo -e "${YELLOW}[$(timestamp)] Starting monitoring...${NC}"

# Monitor PgBouncer stats every 5 seconds
(
    while true; do
        timestamp_str=$(date +%s)
        get_pgbouncer_stats "during_${timestamp_str}"
        get_postgres_stats "during_${timestamp_str}"
        sleep 5
    done
) &
MONITOR_PID=$!

# Ensure cleanup on exit
cleanup() {
    echo ""
    echo -e "${YELLOW}[$(timestamp)] Cleaning up...${NC}"
    kill $MONITOR_PID 2>/dev/null || true
    
    # Capture final stats
    get_pgbouncer_stats "final"
    get_postgres_stats "final"
    
    # Wait for any remaining connections to close
    sleep 2
    
    echo -e "${GREEN}✓ Cleanup complete${NC}"
}
trap cleanup EXIT

# Run pgbench load test
echo -e "${YELLOW}[$(timestamp)] Starting load test...${NC}"
echo "  Phase 1: Ramp-up ($RAMP_UP seconds)"
echo "  Phase 2: Sustained load ($DURATION seconds)"
echo "  Phase 3: Cool-down (5 seconds)"
echo ""

# Initialize pgbench tables if needed
PGPASSWORD=$PGPASSWORD pgbench -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" -i -s 1 > /dev/null 2>&1 || true

# Run actual load test
PGPASSWORD=$PGPASSWORD pgbench \
    -h "$PGHOST" \
    -p "$PGPORT" \
    -U "$PGUSER" \
    -d "$PGDATABASE" \
    -c "$CONNECTIONS" \
    -j "$(nproc)" \
    -T "$DURATION" \
    -P 5 \
    -f "$RESULTS_DIR/workload.sql" \
    --protocol=prepared \
    --rate=0 \
    2>&1 | tee "$RESULTS_DIR/pgbench_output.txt"

echo ""
echo -e "${GREEN}[$(timestamp)] Load test complete!${NC}"
echo ""

# Parse results
echo -e "${YELLOW}Analyzing results...${NC}"

# Extract key metrics from pgbench output
LATENCY_AVG=$(grep "latency average" "$RESULTS_DIR/pgbench_output.txt" | awk '{print $4}')
LATENCY_STDDEV=$(grep "latency stddev" "$RESULTS_DIR/pgbench_output.txt" | awk '{print $4}')
TPS=$(grep "tps = " "$RESULTS_DIR/pgbench_output.txt" | tail -1 | awk '{print $3}')

# Calculate statistics from PgBouncer stats
python3 << 'PYTHON_SCRIPT' > "$RESULTS_DIR/summary.txt"
import glob
import re
import statistics

# Parse PgBouncer pool stats
pool_files = sorted(glob.glob("$RESULTS_DIR/pgbouncer_pools_during_*.txt"))
waiting_counts = []
active_counts = []

for f in pool_files:
    with open(f) as file:
        for line in file:
            parts = line.split('|')
            if len(parts) >= 8:
                try:
                    waiting = int(parts[5].strip())
                    active = int(parts[6].strip())
                    waiting_counts.append(waiting)
                    active_counts.append(active)
                except:
                    pass

print(f"=== Load Test Summary ===")
print(f"")
print(f"Performance Metrics:")
print(f"  Average Latency: $LATENCY_AVG ms")
print(f"  Latency Std Dev: $LATENCY_STDDEV ms")
print(f"  Transactions/sec: $TPS")
print(f"")
print(f"Connection Pool Metrics:")
if waiting_counts:
    print(f"  Waiting Clients (avg): {statistics.mean(waiting_counts):.1f}")
    print(f"  Waiting Clients (max): {max(waiting_counts)}")
    print(f"  Active Connections (avg): {statistics.mean(active_counts):.1f}")
    print(f"  Active Connections (max): {max(active_counts)}")
print(f"")
print(f"Configuration:")
print(f"  Concurrent Connections: $CONNECTIONS")
print(f"  Test Duration: ${DURATION}s")
print(f"  Ramp-up Time: ${RAMP_UP}s")
PYTHON_SCRIPT

# Display summary
echo ""
echo -e "${GREEN}==================================================${NC}"
cat "$RESULTS_DIR/summary.txt"
echo -e "${GREEN}==================================================${NC}"
echo ""
echo "Detailed results saved to: $RESULTS_DIR"
echo ""

# Performance analysis
if (( $(echo "$LATENCY_AVG < 100" | bc -l) )); then
    echo -e "${GREEN}✓ EXCELLENT: Average latency under 100ms${NC}"
elif (( $(echo "$LATENCY_AVG < 200" | bc -l) )); then
    echo -e "${YELLOW}⚠ GOOD: Average latency under 200ms${NC}"
else
    echo -e "${RED}✗ POOR: Average latency above 200ms - consider optimization${NC}"
fi

# Check for connection waiting
MAX_WAITING=$(grep "cl_waiting" "$RESULTS_DIR"/pgbouncer_pools_during_*.txt | awk -F'|' '{print $6}' | sort -n | tail -1 | tr -d ' ')
if [ -n "$MAX_WAITING" ] && [ "$MAX_WAITING" -gt 100 ]; then
    echo -e "${RED}✗ WARNING: High connection wait count ($MAX_WAITING) - increase pool_size${NC}"
else
    echo -e "${GREEN}✓ Connection pooling performing well${NC}"
fi

echo ""
echo -e "${YELLOW}Next steps:${NC}"
echo "  1. Review detailed metrics in: $RESULTS_DIR"
echo "  2. Check Grafana dashboards for visualizations"
echo "  3. Tune pool_size if wait times are high"
echo "  4. Optimize slow queries identified in logs"
echo ""
