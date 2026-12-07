"""FastAPI application for Alphapoly."""

from contextlib import asynccontextmanager

from dotenv import load_dotenv

load_dotenv()  # Load .env before any modules that read env vars at import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from loguru import logger

from core.market_poller import market_poller
from core.positions.storage import PositionsFileError
from core.redact import RedactJSONResponses, install_log_redaction
from server import __version__
from server.price_aggregation import price_aggregation
from server.routers import (
    data,
    pipeline,
    portfolio_prices,
    positions,
    position_actions,
    prices,
    wallet,
    trading,
)
from server.security import add_origin_protection


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifecycle - start/stop background services."""
    # Startup
    logger.info("Starting Alphapoly API...")
    await price_aggregation.start()
    await market_poller.start()

    yield

    # Shutdown
    logger.info("Shutting down Alphapoly API...")
    await market_poller.stop()
    await price_aggregation.stop()


app = FastAPI(
    title="Alphapoly API",
    description="API for Polymarket alpha detection pipeline",
    version=__version__,
    lifespan=lifespan,
)

# CORS allow-list + refuse writes from foreign browser origins (see security.py)
add_origin_protection(app)

# Keep the RPC URL's access key out of logs and API responses (see core/redact.py)
install_log_redaction()
app.add_middleware(RedactJSONResponses)


@app.exception_handler(PositionsFileError)
async def positions_file_unreadable(request, exc: PositionsFileError):
    """A corrupt positions.json: say so instead of a bare 500 (nothing was written)."""
    return JSONResponse(status_code=500, content={"detail": str(exc)})


# Include routers
app.include_router(data.router, prefix="/data", tags=["data"])
app.include_router(prices.router, prefix="/prices", tags=["prices"])
app.include_router(pipeline.router, prefix="/pipeline", tags=["pipeline"])
app.include_router(wallet.router, prefix="/wallet", tags=["wallet"])
app.include_router(trading.router, prefix="/trading", tags=["trading"])

# Positions tracking

app.include_router(positions.router, prefix="/positions", tags=["positions"])
app.include_router(position_actions.router, prefix="/positions", tags=["positions"])

# Portfolio real-time updates

app.include_router(portfolio_prices.router, prefix="/portfolios", tags=["portfolios"])


@app.get("/")
async def root():
    """Root endpoint with API info."""
    return {
        "name": "Alphapoly API",
        "version": __version__,
        "docs": "/docs",
        "endpoints": {
            "data": "/data",
            "prices": "/prices",
            "pipeline": "/pipeline",
            "portfolios": "/portfolios",
        },
    }


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "healthy"}
