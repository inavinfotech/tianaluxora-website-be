"""
Admin Analytics API routes — funnel drop-off, traffic, pages, products, acquisition, telemetry, and live feed.
Protected by require_admin dependency.
"""
from fastapi import APIRouter, Depends, Query
from app.middleware.auth import require_admin
from app.services.analytics_service import analytics_service

router = APIRouter(
    prefix="/admin/analytics",
    tags=["admin-analytics"],
    dependencies=[Depends(require_admin)],
)


@router.get("/overview")
async def get_analytics_overview(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_overview(days=days)


@router.get("/funnel")
async def get_analytics_funnel(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_funnel(days=days)


@router.get("/pages")
async def get_analytics_pages(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_pages(days=days)


@router.get("/products")
async def get_analytics_products(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_products(days=days)


@router.get("/acquisition")
async def get_analytics_acquisition(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_acquisition(days=days)


@router.get("/telemetry")
async def get_analytics_telemetry(days: int = Query(30, ge=1, le=365)):
    return await analytics_service.get_telemetry(days=days)


@router.get("/live")
async def get_analytics_live(minutes: int = Query(15, ge=1, le=120)):
    return await analytics_service.get_live(minutes=minutes)
