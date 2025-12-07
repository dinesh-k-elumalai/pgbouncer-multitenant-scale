"""
Multi-Tenant Database Middleware for FastAPI
Schema-per-tenant isolation with PgBouncer transaction pooling
"""

import os
import asyncio
from typing import Optional, Callable, Any
from contextlib import asynccontextmanager
import asyncpg
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
import logging

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Database connection pool
# Keep small - PgBouncer does the real pooling
db_pool: Optional[asyncpg.Pool] = None


class TenantContext:
    """
    Tenant context holder for request-scoped tenant information
    """
    def __init__(self, tenant_id: str):
        self.tenant_id = tenant_id
        self.schema_name = f"tenant_{tenant_id}"


class DatabasePool:
    """
    Wrapper around asyncpg pool with tenant-aware query execution
    """
    
    def __init__(self):
        self.pool: Optional[asyncpg.Pool] = None
    
    async def initialize(
        self,
        host: str = "localhost",
        port: int = 6432,  # PgBouncer port
        database: str = "production",
        user: str = "postgres",
        password: str = None,
        min_size: int = 2,
        max_size: int = 10,  # Small pool - PgBouncer handles scaling
    ):
        """Initialize connection pool"""
        try:
            self.pool = await asyncpg.create_pool(
                host=host,
                port=port,
                database=database,
                user=user,
                password=password,
                min_size=min_size,
                max_size=max_size,
                command_timeout=60.0,  # 60 second query timeout
                server_settings={
                    'application_name': 'fastapi_api',
                    'jit': 'off',  # Disable JIT for short-lived connections
                },
            )
            logger.info(f"Database pool initialized: {host}:{port}/{database}")
            
        except Exception as e:
            logger.error(f"Failed to initialize database pool: {e}")
            raise
    
    async def close(self):
        """Close connection pool"""
        if self.pool:
            await self.pool.close()
            logger.info("Database pool closed")
    
    @asynccontextmanager
    async def acquire_connection(self):
        """Acquire connection from pool"""
        if not self.pool:
            raise RuntimeError("Database pool not initialized")
        
        async with self.pool.acquire() as connection:
            yield connection
    
    async def execute_with_tenant(
        self,
        tenant_id: str,
        query: str,
        *args,
        timeout: float = 30.0
    ) -> Any:
        """
        Execute query with tenant schema isolation
        
        Uses SET LOCAL to set search_path for current transaction only.
        Compatible with PgBouncer transaction pooling.
        
        Args:
            tenant_id: Tenant identifier
            query: SQL query
            *args: Query parameters
            timeout: Query timeout in seconds
            
        Returns:
            Query result
        """
        schema_name = f"tenant_{tenant_id}"
        
        async with self.acquire_connection() as conn:
            try:
                # Begin transaction
                tr = conn.transaction()
                await tr.start()
                
                # Set search_path for this transaction only
                # SET LOCAL is critical - scoped to transaction
                await conn.execute(
                    f"SET LOCAL search_path TO {schema_name}, public"
                )
                
                # Execute query
                result = await conn.fetch(query, *args, timeout=timeout)
                
                # Commit transaction
                await tr.commit()
                
                return result
                
            except asyncio.TimeoutError:
                await tr.rollback()
                logger.error(f"Query timeout for tenant {tenant_id}")
                raise HTTPException(
                    status_code=504,
                    detail="Query execution timeout"
                )
                
            except Exception as e:
                await tr.rollback()
                logger.error(
                    f"Query error for tenant {tenant_id}: {e}",
                    exc_info=True
                )
                raise
    
    async def execute_in_transaction(
        self,
        tenant_id: str,
        callback: Callable,
    ) -> Any:
        """
        Execute multiple queries in a transaction with tenant isolation
        
        Args:
            tenant_id: Tenant identifier
            callback: Async function receiving connection
            
        Returns:
            Callback result
        """
        schema_name = f"tenant_{tenant_id}"
        
        async with self.acquire_connection() as conn:
            try:
                tr = conn.transaction()
                await tr.start()
                
                # Set search_path for entire transaction
                await conn.execute(
                    f"SET LOCAL search_path TO {schema_name}, public"
                )
                
                # Execute callback
                result = await callback(conn)
                
                await tr.commit()
                
                return result
                
            except Exception as e:
                await tr.rollback()
                logger.error(f"Transaction error for tenant {tenant_id}: {e}")
                raise
    
    async def health_check(self) -> dict:
        """Check database connectivity and pool status"""
        if not self.pool:
            return {
                "status": "unhealthy",
                "error": "Pool not initialized"
            }
        
        try:
            async with self.acquire_connection() as conn:
                result = await conn.fetchval("SELECT 1")
                
            return {
                "status": "healthy",
                "pool_size": self.pool.get_size(),
                "pool_free": self.pool.get_idle_size(),
                "database_check": result == 1,
            }
            
        except Exception as e:
            return {
                "status": "unhealthy",
                "error": str(e)
            }


# Global database pool instance
db = DatabasePool()


async def get_tenant_context(request: Request) -> TenantContext:
    """
    Extract tenant from request and create context
    
    Tenant can be identified via:
    - Header: X-Tenant-ID
    - Subdomain: {tenant}.api.example.com
    - JWT claim: tenant_id
    """
    # Try header first
    tenant_id = request.headers.get("X-Tenant-ID")
    
    # Try subdomain
    if not tenant_id:
        host = request.headers.get("host", "")
        parts = host.split(".")
        if len(parts) > 2:
            tenant_id = parts[0]
    
    # Try JWT (requires authentication middleware)
    # if not tenant_id and hasattr(request.state, "user"):
    #     tenant_id = request.state.user.get("tenant_id")
    
    if not tenant_id:
        raise HTTPException(
            status_code=400,
            detail="Tenant ID required (X-Tenant-ID header)"
        )
    
    # Validate tenant_id format (alphanumeric only)
    if not tenant_id.isalnum():
        raise HTTPException(
            status_code=400,
            detail="Invalid tenant ID format"
        )
    
    return TenantContext(tenant_id=tenant_id)


# FastAPI application setup
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager"""
    # Startup
    await db.initialize(
        host=os.getenv("PGHOST", "localhost"),
        port=int(os.getenv("PGPORT", 6432)),
        database=os.getenv("PGDATABASE", "production"),
        user=os.getenv("PGUSER", "postgres"),
        password=os.getenv("PGPASSWORD"),
    )
    
    yield
    
    # Shutdown
    await db.close()


app = FastAPI(
    title="Multi-Tenant API",
    description="FastAPI with PgBouncer connection pooling",
    lifespan=lifespan,
)


# Health check endpoint
@app.get("/health")
async def health_check():
    """Health check endpoint"""
    db_health = await db.health_check()
    
    return {
        "status": "healthy" if db_health["status"] == "healthy" else "unhealthy",
        "database": db_health,
    }


# Example: Get users for tenant
@app.get("/users")
async def get_users(
    tenant: TenantContext = Depends(get_tenant_context),
    active: bool = True,
):
    """Get users for current tenant"""
    try:
        users = await db.execute_with_tenant(
            tenant.tenant_id,
            "SELECT id, email, created_at FROM users WHERE active = $1 ORDER BY created_at DESC",
            active,
        )
        
        return {
            "tenant_id": tenant.tenant_id,
            "users": [dict(user) for user in users],
            "count": len(users),
        }
        
    except Exception as e:
        logger.error(f"Error fetching users: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# Example: Create order (multi-query transaction)
@app.post("/orders")
async def create_order(
    order_data: dict,
    tenant: TenantContext = Depends(get_tenant_context),
):
    """Create order with items in a transaction"""
    try:
        async def create_order_transaction(conn):
            # Insert order
            order_id = await conn.fetchval(
                """
                INSERT INTO orders (customer_id, status, created_at)
                VALUES ($1, $2, NOW())
                RETURNING id
                """,
                order_data["customer_id"],
                "pending",
            )
            
            # Insert order items
            for item in order_data["items"]:
                await conn.execute(
                    """
                    INSERT INTO order_items (order_id, product_id, quantity, price)
                    VALUES ($1, $2, $3, $4)
                    """,
                    order_id,
                    item["product_id"],
                    item["quantity"],
                    item["price"],
                )
            
            # Update inventory
            for item in order_data["items"]:
                rows_updated = await conn.fetchval(
                    """
                    UPDATE products
                    SET stock = stock - $1
                    WHERE id = $2 AND stock >= $1
                    RETURNING id
                    """,
                    item["quantity"],
                    item["product_id"],
                )
                
                if not rows_updated:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Insufficient stock for product {item['product_id']}"
                    )
            
            return {"order_id": order_id}
        
        result = await db.execute_in_transaction(
            tenant.tenant_id,
            create_order_transaction,
        )
        
        return {
            "success": True,
            "tenant_id": tenant.tenant_id,
            **result,
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating order: {e}")
        raise HTTPException(status_code=500, detail="Failed to create order")


# Example: Analytics query with custom timeout
@app.get("/analytics/sales")
async def get_sales_analytics(
    tenant: TenantContext = Depends(get_tenant_context),
    days: int = 30,
):
    """Get sales analytics with longer timeout"""
    try:
        results = await db.execute_with_tenant(
            tenant.tenant_id,
            """
            SELECT 
                DATE(created_at) as date,
                COUNT(*) as order_count,
                SUM(total_amount) as total_sales
            FROM orders
            WHERE created_at > NOW() - INTERVAL '$1 days'
            GROUP BY DATE(created_at)
            ORDER BY date DESC
            """,
            days,
            timeout=120.0,  # 2 minutes for analytics
        )
        
        return {
            "tenant_id": tenant.tenant_id,
            "period_days": days,
            "analytics": [dict(row) for row in results],
        }
        
    except Exception as e:
        logger.error(f"Error fetching analytics: {e}")
        raise HTTPException(status_code=500, detail="Analytics query failed")


# Error handlers
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Handle HTTP exceptions"""
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail,
            "path": str(request.url),
        },
    )


if __name__ == "__main__":
    import uvicorn
    
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        log_level="info",
    )
