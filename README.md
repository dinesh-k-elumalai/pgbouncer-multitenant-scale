# PgBouncer Multi-Tenant Scale: 10K Concurrent Connections

Production-ready implementation for scaling PostgreSQL multi-tenant applications to 10,000+ concurrent connections using PgBouncer.

## Overview

This repository contains the complete implementation referenced in the DZone article "Database Connection Pooling at Scale: PgBouncer + Multi-Tenant Postgres (10K Concurrent Connections)". It includes:

- Production-tested PgBouncer configurations
- Multi-tenant schema management
- Monitoring and alerting setup
- Application middleware for connection management
- Load testing framework
- Docker-based development environment

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│  Application Layer (Microservices)                      │
│  10,000+ concurrent connections                          │
└────────────────┬────────────────────────────────────────┘
                 │
                 ▼
┌─────────────────────────────────────────────────────────┐
│  PgBouncer (Transaction Pooling)                         │
│  pool_mode = transaction | pool_size = 25                │
└────────────────┬────────────────────────────────────────┘
                 │
                 ▼ (100 pooled connections)
┌─────────────────────────────────────────────────────────┐
│  PostgreSQL 16 (Multi-Tenant)                            │
│  Schema-per-tenant + Shared tables (RLS)                 │
│  500+ tenants | max_connections = 200                    │
└─────────────────────────────────────────────────────────┘
```

## Quick Start

### Prerequisites

- Docker & Docker Compose
- 4GB+ RAM
- PostgreSQL client tools (psql)

### 1. Clone and Setup

```bash
git clone https://github.com/dinesh-k-elumalai/pgbouncer-multitenant-scale.git
cd pgbouncer-multitenant-scale
```

### 2. Start the Stack

```bash
docker-compose up -d
```

This starts:
- PostgreSQL 16 with multi-tenant configuration
- PgBouncer with optimized settings
- Prometheus for metrics collection
- Grafana with pre-configured dashboards

### 3. Initialize Tenants

```bash
./scripts/init-tenants.sh 100
```

Creates 100 tenant schemas with sample data.

### 4. Run Load Test

```bash
./tests/load-test.sh 10000
```

Simulates 10,000 concurrent connections and measures performance.

## Performance Results

Based on production deployment with 500+ tenants:

| Metric | Before PgBouncer | After PgBouncer | Improvement |
|--------|------------------|-----------------|-------------|
| Max concurrent connections | 2,000 (crash) | 10,000+ | +400% |
| Database memory (connections) | 18 GB | 180 MB | -99% |
| Context switch overhead | 73% CPU | 8% CPU | -89% |
| P95 query latency | 450 ms | 85 ms | -81% |
| Queries per second (peak) | 3,200 QPS | 14,500 QPS | +353% |
| Monthly database cost | $8,400 | $3,200 | -62% |

## Configuration

### PgBouncer Settings

Key configuration for 10K connections:

```ini
[pgbouncer]
pool_mode = transaction
default_pool_size = 25
max_client_conn = 10000
max_db_connections = 100
query_timeout = 120
server_lifetime = 3600
```

See `config/pgbouncer.ini` for complete configuration.

### PostgreSQL Settings

Optimized for high connection count:

```sql
max_connections = 200
shared_buffers = 64GB
effective_cache_size = 192GB
work_mem = 128MB
maintenance_work_mem = 2GB
```

See `config/postgresql.conf` for complete tuning.

## Multi-Tenant Strategies

This implementation supports three strategies:

1. **Schema-per-Tenant** (Primary)
   - Best for: 50-500 tenants
   - Isolation: Excellent
   - Performance: Very Good
   - Implementation: `middleware/schema-per-tenant/`

2. **Shared Schema + RLS** (New Features)
   - Best for: 500-2000 tenants
   - Isolation: Good (requires discipline)
   - Performance: Excellent
   - Implementation: `middleware/shared-rls/`

3. **Hybrid Approach** (Migration Path)
   - Combines both strategies
   - Implementation: `middleware/hybrid/`

## Monitoring

Access Grafana dashboards at `http://localhost:3000`:

- PgBouncer connection pools
- Query performance metrics
- Tenant-specific statistics
- Alert conditions

### Key Metrics to Watch

```sql
-- Check pool status
SHOW POOLS;

-- Monitor waiting clients
SELECT database, cl_waiting FROM pgbouncer.stats;

-- Active connections per tenant
SELECT schema_name, COUNT(*) FROM pg_stat_activity GROUP BY schema_name;
```

## Application Integration

### Node.js Example

```javascript
const { Pool } = require('pg');

const pool = new Pool({
  host: 'pgbouncer',
  port: 6432,
  database: 'production',
  user: 'app_user',
  password: process.env.DB_PASSWORD,
  max: 10, // App-level pool
});

async function queryWithTenant(tenantId, sql, params) {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');
    await client.query(`SET LOCAL search_path TO tenant_${tenantId}, public`);
    const result = await client.query(sql, params);
    await client.query('COMMIT');
    return result;
  } catch (error) {
    await client.query('ROLLBACK');
    throw error;
  } finally {
    client.release();
  }
}
```

See `middleware/` directory for complete examples in:
- Node.js (Express)
- Python (FastAPI)
- Go (net/http)
- Ruby (Rails)

## Load Testing

### Basic Test (1K Connections)

```bash
./tests/load-test.sh 1000
```

### Full Scale Test (10K Connections)

```bash
./tests/load-test.sh 10000 --duration 300 --ramp-up 60
```

### Custom Workload

```bash
./tests/custom-workload.sh --connections 5000 --read-write-ratio 80:20
```

## Troubleshooting

### Connection Pool Exhaustion

**Symptom:** `cl_waiting` count increasing in `SHOW POOLS`

**Solutions:**
1. Increase `default_pool_size` (test incrementally)
2. Optimize slow queries holding connections
3. Reduce `query_timeout` to kill runaway queries

### High Wait Times

**Symptom:** `avg_wait > 100ms` in pool stats

**Solutions:**
1. Check for long-running transactions
2. Verify database isn't saturated (CPU/IO)
3. Consider read replicas for read-heavy workloads

### Transaction Pooling Errors

**Symptom:** Errors about prepared statements or temporary tables

**Solutions:**
1. Refactor queries to avoid session-level features
2. Use dedicated session-mode pool for problematic queries
3. See migration guide: `docs/migration-guide.md`

## Production Deployment

### Security Checklist

- [ ] Use `auth_query` instead of plaintext `userlist.txt`
- [ ] Enable TLS for PgBouncer ↔ PostgreSQL connections
- [ ] Set up connection limits per tenant
- [ ] Configure firewall rules (allow only app servers)
- [ ] Enable audit logging for authentication failures
- [ ] Rotate credentials regularly

### High Availability

For production HA setup:

1. Deploy PgBouncer as sidecar on each app server
2. Use HAProxy/Consul for database endpoint discovery
3. Configure automatic failover detection
4. Set `server_check_delay = 10` for faster failure detection

See `docs/ha-setup.md` for detailed guide.

## Migration Guide

Phased rollout strategy for zero-downtime migration:

**Phase 1 (Week 1):** Deploy PgBouncer alongside direct connections
- Route 10% traffic through PgBouncer
- Use session mode (safest)
- Monitor all metrics

**Phase 2 (Week 2):** Increase traffic to 50%
- Identify queries incompatible with transaction mode
- Begin query refactoring

**Phase 3 (Week 3):** Switch to transaction mode
- Route 90% traffic
- Keep session-mode fallback pool

**Phase 4 (Week 4):** Full cutover
- Remove direct database access
- Monitor for 48 hours

See `docs/migration-guide.md` for complete procedures.

## Common Pitfalls

### ❌ Using Default Settings

Default `pool_size = 20` and `max_db_connections = 100` work for 100 connections, not 10,000.

### ❌ Session Mode for High Concurrency

Session mode defeats the purpose of pooling. Use transaction mode for OLTP workloads.

### ❌ Ignoring `query_timeout`

Without timeouts, a single runaway query can exhaust the pool. Set aggressive timeouts (120s).

### ❌ No Monitoring

You can't optimize what you don't measure. Always monitor pool stats and query performance.

### ❌ Forgetting Application-Level Pooling

PgBouncer doesn't replace application connection pools. Use both for optimal performance.

## Performance Tuning

### Finding Optimal Pool Size

```bash
./tests/optimize-pool-size.sh
```

Tests pool sizes from 10-100 and reports optimal configuration.

### Database-Specific Tuning

For your workload, tune:

1. **Write-Heavy:** Increase `max_wal_size`, tune checkpoint settings
2. **Read-Heavy:** Increase `shared_buffers`, add read replicas
3. **Mixed:** Balance pool allocation between read/write endpoints

## Contributing

Contributions welcome! Please:

1. Test changes with load testing suite
2. Update documentation
3. Add monitoring for new features
4. Follow existing code style

## License

MIT License - see LICENSE file

## Support

- GitHub Issues: Bug reports and features
- Discussions: Architecture questions
- Article: Full context and production insights

## Acknowledgments

Based on production experience running 500+ tenant SaaS platform with 10,000+ concurrent connections. Special thanks to the PostgreSQL and PgBouncer communities.

---

**⚠️ Production Warning:** This configuration handles 10K connections by trading safety for performance. Test thoroughly with your workload before deploying to production. Connection pooling is powerful but not a substitute for good application architecture.
