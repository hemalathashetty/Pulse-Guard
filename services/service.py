import os
import time
import uuid
import random
import asyncio
import httpx
import logging
import psutil
from typing import Optional
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import redis.asyncio as redis
from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("service")

SERVICE_NAME = os.getenv("SERVICE_NAME", "service-a")
DOWNSTREAM_URL = os.getenv("DOWNSTREAM_URL", "")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

app = FastAPI(title=f"PulseGuard Service - {SERVICE_NAME}")
redis_client = redis.from_url(REDIS_URL, decode_responses=True)
http_client = None

# Prometheus Metrics
PROM_REQUEST_TOTAL = Counter(
    "pulseguard_requests_total",
    "Total requests processed",
    ["service", "endpoint", "status"]
)
PROM_LATENCY = Histogram(
    "pulseguard_latency_seconds",
    "Request latency in seconds",
    ["service", "endpoint"],
    buckets=[0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0]
)
PROM_CIRCUIT_STATE = Gauge(
    "pulseguard_circuit_breaker_state",
    "Circuit breaker state (0=closed, 1=half_open, 2=open)",
    ["service"]
)
PROM_THROTTLE_COUNT = Counter(
    "pulseguard_throttle_events_total",
    "Total throttle events",
    ["service"]
)
PROM_BACKPRESSURE_ACTIVE = Gauge(
    "pulseguard_backpressure_active",
    "Backpressure active flag (0=no, 1=yes)",
    ["service"]
)

# In-memory chaos state
class ChaosConfig:
    def __init__(self):
        self.delay: float = 0.0
        self.error_rate: float = 0.0
        self.crash: bool = False
        self.cpu_load: float = 0.0
        self.memory_load: int = 0
        self.packet_loss: float = 0.0
        self.cpu_task: Optional[asyncio.Task] = None
        self.memory_holder = []

chaos = ChaosConfig()

# Token Bucket Lua Script
LUA_TOKEN_BUCKET = """
local key_tokens = KEYS[1]
local key_last_updated = KEYS[2]

local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local consume = tonumber(ARGV[3])
local now = tonumber(ARGV[4])

local current_tokens = tonumber(redis.call('get', key_tokens))
local last_updated = tonumber(redis.call('get', key_last_updated))

if not current_tokens then
    current_tokens = capacity
    last_updated = now
else
    local delta = math.max(0, now - last_updated)
    local tokens_to_add = delta * refill_rate
    current_tokens = math.min(capacity, current_tokens + tokens_to_add)
    last_updated = now
end

if current_tokens >= consume then
    current_tokens = current_tokens - consume
    redis.call('set', key_tokens, current_tokens)
    redis.call('set', key_last_updated, last_updated)
    return 1
else
    redis.call('set', key_tokens, current_tokens)
    redis.call('set', key_last_updated, last_updated)
    return 0
end
"""

async def check_rate_limit(service_name: str) -> bool:
    """Checks the token bucket limits in Redis. Default is 100 RPS capacity/rate if unset."""
    capacity_key = f"limit:capacity:{service_name}"
    rate_key = f"limit:rate:{service_name}"
    
    # Fetch configurations from Redis, fallback to defaults
    capacity = await redis_client.get(capacity_key)
    rate = await redis_client.get(rate_key)
    
    capacity = float(capacity) if capacity else 100.0
    rate = float(rate) if rate else 100.0
    
    token_key = f"limit:tokens:{service_name}"
    updated_key = f"limit:last_updated:{service_name}"
    
    # Execute Lua script
    allowed = await redis_client.eval(LUA_TOKEN_BUCKET, 2, token_key, updated_key, capacity, rate, 1, time.time())
    return allowed == 1

async def log_telemetry(service: str, elapsed: float, status_code: int, path: str, downstream_error: bool = False):
    """Pushes a telemetry record to Redis sorted set for analysis."""
    ts = time.time()
    record = {
        "timestamp": ts,
        "service": service,
        "latency_ms": elapsed * 1000,
        "status_code": status_code,
        "path": path,
        "downstream_error": downstream_error
    }
    
    # Store in Redis sorted set
    import json
    member = f"{ts}:{uuid.uuid4().hex}"
    await redis_client.zadd(f"metrics:raw:{service}", {json.dumps(record): ts})
    # Set a TTL or clean up old metrics in background (keep 60 seconds)
    cutoff = ts - 60
    await redis_client.zremrangebyscore(f"metrics:raw:{service}", 0, cutoff)

async def cpu_spinnner_task(pct: float):
    """Generates continuous CPU load."""
    while True:
        # Spin for active duration, then sleep
        start = time.perf_counter()
        while time.perf_counter() - start < pct * 0.05:
            _ = 2 * 2
        await asyncio.sleep(0.05 * (1 - pct))

@app.on_event("startup")
async def startup_event():
    global http_client
    http_client = httpx.AsyncClient(timeout=2.0, limits=httpx.Limits(max_keepalive_connections=100, max_connections=500))
    # Sync circuit state gauge from Redis in loop
    async def sync_circuit_states():
        while True:
            try:
                state = await redis_client.get(f"circuit_breaker:state:{SERVICE_NAME}")
                if state == "CLOSED":
                    PROM_CIRCUIT_STATE.labels(service=SERVICE_NAME).set(0)
                elif state == "HALF_OPEN":
                    PROM_CIRCUIT_STATE.labels(service=SERVICE_NAME).set(1)
                elif state == "OPEN":
                    PROM_CIRCUIT_STATE.labels(service=SERVICE_NAME).set(2)
                else:
                    PROM_CIRCUIT_STATE.labels(service=SERVICE_NAME).set(0)
            except Exception:
                pass
            await asyncio.sleep(2)
            
    asyncio.create_task(sync_circuit_states())

class ChaosInjectRequest(BaseModel):
    delay: Optional[float] = 0.0
    error_rate: Optional[float] = 0.0
    crash: Optional[bool] = False
    cpu_load: Optional[float] = 0.0
    memory_load: Optional[int] = 0
    packet_loss: Optional[float] = 0.0

@app.post("/chaos/inject")
async def inject_chaos(req: ChaosInjectRequest):
    chaos.delay = req.delay
    chaos.error_rate = req.error_rate
    chaos.crash = req.crash
    chaos.packet_loss = req.packet_loss
    
    # CPU load
    if chaos.cpu_task:
        chaos.cpu_task.cancel()
        chaos.cpu_task = None
    if req.cpu_load > 0:
        chaos.cpu_load = min(1.0, max(0.0, req.cpu_load))
        chaos.cpu_task = asyncio.create_task(cpu_spinnner_task(chaos.cpu_load))
    else:
        chaos.cpu_load = 0.0

    # Memory load
    chaos.memory_holder = []
    if req.memory_load > 0:
        chaos.memory_load = req.memory_load
        # Allocate about memory_load MB
        try:
            # 1MB is ~10**6 bytes
            chaos.memory_holder.append(bytearray(req.memory_load * 1024 * 1024))
        except MemoryError:
            logger.error("Failed to allocate memory load (MemoryError)")
            raise HTTPException(status_code=500, detail="Out of memory simulator")
    else:
        chaos.memory_load = 0
        
    # Also publish event to redis event stream
    event = {
        "event_type": "CHAOS_INJECTED",
        "service": SERVICE_NAME,
        "severity": "WARNING",
        "message": f"Chaos injected: delay={req.delay}s, error={req.error_rate * 100}%, crash={req.crash}, CPU={req.cpu_load * 100}%, RAM={req.memory_load}MB",
        "timestamp": time.time()
    }
    import json
    await redis_client.publish("reliability_events", json.dumps(event))
    
    return {"status": "chaos injected", "config": req.dict()}

@app.post("/chaos/clear")
async def clear_chaos():
    if chaos.cpu_task:
        chaos.cpu_task.cancel()
        chaos.cpu_task = None
    chaos.delay = 0.0
    chaos.error_rate = 0.0
    chaos.crash = False
    chaos.cpu_load = 0.0
    chaos.memory_load = 0
    chaos.packet_loss = 0.0
    chaos.memory_holder = []
    
    event = {
        "event_type": "CHAOS_CLEARED",
        "service": SERVICE_NAME,
        "severity": "INFO",
        "message": "Chaos cleared, normal operations restored",
        "timestamp": time.time()
    }
    import json
    await redis_client.publish("reliability_events", json.dumps(event))
    
    return {"status": "chaos cleared"}

@app.get("/chaos/status")
async def get_chaos_status():
    return {
        "delay": chaos.delay,
        "error_rate": chaos.error_rate,
        "crash": chaos.crash,
        "cpu_load": chaos.cpu_load,
        "memory_load": chaos.memory_load,
        "packet_loss": chaos.packet_loss,
        "system_cpu": psutil.cpu_percent(),
        "system_memory": psutil.virtual_memory().percent
    }

@app.get("/health")
@app.get("/healthz")
async def health_check():
    if chaos.crash:
        raise HTTPException(status_code=500, detail="CRITICAL: Service is in crashed state (chaos)")
    return {"status": "Healthy", "service": SERVICE_NAME}

@app.get("/metrics")
async def metrics_endpoint():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

@app.get("/request")
async def handle_request(request: Request):
    start_time = time.perf_counter()
    
    # 1. Chaos Crash Check
    if chaos.crash:
        PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="500").inc()
        await log_telemetry(SERVICE_NAME, time.perf_counter() - start_time, 500, "/request")
        raise HTTPException(status_code=500, detail="Internal Server Error: Crashed")
        
    # 2. Chaos Packet Loss check
    if chaos.packet_loss > 0 and random.random() < chaos.packet_loss:
        # Simulate network drop by dropping the request (either sleep indefinitely or raise timeout-like error)
        PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="timeout").inc()
        await log_telemetry(SERVICE_NAME, time.perf_counter() - start_time, 504, "/request")
        await asyncio.sleep(5.0) # wait long time to trigger client timeout
        raise HTTPException(status_code=504, detail="Gateway Timeout (Chaos Packet Loss)")

    # 3. Chaos Delay injection
    if chaos.delay > 0:
        await asyncio.sleep(chaos.delay)
        
    # 4. Chaos Error Rate injection
    if chaos.error_rate > 0 and random.random() < chaos.error_rate:
        PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="500").inc()
        await log_telemetry(SERVICE_NAME, time.perf_counter() - start_time, 500, "/request")
        raise HTTPException(status_code=500, detail="Internal Server Error (Chaos Injected)")

    # 5. Token Bucket Rate Limit check
    allowed = await check_rate_limit(SERVICE_NAME)
    if not allowed:
        PROM_THROTTLE_COUNT.labels(service=SERVICE_NAME).inc()
        PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="429").inc()
        elapsed = time.perf_counter() - start_time
        await log_telemetry(SERVICE_NAME, elapsed, 429, "/request")
        return JSONResponse(
            status_code=429,
            content={"error": "Too Many Requests", "service": SERVICE_NAME},
            headers={"Retry-After": "1"}
        )

    # 6. Downstream Call handling
    response_data = {"service": SERVICE_NAME, "status": "OK"}
    downstream_error = False
    
    if DOWNSTREAM_URL:
        # Check downstream circuit breaker state from Redis
        downstream_name = DOWNSTREAM_URL.split("//")[1].split(":")[0] # e.g. service-b
        cb_state = await redis_client.get(f"circuit_breaker:state:{downstream_name}")
        
        # If open, fail-fast
        if cb_state == "OPEN":
            PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="503").inc()
            elapsed = time.perf_counter() - start_time
            await log_telemetry(SERVICE_NAME, elapsed, 503, "/request", downstream_error=False)
            PROM_BACKPRESSURE_ACTIVE.labels(service=SERVICE_NAME).set(1)
            return JSONResponse(
                status_code=503,
                content={"error": f"Service Unavailable: Circuit breaker for {downstream_name} is OPEN", "service": SERVICE_NAME},
                headers={"X-PulseGuard-Backpressure": "true"}
            )
            
        elif cb_state == "HALF_OPEN":
            # Allow only 10% of traffic
            if random.random() > 0.1:
                PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="503").inc()
                elapsed = time.perf_counter() - start_time
                await log_telemetry(SERVICE_NAME, elapsed, 503, "/request", downstream_error=False)
                return JSONResponse(
                    status_code=503,
                    content={"error": f"Service Unavailable: Circuit breaker for {downstream_name} is HALF-OPEN (throttling)", "service": SERVICE_NAME},
                    headers={"X-PulseGuard-Backpressure": "true"}
                )

        # Call downstream
        try:
            res = await http_client.get(f"{DOWNSTREAM_URL}/request")
            
            # Check for backpressure header
            if res.headers.get("X-PulseGuard-Backpressure") == "true":
                PROM_BACKPRESSURE_ACTIVE.labels(service=SERVICE_NAME).set(1)
            else:
                PROM_BACKPRESSURE_ACTIVE.labels(service=SERVICE_NAME).set(0)
                
            if res.status_code >= 500:
                downstream_error = True
                response_data["downstream_error"] = res.json()
            else:
                response_data["downstream"] = res.json()
        except httpx.RequestError as exc:
            downstream_error = True
            logger.error(f"Downstream call to {downstream_name} failed: {exc}")
            response_data["downstream_error"] = {"error": f"Downstream request failed: {str(exc)}"}
            
            # Log failure immediately for downstream service circuit breaker loop
            await log_telemetry(downstream_name, 2.0, 504, "/request", downstream_error=True)
            
        if downstream_error:
            # We fail too or handle gracefully. Let's return 500 to propagate cascading errors,
            # or 503 if we are backing off
            PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="502").inc()
            elapsed = time.perf_counter() - start_time
            await log_telemetry(SERVICE_NAME, elapsed, 502, "/request", downstream_error=True)
            return JSONResponse(
                status_code=502,
                content={"error": f"Bad Gateway from downstream call", "details": response_data, "service": SERVICE_NAME},
                headers={"X-PulseGuard-Backpressure": "true"}
            )
            
    # Success path
    elapsed = time.perf_counter() - start_time
    PROM_REQUEST_TOTAL.labels(service=SERVICE_NAME, endpoint="/request", status="200").inc()
    PROM_LATENCY.labels(service=SERVICE_NAME, endpoint="/request").observe(elapsed)
    await log_telemetry(SERVICE_NAME, elapsed, 200, "/request")
    
    return response_data

@app.on_event("shutdown")
async def shutdown_event():
    global http_client
    if http_client:
        await http_client.aclose()
