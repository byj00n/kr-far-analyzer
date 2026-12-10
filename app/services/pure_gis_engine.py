"""
순수 Python 기반 EPSG:5179 (GRS80 UTM-K) 정밀 공간 연산 엔진 — 100% 실제 연속지적도 전용.

핵심 아키텍처 (가짜 격자 완전 폐기):
1. OSM 도로 기반 임의 사각형 필지 생성 및 해시 기반 가짜 속성 생성을 완전히 제거했습니다.
2. 오직 국토교통부 브이월드 실제 연속지적도(LP_PA_CBND_BUBUN) · 용도지역(LT_C_UQ111) · 지구단위계획(LT_C_UPISUQ161)
   · 국가중점데이터(토지특성·토지소유 공유인수·건축물연령) · 건축HUB 표제부 또는
   사용자가 직접 넣은 공식 연속지적도 SHP/GeoJSON 파일의 실제 비정형 필지 폴리곤만 그대로 사용합니다.
3. 실제 비정형 필지(L자형, 사다리꼴, 자루형, 빌라 단지 사이 실제 '도' 도로 필지, 아파트 단일 필지)에 대해
   EPSG:5179 투영 좌표계 기준 면적 및 포인터 영역 ≥50% 중첩 선별을 오차 없이 수행합니다.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import math
import threading
from typing import Any

from app.services.real_cadastral_provider import REAL_PROVIDER

# =============================================================================
# 1. GRS80 / EPSG:5179 정밀 좌표 투영 및 일반 비정형 다각형(오목·볼록) 면적·중첩 연산
# =============================================================================
_A = 6378137.0
_F = 1.0 / 298.257222101
_E2 = 2.0 * _F - _F * _F
_EP2 = _E2 / (1.0 - _E2)
_K0 = 0.9996
_LON0 = math.radians(127.5)
_LAT0 = math.radians(38.0)
_FE = 1000000.0
_FN = 2000000.0
_PYEONG_FACTOR = 0.3025
DATA_REFERENCE_DATE = datetime.now().strftime("%Y.%m.%d")

APT_KEYWORDS: tuple[str, ...] = (
    "아파트",
    "그레이스힐",
    "푸르지오",
    "래미안",
    "자이",
    "아이파크",
    "힐스테이트",
    "롯데캐슬",
    "더샵",
    "e편한세상",
    "리센츠",
    "엘스",
    "트리지움",
    "파크리오",
    "아크로",
    "타워팰리스",
    "마드레빌",
    "센트럴파크",
    "위브",
    "스위첸",
    "데시앙",
    "호반써밋",
    "포레나",
    "센트레빌",
    "주공",
)

# 기본 데모 폴리곤 (실데이터 연결 후 성내3동 또는 서초동 등에서 영역 분석 테스트 시 사용)
DEFAULT_SEONGNAE_POLYGON_4326: dict[str, Any] = {
    "type": "Polygon",
    "coordinates": [[
        [127.13548, 37.53414],
        [127.13626, 37.53391],
        [127.13677, 37.53309],
        [127.13738, 37.53290],
        [127.13808, 37.53269],
        [127.13785, 37.53209],
        [127.13769, 37.53166],
        [127.13742, 37.53095],
        [127.13715, 37.53052],
        [127.13642, 37.53052],
        [127.13603, 37.53128],
        [127.13531, 37.53145],
        [127.13465, 37.53161],
        [127.13481, 37.53274],
        [127.13521, 37.53356],
        [127.13548, 37.53414],
    ]],
}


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


def wgs84_to_5179(lon: float, lat: float) -> tuple[float, float]:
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
    return (x, y)


def _clean_ring(ring: list[Any]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for p in ring:
        pt = (float(p[0]), float(p[1]))
        if not pts or abs(pt[0] - pts[-1][0]) > 1e-11 or abs(pt[1] - pts[-1][1]) > 1e-11:
            pts.append(pt)
    if (
        len(pts) >= 2
        and abs(pts[0][0] - pts[-1][0]) < 1e-11
        and abs(pts[0][1] - pts[-1][1]) < 1e-11
    ):
        pts = pts[:-1]
    return pts


def project_ring_5179(ring_4326: list[Any]) -> list[tuple[float, float]]:
    return [wgs84_to_5179(lon, lat) for lon, lat in _clean_ring(ring_4326)]


def signed_area(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def polygon_area(pts: list[tuple[float, float]]) -> float:
    return abs(signed_area(pts))


def ensure_ccw(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return list(reversed(pts)) if signed_area(pts) < 0 else list(pts)


def is_convex_polygon(pts_ccw: list[tuple[float, float]], eps: float = -1e-5) -> bool:
    n = len(pts_ccw)
    if n < 3:
        return False
    if n == 3:
        return True
    for i in range(n):
        p0 = pts_ccw[(i - 1) % n]
        p1 = pts_ccw[i]
        p2 = pts_ccw[(i + 1) % n]
        cross = (p1[0] - p0[0]) * (p2[1] - p1[1]) - (p1[1] - p0[1]) * (p2[0] - p1[0])
        if cross < eps:
            return False
    return True


def ear_clip_triangulate(poly: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """실제 비정형·오목(L자·자루형·곡선 도로변) 필지를 볼록 삼각형으로 정확히 분할합니다."""
    pts: list[tuple[float, float]] = []
    for p in poly:
        if not pts or math.hypot(p[0] - pts[-1][0], p[1] - pts[-1][1]) > 1e-3:
            pts.append(p)
    if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-3:
        pts.pop()
    if len(pts) < 3:
        return []
    pts = ensure_ccw(pts)
    if len(pts) == 3:
        return [pts]

    def cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def pt_in_tri(
        p: tuple[float, float],
        a: tuple[float, float],
        b: tuple[float, float],
        c: tuple[float, float],
    ) -> bool:
        for v in (a, b, c):
            if abs(p[0] - v[0]) < 1e-3 and abs(p[1] - v[1]) < 1e-3:
                return False
        return (
            cross(a, b, p) >= -1e-7
            and cross(b, c, p) >= -1e-7
            and cross(c, a, p) >= -1e-7
        )

    tris: list[list[tuple[float, float]]] = []
    rem = list(pts)
    guard = 0
    while len(rem) > 3 and guard < 1200:
        guard += 1
        m = len(rem)
        ear_found = False
        for i in range(m):
            p_prev = rem[(i - 1) % m]
            p_cur = rem[i]
            p_next = rem[(i + 1) % m]
            if cross(p_prev, p_cur, p_next) <= 1e-6:
                continue
            contains_other = False
            for j in range(m):
                if j in ((i - 1) % m, i, (i + 1) % m):
                    continue
                if pt_in_tri(rem[j], p_prev, p_cur, p_next):
                    contains_other = True
                    break
            if not contains_other:
                tris.append([p_prev, p_cur, p_next])
                rem.pop(i)
                ear_found = True
                break
        if not ear_found:
            break
    if len(rem) == 3 and polygon_area(rem) > 1e-4:
        tris.append(rem)
    return tris


def _canonical_line_intersect(
    a: tuple[float, float],
    b: tuple[float, float],
    s: tuple[float, float],
    e: tuple[float, float],
) -> tuple[float, float]:
    a0, b0 = (a, b) if a <= b else (b, a)
    s0, e0 = (s, e) if s <= e else (e, s)
    dc = (a0[0] - b0[0], a0[1] - b0[1])
    dp = (s0[0] - e0[0], s0[1] - e0[1])
    n1 = a0[0] * b0[1] - a0[1] * b0[0]
    n2 = s0[0] * e0[1] - s0[1] * e0[0]
    denom = dc[0] * dp[1] - dc[1] * dp[0]
    if abs(denom) < 1e-12:
        return e
    return ((n1 * dp[0] - n2 * dc[0]) / denom, (n1 * dp[1] - n2 * dc[1]) / denom)


def clip_by_halfplane(
    poly: list[tuple[float, float]],
    a: tuple[float, float],
    b: tuple[float, float],
) -> list[tuple[float, float]]:
    if len(poly) < 3:
        return []
    out: list[tuple[float, float]] = []
    abx, aby = b[0] - a[0], b[1] - a[1]

    def is_inside(p: tuple[float, float]) -> bool:
        return abx * (p[1] - a[1]) - aby * (p[0] - a[0]) >= -1e-8

    s = poly[-1]
    ins_s = is_inside(s)
    for e in poly:
        ins_e = is_inside(e)
        if ins_e:
            if not ins_s:
                out.append(_canonical_line_intersect(a, b, s, e))
            out.append(e)
        elif ins_s:
            out.append(_canonical_line_intersect(a, b, s, e))
        s, ins_s = e, ins_e
    return out


def clip_polygon_by_convex(
    subject_polygon: list[tuple[float, float]],
    convex_clip_polygon: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    if len(subject_polygon) < 3 or len(convex_clip_polygon) < 3:
        return []
    clip = ensure_ccw(convex_clip_polygon)
    out = list(subject_polygon)
    for i in range(len(clip)):
        out = clip_by_halfplane(out, clip[i], clip[(i + 1) % len(clip)])
        if len(out) < 3:
            return []
    return out


def compute_overlap_ratio_5179(
    drawn_rings_5179: list[list[tuple[float, float]]],
    parcel_ring_5179: list[tuple[float, float]],
) -> tuple[float, float]:
    p_ccw = ensure_ccw(parcel_ring_5179)
    p_area = polygon_area(p_ccw)
    if p_area <= 0:
        return 0.0, 0.0

    pxs = [p[0] for p in p_ccw]
    pys = [p[1] for p in p_ccw]
    p_minx, p_maxx, p_miny, p_maxy = min(pxs), max(pxs), min(pys), max(pys)

    convex_parts = [p_ccw] if is_convex_polygon(p_ccw) else ear_clip_triangulate(p_ccw)
    if not convex_parts:
        convex_parts = [p_ccw]

    inter_area_sum = 0.0
    for d_ring in drawn_rings_5179:
        if len(d_ring) < 3:
            continue
        dxs = [p[0] for p in d_ring]
        dys = [p[1] for p in d_ring]
        if max(dxs) < p_minx or min(dxs) > p_maxx or max(dys) < p_miny or min(dys) > p_maxy:
            continue
        d_ccw = ensure_ccw(d_ring)
        for part in convex_parts:
            clipped = clip_polygon_by_convex(d_ccw, part)
            if len(clipped) >= 3:
                inter_area_sum += polygon_area(clipped)

    inter_area = min(p_area, inter_area_sum)
    return inter_area, (inter_area / p_area)


def _polygon_centroid(ring: list[tuple[float, float]]) -> tuple[float, float]:
    """비정형·오목 다각형에서도 시각적 무게중심을 안정적으로 계산합니다."""
    n = len(ring)
    if n == 0:
        return (0.0, 0.0)
    sa = signed_area(ring)
    if abs(sa) < 1e-12:
        return (sum(p[0] for p in ring) / n, sum(p[1] for p in ring) / n)
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x0, y0 = ring[i]
        x1, y1 = ring[(i + 1) % n]
        cr = x0 * y1 - x1 * y0
        cx += (x0 + x1) * cr
        cy += (y0 + y1) * cr
    cx /= 6.0 * sa
    cy /= 6.0 * sa
    return (cx, cy)


def extract_merged_boundary_geojson(selected_parcels: list[dict[str, Any]]) -> dict[str, Any]:
    if not selected_parcels:
        return {"type": "MultiLineString", "coordinates": [], "center": None}

    def snap(pt: tuple[float, float]) -> tuple[float, float]:
        return (round(pt[0], 6), round(pt[1], 6))

    edge_counts: dict[tuple[tuple[float, float], tuple[float, float]], int] = defaultdict(int)
    for p in selected_parcels:
        ring = ensure_ccw(p["ring_4326"])
        n = len(ring)
        for i in range(n):
            a = snap(ring[i])
            b = snap(ring[(i + 1) % n])
            if a == b:
                continue
            rev = (b, a)
            if edge_counts.get(rev, 0) > 0:
                edge_counts[rev] -= 1
                if edge_counts[rev] == 0:
                    del edge_counts[rev]
            else:
                edge_counts[(a, b)] += 1

    adj: dict[tuple[float, float], list[tuple[float, float]]] = defaultdict(list)
    for (a, b), cnt in edge_counts.items():
        for _ in range(cnt):
            adj[a].append(b)

    lines: list[list[list[float]]] = []
    while adj:
        start = next(iter(adj.keys()))
        chain = [list(start)]
        cur = start
        while adj.get(cur):
            nxt = adj[cur].pop()
            if not adj[cur]:
                del adj[cur]
            chain.append(list(nxt))
            cur = nxt
            if cur == start:
                break
        if len(chain) >= 2:
            lines.append(chain)

    sum_lon = sum(p["center_4326"][0] for p in selected_parcels)
    sum_lat = sum(p["center_4326"][1] for p in selected_parcels)
    center = [round(sum_lon / len(selected_parcels), 7), round(sum_lat / len(selected_parcels), 7)]

    return {
        "type": "MultiLineString",
        "coordinates": lines,
        "center": center,
    }


# =============================================================================
# 2. 서울시 도시계획 조례 16개 용도지역 기준표 (법규 위계 1·2·3순위)
# =============================================================================
def build_base_ordinance_standards() -> dict[str, dict[str, Any]]:
    return {
        "UQA111": {"zoning_code": "UQA111", "zoning_name": "제1종전용주거지역", "max_bcr": 50.0, "max_far": 100.0, "national_cap_far": 100.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA112": {"zoning_code": "UQA112", "zoning_name": "제2종전용주거지역", "max_bcr": 50.0, "max_far": 120.0, "national_cap_far": 150.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA121": {"zoning_code": "UQA121", "zoning_name": "제1종일반주거지역", "max_bcr": 60.0, "max_far": 150.0, "national_cap_far": 200.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA122": {"zoning_code": "UQA122", "zoning_name": "제2종일반주거지역", "max_bcr": 60.0, "max_far": 200.0, "national_cap_far": 250.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA123": {"zoning_code": "UQA123", "zoning_name": "제3종일반주거지역", "max_bcr": 50.0, "max_far": 250.0, "national_cap_far": 300.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA130": {"zoning_code": "UQA130", "zoning_name": "준주거지역", "max_bcr": 60.0, "max_far": 400.0, "national_cap_far": 500.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA210": {"zoning_code": "UQA210", "zoning_name": "중심상업지역", "max_bcr": 60.0, "max_far": 1000.0, "national_cap_far": 1500.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA220": {"zoning_code": "UQA220", "zoning_name": "일반상업지역", "max_bcr": 60.0, "max_far": 800.0, "national_cap_far": 1300.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA230": {"zoning_code": "UQA230", "zoning_name": "근린상업지역", "max_bcr": 60.0, "max_far": 600.0, "national_cap_far": 900.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA240": {"zoning_code": "UQA240", "zoning_name": "유통상업지역", "max_bcr": 60.0, "max_far": 600.0, "national_cap_far": 1100.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA310": {"zoning_code": "UQA310", "zoning_name": "전용공업지역", "max_bcr": 60.0, "max_far": 200.0, "national_cap_far": 300.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA320": {"zoning_code": "UQA320", "zoning_name": "일반공업지역", "max_bcr": 60.0, "max_far": 250.0, "national_cap_far": 350.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA330": {"zoning_code": "UQA330", "zoning_name": "준공업지역", "max_bcr": 60.0, "max_far": 400.0, "national_cap_far": 400.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA410": {"zoning_code": "UQA410", "zoning_name": "보전녹지지역", "max_bcr": 20.0, "max_far": 50.0, "national_cap_far": 80.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA420": {"zoning_code": "UQA420", "zoning_name": "생산녹지지역", "max_bcr": 20.0, "max_far": 50.0, "national_cap_far": 100.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
        "UQA430": {"zoning_code": "UQA430", "zoning_name": "자연녹지지역", "max_bcr": 20.0, "max_far": 50.0, "national_cap_far": 100.0, "law_ref": "서울특별시 도시계획 조례 제54·55조"},
    }


def _classify_real_ownership(
    is_road: bool,
    posesn_se_nm: str,
    owner_count: int | None,
    land_area_m2: float,
) -> dict[str, Any]:
    """
    실제 토지소유정보(VWorld NED getPossessionAttr) 기반 소유구분·지분쪼개기 진단.
    미조회 시에는 가짜 숫자를 지어내지 않고 '미조회'로 정직하게 표기합니다.
    """
    if not posesn_se_nm and owner_count is None:
        return {
            "owner_count": 0,
            "ownership_type": "UNFETCHED",
            "ownership_label": "소유정보 미조회 (클릭·분석 시 실시간 조회)",
            "rep_owner_name": "토지소유정보 조회 전",
            "share_split_risk": "UNKNOWN",
            "share_split_label": "소유인수 조회 대기",
            "max_share_pct": 0.0,
            "min_share_pct": 0.0,
            "min_share_area_m2": 0.0,
            "recent_split_tx_5yr": 0,
            "owner_shares_summary": "필지 클릭 또는 구역 분석 시 브이월드 토지소유정보(공유인수)를 실시간 조회합니다.",
            "legal_advisory": (
                "도로 필지 — 토지소유정보(공유인수) 조회 후 국·공유지(무상귀속) 또는 사도 지분쪼개기 여부를 판별합니다."
                if is_road
                else ""
            ),
        }

    cnt = max(1, int(owner_count or 1))
    pos = posesn_se_nm or "개인"
    is_public = any(k in pos for k in ("국유", "시유", "도유", "군유", "구유", "공유", "국가", "지자체"))

    if is_public:
        return {
            "owner_count": 1,
            "ownership_type": "PUBLIC_CITY" if ("국" in pos or "시" in pos) else "PUBLIC_GU",
            "ownership_label": f"공공 소유 ({pos})",
            "rep_owner_name": f"{pos} (도로/재산관리청)",
            "share_split_risk": "NONE",
            "share_split_label": f"공공 {pos} (지분쪼개기 없음)",
            "max_share_pct": 100.0,
            "min_share_pct": 100.0,
            "min_share_area_m2": round(land_area_m2, 1),
            "recent_split_tx_5yr": 0,
            "owner_shares_summary": f"{pos} 단독 소유 (등기 공유인수 1)",
            "legal_advisory": (
                "국·공유 도로 — 정비사업 추진 시 국토계획법 제65조 무상귀속·용도폐지 협의 대상"
                if is_road
                else "국·공유지 — 매입 또는 무상양여 협의 필요"
            ),
        }

    avg_pct = round(100.0 / cnt, 1)
    avg_m2 = round(land_area_m2 / cnt, 1)
    if cnt >= 12:
        return {
            "owner_count": cnt,
            "ownership_type": "PRIVATE_SPLIT_HIGH",
            "ownership_label": f"{pos} (다수 공유 · 지분쪼개기 고위험 🚨)",
            "rep_owner_name": f"{pos} (공유자 {cnt}명)",
            "share_split_risk": "HIGH",
            "share_split_label": f"🚨 지분쪼개기 고위험 (실제 공유자 {cnt}명)",
            "max_share_pct": avg_pct,
            "min_share_pct": avg_pct,
            "min_share_area_m2": avg_m2,
            "recent_split_tx_5yr": 0,
            "owner_shares_summary": f"국토부 토지소유정보 실측 공유인수 {cnt}명 (1인당 평균 약 {avg_pct}% · {avg_m2}㎡)",
            "legal_advisory": (
                "🚨 실제 등기 공유인수 12명 이상 — 지분쪼개기 고위험 사도! 대표소유자 1인 동의권 및 권리산정기준일·현금청산 검토 필수"
                if is_road
                else "다수 공유 필지(12명 이상) — 대표소유자 1인 선임 및 동의율 산정 주의"
            ),
        }

    if cnt >= 5:
        return {
            "owner_count": cnt,
            "ownership_type": "PRIVATE_SPLIT_CAUTION",
            "ownership_label": f"{pos} (다수 공유 · 지분쪼개기 주의)",
            "rep_owner_name": f"{pos} (공유자 {cnt}명)",
            "share_split_risk": "CAUTION",
            "share_split_label": f"⚠️ 지분쪼개기 주의 (실제 공유자 {cnt}명)",
            "max_share_pct": avg_pct,
            "min_share_pct": avg_pct,
            "min_share_area_m2": avg_m2,
            "recent_split_tx_5yr": 0,
            "owner_shares_summary": f"국토부 토지소유정보 실측 공유인수 {cnt}명 (1인당 평균 약 {avg_pct}% · {avg_m2}㎡)",
            "legal_advisory": (
                "실제 공유인수 5~11명 — 사도 다수 공유 필지로 조합 동의 시 대표소유자 1인 선임 필요"
                if is_road
                else "공유 필지 — 대표소유자 동의 확인 필요"
            ),
        }

    return {
        "owner_count": cnt,
        "ownership_type": "PRIVATE_NORMAL" if is_road else "PRIVATE_LOT",
        "ownership_label": f"사유지 ({pos} · {cnt}명)",
        "rep_owner_name": f"{pos}" if cnt == 1 else f"{pos} ({cnt}명 공유)",
        "share_split_risk": "LOW" if is_road else "NONE",
        "share_split_label": f"일반 사도 (공유자 {cnt}명)" if is_road else f"일반 소유 ({cnt}명)",
        "max_share_pct": avg_pct,
        "min_share_pct": avg_pct,
        "min_share_area_m2": avg_m2,
        "recent_split_tx_5yr": 0,
        "owner_shares_summary": f"국토부 토지소유정보 실측 소유구분: {pos} (공유인수 {cnt}명)",
        "legal_advisory": (
            "일반 사유 사도 — 감정평가 시 인근 대지 가격의 약 1/3 수준 보상 평가 관행"
            if is_road
            else ""
        ),
    }


def _build_real_parcel_record(
    raw: dict[str, Any],
    z_code_poly: str = "",
    z_name_poly: str = "",
    is_dup_poly: bool = False,
    dup_nm_poly: str = "",
    enriched: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """실제 연속지적도 원본 레코드 + 실제 용도지역 + 실제 NED/건축HUB 속성을 정직하게 조립합니다."""
    pnu = raw["pnu"]
    ring_4326 = [(float(pt[0]), float(pt[1])) for pt in _clean_ring(raw["ring_4326"])]
    ring_5179 = ensure_ccw(project_ring_5179(ring_4326))
    geom_area = round(polygon_area(ring_5179), 2)
    cx, cy = _polygon_centroid(ring_4326)
    cx, cy = round(cx, 7), round(cy, 7)

    enr = enriched or {}
    jimok_nm = str(enr.get("jimok_nm") or raw.get("jimok_nm") or "대")
    if len(jimok_nm) > 1:
        jimok_nm = "도" if "도로" in jimok_nm else ("대" if "대지" in jimok_nm else jimok_nm[0])
    is_road = jimok_nm == "도"

    land_area = round(float(enr.get("land_area_m2") or geom_area), 2)
    unit_price_krw = int(enr.get("official_price_per_m2") or raw.get("jiga") or 0)
    total_price_eok = round((land_area * unit_price_krw) / 100_000_000, 2) if unit_price_krw > 0 else 0.0

    # 용도지역 (실제 토지특성 > 실제 LT_C_UQ111 폴리곤 > 미조회)
    z_code = str(enr.get("zoning_code") or z_code_poly or "").strip()
    z_name_real = str(enr.get("zoning_name") or z_name_poly or "").strip()

    has_bld = bool(enr.get("has_building")) and not is_road
    bld_nm = str(enr.get("bld_nm") or "").strip()
    purps_nm = str(enr.get("main_purps_cd_nm") or "").strip()
    if is_road:
        purps_nm = "도로 (실제 연속지적도 지목: 도)"
        bld_nm = bld_nm or f"도로 필지 ({raw.get('short_jibun', '')})"
    elif not has_bld:
        purps_nm = purps_nm or ("건축물대장 미조회" if not enr.get("enriched") else "나대지 / 건축물 없음")

    arch_area = round(float(enr.get("arch_area_m2") or 0.0), 2)
    tot_area = round(float(enr.get("tot_area_m2") or 0.0), 2)
    far_calc_area = round(float(enr.get("far_calc_area_m2") or tot_area), 2)
    grnd_flr = int(enr.get("grnd_flr_cnt") or 0)
    ugrnd_flr = int(enr.get("ugrnd_flr_cnt") or 0)
    use_apr_day = str(enr.get("use_apr_day") or "-")
    dong_cnt = int(enr.get("dong_count") or 1)

    bc_rat = round((arch_area / land_area) * 100.0, 2) if (land_area > 0 and arch_area > 0 and not is_road) else 0.0
    vl_rat = round((far_calc_area / land_area) * 100.0, 2) if (land_area > 0 and far_calc_area > 0 and not is_road) else 0.0

    age_years: int | None = None
    if len(use_apr_day) >= 4 and use_apr_day[:4].isdigit() and not is_road:
        age_years = max(0, datetime.now().year - int(use_apr_day[:4]))
    elif enr.get("building_age") is not None and not is_road:
        try:
            age_years = max(0, int(enr["building_age"]))
        except (TypeError, ValueError):
            age_years = None

    is_apt = (not is_road) and (
        ("아파트" in purps_nm)
        or ("공동주택" in purps_nm and dong_cnt >= 2)
        or any(kw in bld_nm for kw in APT_KEYWORDS)
    )

    own_meta = _classify_real_ownership(
        is_road=is_road,
        posesn_se_nm=str(enr.get("posesn_se_nm") or ""),
        owner_count=enr.get("owner_count"),
        land_area_m2=land_area,
    )

    # 실제 원본 GeoJSON 형상 보존 (MultiPolygon 지원!)
    all_rings = raw.get("all_rings_4326") or [raw["ring_4326"]]
    if len(all_rings) == 1:
        r0 = [list(pt) for pt in all_rings[0]]
        if r0 and r0[0] != r0[-1]:
            r0.append(list(r0[0]))
        geom_geojson: dict[str, Any] = {"type": "Polygon", "coordinates": [r0]}
    else:
        mp_coords = []
        for rr in all_rings:
            r_c = [list(pt) for pt in rr]
            if r_c and r_c[0] != r_c[-1]:
                r_c.append(list(r_c[0]))
            if len(r_c) >= 4:
                mp_coords.append([r_c])
        geom_geojson = {"type": "MultiPolygon", "coordinates": mp_coords}

    addr_full = raw.get("addr") or f"{raw.get('dong_nm', '')} {raw.get('short_jibun', '')}".strip()
    jibun_disp = addr_full + (" (도로)" if is_road and "(도로)" not in addr_full else "")
    sources = [raw.get("data_source", "REAL_CADASTRAL")]
    if enr.get("sources"):
        sources.extend(enr["sources"])

    return {
        "pnu": pnu,
        "jibun": jibun_disp,
        "short_jibun": raw.get("short_jibun", ""),
        "bonbun_num": int(raw.get("bonbun") or 0),
        "bubun_num": int(raw.get("bubun") or 0),
        "bld_nm": bld_nm,
        "is_named_poi": bool(bld_nm and not is_road),
        "is_apartment_complex": is_apt,
        "dong_count": dong_cnt,
        "main_purps_cd_nm": purps_nm,
        "jimok_nm": jimok_nm,
        "is_road": is_road,
        "parcel_type": "ROAD" if is_road else "LOT",
        "zoning_code": z_code or "UQA122",
        "zoning_code_verified": bool(z_code),
        "zoning_name_raw": z_name_real,
        "is_district_plan_lot": bool(is_dup_poly),
        "district_plan_zone_nm": dup_nm_poly,
        "land_area_m2": land_area,
        "land_area_py": round(land_area * _PYEONG_FACTOR, 1),
        "arch_area_m2": arch_area,
        "tot_area_m2": tot_area,
        "far_calc_area_m2": far_calc_area,
        "bc_rat": bc_rat,
        "vl_rat": vl_rat,
        "grnd_flr_cnt": grnd_flr,
        "ugrnd_flr_cnt": ugrnd_flr,
        "use_apr_day": use_apr_day,
        "building_age": age_years,
        "official_price_per_m2": unit_price_krw,
        "total_official_price_eok": total_price_eok,
        "has_building": has_bld,
        "enriched": bool(enr.get("enriched")),
        "detail_enriched": bool(enr.get("enriched")) and not bool(enr.get("wfs_enriched")),
        "hub_checked": bool(enr.get("hub_checked") or enr.get("hub_enriched")),
        "is_attached_parcel": bool(enr.get("is_attached_parcel")),
        "main_parcel_pnu": str(enr.get("main_parcel_pnu") or ""),
        "main_parcel_jibun": str(enr.get("main_parcel_jibun") or ""),
        "data_sources": sources,
        "gosi_ym": raw.get("gosi_ym", ""),
        "change_status": "NORMAL",
        **own_meta,
        "center_4326": (cx, cy),
        "ring_4326": ring_4326,
        "ring_5179": ring_5179,
        "geom_area_5179": geom_area,
        "building_footprint_coords": [],
        "geom_geojson": geom_geojson,
    }


def _merge_enrichment_layers(
    wfs_enr: dict[str, Any] | None,
    hub_enr: dict[str, Any] | None,
    pnu_enr: dict[str, Any] | None,
    hub_checked: bool = False,
) -> dict[str, Any] | None:
    """WFS(기본 광역) < 건축HUB 표제부(공식 준공일·용적률연면적) < 단건 정밀캐시 순으로 병합합니다."""
    layers = [x for x in (wfs_enr, hub_enr, pnu_enr) if isinstance(x, dict)]
    if not layers:
        if hub_checked:
            return {"enriched": False, "hub_checked": True, "sources": []}
        return None
    merged: dict[str, Any] = {}
    sources: list[str] = []
    for layer in layers:
        for k, v in layer.items():
            if k == "sources":
                for src in v or []:
                    if src not in sources:
                        sources.append(src)
            elif v not in (None, "", 0, False):
                merged[k] = v
    merged["sources"] = sources
    merged["enriched"] = any(bool(l.get("enriched")) for l in layers)
    merged["hub_checked"] = bool(hub_checked or hub_enr is not None or (pnu_enr and "국토부 건축HUB 표제부" in (pnu_enr.get("sources") or [])))
    merged["wfs_enriched"] = (hub_enr is None) and (pnu_enr is None) and bool(wfs_enr)
    return merged


# =============================================================================
# 3. 실시간 실데이터 공간 저장소 (LiveSpatialStore) & 사업성 분석기
# =============================================================================
class LiveSpatialStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.ordinance_standards = build_base_ordinance_standards()
            self.parcel_overrides_by_pnu: dict[str, dict[str, Any]] = {}
            self.dynamic_cache_by_pnu: dict[str, dict[str, Any]] = {}
            self.raw_cache_by_pnu: dict[str, dict[str, Any]] = {}
            self.wfs_cache_by_pnu: dict[str, dict[str, Any]] = {}
            self.district_plan_bonus_far_pct = 0.0
            self.district_plan_name = "서울특별시 도시계획 조례 제54·55조 (현행)"

    def resolve_parcel_legal_far(self, p: dict[str, Any]) -> tuple[float, float, str, str]:
        z_code = p.get("zoning_code", "UQA122")
        std = self.ordinance_standards.get(z_code, self.ordinance_standards["UQA122"])
        base_bcr = float(std["max_bcr"])
        base_far = float(std["max_far"])
        nat_cap = float(std.get("national_cap_far", base_far + 50.0))

        if p.get("is_district_plan_lot") or self.district_plan_bonus_far_pct > 0:
            dup_bonus = self.district_plan_bonus_far_pct if self.district_plan_bonus_far_pct > 0 else 0.0
            eff_far = min(nat_cap, base_far + dup_bonus)
            zone_nm = p.get("district_plan_zone_nm") or self.district_plan_name
            return (
                base_bcr,
                eff_far,
                "1순위: 지구단위계획구역 지정 (별도 고시 확인)",
                f"{zone_nm} (조례 기준 {base_far:.0f}% / 적용 {eff_far:.0f}%)",
            )

        if not p.get("zoning_code_verified", True):
            return (
                base_bcr,
                base_far,
                "용도지역 미조회 (기본 기준 참고)",
                "브이월드 용도지역(LT_C_UQ111) 연결 시 실제 용도지역 자동 적용",
            )

        return (
            base_bcr,
            base_far,
            "2순위: 시·도 도시계획 조례 (지구단위 미지정)",
            std.get("law_ref", "서울특별시 도시계획 조례 제54조·제55조"),
        )

    @property
    def parcels(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.dynamic_cache_by_pnu.values())

    def get_parcels_for_bbox(
        self,
        min_lon: float,
        min_lat: float,
        max_lon: float,
        max_lat: float,
        max_parcels: int = 2500,
        include_roads: bool = True,
    ) -> list[dict[str, Any]]:
        if REAL_PROVIDER.active_mode == "UNCONFIGURED":
            return []

        # 연속지적도(LP_PA_CBND_BUBUN)와 국가중점데이터 WFS(건축물연령·소유인수·토지특성) 병렬 조회!
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_raw = pool.submit(
                REAL_PROVIDER.get_real_raw_parcels_in_bbox,
                min_lon,
                min_lat,
                max_lon,
                max_lat,
                max_parcels,
            )
            f_wfs = pool.submit(
                REAL_PROVIDER.get_wfs_enrichment_for_bbox,
                min_lon,
                min_lat,
                max_lon,
                max_lat,
            )
            raw_list = f_raw.result()
            wfs_enr_map = f_wfs.result()

        out: list[dict[str, Any]] = []
        for raw in raw_list:
            if not include_roads and raw.get("is_road"):
                continue
            pnu = raw["pnu"]
            with self._lock:
                self.raw_cache_by_pnu[pnu] = raw
                if pnu in self.parcel_overrides_by_pnu:
                    out.append(self.parcel_overrides_by_pnu[pnu])
                    continue

            ring = raw["ring_4326"]
            cx = sum(pt[0] for pt in ring) / len(ring)
            cy = sum(pt[1] for pt in ring) / len(ring)
            zc, zn, is_dup, dup_nm = REAL_PROVIDER.lookup_real_zoning_for_point(cx, cy)

            # WFS 타일 속성(기본) + 건축HUB 본번 캐시(공식 준공일·용적률연면적) + 단건 정밀 캐시 병합!
            wfs_enr = wfs_enr_map.get(pnu)
            if wfs_enr:
                with self._lock:
                    self.wfs_cache_by_pnu[pnu] = wfs_enr
            hub_checked, hub_enr = REAL_PROVIDER.get_cached_hub_for_pnu(pnu)
            pnu_enr = REAL_PROVIDER.get_cached_enrichment(pnu)
            merged_enr = _merge_enrichment_layers(wfs_enr, hub_enr, pnu_enr, hub_checked=hub_checked)

            rec = _build_real_parcel_record(raw, zc, zn, is_dup, dup_nm, merged_enr)
            with self._lock:
                self.dynamic_cache_by_pnu[pnu] = rec
            out.append(rec)
        return out

    def enrich_viewport_hub_now(self, pnus: list[str], max_buns: int = 8) -> dict[str, Any]:
        """
        현재 화면의 미조회/노란 필지들을 본번(bun) 단위로 국토부 건축HUB에서 자동 일괄 보강하고,
        갱신된 필지들의 최신 속성을 반환합니다.
        """
        res = REAL_PROVIDER.enrich_hub_for_pnus_by_bun(pnus, max_buns=max_buns)
        checked_bun_set = set(res.get("checked_bun_keys") or [])
        newly_linked_set = set(res.get("newly_linked_pnus") or [])
        if not checked_bun_set and not newly_linked_set:
            return {
                "ok": bool(res.get("ok")),
                "updated_properties": [],
                "checked_pnus": [],
                "fetched_buns": res.get("fetched_buns", 0),
                "remaining_buns": res.get("remaining_buns", 0),
                "rate_limited": res.get("rate_limited", False),
            }

        # 방금 조회 완료된 본번(bun) 및 타 본번 연계 부속지번에 속한 모든 캐시 필지를 최신 건축HUB 데이터로 갱신!
        with self._lock:
            target_pnus = [
                pnu
                for pnu in self.raw_cache_by_pnu.keys()
                if (REAL_PROVIDER._pnu_to_bun_key(pnu) in checked_bun_set) or (pnu in newly_linked_set)
            ]

        updated_props: list[dict[str, Any]] = []
        checked_pnus: list[str] = []
        for pnu in target_pnus:
            with self._lock:
                raw = self.raw_cache_by_pnu.get(pnu)
                if raw is None or pnu in self.parcel_overrides_by_pnu:
                    continue
                wfs_enr = self.wfs_cache_by_pnu.get(pnu)
            hub_checked, hub_enr = REAL_PROVIDER.get_cached_hub_for_pnu(pnu)
            pnu_enr = REAL_PROVIDER.get_cached_enrichment(pnu)
            merged_enr = _merge_enrichment_layers(wfs_enr, hub_enr, pnu_enr, hub_checked=hub_checked)
            ring = raw["ring_4326"]
            cx = sum(pt[0] for pt in ring) / len(ring)
            cy = sum(pt[1] for pt in ring) / len(ring)
            zc, zn, is_dup, dup_nm = REAL_PROVIDER.lookup_real_zoning_for_point(cx, cy)
            rec = _build_real_parcel_record(raw, zc, zn, is_dup, dup_nm, merged_enr)
            with self._lock:
                self.dynamic_cache_by_pnu[pnu] = rec
            checked_pnus.append(pnu)
            if hub_enr is not None:
                updated_props.append(self._format_feature_properties(rec))

        return {
            "ok": True,
            "updated_properties": updated_props,
            "checked_pnus": checked_pnus,
            "fetched_buns": res.get("fetched_buns", 0),
            "remaining_buns": res.get("remaining_buns", 0),
            "rate_limited": res.get("rate_limited", False),
        }

    def get_parcel_by_pnu(self, pnu: str) -> dict[str, Any] | None:
        with self._lock:
            if pnu in self.parcel_overrides_by_pnu:
                return self.parcel_overrides_by_pnu[pnu]
            if pnu in self.dynamic_cache_by_pnu:
                return self.dynamic_cache_by_pnu[pnu]
        return None

    def enrich_single_parcel_now(self, pnu: str) -> dict[str, Any] | None:
        """사용자가 지도에서 특정 실필지를 클릭했을 때 브이월드 NED·건축HUB 실데이터를 즉시 조회해 갱신합니다."""
        with self._lock:
            raw = self.raw_cache_by_pnu.get(pnu)
            existing = self.dynamic_cache_by_pnu.get(pnu)
        if raw is None:
            return existing

        enr = REAL_PROVIDER.enrich_pnu_live(pnu)
        hub_checked, hub_enr = REAL_PROVIDER.get_cached_hub_for_pnu(pnu)
        with self._lock:
            wfs_enr = self.wfs_cache_by_pnu.get(pnu)
        merged_enr = _merge_enrichment_layers(wfs_enr, hub_enr, enr, hub_checked=hub_checked)
        ring = raw["ring_4326"]
        cx = sum(pt[0] for pt in ring) / len(ring)
        cy = sum(pt[1] for pt in ring) / len(ring)
        zc, zn, is_dup, dup_nm = REAL_PROVIDER.lookup_real_zoning_for_point(cx, cy)
        updated = _build_real_parcel_record(raw, zc, zn, is_dup, dup_nm, merged_enr)
        with self._lock:
            self.dynamic_cache_by_pnu[pnu] = updated
        return self._format_feature_properties(updated)

    def _format_feature_properties(self, p: dict[str, Any]) -> dict[str, Any]:
        std = self.ordinance_standards.get(p["zoning_code"], self.ordinance_standards["UQA122"])
        _, legal_far, rule_layer, rule_source = self.resolve_parcel_legal_far(p)
        util_pct = (
            round((p["vl_rat"] / legal_far) * 100.0, 1)
            if (legal_far > 0 and p["vl_rat"] > 0 and not p.get("is_road"))
            else 0.0
        )
        z_disp = p.get("zoning_name_raw") or (
            std.get("zoning_name", "일반주거지역") if p.get("zoning_code_verified") else "용도지역 미조회"
        )
        return {
            "pnu": p["pnu"],
            "jibun": p["jibun"],
            "short_jibun": p["short_jibun"],
            "bonbun_num": p["bonbun_num"],
            "bubun_num": p["bubun_num"],
            "bld_nm": p["bld_nm"],
            "is_named_poi": p.get("is_named_poi", False),
            "is_apartment_complex": p.get("is_apartment_complex", False),
            "dong_count": p.get("dong_count", 1),
            "main_purps_cd_nm": p["main_purps_cd_nm"],
            "jimok_nm": p["jimok_nm"],
            "is_road": p.get("is_road", False),
            "parcel_type": p.get("parcel_type", "LOT"),
            "zoning_code": p["zoning_code"],
            "zoning_code_verified": p.get("zoning_code_verified", False),
            "zoning_name": z_disp,
            "legal_max_far": legal_far,
            "applied_rule_layer": rule_layer,
            "applied_rule_source": rule_source,
            "far_utilization_pct": util_pct,
            "land_area_m2": p["land_area_m2"],
            "land_area_py": p["land_area_py"],
            "arch_area_m2": p["arch_area_m2"],
            "tot_area_m2": p["tot_area_m2"],
            "far_calc_area_m2": p["far_calc_area_m2"],
            "bc_rat": p["bc_rat"],
            "vl_rat": p["vl_rat"],
            "grnd_flr_cnt": p["grnd_flr_cnt"],
            "ugrnd_flr_cnt": p["ugrnd_flr_cnt"],
            "use_apr_day": p["use_apr_day"],
            "building_age": p["building_age"],
            "official_price_per_m2": p["official_price_per_m2"],
            "total_official_price_eok": p["total_official_price_eok"],
            "has_building": p["has_building"],
            "enriched": p.get("enriched", False),
            "detail_enriched": p.get("detail_enriched", False),
            "hub_checked": p.get("hub_checked", False),
            "is_attached_parcel": p.get("is_attached_parcel", False),
            "main_parcel_pnu": p.get("main_parcel_pnu", ""),
            "main_parcel_jibun": p.get("main_parcel_jibun", ""),
            "data_sources": p.get("data_sources", []),
            "gosi_ym": p.get("gosi_ym", ""),
            "change_status": p["change_status"],
            "owner_count": p.get("owner_count", 0),
            "ownership_type": p.get("ownership_type", "UNFETCHED"),
            "ownership_label": p.get("ownership_label", ""),
            "rep_owner_name": p.get("rep_owner_name", ""),
            "share_split_risk": p.get("share_split_risk", "UNKNOWN"),
            "share_split_label": p.get("share_split_label", ""),
            "max_share_pct": p.get("max_share_pct", 0.0),
            "min_share_pct": p.get("min_share_pct", 0.0),
            "min_share_area_m2": p.get("min_share_area_m2", 0.0),
            "recent_split_tx_5yr": p.get("recent_split_tx_5yr", 0),
            "owner_shares_summary": p.get("owner_shares_summary", ""),
            "legal_advisory": p.get("legal_advisory", ""),
            "center_4326": list(p["center_4326"]),
            "building_footprint_coords": [],
            "geom_area_5179": p["geom_area_5179"],
        }

    def to_geojson_collection(
        self,
        bjdong_prefix: str | None = None,
        bbox: tuple[float, float, float, float] | None = None,
        include_roads: bool = True,
    ) -> dict[str, Any]:
        status = REAL_PROVIDER.get_status()
        if not status["is_real_data_connected"]:
            return {
                "type": "FeatureCollection",
                "features": [],
                "meta": status,
            }

        target_parcels = (
            self.get_parcels_for_bbox(*bbox, include_roads=include_roads)
            if bbox is not None
            else self.get_parcels_for_bbox(127.0110, 37.4780, 127.0165, 37.4820, include_roads=include_roads)
        )

        features = []
        for p in target_parcels:
            if bjdong_prefix and not p["pnu"].startswith(bjdong_prefix):
                continue
            features.append(
                {
                    "type": "Feature",
                    "geometry": p["geom_geojson"],
                    "properties": self._format_feature_properties(p),
                }
            )
        return {
            "type": "FeatureCollection",
            "features": features,
            "meta": status,
        }


LIVE_STORE = LiveSpatialStore()


def analyze_zone_pure_5179(
    zone_name: str | None = "사용자 설정 사업구역",
    geometry_dict: dict[str, Any] | None = None,
    selected_pnu_override: list[str] | None = None,
    min_overlap_ratio: float = 0.50,
    aging_threshold_years: int = 30,
    include_roads: bool = True,
) -> dict[str, Any]:
    drawn_rings_5179: list[list[tuple[float, float]]] = []
    drawn_zone_area_m2 = 0.0
    all_lons: list[float] = []
    all_lats: list[float] = []

    if geometry_dict and "coordinates" in geometry_dict:
        g_type = geometry_dict.get("type", "Polygon")
        coords = geometry_dict.get("coordinates", [])
        if g_type == "Polygon" and coords and coords[0]:
            cleaned = _clean_ring(coords[0])
            all_lons.extend(pt[0] for pt in cleaned)
            all_lats.extend(pt[1] for pt in cleaned)
            ring_5179 = [wgs84_to_5179(lon, lat) for lon, lat in cleaned]
            drawn_rings_5179.append(ring_5179)
            drawn_zone_area_m2 = polygon_area(ring_5179)
        elif g_type == "MultiPolygon" and coords:
            for poly_coords in coords:
                if poly_coords and poly_coords[0]:
                    cleaned = _clean_ring(poly_coords[0])
                    all_lons.extend(pt[0] for pt in cleaned)
                    all_lats.extend(pt[1] for pt in cleaned)
                    ring_5179 = [wgs84_to_5179(lon, lat) for lon, lat in cleaned]
                    drawn_rings_5179.append(ring_5179)
                    drawn_zone_area_m2 += polygon_area(ring_5179)

    selected_parcels: list[dict[str, Any]] = []
    excluded_under_50pct: list[dict[str, Any]] = []
    parcel_overlap_map: dict[str, float] = {}

    if selected_pnu_override is not None:
        for pnu in selected_pnu_override:
            p = LIVE_STORE.get_parcel_by_pnu(pnu)
            if p is not None:
                if not include_roads and p.get("is_road"):
                    continue
                selected_parcels.append(p)
                parcel_overlap_map[pnu] = 100.0
    elif drawn_rings_5179 and all_lons and all_lats:
        pad = 0.0006
        candidate_parcels = LIVE_STORE.get_parcels_for_bbox(
            min(all_lons) - pad,
            min(all_lats) - pad,
            max(all_lons) + pad,
            max(all_lats) + pad,
            max_parcels=3000,
            include_roads=include_roads,
        )
        for p in candidate_parcels:
            _, ratio = compute_overlap_ratio_5179(drawn_rings_5179, p["ring_5179"])
            pct = round(ratio * 100.0, 2)
            if ratio >= min_overlap_ratio:
                selected_parcels.append(p)
                parcel_overlap_map[p["pnu"]] = pct
            elif ratio > 0.005:
                excluded_under_50pct.append(
                    {
                        "pnu": p["pnu"],
                        "jibun": p["jibun"],
                        "bld_nm": p["bld_nm"],
                        "jimok_nm": p.get("jimok_nm", "대"),
                        "overlap_pct": pct,
                    }
                )

    # 선택된 실제 필지들에 대해 브이월드 NED(토지특성·공유인수·건축물연령) + 건축HUB 표제부 병렬 실시간 보강!
    if selected_parcels and (REAL_PROVIDER.has_vworld or REAL_PROVIDER.public_data_api_key):
        enr_map = REAL_PROVIDER.enrich_pnus_batch([p["pnu"] for p in selected_parcels], max_count=80)
        refreshed: list[dict[str, Any]] = []
        for p in selected_parcels:
            pnu = p["pnu"]
            enr = enr_map.get(pnu)
            raw = LIVE_STORE.raw_cache_by_pnu.get(pnu)
            if enr and enr.get("enriched") and raw is not None and pnu not in LIVE_STORE.parcel_overrides_by_pnu:
                cx, cy = p["center_4326"]
                zc, zn, is_dup, dup_nm = REAL_PROVIDER.lookup_real_zoning_for_point(cx, cy)
                upd = _build_real_parcel_record(raw, zc, zn, is_dup, dup_nm, enr)
                LIVE_STORE.dynamic_cache_by_pnu[pnu] = upd
                refreshed.append(upd)
            else:
                refreshed.append(p)
        selected_parcels = refreshed

    excluded_under_50pct.sort(key=lambda x: x["overlap_pct"], reverse=True)
    parcel_count = len(selected_parcels)
    lot_parcels = [p for p in selected_parcels if not p.get("is_road")]
    road_parcels = [p for p in selected_parcels if p.get("is_road")]

    lot_area_m2 = round(sum(float(p["land_area_m2"]) for p in lot_parcels), 2)
    road_area_m2 = round(sum(float(p["land_area_m2"]) for p in road_parcels), 2)
    total_parcel_area_m2 = round(lot_area_m2 + road_area_m2, 2)
    selected_geom_area_m2 = round(sum(float(p["geom_area_5179"]) for p in selected_parcels), 2)
    total_official_price_eok = round(
        sum(float(p.get("total_official_price_eok", 0.0)) for p in selected_parcels), 2
    )
    merged_boundary = extract_merged_boundary_geojson(selected_parcels)

    public_roads = [
        r for r in road_parcels if str(r.get("ownership_type", "")).startswith("PUBLIC")
    ]
    private_roads = [
        r for r in road_parcels if str(r.get("ownership_type", "")).startswith("PRIVATE")
    ]
    split_caution_roads = [r for r in private_roads if r.get("share_split_risk") == "CAUTION"]
    split_high_roads = [r for r in private_roads if r.get("share_split_risk") == "HIGH"]
    total_road_owners = sum(int(r.get("owner_count", 0)) for r in road_parcels)
    private_road_owners = sum(int(r.get("owner_count", 0)) for r in private_roads)

    road_details_list = sorted(
        [
            {
                "pnu": r["pnu"],
                "jibun": r["jibun"],
                "short_jibun": r["short_jibun"],
                "road_label": r["main_purps_cd_nm"],
                "area_m2": r["land_area_m2"],
                "ownership_type": r.get("ownership_type"),
                "ownership_label": r.get("ownership_label"),
                "owner_count": r.get("owner_count", 0),
                "rep_owner_name": r.get("rep_owner_name", ""),
                "share_split_risk": r.get("share_split_risk", "UNKNOWN"),
                "share_split_label": r.get("share_split_label", ""),
                "min_share_area_m2": r.get("min_share_area_m2", 0.0),
                "max_share_pct": r.get("max_share_pct", 0.0),
                "min_share_pct": r.get("min_share_pct", 0.0),
                "recent_split_tx_5yr": r.get("recent_split_tx_5yr", 0),
                "owner_shares_summary": r.get("owner_shares_summary", ""),
                "legal_advisory": r.get("legal_advisory", ""),
                "official_price_eok": r.get("total_official_price_eok", 0.0),
            }
            for r in road_parcels
        ],
        key=lambda x: (x["owner_count"], x["area_m2"]),
        reverse=True,
    )

    road_analysis = {
        "include_roads": include_roads,
        "road_parcel_count": len(road_parcels),
        "road_area_m2": road_area_m2,
        "road_area_ratio_pct": round((road_area_m2 / total_parcel_area_m2) * 100.0, 2)
        if total_parcel_area_m2 > 0
        else 0.0,
        "public_road_count": len(public_roads),
        "public_road_area_m2": round(sum(float(r["land_area_m2"]) for r in public_roads), 2),
        "private_road_count": len(private_roads),
        "private_road_area_m2": round(sum(float(r["land_area_m2"]) for r in private_roads), 2),
        "private_road_price_eok": round(
            sum(float(r.get("total_official_price_eok", 0.0)) for r in private_roads), 2
        ),
        "total_road_owners_count": total_road_owners,
        "private_road_owners_count": private_road_owners,
        "effective_consent_rep_count": len(private_roads),
        "share_split_caution_count": len(split_caution_roads),
        "share_split_high_risk_count": len(split_high_roads),
        "road_parcels_detail": road_details_list,
    }

    if parcel_count == 0:
        return {
            "data_reference_date": DATA_REFERENCE_DATE,
            "data_source_status": REAL_PROVIDER.get_status(),
            "zone_name": zone_name,
            "selection_mode": f"parcel_overlap_{int(min_overlap_ratio * 100)}pct",
            "min_overlap_pct": round(min_overlap_ratio * 100.0, 1),
            "drawn_zone_area_m2": round(drawn_zone_area_m2, 2),
            "zone_area_m2": 0.0,
            "parcel_count": 0,
            "building_lot_count": 0,
            "building_lot_area_m2": 0.0,
            "total_parcel_area_m2": 0.0,
            "total_official_price_eok": 0.0,
            "merged_zone_boundary": merged_boundary,
            "selected_pnu_list": [],
            "parcel_overlap_pct_map": {},
            "excluded_under_50pct": excluded_under_50pct,
            "weighted_legal_bcr_pct": 0.0,
            "weighted_legal_far_pct": 0.0,
            "current_total_far_calc_area_m2": 0.0,
            "current_achieved_far_pct": 0.0,
            "max_legal_far_area_m2": 0.0,
            "capacity_gap_m2": 0.0,
            "zoning_breakdown": [],
            "legal_hierarchy_summary": {
                "district_plan_parcel_count": 0,
                "ordinance_only_parcel_count": 0,
                "rule_description": "1순위 지구단위계획 결정고시 → 2순위 시·도 도시계획 조례 → 3순위 국토계획법 시행령 상한",
            },
            "road_analysis": road_analysis,
            "aging": {
                "threshold_years": aging_threshold_years,
                "total_building_count": 0,
                "aged_building_count": 0,
                "aged_building_count_ratio_pct": 0.0,
                "aged_building_floor_area_ratio_pct": 0.0,
            },
        }

    bucket_acc: dict[tuple[str, str, str, float, float], float] = defaultdict(float)
    dup_cnt = 0
    ord_cnt = 0
    for p in selected_parcels:
        z_code = p.get("zoning_code", "UQA122")
        bcr_i, far_i, r_layer, r_src = LIVE_STORE.resolve_parcel_legal_far(p)
        if r_layer.startswith("1순위"):
            dup_cnt += 1
        else:
            ord_cnt += 1
        bucket_acc[(z_code, r_layer, r_src, bcr_i, far_i)] += float(p["land_area_m2"])

    total_zoning_area = sum(bucket_acc.values())
    breakdown: list[dict[str, Any]] = []
    weighted_bcr = 0.0
    weighted_far = 0.0

    for (z_code, r_layer, r_src, bcr_i, far_i), area_i in sorted(
        bucket_acc.items(), key=lambda kv: kv[1], reverse=True
    ):
        std = LIVE_STORE.ordinance_standards.get(z_code, LIVE_STORE.ordinance_standards["UQA122"])
        ratio_pct = round((area_i / total_zoning_area) * 100.0, 2) if total_zoning_area > 0 else 0.0
        if total_zoning_area > 0:
            weighted_bcr += (area_i * bcr_i) / total_zoning_area
            weighted_far += (area_i * far_i) / total_zoning_area
        breakdown.append(
            {
                "zoning_code": z_code,
                "zoning_name": std["zoning_name"],
                "applied_rule_layer": r_layer,
                "applied_rule_source": r_src,
                "intersect_area_m2": round(area_i, 2),
                "area_ratio_pct": ratio_pct,
                "legal_max_bcr_pct": round(bcr_i, 2),
                "legal_max_far_pct": round(far_i, 2),
            }
        )

    current_far_calc_area_m2 = round(
        sum(float(p["far_calc_area_m2"]) for p in selected_parcels if p["has_building"]), 2
    )
    current_achieved_far_pct = (
        round((current_far_calc_area_m2 / total_parcel_area_m2) * 100.0, 2)
        if total_parcel_area_m2 > 0
        else 0.0
    )
    max_legal_far_area_m2 = round(total_parcel_area_m2 * (weighted_far / 100.0), 2)
    capacity_gap_m2 = round(max_legal_far_area_m2 - current_far_calc_area_m2, 2)

    cutoff_year = datetime.now().year - aging_threshold_years
    cutoff_str = f"{cutoff_year:04d}1231"
    active_buildings = [p for p in selected_parcels if p["has_building"]]
    total_bld_cnt = len(active_buildings)
    aged_blds = [
        p
        for p in active_buildings
        if len(str(p["use_apr_day"])) == 8
        and str(p["use_apr_day"]).isdigit()
        and str(p["use_apr_day"]) <= cutoff_str
    ]
    aged_bld_cnt = len(aged_blds)
    sum_tot_area_m2 = sum(float(p["tot_area_m2"]) for p in active_buildings)
    aged_tot_area_m2 = sum(float(p["tot_area_m2"]) for p in aged_blds)

    return {
        "data_reference_date": DATA_REFERENCE_DATE,
        "data_source_status": REAL_PROVIDER.get_status(),
        "zone_name": zone_name,
        "selection_mode": (
            "manual_parcel_override"
            if selected_pnu_override is not None
            else f"parcel_overlap_{int(min_overlap_ratio * 100)}pct"
        ),
        "min_overlap_pct": round(min_overlap_ratio * 100.0, 1),
        "drawn_zone_area_m2": round(drawn_zone_area_m2, 2),
        "zone_area_m2": selected_geom_area_m2,
        "parcel_count": parcel_count,
        "building_lot_count": len(lot_parcels),
        "building_lot_area_m2": lot_area_m2,
        "total_parcel_area_m2": total_parcel_area_m2,
        "total_official_price_eok": total_official_price_eok,
        "merged_zone_boundary": merged_boundary,
        "selected_pnu_list": [p["pnu"] for p in selected_parcels],
        "selected_parcels_refreshed": [
            LIVE_STORE._format_feature_properties(p) for p in selected_parcels
        ],
        "parcel_overlap_pct_map": parcel_overlap_map,
        "excluded_under_50pct": excluded_under_50pct,
        "weighted_legal_bcr_pct": round(weighted_bcr, 2),
        "weighted_legal_far_pct": round(weighted_far, 2),
        "current_total_far_calc_area_m2": current_far_calc_area_m2,
        "current_achieved_far_pct": current_achieved_far_pct,
        "max_legal_far_area_m2": max_legal_far_area_m2,
        "capacity_gap_m2": capacity_gap_m2,
        "zoning_breakdown": breakdown,
        "legal_hierarchy_summary": {
            "district_plan_parcel_count": dup_cnt,
            "ordinance_only_parcel_count": ord_cnt,
            "rule_description": "1순위 지구단위계획 결정고시(조례 우선) → 2순위 시·도 도시계획 조례 → 3순위 국토계획법 시행령 상한",
        },
        "road_analysis": road_analysis,
        "aging": {
            "threshold_years": aging_threshold_years,
            "total_building_count": total_bld_cnt,
            "aged_building_count": aged_bld_cnt,
            "aged_building_count_ratio_pct": round((aged_bld_cnt / total_bld_cnt) * 100.0, 2)
            if total_bld_cnt > 0
            else 0.0,
            "aged_building_floor_area_ratio_pct": round((aged_tot_area_m2 / sum_tot_area_m2) * 100.0, 2)
            if sum_tot_area_m2 > 0
            else 0.0,
        },
    }
