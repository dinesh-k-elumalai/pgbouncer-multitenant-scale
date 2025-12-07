# Migration Guide: Implementing PgBouncer for Multi-Tenant PostgreSQL

This guide walks through the phased deployment of PgBouncer for a production multi-tenant PostgreSQL application, supporting 10,000+ concurrent connections.

## Table of Contents

1. [Pre-Migration Assessment](#pre-migration-assessment)
2. [Phase 1: Preparation (Week 0)](#phase-1-preparation)
3. [Phase 2: Pilot Deployment (Week 1)](#phase-2-pilot-deployment)
4. [Phase 3: Gradual Rollout (Week 2-3)](#phase-3-gradual-rollout)
5. [Phase 4: Full Cutover (Week 4)](#phase-4-full-cutover)
6. [Post-Migration Optimization](#post-migration-optimization)
7. [Rollback Procedures](#rollback-procedures)

## Pre-Migration Assessment

### Current State Analysis

Before starting migration, document your current setup:

```sql
-- Check current connection patterns
SELECT 
    COUNT(*) as total_connections,
    COUNT(*) FILTER (WHERE state = 'active') as active,
    COUNT(*) FILTER (WHERE state = 'idle') as idle,
    MAX(state_change) as last_activity
FROM pg_stat_activity
WHERE pid != pg_backend_pid();

-- Identify long-running queries
SELECT 
    pid,
    usename,
    application_name,
    state,
    query_start,
    state_change,
    LEFT(query, 100) as query_preview
FROM pg_stat_activity
WHERE state = 'active'
  AND query_start < NOW() - INTERVAL '1 minute'
ORDER BY query_start;

-- Check for session-level features
SELECT 
    COUNT(*) FILTER (WHERE query LIKE '%PREPARE%') as prepared_statements,
    COUNT(*) FILTER (WHERE query LIKE '%CREATE TEMP%') as temp_tables,
    COUNT(*) FILTER (WHERE query LIKE '%SET%') as session_settings
FROM pg_stat_activity;
```

### Compatibility Check

**Transaction pooling breaks these features:**

❌ Prepared statements (protocol-level exceptions apply)  
❌ Temporary tables across transactions  
❌ Session-level SET commands (use SET LOCAL instead)  
❌ Advisory locks across transactions  
❌ LISTEN/NOTIFY  
❌ WITH HOLD cursors  

**Audit your application for these patterns:**

```bash
# Search codebase for problematic patterns
grep -r "PREPARE" ./src/
grep -r "CREATE TEMP" ./src/
grep -r "SET SESSION" ./src/
grep -r "pg_advisory" ./src/
grep -r "LISTEN\|NOTIFY" ./src/
```

### Performance Baseline

Establish baseline metrics before migration:

- P50, P95, P99 query latency
- Connection establishment time
- Queries per second (QPS)
- Database CPU and memory usage
- Connection count over time

Save these to compare post-migration.

## Phase 1: Preparation (Week 0)

### 1.1 Infrastructure Setup

**Deploy PgBouncer in shadow mode:**

```bash
# Install PgBouncer
sudo apt-get update
sudo apt-get install pgbouncer

# Or use Docker
docker pull pgbouncer/pgbouncer:latest
```

**Initial configuration (session mode - safest):**

```ini
[databases]
production = host=db.internal port=5432

[pgbouncer]
pool_mode = session  # Start with session mode
default_pool_size = 20
max_client_conn = 1000  # Start small
max_db_connections = 50
listen_addr = *
listen_port = 6432
auth_type = md5
auth_file = /etc/pgbouncer/userlist.txt
```

### 1.2 Application Preparation

**Update connection strings (prepare but don't deploy):**

```javascript
// Before
const dbUrl = 'postgresql://user:pass@db.internal:5432/production';

// After (but don't deploy yet)
const dbUrl = process.env.USE_PGBOUNCER === 'true'
  ? 'postgresql://user:pass@pgbouncer.internal:6432/production'
  : 'postgresql://user:pass@db.internal:5432/production';
```

### 1.3 Monitoring Setup

**Add PgBouncer metrics to monitoring:**

```bash
# Deploy PgBouncer exporter
docker run -d \
  --name pgbouncer-exporter \
  -p 9127:9127 \
  -e PGBOUNCER_EXPORTER_HOST=pgbouncer.internal \
  -e PGBOUNCER_EXPORTER_PORT=6432 \
  prometheuscommunity/pgbouncer-exporter
```

**Create Grafana dashboards for:**
- Connection pool utilization
- Wait times
- Client vs server connections
- Query latency

### 1.4 Test Environment Validation

**Deploy to staging environment:**

```bash
# Start PgBouncer
docker-compose -f docker-compose.staging.yml up -d pgbouncer

# Run integration tests
npm run test:integration -- --use-pgbouncer

# Run load tests
./tests/load-test.sh 1000
```

**Verify all tests pass before proceeding.**

## Phase 2: Pilot Deployment (Week 1)

### 2.1 Deploy PgBouncer to Production

**Deploy alongside existing connections (no routing yet):**

```bash
# Production deployment
kubectl apply -f k8s/pgbouncer-deployment.yaml

# Verify health
kubectl get pods -l app=pgbouncer
kubectl logs -l app=pgbouncer
```

### 2.2 Route 10% of Traffic

**Use feature flag or canary deployment:**

```javascript
// Feature flag approach
const shouldUsePgBouncer = () => {
  // Route 10% of users to PgBouncer
  const userId = getCurrentUserId();
  return userId % 10 === 0;
};

const dbUrl = shouldUsePgBouncer()
  ? config.pgbouncerUrl
  : config.postgresUrl;
```

**Or Kubernetes canary:**

```yaml
apiVersion: v1
kind: Service
metadata:
  name: database-service
spec:
  ports:
  - port: 5432
    targetPort: 6432
  selector:
    app: pgbouncer
---
# 10% weight to PgBouncer
apiVersion: networking.istio.io/v1beta1
kind: VirtualService
metadata:
  name: database-routing
spec:
  http:
  - match:
    - headers:
        x-use-pgbouncer:
          exact: "true"
    route:
    - destination:
        host: pgbouncer-service
      weight: 10
    - destination:
        host: postgres-service
      weight: 90
```

### 2.3 Monitor Closely

**Watch these metrics hourly:**

```sql
-- PgBouncer pool status
SHOW POOLS;
-- Look for: cl_waiting > 0, sv_idle depleted

-- Application errors
-- Check logs for connection errors, query failures

-- Database performance
SELECT * FROM pg_stat_database WHERE datname = 'production';
```

**Alert thresholds:**
- Error rate increase > 1%
- P95 latency increase > 20%
- PgBouncer cl_waiting > 50

### 2.4 Identify Issues

**Common issues at this stage:**

```bash
# Issue: Connection establishment failures
# Fix: Verify auth_file has all users

# Issue: Queries timing out
# Fix: Increase query_timeout in pgbouncer.ini

# Issue: "prepared statement does not exist"
# Fix: Application using prepared statements
#      -> Needs refactoring or session mode for those queries
```

**Document all issues and fixes.**

## Phase 3: Gradual Rollout (Week 2-3)

### 3.1 Increase to 50% Traffic (Week 2, Day 1)

**If Phase 2 succeeded, increase traffic:**

```javascript
const shouldUsePgBouncer = () => {
  const userId = getCurrentUserId();
  return userId % 2 === 0; // 50%
};
```

**Monitor for 48 hours before proceeding.**

### 3.2 Address Application Issues

**Refactor incompatible code:**

```javascript
// ❌ Before: Session-level temp table
await client.query('CREATE TEMP TABLE tmp_data (id INT)');
await client.query('INSERT INTO tmp_data VALUES (1), (2), (3)');
const result = await client.query('SELECT * FROM tmp_data');
await client.query('DROP TABLE tmp_data');

// ✅ After: Transaction-scoped temp table
await client.query('BEGIN');
await client.query('CREATE TEMP TABLE tmp_data (id INT) ON COMMIT DROP');
await client.query('INSERT INTO tmp_data VALUES (1), (2), (3)');
const result = await client.query('SELECT * FROM tmp_data');
await client.query('COMMIT'); // Temp table auto-dropped
```

```javascript
// ❌ Before: Session-level setting
await client.query('SET work_mem = "128MB"');
await client.query('SELECT * FROM large_table ORDER BY id');

// ✅ After: Transaction-scoped setting
await client.query('BEGIN');
await client.query('SET LOCAL work_mem = "128MB"');
await client.query('SELECT * FROM large_table ORDER BY id');
await client.query('COMMIT');
```

### 3.3 Switch to Transaction Mode (Week 2, Day 3)

**CRITICAL: This is the big change**

Update PgBouncer configuration:

```ini
[pgbouncer]
pool_mode = transaction  # Changed from session
# ... other settings unchanged
```

Reload configuration:

```bash
# Graceful reload (no connection drops)
docker exec pgbouncer kill -HUP 1
# Or via admin console
psql -h pgbouncer.internal -p 6432 -U pgbouncer pgbouncer -c "RELOAD"
```

**Monitor aggressively for 24 hours:**
- Error rates
- Connection failures
- Query errors
- Latency spikes

### 3.4 Create Session-Mode Fallback Pool (Week 2, Day 4)

**For queries that can't be refactored:**

```ini
[databases]
production_txn = host=db.internal port=5432 pool_mode=transaction pool_size=25
production_session = host=db.internal port=5432 pool_mode=session pool_size=5 dbname=production_txn
```

Application routing:

```javascript
// Most queries use transaction pool
const dbUrl = 'postgresql://user:pass@pgbouncer:6432/production_txn';

// Legacy reports use session pool
const reportDbUrl = 'postgresql://user:pass@pgbouncer:6432/production_session';
```

### 3.5 Increase to 90% Traffic (Week 3)

**Deploy to majority of users:**

```javascript
const shouldUsePgBouncer = () => {
  const userId = getCurrentUserId();
  return userId % 10 !== 0; // 90% through PgBouncer
};
```

**Continue monitoring all metrics.**

## Phase 4: Full Cutover (Week 4)

### 4.1 Route 100% Traffic

**Update all connection strings:**

```javascript
// Remove conditional logic
const dbUrl = 'postgresql://user:pass@pgbouncer.internal:6432/production';
```

Deploy during low-traffic window:

```bash
# Blue-green deployment
kubectl set image deployment/app-deployment app=app:v2.0-pgbouncer

# Monitor rollout
kubectl rollout status deployment/app-deployment
```

### 4.2 Remove Direct Database Access

**Update firewall rules:**

```bash
# Only allow PgBouncer -> PostgreSQL
# Block app servers -> PostgreSQL

# Example AWS security group
aws ec2 revoke-security-group-ingress \
  --group-id sg-database \
  --source-group sg-app-servers \
  --protocol tcp \
  --port 5432

aws ec2 authorize-security-group-ingress \
  --group-id sg-database \
  --source-group sg-pgbouncer \
  --protocol tcp \
  --port 5432
```

### 4.3 Tune Pool Size

**Now with all traffic, optimize pool_size:**

```bash
# Test different pool sizes
for SIZE in 20 25 30 35 40; do
  ./tests/optimize-pool.sh --pool-size=$SIZE --duration=300
done

# Analyze results
./tests/analyze-pool-optimization.sh
```

Our testing found 25 optimal, but yours may differ.

### 4.4 48-Hour Monitoring Period

**Watch intensely for two days:**

- [ ] Error rates normal
- [ ] Latency within baseline
- [ ] No connection exhaustion
- [ ] Database CPU/memory healthy
- [ ] No user complaints

## Post-Migration Optimization

### Continuous Monitoring

**Set up alerts for:**

```yaml
# Prometheus alert rules
- alert: PgBouncerHighWaitTime
  expr: pgbouncer_stats_avg_wait_time_seconds > 0.1
  for: 5m
  
- alert: PgBouncerPoolExhaustion
  expr: pgbouncer_pools_cl_waiting > 100
  for: 2m
  
- alert: PgBouncerHighServerUtilization
  expr: (pgbouncer_pools_sv_active / pgbouncer_pools_sv_total) > 0.9
  for: 5m
```

### Query Optimization

**Find queries that hold connections too long:**

```sql
-- Queries holding connections > 1 second
SELECT 
    query,
    COUNT(*) as frequency,
    AVG(total_exec_time) as avg_time_ms,
    MAX(total_exec_time) as max_time_ms
FROM pg_stat_statements
WHERE total_exec_time / calls > 1000
GROUP BY query
ORDER BY avg_time_ms DESC
LIMIT 20;
```

### Scale Testing

**Test maximum capacity:**

```bash
# Gradually increase connections
for CONNS in 5000 7500 10000 12500 15000; do
  ./tests/load-test.sh $CONNS 300 60
  sleep 300 # Cool down
done
```

## Rollback Procedures

### Emergency Rollback

**If critical issues arise:**

```bash
# Immediate rollback
# 1. Revert application deployment
kubectl rollout undo deployment/app-deployment

# 2. Re-enable direct database access
aws ec2 authorize-security-group-ingress \
  --group-id sg-database \
  --source-group sg-app-servers \
  --protocol tcp \
  --port 5432

# 3. Update DNS/service mesh to bypass PgBouncer
kubectl delete service database-pgbouncer
kubectl create service database-postgres
```

### Planned Rollback

**If persistent issues discovered:**

1. Reduce traffic back to 50%
2. Investigate root cause
3. Fix issues in staging
4. Retry migration

### Data Safety

**PgBouncer doesn't modify data, so rollback is safe:**
- No data migration needed
- No schema changes
- Just routing changes

## Success Criteria

Migration is successful when:

✅ All traffic routing through PgBouncer  
✅ Error rate within normal baseline  
✅ Latency improved or unchanged  
✅ Database resource usage reduced  
✅ No connection exhaustion events  
✅ Application fully refactored for transaction pooling  
✅ Monitoring and alerting functional  

## Lessons Learned

**From our production migration:**

1. **Start with session mode** - Don't jump to transaction mode immediately
2. **Monitor obsessively** - Automate alerts for anomalies
3. **Test extensively** - Load testing revealed issues staging didn't
4. **Keep escape hatch** - Session-mode fallback pool saved us
5. **Gradual rollout** - 10% → 50% → 90% → 100% caught issues early
6. **Document everything** - Queries that failed, fixes applied, metrics

**Timeline:**
- Planned: 4 weeks
- Actual: 5 weeks (extra week for query refactoring)
- Downtime: 0 seconds
- Critical incidents: 2 (both resolved in < 1 hour)

## Getting Help

If you encounter issues during migration:

1. Check logs: PgBouncer, PostgreSQL, application
2. Review PgBouncer SHOW commands
3. Consult this repo's troubleshooting guide
4. GitHub Issues for this project
5. PostgreSQL and PgBouncer mailing lists

**Remember: Slow and steady wins the race. Better to take 6 weeks with zero downtime than rush and cause an outage.**
