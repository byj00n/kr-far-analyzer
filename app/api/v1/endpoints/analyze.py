import json
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.analysis import ZoneAnalysisRequest, ZoneAnalysisResponse
from app.services.pure_gis_engine import LIVE_STORE
from app.services.zone_analyzer import ZoneAnalyzerService

router = APIRouter()


@router.post(
    "/zone",
    response_model=ZoneAnalysisResponse,
    status_code=status.HTTP_200_OK,
    summary="지도 전 영역 자유 구역 설정(포함률 ≥ 50% 필지 자동 선별) 및 사업성 산출",
)
async def analyze_zone_polygon(
    payload: ZoneAnalysisRequest,
    db: AsyncSession = Depends(get_db),
) -> ZoneAnalysisResponse:
    service = ZoneAnalyzerService(db)
    try:
        return await service.analyze_zone(payload)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"구역 공간 분석 중 오류가 발생했습니다: {exc}",
        ) from exc


@router.get(
    "/parcels",
    status_code=status.HTTP_200_OK,
    summary="현재 지도 뷰포트(bbox) 내 필지 및 건축물 현황 GeoJSON 실시간 조회",
)
async def get_parcels_geojson(
    bbox: str | None = Query(
        default=None, description="뷰포트 BBOX (minLon,minLat,maxLon,maxLat)"
    ),
    bjdong_prefix: str | None = Query(default=None, description="선택적 법정동 필터"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    parsed_bbox: tuple[float, float, float, float] | None = None
    if bbox:
        try:
            parts = [float(x) for x in bbox.split(",")]
            if len(parts) == 4:
                parsed_bbox = (parts[0], parts[1], parts[2], parts[3])
        except ValueError:
            parsed_bbox = None

    try:
        if parsed_bbox is not None:
            sql = text(
                """
                SELECT
                    c.pnu,
                    c.jibun,
                    c.land_area_m2,
                    ST_Area(c.geom) AS geom_area_5179,
                    ST_AsGeoJSON(ST_Transform(c.geom, 4326)) AS geom_json,
                    b.bld_nm,
                    b.main_purps_cd_nm,
                    b.arch_area_m2,
                    b.tot_area_m2,
                    b.far_calc_area_m2,
                    b.bc_rat,
                    b.vl_rat,
                    b.grnd_flr_cnt,
                    b.ugrnd_flr_cnt,
                    b.use_apr_day
                FROM cadastral_map c
                LEFT JOIN building_register_summary b ON b.pnu = c.pnu
                WHERE ST_Intersects(
                    c.geom,
                    ST_Transform(ST_MakeEnvelope(:minx, :miny, :maxx, :maxy, 4326), 5179)
                )
                LIMIT 1000;
                """
            )
            rows = (
                await db.execute(
                    sql,
                    {
                        "minx": parsed_bbox[0],
                        "miny": parsed_bbox[1],
                        "maxx": parsed_bbox[2],
                        "maxy": parsed_bbox[3],
                    },
                )
            ).mappings().all()
            if rows:
                features = [
                    {
                        "type": "Feature",
                        "geometry": json.loads(r["geom_json"]),
                        "properties": {
                            "pnu": r["pnu"],
                            "jibun": r["jibun"],
                            "bld_nm": r["bld_nm"] or "멸실(나대지)",
                            "main_purps_cd_nm": r["main_purps_cd_nm"] or "나대지",
                            "land_area_m2": float(r["land_area_m2"] or 0),
                            "arch_area_m2": float(r["arch_area_m2"] or 0),
                            "tot_area_m2": float(r["tot_area_m2"] or 0),
                            "far_calc_area_m2": float(r["far_calc_area_m2"] or 0),
                            "bc_rat": float(r["bc_rat"] or 0),
                            "vl_rat": float(r["vl_rat"] or 0),
                            "grnd_flr_cnt": int(r["grnd_flr_cnt"] or 0),
                            "ugrnd_flr_cnt": int(r["ugrnd_flr_cnt"] or 0),
                            "use_apr_day": r["use_apr_day"] or "-",
                            "has_building": r["bld_nm"] is not None
                            or float(r["tot_area_m2"] or 0) > 0,
                            "change_status": "NORMAL",
                            "geom_area_5179": round(float(r["geom_area_5179"] or 0), 2),
                        },
                    }
                    for r in rows
                ]
                return {"type": "FeatureCollection", "features": features}
    except Exception:
        pass

    return LIVE_STORE.to_geojson_collection(bjdong_prefix=bjdong_prefix, bbox=parsed_bbox)
