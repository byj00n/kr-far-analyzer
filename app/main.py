from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import engine, get_db

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """애플리케이션 시작 및 종료 시 DB 커넥션 풀 라이프사이클 관리."""
    yield
    await engine.dispose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description=(
        "한국 내 특정 구역(Polygon) 조례 용적률 가중평균, "
        "개발 가용 연면적(Capacity Gap), 노후도 자동 산출 MVP API"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", include_in_schema=False)
async def serve_dashboard() -> FileResponse:
    """강동구 성내동 사업성 평가 인터랙티브 웹 대시보드 제공."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health", tags=["Health"])
async def health_check(db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    """서버 및 PostGIS 확장 버전 상태 확인."""
    try:
        result = await db.execute(text("SELECT PostGIS_Full_Version();"))
        postgis_version = result.scalar_one_or_none() or "unknown"
        return {"status": "ok", "postgis": postgis_version}
    except Exception as exc:
        return {"status": "degraded", "detail": str(exc)}


app.include_router(api_router, prefix=settings.API_V1_STR)
