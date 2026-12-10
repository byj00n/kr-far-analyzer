import json
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.analysis import (
    AgingMetrics,
    ExcludedParcelItem,
    ZoneAnalysisRequest,
    ZoneAnalysisResponse,
    ZoningBreakdownItem,
)
from app.services.pure_gis_engine import analyze_zone_pure_5179


class ZoneAnalyzerService:
    """
    PostGIS 및 순수 Python(EPSG:5179) 하이브리드 구역 공간 분석 서비스.
    마우스 포인터로 그린 다각형 자체가 아니라, 다각형 내부에 50% 이상 포함된 필지만 선별하여
    확정 사업구역 및 조례 용적률 가중평균·Capacity Gap·노후도를 산출합니다.
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def analyze_zone(self, payload: ZoneAnalysisRequest) -> ZoneAnalysisResponse:
        try:
            if payload.selected_pnu_list is None and payload.geometry is not None:
                res = await self._analyze_via_postgis(payload)
                if res is not None:
                    return res
        except Exception:
            pass

        raw = analyze_zone_pure_5179(
            zone_name=payload.zone_name,
            geometry_dict=payload.geometry.model_dump() if payload.geometry else None,
            selected_pnu_override=payload.selected_pnu_list,
            min_overlap_ratio=payload.min_overlap_ratio,
            aging_threshold_years=payload.aging_threshold_years,
        )
        return ZoneAnalysisResponse.model_validate(raw)

    async def _analyze_via_postgis(
        self, payload: ZoneAnalysisRequest
    ) -> ZoneAnalysisResponse | None:
        if payload.geometry is None:
            return None

        geojson_str = json.dumps(payload.geometry.model_dump())
        min_ratio = payload.min_overlap_ratio

        # 1. 포인터 다각형과 필지의 EPSG:5179 교차 비율(overlap_ratio) 계산 및 50% 기준 분류
        candidate_sql = text(
            """
            WITH drawn_zone AS (
                SELECT ST_MakeValid(
                    ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(:geojson), 4326), 5179)
                ) AS geom
            ),
            drawn_meta AS (
                SELECT ST_Area(geom) AS drawn_area_m2 FROM drawn_zone
            ),
            candidates AS (
                SELECT
                    c.pnu,
                    COALESCE(c.jibun, '') AS jibun,
                    COALESCE(b.bld_nm, '일반건축물') AS bld_nm,
                    COALESCE(NULLIF(c.land_area_m2, 0), ST_Area(c.geom)) AS parcel_area_m2,
                    ST_Area(c.geom) AS geom_area_m2,
                    ST_Area(ST_Intersection(c.geom, d.geom)) / NULLIF(ST_Area(c.geom), 0) AS overlap_ratio
                FROM cadastral_map c
                JOIN drawn_zone d
                  ON ST_Intersects(c.geom, d.geom)
                LEFT JOIN building_register_summary b
                  ON b.pnu = c.pnu
            )
            SELECT
                dm.drawn_area_m2,
                cd.pnu,
                cd.jibun,
                cd.bld_nm,
                cd.parcel_area_m2,
                cd.geom_area_m2,
                cd.overlap_ratio
            FROM drawn_meta dm
            LEFT JOIN candidates cd ON TRUE
            ORDER BY cd.overlap_ratio DESC NULLS LAST;
            """
        )

        cand_rows = (
            await self.db.execute(candidate_sql, {"geojson": geojson_str})
        ).mappings().all()

        if not cand_rows or cand_rows[0]["pnu"] is None:
            return None

        drawn_area_m2 = float(cand_rows[0]["drawn_area_m2"] or 0.0)
        selected_pnu_list: list[str] = []
        overlap_map: dict[str, float] = {}
        excluded_list: list[ExcludedParcelItem] = []

        for r in cand_rows:
            pnu = r["pnu"]
            if not pnu:
                continue
            ratio = float(r["overlap_ratio"] or 0.0)
            pct = round(ratio * 100.0, 2)
            if ratio >= min_ratio:
                selected_pnu_list.append(pnu)
                overlap_map[pnu] = pct
            elif ratio > 0.005:
                excluded_list.append(
                    ExcludedParcelItem(
                        pnu=pnu,
                        jibun=r["jibun"],
                        bld_nm=r["bld_nm"],
                        overlap_pct=pct,
                    )
                )

        if not selected_pnu_list:
            return ZoneAnalysisResponse(
                zone_name=payload.zone_name,
                selection_mode=f"parcel_overlap_{int(min_ratio * 100)}pct",
                min_overlap_pct=round(min_ratio * 100.0, 1),
                drawn_zone_area_m2=round(drawn_area_m2, 2),
                zone_area_m2=0.0,
                parcel_count=0,
                total_parcel_area_m2=0.0,
                selected_pnu_list=[],
                parcel_overlap_pct_map={},
                excluded_under_50pct=excluded_list,
                weighted_legal_bcr_pct=0.0,
                weighted_legal_far_pct=0.0,
                current_total_far_calc_area_m2=0.0,
                current_achieved_far_pct=0.0,
                max_legal_far_area_m2=0.0,
                capacity_gap_m2=0.0,
                zoning_breakdown=[],
                aging=AgingMetrics(
                    threshold_years=payload.aging_threshold_years,
                    total_building_count=0,
                    aged_building_count=0,
                    aged_building_count_ratio_pct=0.0,
                    aged_building_floor_area_ratio_pct=0.0,
                ),
            )

        # 2. 선택된 필지들의 합집합(ST_Union) 기준 용도지역 교차 면적 가중평균 산출
        zoning_sql = text(
            """
            WITH selected_union AS (
                SELECT
                    ST_Union(c.geom) AS geom,
                    SUM(ST_Area(c.geom)) AS geom_area_m2
                FROM cadastral_map c
                WHERE c.pnu = ANY(:pnu_list)
            ),
            intersected_zoning AS (
                SELECT
                    z.zoning_code,
                    z.zoning_name,
                    COALESCE(f.max_bcr, 0) AS max_bcr,
                    COALESCE(f.max_far, 0) AS max_far,
                    SUM(ST_Area(ST_Intersection(su.geom, z.geom))) AS intersect_area_m2
                FROM selected_union su
                JOIN zoning_district z
                  ON ST_Intersects(su.geom, z.geom)
                LEFT JOIN far_limit_standard f
                  ON f.sido_cd = :sido_cd AND f.zoning_code = z.zoning_code
                GROUP BY z.zoning_code, z.zoning_name, f.max_bcr, f.max_far
            )
            SELECT
                su.geom_area_m2,
                iz.zoning_code,
                iz.zoning_name,
                iz.max_bcr,
                iz.max_far,
                iz.intersect_area_m2
            FROM selected_union su
            LEFT JOIN intersected_zoning iz ON TRUE
            ORDER BY iz.intersect_area_m2 DESC NULLS LAST;
            """
        )

        zoning_rows = (
            await self.db.execute(
                zoning_sql, {"pnu_list": selected_pnu_list, "sido_cd": payload.sido_cd}
            )
        ).mappings().all()

        if not zoning_rows or zoning_rows[0]["zoning_code"] is None:
            return None

        zone_area_m2 = float(zoning_rows[0]["geom_area_m2"] or 0.0)
        total_zoning_area = sum(
            float(r["intersect_area_m2"] or 0.0) for r in zoning_rows if r["zoning_code"]
        )

        breakdown: list[ZoningBreakdownItem] = []
        weighted_bcr = 0.0
        weighted_far = 0.0
        if total_zoning_area > 0:
            for r in zoning_rows:
                if not r["zoning_code"]:
                    continue
                area_i = float(r["intersect_area_m2"] or 0.0)
                bcr_i = float(r["max_bcr"] or 0.0)
                far_i = float(r["max_far"] or 0.0)
                ratio_pct = round((area_i / total_zoning_area) * 100.0, 2)
                weighted_bcr += (area_i * bcr_i) / total_zoning_area
                weighted_far += (area_i * far_i) / total_zoning_area
                breakdown.append(
                    ZoningBreakdownItem(
                        zoning_code=r["zoning_code"],
                        zoning_name=r["zoning_name"],
                        intersect_area_m2=round(area_i, 2),
                        area_ratio_pct=ratio_pct,
                        legal_max_bcr_pct=bcr_i,
                        legal_max_far_pct=far_i,
                    )
                )

        # 3. 선택된 필지들의 대지면적·건축물 연면적·노후도 집계
        agg_sql = text(
            """
            WITH selected_parcels AS (
                SELECT
                    c.pnu,
                    COALESCE(NULLIF(c.land_area_m2, 0), ST_Area(c.geom)) AS parcel_area_m2
                FROM cadastral_map c
                WHERE c.pnu = ANY(:pnu_list)
            ),
            parcel_summary AS (
                SELECT
                    COUNT(*) AS parcel_count,
                    COALESCE(SUM(parcel_area_m2), 0) AS total_parcel_area_m2
                FROM selected_parcels
            ),
            building_summary AS (
                SELECT
                    COUNT(b.mgm_bldrgst_pk) AS total_bld_cnt,
                    COALESCE(SUM(b.far_calc_area_m2), 0) AS sum_far_calc_area_m2,
                    COALESCE(SUM(b.tot_area_m2), 0) AS sum_tot_area_m2,
                    COUNT(b.mgm_bldrgst_pk) FILTER (
                        WHERE b.use_apr_day ~ '^[0-9]{8}$'
                          AND TO_DATE(b.use_apr_day, 'YYYYMMDD') <= (CURRENT_DATE - make_interval(years => :aging_years))
                    ) AS aged_bld_cnt,
                    COALESCE(SUM(b.tot_area_m2) FILTER (
                        WHERE b.use_apr_day ~ '^[0-9]{8}$'
                          AND TO_DATE(b.use_apr_day, 'YYYYMMDD') <= (CURRENT_DATE - make_interval(years => :aging_years))
                    ), 0) AS aged_tot_area_m2
                FROM selected_parcels sp
                LEFT JOIN building_register_summary b
                  ON b.pnu = sp.pnu
            )
            SELECT
                ps.parcel_count,
                ps.total_parcel_area_m2,
                bs.total_bld_cnt,
                bs.sum_far_calc_area_m2,
                bs.sum_tot_area_m2,
                bs.aged_bld_cnt,
                bs.aged_tot_area_m2
            FROM parcel_summary ps
            CROSS JOIN building_summary bs;
            """
        )

        agg = (
            await self.db.execute(
                agg_sql,
                {
                    "pnu_list": selected_pnu_list,
                    "aging_years": payload.aging_threshold_years,
                },
            )
        ).mappings().first()

        parcel_count = int(agg["parcel_count"] or 0) if agg else 0
        total_parcel_area_m2 = float(agg["total_parcel_area_m2"] or 0.0) if agg else 0.0
        current_far_calc_area_m2 = float(agg["sum_far_calc_area_m2"] or 0.0) if agg else 0.0
        current_achieved_far_pct = (
            round((current_far_calc_area_m2 / total_parcel_area_m2) * 100.0, 2)
            if total_parcel_area_m2 > 0
            else 0.0
        )
        max_legal_far_area_m2 = round(total_parcel_area_m2 * (weighted_far / 100.0), 2)
        capacity_gap_m2 = round(max_legal_far_area_m2 - current_far_calc_area_m2, 2)

        total_bld_cnt = int(agg["total_bld_cnt"] or 0) if agg else 0
        aged_bld_cnt = int(agg["aged_bld_cnt"] or 0) if agg else 0
        sum_tot_area_m2 = float(agg["sum_tot_area_m2"] or 0.0) if agg else 0.0
        aged_tot_area_m2 = float(agg["aged_tot_area_m2"] or 0.0) if agg else 0.0

        aged_cnt_ratio = (
            round((aged_bld_cnt / total_bld_cnt) * 100.0, 2) if total_bld_cnt > 0 else 0.0
        )
        aged_area_ratio = (
            round((aged_tot_area_m2 / sum_tot_area_m2) * 100.0, 2)
            if sum_tot_area_m2 > 0
            else 0.0
        )

        return ZoneAnalysisResponse(
            zone_name=payload.zone_name,
            selection_mode=f"parcel_overlap_{int(min_ratio * 100)}pct",
            min_overlap_pct=round(min_ratio * 100.0, 1),
            drawn_zone_area_m2=round(drawn_area_m2, 2),
            zone_area_m2=round(zone_area_m2, 2),
            parcel_count=parcel_count,
            total_parcel_area_m2=round(total_parcel_area_m2, 2),
            selected_pnu_list=selected_pnu_list,
            parcel_overlap_pct_map=overlap_map,
            excluded_under_50pct=excluded_list,
            weighted_legal_bcr_pct=round(weighted_bcr, 2),
            weighted_legal_far_pct=round(weighted_far, 2),
            current_total_far_calc_area_m2=round(current_far_calc_area_m2, 2),
            current_achieved_far_pct=current_achieved_far_pct,
            max_legal_far_area_m2=max_legal_far_area_m2,
            capacity_gap_m2=capacity_gap_m2,
            zoning_breakdown=breakdown,
            aging=AgingMetrics(
                threshold_years=payload.aging_threshold_years,
                total_building_count=total_bld_cnt,
                aged_building_count=aged_bld_cnt,
                aged_building_count_ratio_pct=aged_cnt_ratio,
                aged_building_floor_area_ratio_pct=aged_area_ratio,
            ),
        )
