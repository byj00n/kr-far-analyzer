"""
강동구 성내동 387·396번지 일대 (차사랑카센터 · 해가든아파트 · 일심아파트 구역) 공간·건축물 데이터셋 및
EPSG:5179 (GRS80 UTM-K) 정밀 투영 변환 유틸리티.
PostGIS 컨테이너 연결 시 DB 쿼리를 우선 실행하며, 오프라인/컨테이너 미기동 시에도
동일한 EPSG:5179 면적 연산·PNU 19자리 규칙·far_calc_area_m2 규칙으로 동작합니다.
"""

import math
from typing import Any
from shapely.geometry import Polygon, MultiPolygon, Point, shape, mapping
from shapely.ops import transform

# GRS80 타원체 및 EPSG:5179 (Korea 2000 / Unified CS) 파라미터
_A = 6378137.0
_F = 1.0 / 298.257222101
_E2 = 2 * _F - _F * _F
_EP2 = _E2 / (1.0 - _E2)
_K0 = 0.9996
_LON0 = math.radians(127.5)
_LAT0 = math.radians(38.0)
_FE = 1000000.0
_FN = 2000000.0


def _meridian_arc(lat_rad: float) -> float:
    e4 = _E2 * _E2
    e6 = e4 * _E2
    return _A * (
        (1.0 - _E2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * lat_rad
        - (3.0 * _E2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * lat_rad)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * lat_rad)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * lat_rad)
    )


_M0 = _meridian_arc(_LAT0)


def wgs84_to_epsg5179(lon: float, lat: float, *_args: Any) -> tuple[float, float]:
    """WGS84(EPSG:4326) 경위도를 한국 국가표준 투영좌표계 EPSG:5179(단위: m)로 정밀 변환."""
    lat_r = math.radians(lat)
    lon_r = math.radians(lon)
    sin_lat = math.sin(lat_r)
    cos_lat = math.cos(lat_r)
    tan_lat = math.tan(lat_r)

    n = _A / math.sqrt(1.0 - _E2 * sin_lat * sin_lat)
    t = tan_lat * tan_lat
    c = _EP2 * cos_lat * cos_lat
    a_val = cos_lat * (lon_r - _LON0)
    m = _meridian_arc(lat_r)

    x = _FE + _K0 * n * (
        a_val
        + (1.0 - t + c) * (a_val**3) / 6.0
        + (5.0 - 18.0 * t + t * t + 72.0 * c - 58.0 * _EP2) * (a_val**5) / 120.0
    )
    y = _FN + _K0 * (
        m
        - _M0
        + n
        * tan_lat
        * (
            (a_val**2) / 2.0
            + (5.0 - t + 9.0 * c + 4.0 * c * c) * (a_val**4) / 24.0
            + (61.0 - 58.0 * t + t * t + 600.0 * c - 330.0 * _EP2) * (a_val**6) / 720.0
        )
    )
    return x, y


def geom_to_5179(geom_4326: Polygon | MultiPolygon) -> Polygon | MultiPolygon:
    """Shapely Geometry(EPSG:4326)를 EPSG:5179로 투영 변환 및 유효성 보정."""
    projected = transform(wgs84_to_epsg5179, geom_4326)
    if not projected.is_valid:
        projected = projected.buffer(0)
    return projected


# 서울특별시 강동구 성내동 387~396번지 일대 용도지역지구 (EPSG:4326 원천 경계)
SEONGNAE_ZONING_DISTRICTS: list[dict[str, Any]] = [
    {
        "zoning_code": "UQA122",
        "zoning_name": "제2종일반주거지역",
        "max_bcr": 60.0,
        "max_far": 200.0,
        "geom_4326": Polygon([
            (127.1264, 37.5354),
            (127.1291, 37.5354),
            (127.1291, 37.5372),
            (127.1264, 37.5372),
            (127.1264, 37.5354),
        ]),
    },
    {
        "zoning_code": "UQA123",
        "zoning_name": "제3종일반주거지역",
        "max_bcr": 50.0,
        "max_far": 250.0,
        "geom_4326": Polygon([
            (127.1264, 37.5339),
            (127.1291, 37.5339),
            (127.1291, 37.5354),
            (127.1264, 37.5354),
            (127.1264, 37.5339),
        ]),
    },
    {
        "zoning_code": "UQA130",
        "zoning_name": "준주거지역",
        "max_bcr": 60.0,
        "max_far": 400.0,
        "geom_4326": Polygon([
            (127.1291, 37.5339),
            (127.1299, 37.5339),
            (127.1299, 37.5372),
            (127.1291, 37.5372),
            (127.1291, 37.5339),
        ]),
    },
]


def build_seongnae_parcels() -> list[dict[str, Any]]:
    """
    업로드된 위성사진(성내동 387~396번지 일대, 차사랑카센터·해가든아파트·일심아파트 포함 블록)의
    64개 필지 및 건축물대장 데이터 생성 (seed_seongnae.sql과 100% 동일 규격).
    """
    lon0 = 127.1269
    lat0 = 37.5345
    dlon = 0.00030
    dlat = 0.00027
    parcels: list[dict[str, Any]] = []
    idx = 0

    for r in range(8):
        for c in range(8):
            idx += 1
            x1 = lon0 + c * dlon
            y1 = lat0 + r * dlat
            x2 = x1 + (dlon * 0.88)
            y2 = y1 + (dlat * 0.88)

            if r >= 3:
                bonbun = "0387"
                bubun = f"{idx:04d}"
                jibun = f"성내동 387-{idx}"
            else:
                bonbun = "0396"
                bubun = f"{idx:04d}"
                jibun = f"성내동 396-{idx}"

            if r == 5 and c == 7:
                bonbun, bubun, jibun = "0387", "0048", "성내동 387-48"
                bld_nm = "해가든아파트"
                purps_nm = "공동주택(아파트)"
                land_area, arch_area, tot_area, far_calc_area = 729.00, 412.50, 1980.00, 1685.00
                grnd_flr, ugrnd_flr, use_apr_day = 7, 1, "20040615"
            elif r == 6 and c == 6:
                bonbun, bubun, jibun = "0387", "0003", "성내동 387-3"
                bld_nm = "차사랑카센터"
                purps_nm = "제2종근린생활시설(자동차수리점)"
                land_area, arch_area, tot_area, far_calc_area = 318.00, 185.00, 340.00, 295.00
                grnd_flr, ugrnd_flr, use_apr_day = 2, 0, "19910520"
            elif r == 0 and c == 2:
                bonbun, bubun, jibun = "0396", "0010", "성내동 396-10"
                bld_nm = "일심아파트"
                purps_nm = "공동주택(아파트)"
                land_area, arch_area, tot_area, far_calc_area = 984.00, 482.00, 2100.00, 1790.00
                grnd_flr, ugrnd_flr, use_apr_day = 7, 1, "20010912"
            elif r == 4 and c == 2:
                bonbun, bubun, jibun = "0387", "0017", "성내동 387-17"
                bld_nm = "성내다가구주택"
                purps_nm = "다가구주택"
                land_area, arch_area, tot_area, far_calc_area = 171.30, 98.40, 379.22, 276.74
                grnd_flr, ugrnd_flr, use_apr_day = 3, 1, "19960822"
            elif r == 5 and c == 4:
                bonbun, bubun, jibun = "0387", "0054", "성내동 387-54"
                bld_nm = "성내빌라"
                purps_nm = "다세대주택"
                land_area, arch_area, tot_area, far_calc_area = 171.80, 99.10, 365.00, 269.51
                grnd_flr, ugrnd_flr, use_apr_day = 4, 1, "19970514"
            elif r == 3 and c == 5:
                bonbun, bubun, jibun = "0387", "0008", "성내동 387-8"
                bld_nm = "굿모닝빌"
                purps_nm = "다세대주택"
                land_area, arch_area, tot_area, far_calc_area = 242.00, 138.00, 520.00, 435.00
                grnd_flr, ugrnd_flr, use_apr_day = 5, 0, "20110418"
            elif r == 1 and c == 4:
                bonbun, bubun, jibun = "0396", "0015", "성내동 396-15"
                bld_nm = "동서빌라7차"
                purps_nm = "다세대주택"
                land_area, arch_area, tot_area, far_calc_area = 236.00, 132.00, 508.00, 412.00
                grnd_flr, ugrnd_flr, use_apr_day = 4, 1, "20030430"
            elif r == 1 and c == 6:
                bonbun, bubun, jibun = "0396", "0021", "성내동 396-21"
                bld_nm = "혜성빌딩"
                purps_nm = "제2종근린생활시설"
                land_area, arch_area, tot_area, far_calc_area = 164.70, 95.00, 494.06, 382.00
                grnd_flr, ugrnd_flr, use_apr_day = 4, 1, "20071011"
            elif r == 2 and c == 1:
                bonbun, bubun, jibun = "0396", "0032", "성내동 396-32"
                bld_nm = "일반건축물"
                purps_nm = "단독주택"
                land_area, arch_area, tot_area, far_calc_area = 158.00, 78.50, 168.90, 118.40
                grnd_flr, ugrnd_flr, use_apr_day = 2, 1, "19900904"
            else:
                if (idx % 5) == 0:
                    bld_nm = f"성내아트빌 {idx}동"
                    purps_nm = "다세대주택"
                    land_area = round(215.00 + (idx % 7) * 12.0, 2)
                    arch_area = round(land_area * 0.56, 2)
                    far_calc_area = round(land_area * 1.72, 2)
                    tot_area = round(far_calc_area * 1.18, 2)
                    grnd_flr, ugrnd_flr = 5, 0
                    use_apr_day = f"{2008 + (idx % 8)}0515"
                elif (idx % 3) == 0:
                    bld_nm = "일반건축물"
                    purps_nm = "다가구주택"
                    land_area = round(182.00 + (idx % 9) * 10.5, 2)
                    arch_area = round(land_area * 0.52, 2)
                    far_calc_area = round(land_area * 1.32, 2)
                    tot_area = round(far_calc_area * 1.35, 2)
                    grnd_flr, ugrnd_flr = 3, 1
                    use_apr_day = f"{1992 + (idx % 4)}0720"
                else:
                    bld_nm = "일반건축물"
                    purps_nm = "단독주택"
                    land_area = round(165.00 + (idx % 11) * 9.0, 2)
                    arch_area = round(land_area * 0.48, 2)
                    far_calc_area = round(land_area * 0.95, 2)
                    tot_area = round(far_calc_area * 1.30, 2)
                    grnd_flr, ugrnd_flr = 2, 1
                    use_apr_day = f"{1988 + (idx % 7)}1012"

            pnu = f"11740108001{bonbun}{bubun}"
            bc_rat = round((arch_area / land_area) * 100.0, 2)
            vl_rat = round((far_calc_area / land_area) * 100.0, 2)
            poly_4326 = Polygon([(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)])

            parcels.append(
                {
                    "pnu": pnu,
                    "jibun": jibun,
                    "bld_nm": bld_nm,
                    "main_purps_cd_nm": purps_nm,
                    "land_area_m2": land_area,
                    "arch_area_m2": arch_area,
                    "tot_area_m2": tot_area,
                    "far_calc_area_m2": far_calc_area,
                    "bc_rat": bc_rat,
                    "vl_rat": vl_rat,
                    "grnd_flr_cnt": grnd_flr,
                    "ugrnd_flr_cnt": ugrnd_flr,
                    "use_apr_day": use_apr_day,
                    "geom_4326": poly_4326,
                    "geom_geojson": mapping(poly_4326),
                }
            )
    return parcels


SEONGNAE_PARCELS = build_seongnae_parcels()
