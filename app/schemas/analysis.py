from typing import Any, Literal
from pydantic import BaseModel, Field


class GeoJSONPolygon(BaseModel):
    """클라이언트 입력 GeoJSON Polygon 또는 MultiPolygon (EPSG:4326)."""

    type: Literal["Polygon", "MultiPolygon"] = Field(
        default="Polygon", description="GeoJSON Geometry Type"
    )
    coordinates: list[Any] = Field(
        ..., description="WGS84(EPSG:4326) 경위도 좌표 배열"
    )


class ExcludedParcelItem(BaseModel):
    """포인터 구역에 일부 걸쳤으나 50% 미만 포함으로 자동 제외된 필지 정보."""

    pnu: str
    jibun: str
    bld_nm: str
    overlap_pct: float = Field(..., description="포인터 구역 내 포함 면적 비율 (%)")


class ZoneAnalysisRequest(BaseModel):
    """특정 구역(Polygon 또는 직접 선택 PNU) 용적률·잔여용량·노후도 분석 요청 스키마."""

    zone_name: str | None = Field(default="사용자 설정 사업구역", description="분석 구역 명칭")
    sido_cd: str = Field(default="11", min_length=2, max_length=2, description="시도 코드 (서울: 11)")
    geometry: GeoJSONPolygon | None = Field(
        default=None, description="마우스 포인터로 그린 구역 경계 (EPSG:4326 GeoJSON)"
    )
    selected_pnu_list: list[str] | None = Field(
        default=None, description="개별 필지 클릭 추가/제척 시 확정된 PNU 목록"
    )
    min_overlap_ratio: float = Field(
        default=0.50,
        ge=0.01,
        le=1.0,
        description="필지 선택 최소 포함 면적 비율 (기본 0.50 = 50% 이상 포함 필지만 선택)",
    )
    aging_threshold_years: int = Field(
        default=30, ge=10, le=50, description="노후 건축물 판정 기준 연수(기본 30년)"
    )


class ZoningBreakdownItem(BaseModel):
    """선택된 필지 집합 내 용도지역별 면적 및 조례 용적률 내역."""

    zoning_code: str
    zoning_name: str
    intersect_area_m2: float = Field(..., description="교차 면적 (m2, EPSG:5179 기준)")
    area_ratio_pct: float = Field(..., description="구역 내 면적 비중 (%)")
    legal_max_bcr_pct: float = Field(..., description="조례 상한 건폐율 (%)")
    legal_max_far_pct: float = Field(..., description="조례 상한 용적률 (%)")


class AgingMetrics(BaseModel):
    """선택된 필지 내 건축물 노후도 분석 지표."""

    threshold_years: int = Field(..., description="노후도 기준 연수 (년)")
    total_building_count: int = Field(..., description="구역 내 전체 건축물 동수")
    aged_building_count: int = Field(..., description="노후 기준 경과 건축물 동수")
    aged_building_count_ratio_pct: float = Field(..., description="노후 건축물 동수 비율 (%)")
    aged_building_floor_area_ratio_pct: float = Field(
        ..., description="노후 건축물 연면적 비율 (%)"
    )


class ZoneAnalysisResponse(BaseModel):
    """필지 기반 구역 분석 결과 응답 스키마."""

    zone_name: str | None
    selection_mode: str = Field(
        default="parcel_overlap_50pct",
        description="필지 선택 방식 (parcel_overlap_50pct | manual_parcel_override)",
    )
    min_overlap_pct: float = Field(default=50.0, description="적용된 최소 필지 포함률 기준 (%)")
    drawn_zone_area_m2: float = Field(default=0.0, description="포인터로 그린 스케치 다각형 면적 (m2)")
    zone_area_m2: float = Field(..., description="최종 선택된 필지 도형 합산 면적 (m2, EPSG:5179 기준)")
    parcel_count: int = Field(..., description="50% 이상 포함되어 최종 선택된 필지 수")
    total_parcel_area_m2: float = Field(..., description="최종 선택된 필지 공부상 대지면적 합계 (m2)")
    total_official_price_eok: float = Field(default=0.0, description="선택 필지 추정 공시지가 합계 (억원)")
    merged_zone_boundary: dict[str, Any] | None = Field(
        default=None, description="선택 필지 집합의 통합 외곽 경계선 GeoJSON"
    )
    selected_pnu_list: list[str] = Field(default_factory=list, description="최종 선택된 필지 PNU 목록")
    parcel_overlap_pct_map: dict[str, float] = Field(
        default_factory=dict, description="선택된 필지별 포인터 구역 포함률 (%)"
    )
    excluded_under_50pct: list[ExcludedParcelItem] = Field(
        default_factory=list, description="50% 미만 포함으로 자동 제외된 경계 필지 목록"
    )
    weighted_legal_bcr_pct: float = Field(..., description="조례 건폐율 가중평균 (%)")
    weighted_legal_far_pct: float = Field(..., description="조례 용적률 가중평균 (%)")
    current_total_far_calc_area_m2: float = Field(
        ..., description="현황 용적률산정용연면적(far_calc_area_m2) 합계 (m2)"
    )
    current_achieved_far_pct: float = Field(..., description="현황 달성 용적률 (%)")
    max_legal_far_area_m2: float = Field(..., description="조례 기준 최대 허용 연면적 (m2)")
    capacity_gap_m2: float = Field(
        ..., description="개발 가용 연면적 (Capacity Gap = 최대 허용 연면적 - 현황 용적률산정용연면적, m2)"
    )
    zoning_breakdown: list[ZoningBreakdownItem] = Field(
        default_factory=list, description="용도지역별 면적 및 용적률 상세"
    )
    aging: AgingMetrics = Field(..., description="건축물 노후도 지표")
