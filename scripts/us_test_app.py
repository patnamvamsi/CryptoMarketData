"""Standalone test app: mounts ONLY the US market router (no crypto/zerodha startup)."""
from fastapi import FastAPI
from app.us_market.router import router as us_router

app = FastAPI(title="US market data test")
app.include_router(us_router)
