from typing import Any
from fastapi import APIRouter, Body, status

from app.services.sync_manager import SYNC_MANAGER

router = APIRouter()


@router.get(
    "/status",
    status_code=status.HTTP_200_OK,
    summary="조례·지구단위계획·건축물 신축/멸실 3계층 자동 갱신 상태 및 변동 로그 조회",
)
async def get_sync_status() -> dict[str, Any]:
    return SYNC_MANAGER.get_status()


@router.patch(
    "/policy",
    status_code=status.HTTP_200_OK,
    summary="계층별 자동 갱신 주기(일간/주간/월간/실시간) 및 스케줄러 활성화 설정 변경",
)
async def update_sync_policy(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return SYNC_MANAGER.update_policy(payload)


@router.post(
    "/run",
    status_code=status.HTTP_200_OK,
    summary="지정 계층(all | ordinance | district_plan | building_change) 즉시 동기화 실행",
)
async def run_sync_now(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    target = str(payload.get("target", "all"))
    return SYNC_MANAGER.run_manual_sync(target)


@router.post(
    "/simulate",
    status_code=status.HTTP_200_OK,
    summary="원천 데이터 변동 감지 실증 시뮬레이션 (NEW_BUILD | DEMOLISHED | DISTRICT_PLAN | ORDINANCE | RESET)",
)
async def simulate_sync_event(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    event_type = str(payload.get("event_type", "RESET"))
    return SYNC_MANAGER.simulate_change_event(event_type)
