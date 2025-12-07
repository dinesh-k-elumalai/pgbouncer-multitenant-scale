// Schema-per-Tenant Middleware for PgBouncer Transaction Pooling
// Handles automatic search_path setting for multi-tenant isolation

const { Pool } = require('pg');

// Connection pool configuration
const pool = new Pool({
  host: process.env.PGHOST || 'localhost',
  port: process.env.PGPORT || 6432,
  database: process.env.PGDATABASE || 'production',
  user: process.env.PGUSER || 'postgres',
  password: process.env.PGPASSWORD,
  
  // Application-level connection pool
  // Keep this SMALL - PgBouncer handles the real pooling
  max: 10,
  min: 2,
  
  // Connection timeouts
  connectionTimeoutMillis: 5000,
  idleTimeoutMillis: 30000,
  
  // Statement timeout (additional safety layer)
  statement_timeout: 60000, // 60 seconds
  
  // Application name for debugging
  application_name: 'nodejs_api',
});

// Graceful shutdown
process.on('SIGTERM', () => {
  pool.end(() => {
    console.log('PostgreSQL pool has ended');
    process.exit(0);
  });
});

/**
 * Execute query with automatic tenant schema isolation
 * 
 * CRITICAL: Uses SET LOCAL to set search_path per transaction
 * This is compatible with PgBouncer's transaction pooling mode
 * 
 * @param {string} tenantId - Tenant identifier
 * @param {string} query - SQL query
 * @param {Array} params - Query parameters
 * @returns {Promise} Query result
 */
async function queryWithTenant(tenantId, query, params = []) {
  const client = await pool.connect();
  const startTime = Date.now();
  
  try {
    // Begin transaction
    await client.query('BEGIN');
    
    // Set search_path for this transaction only
    // SET LOCAL is crucial - it's scoped to current transaction
    // This works with PgBouncer's transaction pooling
    const schemaName = `tenant_${tenantId}`;
    await client.query(`SET LOCAL search_path TO ${schemaName}, public`);
    
    // Execute the actual query
    const result = await client.query(query, params);
    
    // Commit transaction
    await client.query('COMMIT');
    
    const duration = Date.now() - startTime;
    console.log(`Query executed in ${duration}ms for tenant ${tenantId}`);
    
    return result;
    
  } catch (error) {
    // Rollback on error
    await client.query('ROLLBACK');
    
    console.error('Query error:', {
      tenant: tenantId,
      error: error.message,
      query: query.substring(0, 100),
    });
    
    throw error;
    
  } finally {
    // Always release connection back to pool
    client.release();
  }
}

/**
 * Execute multiple queries in a single transaction
 * Useful for atomic operations across multiple tables
 * 
 * @param {string} tenantId - Tenant identifier
 * @param {Function} callback - Async function receiving client
 * @returns {Promise} Callback result
 */
async function transactionWithTenant(tenantId, callback) {
  const client = await pool.connect();
  const startTime = Date.now();
  
  try {
    await client.query('BEGIN');
    
    // Set schema for entire transaction
    const schemaName = `tenant_${tenantId}`;
    await client.query(`SET LOCAL search_path TO ${schemaName}, public`);
    
    // Execute callback with client
    const result = await callback(client);
    
    await client.query('COMMIT');
    
    const duration = Date.now() - startTime;
    console.log(`Transaction completed in ${duration}ms for tenant ${tenantId}`);
    
    return result;
    
  } catch (error) {
    await client.query('ROLLBACK');
    console.error('Transaction error:', error);
    throw error;
    
  } finally {
    client.release();
  }
}

/**
 * Health check for connection pool
 * Monitors pool status and database connectivity
 */
async function healthCheck() {
  const poolStats = {
    total: pool.totalCount,
    idle: pool.idleCount,
    waiting: pool.waitingCount,
  };
  
  try {
    // Test database connectivity
    const result = await pool.query('SELECT 1 as health');
    
    return {
      status: 'healthy',
      pool: poolStats,
      database: 'connected',
      timestamp: new Date().toISOString(),
    };
    
  } catch (error) {
    return {
      status: 'unhealthy',
      pool: poolStats,
      database: 'disconnected',
      error: error.message,
      timestamp: new Date().toISOString(),
    };
  }
}

/**
 * Get PgBouncer pool statistics
 * Requires connecting directly to 'pgbouncer' database
 */
async function getPgBouncerStats() {
  const pgbouncerPool = new Pool({
    host: process.env.PGHOST || 'localhost',
    port: process.env.PGPORT || 6432,
    database: 'pgbouncer',
    user: process.env.PGUSER || 'postgres',
    password: process.env.PGPASSWORD,
  });
  
  try {
    const pools = await pgbouncerPool.query('SHOW POOLS');
    const stats = await pgbouncerPool.query('SHOW STATS');
    const clients = await pgbouncerPool.query('SHOW CLIENTS');
    
    return {
      pools: pools.rows,
      stats: stats.rows,
      clientCount: clients.rows.length,
    };
    
  } catch (error) {
    console.error('Error fetching PgBouncer stats:', error);
    throw error;
    
  } finally {
    await pgbouncerPool.end();
  }
}

// Express.js middleware example
function tenantMiddleware(req, res, next) {
  // Extract tenant from header, subdomain, or JWT
  const tenantId = req.headers['x-tenant-id'] || 
                   req.subdomains[0] || 
                   req.user?.tenantId;
  
  if (!tenantId) {
    return res.status(400).json({ error: 'Tenant ID required' });
  }
  
  // Attach helper methods to request
  req.db = {
    query: (sql, params) => queryWithTenant(tenantId, sql, params),
    transaction: (callback) => transactionWithTenant(tenantId, callback),
    tenantId,
  };
  
  next();
}

// Example API endpoint
async function getUsersHandler(req, res) {
  try {
    const result = await req.db.query(
      'SELECT id, email, created_at FROM users WHERE active = $1',
      [true]
    );
    
    res.json({
      tenant: req.db.tenantId,
      users: result.rows,
      count: result.rowCount,
    });
    
  } catch (error) {
    console.error('Error fetching users:', error);
    res.status(500).json({ error: 'Internal server error' });
  }
}

// Example transaction usage
async function createOrderHandler(req, res) {
  try {
    const { customerId, items } = req.body;
    
    const order = await req.db.transaction(async (client) => {
      // Insert order
      const orderResult = await client.query(
        'INSERT INTO orders (customer_id, status) VALUES ($1, $2) RETURNING id',
        [customerId, 'pending']
      );
      const orderId = orderResult.rows[0].id;
      
      // Insert order items
      for (const item of items) {
        await client.query(
          'INSERT INTO order_items (order_id, product_id, quantity) VALUES ($1, $2, $3)',
          [orderId, item.productId, item.quantity]
        );
      }
      
      // Update inventory (in same transaction)
      for (const item of items) {
        await client.query(
          'UPDATE products SET stock = stock - $1 WHERE id = $2',
          [item.quantity, item.productId]
        );
      }
      
      return { orderId };
    });
    
    res.json({
      success: true,
      tenant: req.db.tenantId,
      order,
    });
    
  } catch (error) {
    console.error('Error creating order:', error);
    res.status(500).json({ error: 'Failed to create order' });
  }
}

module.exports = {
  pool,
  queryWithTenant,
  transactionWithTenant,
  healthCheck,
  getPgBouncerStats,
  tenantMiddleware,
  getUsersHandler,
  createOrderHandler,
};

/* 
USAGE EXAMPLE:

const express = require('express');
const { tenantMiddleware, getUsersHandler, healthCheck } = require('./tenant-pool');

const app = express();

// Apply tenant middleware to all routes
app.use(tenantMiddleware);

// Health check endpoint
app.get('/health', async (req, res) => {
  const health = await healthCheck();
  res.json(health);
});

// API endpoints
app.get('/users', getUsersHandler);
app.post('/orders', createOrderHandler);

app.listen(3000, () => {
  console.log('Server running on port 3000');
});
*/
