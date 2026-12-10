"""
실제 대한민국 국토교통부 공공데이터 기반 연속지적도·용도지역·토지특성·소유정보·건축물대장 프로바이더
+ 순수 Python 공식 Shapefile(.shp/.dbf/.prj/.zip) & GeoJSON 직접 로더.

핵심 원칙:
- OSM 도로를 임의의 사각형 격자로 쪼개는 가짜 필지 생성을 절대 수행하지 않습니다.
- 오직 (1) 국토부 브이월드 공식 연속지적도 API(LP_PA_CBND_BUBUN) + 국가중점데이터(NED) + 건축HUB API,
  또는 (2) 사용자가 data/raw/ 에 넣거나 UI로 업로드한 공식 연속지적도 SHP/GeoJSON 파일의
  실제 필지 경계선(비정형·도로 필지 '도'·아파트 단일 단지 포함)만 그대로 표시·분석합니다.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import io
import json
import math
import os
from pathlib import Path
import re
import struct
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
RAW_DATA_DIR = PROJECT_ROOT / "data" / "raw"
REAL_CACHE_DIR = Path(os.environ.get("KR_FAR_CACHE_DIR") or (PROJECT_ROOT / "data" / "real_cache"))
PNU_CACHE_DIR = REAL_CACHE_DIR / "pnu"
HUB_BUN_CACHE_DIR = REAL_CACHE_DIR / "hub_bun"
HUB_ATCH_DONE_DIR = REAL_CACHE_DIR / "hub_atch"
HUB_ATCH_LINKS_FILE = REAL_CACHE_DIR / "hub_atch_links.json"

RAW_DATA_DIR.mkdir(parents=True, exist_ok=True)
REAL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
PNU_CACHE_DIR.mkdir(parents=True, exist_ok=True)
HUB_BUN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
HUB_ATCH_DONE_DIR.mkdir(parents=True, exist_ok=True)

# 한국 지목 약칭 28종 (연속지적도 jibun 끝자리 추출용)
KR_JIMOK_SHORT_SET = {
    "전", "답", "과", "목", "임", "광", "염", "대", "장", "학", "차", "주", "창",
    "도", "철", "제", "천", "구", "유", "양", "수", "공", "체", "원", "종", "사", "묘", "잡",
}

KR_ZONING_NAME_TO_CODE = {
    "제1종전용주거지역": "UQA111",
    "제2종전용주거지역": "UQA112",
    "제1종일반주거지역": "UQA121",
    "제2종일반주거지역": "UQA122",
    "제3종일반주거지역": "UQA123",
    "준주거지역": "UQA130",
    "중심상업지역": "UQA210",
    "일반상업지역": "UQA220",
    "근린상업지역": "UQA230",
    "유통상업지역": "UQA240",
    "전용공업지역": "UQA310",
    "일반공업지역": "UQA320",
    "준공업지역": "UQA330",
    "보전녹지지역": "UQA410",
    "생산녹지지역": "UQA420",
    "자연녹지지역": "UQA430",
}


# =============================================================================
# 1. 한국 주요 좌표계(EPSG:5186 / 5181 / 5179 / 5174 / 3857) -> WGS84(EPSG:4326) 정밀 역변환
# =============================================================================
_GRS80_A = 6378137.0
_GRS80_F = 1.0 / 298.257222101
_BESSEL_A = 6377397.155
_BESSEL_F = 1.0 / 299.1528128


def _meridian_arc_ell(lat_rad: float, a: float, e2: float) -> float:
    e4 = e2 * e2
    e6 = e4 * e2
    return a * (
        (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * lat_rad
        - (3.0 * e2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * lat_rad)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * lat_rad)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * lat_rad)
    )


def tm_to_geodetic(
    x: float,
    y: float,
    a: float,
    f: float,
    lat0_deg: float,
    lon0_deg: float,
    k0: float,
    fe: float,
    fn: float,
) -> tuple[float, float]:
    """Transverse Mercator 평면직각좌표 (x, y) -> (lon_deg, lat_deg) 정밀 역변환 (오차 < 1mm)."""
    e2 = 2.0 * f - f * f
    e4 = e2 * e2
    e6 = e4 * e2
    ep2 = e2 / (1.0 - e2)
    e1 = (1.0 - math.sqrt(1.0 - e2)) / (1.0 + math.sqrt(1.0 - e2))

    lat0 = math.radians(lat0_deg)
    lon0 = math.radians(lon0_deg)
    m0 = _meridian_arc_ell(lat0, a, e2)
    m = m0 + (y - fn) / k0
    mu = m / (a * (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0))

    phi1 = (
        mu
        + (3.0 * e1 / 2.0 - 27.0 * (e1**3) / 32.0) * math.sin(2.0 * mu)
        + (21.0 * (e1**2) / 16.0 - 55.0 * (e1**4) / 32.0) * math.sin(4.0 * mu)
        + (151.0 * (e1**3) / 96.0) * math.sin(6.0 * mu)
        + (1097.0 * (e1**4) / 512.0) * math.sin(8.0 * mu)
    )

    sin_p = math.sin(phi1)
    cos_p = math.cos(phi1)
    tan_p = math.tan(phi1)

    c1 = ep2 * cos_p * cos_p
    t1 = tan_p * tan_p
    denom_sq = 1.0 - e2 * sin_p * sin_p
    n1 = a / math.sqrt(denom_sq)
    r1 = a * (1.0 - e2) / (denom_sq**1.5)
    d = (x - fe) / (n1 * k0)

    d2 = d * d
    d3 = d2 * d
    d4 = d2 * d2
    d5 = d4 * d
    d6 = d4 * d2

    lat = phi1 - (n1 * tan_p / r1) * (
        d2 / 2.0
        - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 * c1 - 9.0 * ep2) * d4 / 24.0
        + (61.0 + 90.0 * t1 + 298.0 * c1 + 45.0 * t1 * t1 - 252.0 * ep2 - 3.0 * c1 * c1) * d6 / 720.0
    )
    lon = lon0 + (
        d
        - (1.0 + 2.0 * t1 + c1) * d3 / 6.0
        + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 * c1 + 8.0 * ep2 + 24.0 * t1 * t1) * d5 / 120.0
    ) / cos_p

    return (math.degrees(lon), math.degrees(lat))


def _bessel_to_wgs84_geodetic(lon_deg: float, lat_deg: float) -> tuple[float, float]:
    """국토지리정보원 표준 7-파라미터 헬머트 변환 (Bessel 1841 -> GRS80/WGS84)."""
    dx, dy, dz = -115.80, 474.99, 674.11
    rx = math.radians(-1.16 / 3600.0)
    ry = math.radians(2.31 / 3600.0)
    rz = math.radians(1.63 / 3600.0)
    ds = 6.43e-6

    e2_b = 2.0 * _BESSEL_F - _BESSEL_F * _BESSEL_F
    lat_r = math.radians(lat_deg)
    lon_r = math.radians(lon_deg)
    sin_l, cos_l = math.sin(lat_r), math.cos(lat_r)
    n_b = _BESSEL_A / math.sqrt(1.0 - e2_b * sin_l * sin_l)
    xb = n_b * cos_l * math.cos(lon_r)
    yb = n_b * cos_l * math.sin(lon_r)
    zb = n_b * (1.0 - e2_b) * sin_l

    scale = 1.0 + ds
    xw = dx + scale * (xb + rz * yb - ry * zb)
    yw = dy + scale * (-rz * xb + yb + rx * zb)
    zw = dz + scale * (ry * xb - rx * yb + zb)

    e2_w = 2.0 * _GRS80_F - _GRS80_F * _GRS80_F
    p = math.hypot(xw, yw)
    lon_w = math.atan2(yw, xw)
    lat_w = math.atan2(zw, p * (1.0 - e2_w))
    for _ in range(5):
        nw = _GRS80_A / math.sqrt(1.0 - e2_w * math.sin(lat_w) ** 2)
        lat_w = math.atan2(zw + e2_w * nw * math.sin(lat_w), p)
    return (math.degrees(lon_w), math.degrees(lat_w))


def transform_xy_to_wgs84(x: float, y: float, crs: str) -> tuple[float, float]:
    c = crs.upper()
    if c == "EPSG:4326":
        return (x, y)
    if c in ("EPSG:3857", "EPSG:900913"):
        lon = (x / 20037508.34) * 180.0
        lat = math.degrees(2.0 * math.atan(math.exp((y / 20037508.34) * math.pi)) - math.pi / 2.0)
        return (lon, lat)
    if c == "EPSG:5179":
        return tm_to_wgs84(x, y, _GRS80_A, _GRS80_F, 38.0, 127.5, 0.9996, 1000000.0, 2000000.0)
    if c == "EPSG:5186":
        return tm_to_wgs84(x, y, _GRS80_A, _GRS80_F, 38.0, 127.0, 1.0, 200000.0, 600000.0)
    if c == "EPSG:5181":
        return tm_to_wgs84(x, y, _GRS80_A, _GRS80_F, 38.0, 127.0, 1.0, 200000.0, 500000.0)
    if c == "EPSG:5185":
        return tm_to_wgs84(x, y, _GRS80_A, _GRS80_F, 38.0, 125.0, 1.0, 200000.0, 600000.0)
    if c == "EPSG:5187":
        return tm_to_wgs84(x, y, _GRS80_A, _GRS80_F, 38.0, 129.0, 1.0, 200000.0, 600000.0)
    if c == "EPSG:5174":
        lon_b, lat_b = tm_to_wgs84(
            x, y, _BESSEL_A, _BESSEL_F, 38.0, 127.00289027777778, 1.0, 200000.0, 500000.0
        )
        return _bessel_to_wgs84_geodetic(lon_b, lat_b)
    return (x, y)


def tm_to_wgs84(
    x: float,
    y: float,
    a: float,
    f: float,
    lat0_deg: float,
    lon0_deg: float,
    k0: float,
    fe: float,
    fn: float,
) -> tuple[float, float]:
    return tm_to_geodetic(x, y, a, f, lat0_deg, lon0_deg, k0, fe, fn)


def detect_crs_from_prj_and_coords(prj_text: str, sample_x: float, sample_y: float) -> str:
    txt = (prj_text or "").upper()
    if "124" <= str(int(sample_x)) <= "133" and 32.0 <= sample_y <= 39.5:
        return "EPSG:4326"
    if 120.0 <= sample_x <= 135.0 and 30.0 <= sample_y <= 43.0:
        return "EPSG:4326"
    if abs(sample_x) > 5_000_000:
        return "EPSG:3857"
    if "5179" in txt or ("127.5" in txt and "2000000" in txt):
        return "EPSG:5179"
    if "5174" in txt or ("BESSEL" in txt and "127.00289" in txt):
        return "EPSG:5174"
    if "5186" in txt or ("600000" in txt and ("127" in txt or "CENTRAL" in txt)):
        return "EPSG:5186"
    if "5185" in txt or ("600000" in txt and "125" in txt):
        return "EPSG:5185"
    if "5187" in txt or ("600000" in txt and "129" in txt):
        return "EPSG:5187"
    if "5181" in txt or ("500000" in txt and "GRS" in txt):
        return "EPSG:5181"
    if "BESSEL" in txt:
        return "EPSG:5174"
    # 좌표 크기 기반 자동 추론
    if 650_000 <= sample_x <= 1_450_000 and 1_400_000 <= sample_y <= 2_300_000:
        return "EPSG:5179"
    if 50_000 <= sample_x <= 500_000 and 450_000 <= sample_y <= 750_000:
        return "EPSG:5186"
    if 50_000 <= sample_x <= 500_000 and 350_000 <= sample_y < 450_000:
        return "EPSG:5181"
    return "EPSG:5186"


# =============================================================================
# 2. 순수 Python Shapefile(.shp/.dbf/.prj/.zip) & GeoJSON 파서 (C-확장 무의존!)
# =============================================================================
def _decode_kr_bytes(raw: bytes) -> str:
    cleaned = raw.rstrip(b"\x00 ")
    if not cleaned:
        return ""
    for enc in ("utf-8", "cp949", "euc-kr", "latin1"):
        try:
            return cleaned.decode(enc).strip()
        except Exception:
            continue
    return cleaned.decode("utf-8", errors="ignore").strip()


def _parse_dbf_bytes(dbf_bytes: bytes) -> list[dict[str, Any]]:
    if len(dbf_bytes) < 33:
        return []
    num_records, header_len, record_len = struct.unpack("<IHH", dbf_bytes[4:12])
    fields: list[tuple[str, str, int]] = []
    pos = 32
    while pos < header_len - 1 and pos + 32 <= len(dbf_bytes):
        if dbf_bytes[pos] == 0x0D:
            break
        fname = _decode_kr_bytes(dbf_bytes[pos : pos + 11])
        ftype = chr(dbf_bytes[pos + 11])
        flen = dbf_bytes[pos + 16]
        fields.append((fname, ftype, flen))
        pos += 32

    records: list[dict[str, Any]] = []
    rec_start = header_len
    for i in range(num_records):
        off = rec_start + i * record_len
        if off + record_len > len(dbf_bytes):
            break
        if dbf_bytes[off] == 0x2A:  # deleted record
            records.append({})
            continue
        cursor = off + 1
        row: dict[str, Any] = {}
        for fname, ftype, flen in fields:
            val_raw = dbf_bytes[cursor : cursor + flen]
            cursor += flen
            s_val = _decode_kr_bytes(val_raw)
            if ftype in ("N", "F"):
                if s_val == "":
                    row[fname] = None
                else:
                    try:
                        row[fname] = float(s_val) if "." in s_val else int(s_val)
                    except ValueError:
                        row[fname] = s_val
            else:
                row[fname] = s_val
        records.append(row)
    return records


def _parse_shp_polygon_bytes(shp_bytes: bytes) -> list[list[list[tuple[float, float]]]]:
    """ESRI Shapefile(.shp) 폴리곤 레코드를 읽어 레코드별 링 리스트로 반환합니다."""
    if len(shp_bytes) < 100:
        return []
    pos = 100
    n_bytes = len(shp_bytes)
    geoms: list[list[list[tuple[float, float]]]] = []

    while pos + 8 <= n_bytes:
        _rec_num, content_words = struct.unpack(">II", shp_bytes[pos : pos + 8])
        pos += 8
        content_len = content_words * 2
        if pos + content_len > n_bytes:
            break
        rec = shp_bytes[pos : pos + content_len]
        pos += content_len
        if len(rec) < 4:
            geoms.append([])
            continue
        shape_type = struct.unpack("<i", rec[0:4])[0]
        if shape_type not in (5, 15, 25) or len(rec) < 44:
            geoms.append([])
            continue
        num_parts, num_points = struct.unpack("<ii", rec[36:44])
        parts_end = 44 + 4 * num_parts
        pts_end = parts_end + 16 * num_points
        if pts_end > len(rec) or num_parts <= 0 or num_points < 3:
            geoms.append([])
            continue
        part_indices = list(struct.unpack(f"<{num_parts}i", rec[44:parts_end]))
        part_indices.append(num_points)
        pts_flat = struct.unpack(f"<{num_points * 2}d", rec[parts_end:pts_end])
        rings: list[list[tuple[float, float]]] = []
        for p_idx in range(num_parts):
            a_i = part_indices[p_idx]
            b_i = part_indices[p_idx + 1]
            ring = [(pts_flat[2 * k], pts_flat[2 * k + 1]) for k in range(a_i, b_i)]
            if len(ring) >= 3:
                rings.append(ring)
        geoms.append(rings)
    return geoms


def parse_jibun_and_jimok(jibun_raw: str, pnu: str = "", explicit_jimok: str = "") -> tuple[int, int, str, str]:
    """
    연속지적도의 '1465-3 대', '387-48대', '산12-1 임', '1465-12 도' 문자열 및 PNU에서
    (본번, 부번, 지목약칭, 표시용 단축지번)을 정확히 추출합니다.
    """
    txt = (jibun_raw or "").strip()
    jimok = (explicit_jimok or "").strip()
    if jimok and len(jimok) > 1:
        if "도로" in jimok:
            jimok = "도"
        elif "대지" in jimok:
            jimok = "대"
        else:
            jimok = jimok[0]

    if not jimok and txt:
        last_ch = txt[-1]
        if last_ch in KR_JIMOK_SHORT_SET:
            jimok = last_ch
            txt = txt[:-1].strip()

    bonbun, bubun = 0, 0
    m = re.search(r"(\d+)\s*-\s*(\d+)", txt)
    if m:
        bonbun, bubun = int(m.group(1)), int(m.group(2))
    else:
        m2 = re.search(r"(\d+)", txt)
        if m2:
            bonbun = int(m2.group(1))

    if bonbun == 0 and len(pnu) >= 19 and pnu[11:19].isdigit():
        bonbun = int(pnu[11:15])
        bubun = int(pnu[15:19])

    if not jimok:
        jimok = "대"

    is_san = (len(pnu) >= 11 and pnu[10] == "2") or ("산" in (jibun_raw or ""))
    prefix = "산" if is_san else ""
    num_part = f"{prefix}{bonbun}-{bubun}" if bubun > 0 else f"{prefix}{bonbun}"
    short_jibun = f"{num_part} {jimok}" if jimok == "도" else num_part
    return bonbun, bubun, jimok, short_jibun


def _extract_outer_rings_4326(geom: dict[str, Any]) -> list[list[tuple[float, float]]]:
    """GeoJSON Polygon / MultiPolygon에서 외곽 링 목록을 (lon, lat) 튜플로 추출합니다."""
    gtype = geom.get("type", "")
    coords = geom.get("coordinates") or []
    rings: list[list[tuple[float, float]]] = []
    if gtype == "Polygon" and coords and coords[0]:
        r = [(float(pt[0]), float(pt[1])) for pt in coords[0]]
        if len(r) >= 3:
            rings.append(r)
    elif gtype == "MultiPolygon":
        for poly in coords:
            if poly and poly[0]:
                r = [(float(pt[0]), float(pt[1])) for pt in poly[0]]
                if len(r) >= 3:
                    rings.append(r)
    return rings


def _point_in_ring(x: float, y: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


# =============================================================================
# 3. 환경변수(.env) 실데이터 API 키 관리 및 V-World + 공공데이터포털 + 로컬 SHP 통합 프로바이더
# =============================================================================
def load_env_map() -> dict[str, str]:
    env_map: dict[str, str] = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            env_map[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("VWORLD_API_KEY", "VWORLD_DOMAIN", "PUBLIC_DATA_API_KEY"):
        if os.environ.get(k):
            env_map[k] = os.environ[k].strip()
    return env_map


def save_env_keys(
    vworld_api_key: str | None = None,
    vworld_domain: str | None = None,
    public_data_api_key: str | None = None,
) -> None:
    lines: list[str] = []
    if ENV_FILE.exists():
        lines = ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()

    updates: dict[str, str] = {}
    if vworld_api_key is not None:
        updates["VWORLD_API_KEY"] = vworld_api_key.strip()
    if vworld_domain is not None:
        updates["VWORLD_DOMAIN"] = vworld_domain.strip() or "http://localhost"
    if public_data_api_key is not None:
        updates["PUBLIC_DATA_API_KEY"] = public_data_api_key.strip()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    ENV_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _http_get_json(url: str, timeout: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "kr-far-analyzer/5.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    return json.loads(raw)


class RealCadastralProvider:
    """
    100% 실제 연속지적도(V-World 공식 API + 공식 SHP/GeoJSON 로컬 파일) 및
    토지특성·토지소유(지분쪼개기 공유인수)·건축물대장(건축HUB) 통합 제공자.
    """

    _CBND_TILE_LON = 0.0040  # ~350m
    _CBND_TILE_LAT = 0.0030  # ~330m
    _ZONE_TILE_LON = 0.0080
    _ZONE_TILE_LAT = 0.0060

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.vworld_api_key: str = ""
        self.vworld_domain: str = "http://localhost"
        self.public_data_api_key: str = ""

        # 메모리 캐시
        self._vworld_cbnd_tiles: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self._vworld_zoning_tiles: dict[tuple[int, int], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
        self._vworld_ned_tiles: dict[tuple[int, int], dict[str, dict[str, Any]]] = {}
        self._hub_bun_mem: dict[str, dict[str, dict[str, Any]]] = {}
        self._hub_atch_done_mem: set[str] = set()
        self._hub_atch_links: dict[str, dict[str, Any]] = {}
        self._hub_rate_lock = threading.Lock()
        self._hub_last_req_ts: float = 0.0
        self._hub_cooldown_until: float = 0.0
        self._enrichment_mem: dict[str, dict[str, Any]] = {}

        if HUB_ATCH_LINKS_FILE.exists():
            try:
                loaded_links = json.loads(HUB_ATCH_LINKS_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded_links, dict):
                    self._hub_atch_links = loaded_links
            except Exception:
                pass

        # 로컬 공식 SHP / GeoJSON 데이터 인덱스
        self._local_parcels: list[dict[str, Any]] = []
        self._local_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._local_files_loaded: list[str] = []
        self._local_bounds: tuple[float, float, float, float] | None = None

        self._last_vworld_error: str = ""
        self.reload_from_env()
        self.scan_and_load_local_files()

    def reload_from_env(self) -> None:
        with self._lock:
            env = load_env_map()
            vk = env.get("VWORLD_API_KEY", "").strip()
            if vk.lower().startswith("your_") or vk == "":
                vk = ""
            pk = env.get("PUBLIC_DATA_API_KEY", "").strip()
            if pk.lower().startswith("your_") or pk == "":
                pk = ""
            vd = env.get("VWORLD_DOMAIN", "").strip() or "http://localhost"
            self.vworld_api_key = vk
            self.vworld_domain = vd
            self.public_data_api_key = pk

    def update_credentials(
        self,
        vworld_api_key: str | None = None,
        vworld_domain: str | None = None,
        public_data_api_key: str | None = None,
    ) -> dict[str, Any]:
        save_env_keys(vworld_api_key, vworld_domain, public_data_api_key)
        with self._lock:
            self.reload_from_env()
            self._vworld_cbnd_tiles.clear()
            self._vworld_zoning_tiles.clear()
            self._vworld_ned_tiles.clear()
            self._last_vworld_error = ""
        return self.get_status()

    @property
    def has_vworld(self) -> bool:
        return bool(self.vworld_api_key)

    @property
    def has_local_cadastral(self) -> bool:
        return len(self._local_parcels) > 0

    @property
    def active_mode(self) -> str:
        if self.has_vworld and self.has_local_cadastral:
            return "VWORLD_AND_LOCAL_REAL"
        if self.has_vworld:
            return "VWORLD_REAL"
        if self.has_local_cadastral:
            return "LOCAL_SHP_REAL"
        return "UNCONFIGURED"

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.active_mode,
                "is_real_data_connected": self.active_mode != "UNCONFIGURED",
                "vworld_configured": self.has_vworld,
                "vworld_domain": self.vworld_domain,
                "vworld_key_masked": (
                    f"{self.vworld_api_key[:6]}...{self.vworld_api_key[-4:]}"
                    if len(self.vworld_api_key) >= 12
                    else ("설정됨" if self.has_vworld else "")
                ),
                "public_data_configured": bool(self.public_data_api_key),
                "public_data_key_masked": (
                    f"{self.public_data_api_key[:6]}...{self.public_data_api_key[-4:]}"
                    if len(self.public_data_api_key) >= 12
                    else ("설정됨" if self.public_data_api_key else "")
                ),
                "local_files": list(self._local_files_loaded),
                "local_parcel_count": len(self._local_parcels),
                "local_bounds": list(self._local_bounds) if self._local_bounds else None,
                "last_error": self._last_vworld_error,
            }

    def _parse_cbnd_raw_features(self, raw_features: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parsed_list: list[dict[str, Any]] = []
        seen_pnu: set[str] = set()
        for f in raw_features:
            props = f.get("properties") or {}
            geom = f.get("geometry") or {}
            pnu = str(props.get("pnu") or "").strip()
            if not pnu or pnu in seen_pnu:
                continue
            rings = _extract_outer_rings_4326(geom)
            if not rings:
                continue
            primary_ring = max(rings, key=lambda r: len(r))
            seen_pnu.add(pnu)

            jibun_raw = str(props.get("jibun") or "").strip()
            addr = str(props.get("addr") or "").strip()
            bonbun, bubun, jimok_nm, short_jibun = parse_jibun_and_jimok(jibun_raw, pnu)

            dong_nm = ""
            if addr:
                for tk in addr.split():
                    if tk.endswith(("동", "가", "읍", "면", "리")):
                        dong_nm = tk
            jiga_val = 0
            try:
                jiga_val = int(float(str(props.get("jiga") or "0").replace(",", "")))
            except ValueError:
                jiga_val = 0

            gosi_ym = ""
            gy = str(props.get("gosi_year") or "").strip()
            gm = str(props.get("gosi_month") or "").strip()
            if gy:
                gosi_ym = f"{gy}.{gm.zfill(2)}" if gm else gy

            parsed_list.append(
                {
                    "pnu": pnu,
                    "addr": addr,
                    "dong_nm": dong_nm or "법정동",
                    "bonbun": bonbun,
                    "bubun": bubun,
                    "jibun_raw": jibun_raw,
                    "short_jibun": short_jibun,
                    "jimok_nm": jimok_nm,
                    "is_road": jimok_nm == "도",
                    "jiga": jiga_val,
                    "gosi_ym": gosi_ym,
                    "ring_4326": [[round(pt[0], 7), round(pt[1], 7)] for pt in primary_ring],
                    "all_rings_4326": [
                        [[round(pt[0], 7), round(pt[1], 7)] for pt in r] for r in rings
                    ],
                    "data_source": "VWORLD_LP_PA_CBND_BUBUN",
                }
            )
        return parsed_list

    def _parse_zoning_raw_features(self, features: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for f in features:
            props = f.get("properties") or {}
            rings = _extract_outer_rings_4326(f.get("geometry") or {})
            for r in rings:
                xs = [p[0] for p in r]
                ys = [p[1] for p in r]
                out.append(
                    {
                        "ucode": str(props.get("ucode") or props.get("mnum") or "").strip(),
                        "uname": str(props.get("uname") or props.get("dgm_nm") or "").strip(),
                        "bbox": [min(xs), min(ys), max(xs), max(ys)],
                        "ring": [[round(p[0], 6), round(p[1], 6)] for p in r],
                    }
                )
        return out

    def _parse_ned_wfs_rows(
        self,
        age_rows: list[dict[str, Any]],
        pos_rows: list[dict[str, Any]],
        land_rows: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}

        def _ensure(pnu: str) -> dict[str, Any]:
            rec = merged.get(pnu)
            if rec is None:
                rec = {"pnu": pnu, "enriched": True, "wfs_enriched": True, "sources": []}
                merged[pnu] = rec
            return rec

        for r in land_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) != 19:
                continue
            rec = _ensure(pnu)
            if "VWorld 토지특성(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 토지특성(WFS)")
            if r.get("lndcgr_code_nm"):
                rec["jimok_nm"] = str(r["lndcgr_code_nm"]).strip()
            if r.get("lndpcl_ar"):
                try:
                    v = float(r["lndpcl_ar"])
                    if v > 0:
                        rec["land_area_m2"] = round(v, 2)
                except (TypeError, ValueError):
                    pass
            if r.get("pblntf_pclnd"):
                try:
                    v = int(float(r["pblntf_pclnd"]))
                    if v > 0:
                        rec["official_price_per_m2"] = v
                except (TypeError, ValueError):
                    pass
            zn = str(r.get("prpos_area_1_nm") or "").strip()
            if zn and zn != "지정되지않음":
                rec["zoning_name"] = zn
                if zn in KR_ZONING_NAME_TO_CODE:
                    rec["zoning_code"] = KR_ZONING_NAME_TO_CODE[zn]
            if r.get("lad_use_sittn_nm"):
                rec["land_use_status"] = str(r["lad_use_sittn_nm"]).strip()

        for r in pos_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) != 19:
                continue
            rec = _ensure(pnu)
            if "VWorld 토지소유(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 토지소유(WFS)")
            lbl = str(r.get("lbl") or r.get("posesn_se_code_nm") or "").strip()
            if lbl:
                rec["posesn_se_nm"] = lbl
            cnrs = r.get("cnrs_psn_co")
            if cnrs is not None and str(cnrs).strip() != "":
                try:
                    rec["owner_count"] = max(1, int(float(str(cnrs))))
                except (TypeError, ValueError):
                    pass
            if "land_area_m2" not in rec and r.get("lndpcl_ar"):
                try:
                    v = float(r["lndpcl_ar"])
                    if v > 0:
                        rec["land_area_m2"] = round(v, 2)
                except (TypeError, ValueError):
                    pass

        blds_by_pnu: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in age_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) == 19:
                blds_by_pnu[pnu].append(r)

        for pnu, brows in blds_by_pnu.items():
            rec = _ensure(pnu)
            if "VWorld 건축물연령(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 건축물연령(WFS)")
            rec["has_building"] = True
            rec["dong_count"] = len(brows)
            names = [
                str(r.get("buld_nm") or r.get("buld_dong_nm") or "").strip()
                for r in brows
                if (r.get("buld_nm") or r.get("buld_dong_nm"))
            ]
            if names:
                rec["bld_nm"] = names[0]
            purps = [
                str(r.get("main_prpos_code_nm") or "").strip()
                for r in brows
                if r.get("main_prpos_code_nm")
            ]
            if purps:
                rec["main_purps_cd_nm"] = purps[0]
            aprv_dates = [
                re.sub(r"[^0-9]", "", str(r.get("use_confm_de") or r.get("use_aprv_de") or ""))
                for r in brows
                if (r.get("use_confm_de") or r.get("use_aprv_de"))
            ]
            aprv_dates = [x for x in aprv_dates if len(x) >= 4]
            if aprv_dates:
                aprv_dates.sort()
                rec["use_apr_day"] = aprv_dates[0].ljust(8, "0")[:8]
            ages: list[int] = []
            for r in brows:
                ba = r.get("buld_age")
                if ba is not None and str(ba).strip() != "":
                    try:
                        ages.append(max(0, int(float(str(ba)))))
                    except (TypeError, ValueError):
                        pass
            if ages:
                rec["building_age"] = max(ages)
            tot_sum = 0.0
            far_est_sum = 0.0
            max_grnd = 0
            max_ugrnd = 0
            for r in brows:
                try:
                    t_ar = float(r.get("buld_totar") or 0.0)
                except (TypeError, ValueError):
                    t_ar = 0.0
                try:
                    g_fl = int(float(r.get("ground_floor_co") or 0))
                except (TypeError, ValueError):
                    g_fl = 0
                try:
                    u_fl = int(float(r.get("undgrnd_floor_co") or 0))
                except (TypeError, ValueError):
                    u_fl = 0
                tot_sum += t_ar
                if t_ar > 0:
                    if g_fl > 0 and u_fl > 0:
                        far_est_sum += t_ar * (g_fl / float(g_fl + u_fl))
                    else:
                        far_est_sum += t_ar
                max_grnd = max(max_grnd, g_fl)
                max_ugrnd = max(max_ugrnd, u_fl)
            if tot_sum > 0:
                rec["tot_area_m2"] = round(tot_sum, 2)
                rec["far_calc_area_m2"] = round(far_est_sum, 2)
            if max_grnd > 0:
                rec["grnd_flr_cnt"] = max_grnd
            if max_ugrnd > 0:
                rec["ugrnd_flr_cnt"] = max_ugrnd
        return merged

    def get_missing_vworld_tiles_for_bbox(
        self, min_lon: float, min_lat: float, max_lon: float, max_lat: float
    ) -> dict[str, list[dict[str, Any]]]:
        """해외 클라우드 배포 시 로컬/볼륨 캐시에 없는 V-World 타일 목록을 브라우저 JSONP 수집용으로 반환합니다."""
        mid_lon = 0.5 * (min_lon + max_lon)
        mid_lat = 0.5 * (min_lat + max_lat)
        if (max_lon - min_lon) > 0.014 or (max_lat - min_lat) > 0.011:
            min_lon, max_lon = mid_lon - 0.0055, mid_lon + 0.0055
            min_lat, max_lat = mid_lat - 0.0042, mid_lat + 0.0042

        tx0 = int(math.floor(min_lon / self._CBND_TILE_LON))
        tx1 = int(math.floor(max_lon / self._CBND_TILE_LON))
        ty0 = int(math.floor(min_lat / self._CBND_TILE_LAT))
        ty1 = int(math.floor(max_lat / self._CBND_TILE_LAT))

        missing_cbnd: list[dict[str, Any]] = []
        for ty in range(ty0, ty1 + 1):
            for tx in range(tx0, tx1 + 1):
                has_cbnd = ((tx, ty) in self._vworld_cbnd_tiles) or (
                    REAL_CACHE_DIR / f"vworld_cbnd_{tx}_{ty}.json"
                ).exists()
                has_ned = ((tx, ty) in self._vworld_ned_tiles) or (
                    REAL_CACHE_DIR / f"vworld_ned_{tx}_{ty}.json"
                ).exists()
                if not has_cbnd or not has_ned:
                    missing_cbnd.append(
                        {
                            "tx": tx,
                            "ty": ty,
                            "need_cbnd": not has_cbnd,
                            "need_ned": not has_ned,
                            "bbox": [
                                round(tx * self._CBND_TILE_LON, 6),
                                round(ty * self._CBND_TILE_LAT, 6),
                                round((tx + 1) * self._CBND_TILE_LON, 6),
                                round((ty + 1) * self._CBND_TILE_LAT, 6),
                            ],
                        }
                    )

        zx0 = int(math.floor(min_lon / self._ZONE_TILE_LON))
        zx1 = int(math.floor(max_lon / self._ZONE_TILE_LON))
        zy0 = int(math.floor(min_lat / self._ZONE_TILE_LAT))
        zy1 = int(math.floor(max_lat / self._ZONE_TILE_LAT))
        missing_zoning: list[dict[str, Any]] = []
        for zy in range(zy0, zy1 + 1):
            for zx in range(zx0, zx1 + 1):
                has_z = ((zx, zy) in self._vworld_zoning_tiles) or (
                    REAL_CACHE_DIR / f"vworld_zoning_{zx}_{zy}.json"
                ).exists()
                if not has_z:
                    missing_zoning.append(
                        {
                            "tx": zx,
                            "ty": zy,
                            "bbox": [
                                round(zx * self._ZONE_TILE_LON, 6),
                                round(zy * self._ZONE_TILE_LAT, 6),
                                round((zx + 1) * self._ZONE_TILE_LON, 6),
                                round((zy + 1) * self._ZONE_TILE_LAT, 6),
                            ],
                        }
                    )
        return {"cbnd_tiles": missing_cbnd, "zoning_tiles": missing_zoning}

    def ingest_client_vworld_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """한국 접속 브라우저가 JSONP로 직접 수신한 V-World 실데이터를 파싱해 서버 영구 볼륨 캐시에 저장합니다."""
        ingested_cbnd = 0
        ingested_ned = 0
        ingested_zoning = 0

        for t in payload.get("cbnd_tiles") or []:
            tx, ty = int(t["tx"]), int(t["ty"])
            if "cbnd_features" in t and isinstance(t["cbnd_features"], list):
                parsed = self._parse_cbnd_raw_features(t["cbnd_features"])
                ingested_cbnd += len(parsed)
                if parsed:
                    try:
                        (REAL_CACHE_DIR / f"vworld_cbnd_{tx}_{ty}.json").write_text(
                            json.dumps(parsed, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                with self._lock:
                    self._vworld_cbnd_tiles[(tx, ty)] = parsed

            if any(k in t for k in ("age_props", "pos_props", "land_props")):
                merged = self._parse_ned_wfs_rows(
                    t.get("age_props") or [],
                    t.get("pos_props") or [],
                    t.get("land_props") or [],
                )
                ingested_ned += len(merged)
                if merged:
                    try:
                        (REAL_CACHE_DIR / f"vworld_ned_{tx}_{ty}.json").write_text(
                            json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
                            encoding="utf-8",
                        )
                    except Exception:
                        pass
                with self._lock:
                    self._vworld_ned_tiles[(tx, ty)] = merged

        for zt in payload.get("zoning_tiles") or []:
            zx, zy = int(zt["tx"]), int(zt["ty"])
            z_list = self._parse_zoning_raw_features(zt.get("zoning_features") or [])
            d_list = self._parse_zoning_raw_features(zt.get("dup_features") or [])
            ingested_zoning += len(z_list)
            if z_list or d_list:
                try:
                    (REAL_CACHE_DIR / f"vworld_zoning_{zx}_{zy}.json").write_text(
                        json.dumps(
                            {"zoning": z_list, "district_plans": d_list},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            with self._lock:
                self._vworld_zoning_tiles[(zx, zy)] = (z_list, d_list)

        self._last_vworld_error = ""
        return {
            "ok": True,
            "ingested_cbnd": ingested_cbnd,
            "ingested_ned": ingested_ned,
            "ingested_zoning": ingested_zoning,
        }

    # -------------------------------------------------------------------------
    # A. 브이월드(V-World) API 연결 테스트 (예술의전당 앞 서초구 삼성빌라 실필지 검증!)
    # -------------------------------------------------------------------------
    def test_vworld_connection(self, api_key: str, domain: str = "http://localhost") -> dict[str, Any]:
        key_c = (api_key or "").strip()
        dom_c = (domain or "http://localhost").strip()
        if not key_c:
            return {"ok": False, "error": "V-World API 키를 입력해 주세요."}

        # 예술의전당 앞 서초구 삼성빌라 일대 실제 연속지적도 10필지 즉시 조회 테스트
        params = urllib.parse.urlencode(
            {
                "service": "data",
                "request": "GetFeature",
                "data": "LP_PA_CBND_BUBUN",
                "key": key_c,
                "domain": dom_c,
                "format": "json",
                "crs": "EPSG:4326",
                "size": "10",
                "page": "1",
                "geometry": "true",
                "attribute": "true",
                "geomFilter": "BOX(127.0080,37.4785,127.0105,37.4805)",
            }
        )
        url = f"https://api.vworld.kr/req/data?{params}"
        try:
            res = _http_get_json(url, timeout=10.0)
            resp = res.get("response", {})
            status = resp.get("status", "ERROR")
            if status == "OK":
                feats = resp.get("result", {}).get("featureCollection", {}).get("features", [])
                samples = [
                    f"{f.get('properties', {}).get('addr', '')} ({f.get('properties', {}).get('jibun', '')})"
                    for f in feats[:5]
                ]
                return {
                    "ok": True,
                    "status": "OK",
                    "sample_count": len(feats),
                    "sample_parcels": samples,
                    "message": f"브이월드 연속지적도 연결 성공! (서초구 예술의전당 앞 실필지 {len(feats)}건 즉시 확인)",
                }
            err = resp.get("error", {})
            err_msg = err.get("text") or err.get("code") or str(resp)
            return {
                "ok": False,
                "status": status,
                "error": f"브이월드 응답 오류: {err_msg} (인증키 및 등록 도메인 '{dom_c}'을 확인해 주세요)",
            }
        except Exception as exc:
            return {"ok": False, "error": f"브이월드 API 통신 실패: {exc}"}

    # -------------------------------------------------------------------------
    # B. 브이월드 실제 연속지적도(LP_PA_CBND_BUBUN) & 용도지역(LT_C_UQ111) 조회
    # -------------------------------------------------------------------------
    def _fetch_vworld_cbnd_tile(self, tx: int, ty: int) -> list[dict[str, Any]]:
        if not self.has_vworld:
            return []
        with self._lock:
            if (tx, ty) in self._vworld_cbnd_tiles:
                return self._vworld_cbnd_tiles[(tx, ty)]

        cache_file = REAL_CACHE_DIR / f"vworld_cbnd_{tx}_{ty}.json"
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                with self._lock:
                    self._vworld_cbnd_tiles[(tx, ty)] = cached
                return cached
            except Exception:
                pass

        # 해외 클라우드 배포(VWORLD_CLIENT_DIRECT=true / PUBLIC_DEPLOYMENT=true) 시
        # 서버 직접 호출(502 차단) 대신 브라우저 JSONP 수집 후 영구 캐시 적재 경로를 사용합니다.
        if os.environ.get("PUBLIC_DEPLOYMENT", "").strip().lower() in ("1", "true", "yes"):
            return []

        min_lon = tx * self._CBND_TILE_LON
        max_lon = (tx + 1) * self._CBND_TILE_LON
        min_lat = ty * self._CBND_TILE_LAT
        max_lat = (ty + 1) * self._CBND_TILE_LAT

        raw_features: list[dict[str, Any]] = []
        page = 1
        max_pages = 3
        while page <= max_pages:
            params = urllib.parse.urlencode(
                {
                    "service": "data",
                    "request": "GetFeature",
                    "data": "LP_PA_CBND_BUBUN",
                    "key": self.vworld_api_key,
                    "domain": self.vworld_domain,
                    "format": "json",
                    "crs": "EPSG:4326",
                    "size": "1000",
                    "page": str(page),
                    "geometry": "true",
                    "attribute": "true",
                    "geomFilter": f"BOX({min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f})",
                }
            )
            url = f"https://api.vworld.kr/req/data?{params}"
            try:
                data = _http_get_json(url, timeout=12.0)
                resp = data.get("response", {})
                status = resp.get("status", "")
                if status == "NOT_FOUND":
                    break
                if status != "OK":
                    err_obj = resp.get("error", {})
                    self._last_vworld_error = err_obj.get("text") or err_obj.get("code") or status
                    break
                feats = resp.get("result", {}).get("featureCollection", {}).get("features", [])
                raw_features.extend(feats)
                self._last_vworld_error = ""
                total_pages = int(resp.get("page", {}).get("total", "1") or "1")
                if page >= total_pages or len(feats) < 1000:
                    break
                page += 1
            except Exception as exc:
                self._last_vworld_error = str(exc)
                break

        parsed_list: list[dict[str, Any]] = []
        seen_pnu: set[str] = set()
        for f in raw_features:
            props = f.get("properties") or {}
            geom = f.get("geometry") or {}
            pnu = str(props.get("pnu") or "").strip()
            if not pnu or pnu in seen_pnu:
                continue
            rings = _extract_outer_rings_4326(geom)
            if not rings:
                continue
            # MultiPolygon 중 가장 큰 외곽 링을 대표 링으로 하되, 전체 GeoJSON 원본 형상도 보존
            primary_ring = max(rings, key=lambda r: len(r))
            seen_pnu.add(pnu)

            jibun_raw = str(props.get("jibun") or "").strip()
            addr = str(props.get("addr") or "").strip()
            bonbun, bubun, jimok_nm, short_jibun = parse_jibun_and_jimok(jibun_raw, pnu)

            # 주소에서 법정동명 추출
            dong_nm = ""
            if addr:
                toks = addr.split()
                for tk in toks:
                    if tk.endswith(("동", "가", "읍", "면", "리")):
                        dong_nm = tk
            jiga_val = 0
            try:
                jiga_val = int(float(str(props.get("jiga") or "0").replace(",", "")))
            except ValueError:
                jiga_val = 0

            gosi_ym = ""
            gy = str(props.get("gosi_year") or "").strip()
            gm = str(props.get("gosi_month") or "").strip()
            if gy:
                gosi_ym = f"{gy}.{gm.zfill(2)}" if gm else gy

            parsed_list.append(
                {
                    "pnu": pnu,
                    "addr": addr,
                    "dong_nm": dong_nm or "법정동",
                    "bonbun": bonbun,
                    "bubun": bubun,
                    "jibun_raw": jibun_raw,
                    "short_jibun": short_jibun,
                    "jimok_nm": jimok_nm,
                    "is_road": jimok_nm == "도",
                    "jiga": jiga_val,
                    "gosi_ym": gosi_ym,
                    "ring_4326": [[round(pt[0], 7), round(pt[1], 7)] for pt in primary_ring],
                    "all_rings_4326": [
                        [[round(pt[0], 7), round(pt[1], 7)] for pt in r] for r in rings
                    ],
                    "data_source": "VWORLD_LP_PA_CBND_BUBUN",
                }
            )

        if parsed_list:
            try:
                cache_file.write_text(
                    json.dumps(parsed_list, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
            except Exception:
                pass
        with self._lock:
            self._vworld_cbnd_tiles[(tx, ty)] = parsed_list
        return parsed_list

    def _fetch_vworld_zoning_tile(
        self, tx: int, ty: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """브이월드 도시지역 용도지역(LT_C_UQ111) 및 지구단위계획(LT_C_UPISUQ161) 실제 폴리곤 조회."""
        if not self.has_vworld:
            return ([], [])
        with self._lock:
            if (tx, ty) in self._vworld_zoning_tiles:
                return self._vworld_zoning_tiles[(tx, ty)]

        cache_file = REAL_CACHE_DIR / f"vworld_zoning_{tx}_{ty}.json"
        if cache_file.exists():
            try:
                d = json.loads(cache_file.read_text(encoding="utf-8"))
                pair = (d.get("zoning", []), d.get("district_plans", []))
                with self._lock:
                    self._vworld_zoning_tiles[(tx, ty)] = pair
                return pair
            except Exception:
                pass

        if os.environ.get("PUBLIC_DEPLOYMENT", "").strip().lower() in ("1", "true", "yes"):
            return ([], [])

        min_lon = tx * self._ZONE_TILE_LON
        max_lon = (tx + 1) * self._ZONE_TILE_LON
        min_lat = ty * self._ZONE_TILE_LAT
        max_lat = (ty + 1) * self._ZONE_TILE_LAT
        box_str = f"BOX({min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f})"

        def _query_layer(layer_id: str) -> list[dict[str, Any]]:
            params = urllib.parse.urlencode(
                {
                    "service": "data",
                    "request": "GetFeature",
                    "data": layer_id,
                    "key": self.vworld_api_key,
                    "domain": self.vworld_domain,
                    "format": "json",
                    "crs": "EPSG:4326",
                    "size": "300",
                    "page": "1",
                    "geometry": "true",
                    "attribute": "true",
                    "geomFilter": box_str,
                }
            )
            try:
                res = _http_get_json(f"https://api.vworld.kr/req/data?{params}", timeout=10.0)
                resp = res.get("response", {})
                if resp.get("status") != "OK":
                    return []
                out: list[dict[str, Any]] = []
                for f in resp.get("result", {}).get("featureCollection", {}).get("features", []):
                    props = f.get("properties") or {}
                    rings = _extract_outer_rings_4326(f.get("geometry") or {})
                    for r in rings:
                        xs = [p[0] for p in r]
                        ys = [p[1] for p in r]
                        out.append(
                            {
                                "ucode": str(props.get("ucode") or props.get("mnum") or "").strip(),
                                "uname": str(props.get("uname") or props.get("dgm_nm") or "").strip(),
                                "bbox": [min(xs), min(ys), max(xs), max(ys)],
                                "ring": [[round(p[0], 6), round(p[1], 6)] for p in r],
                            }
                        )
                return out
            except Exception:
                return []

        zoning_list = _query_layer("LT_C_UQ111")
        dup_list = _query_layer("LT_C_UPISUQ161")
        pair = (zoning_list, dup_list)
        if zoning_list or dup_list:
            try:
                cache_file.write_text(
                    json.dumps(
                        {"zoning": zoning_list, "district_plans": dup_list},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass
        with self._lock:
            self._vworld_zoning_tiles[(tx, ty)] = pair
        return pair

    def lookup_real_zoning_for_point(
        self, lon: float, lat: float
    ) -> tuple[str, str, bool, str]:
        """실제 브이월드 용도지역(LT_C_UQ111)·지구단위계획(LT_C_UPISUQ161) 폴리곤에서 필지 중심점 판정."""
        if not self.has_vworld:
            return ("", "", False, "")
        tx = int(math.floor(lon / self._ZONE_TILE_LON))
        ty = int(math.floor(lat / self._ZONE_TILE_LAT))
        zoning_list, dup_list = self._fetch_vworld_zoning_tile(tx, ty)

        z_code, z_name = "", ""
        for zp in zoning_list:
            b = zp["bbox"]
            if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
                ring_t = [(p[0], p[1]) for p in zp["ring"]]
                if _point_in_ring(lon, lat, ring_t):
                    uc = zp["ucode"]
                    un = zp["uname"]
                    if not uc.startswith("UQ") and un in KR_ZONING_NAME_TO_CODE:
                        uc = KR_ZONING_NAME_TO_CODE[un]
                    # 세부 용도지역(예: UQA122 제2종일반주거) 우선
                    if len(uc) >= 6 or not z_code:
                        z_code = uc[:6] if uc.startswith("UQ") else z_code
                        z_name = un or z_name
                        if len(z_code) == 6:
                            break

        is_dup, dup_nm = False, ""
        for dp in dup_list:
            b = dp["bbox"]
            if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
                ring_t = [(p[0], p[1]) for p in dp["ring"]]
                if _point_in_ring(lon, lat, ring_t):
                    is_dup = True
                    dup_nm = dp["uname"] or "지구단위계획구역"
                    break

        return (z_code, z_name, is_dup, dup_nm)

    def _fetch_vworld_ned_tile(self, tx: int, ty: int) -> dict[str, dict[str, Any]]:
        """
        브이월드 국가중점데이터 WFS 3종을 타일 BBOX 단위로 병렬 일괄 조회합니다.
        - getBuildingAgeWFS (dt_d196): 실제 건축물명·사용승인일·노후도(연한)·연면적·층수·주용도
        - getPossessionWFS (dt_d160): 실제 소유구분(국공유/개인/법인) 및 등기 공유인수(지분쪼개기)
        - getLandCharacteristicsWFS (dt_d194): 실제 대장면적·개별공시지가·용도지역·지목
        """
        if not self.has_vworld:
            return {}
        with self._lock:
            if (tx, ty) in self._vworld_ned_tiles:
                return self._vworld_ned_tiles[(tx, ty)]

        cache_file = REAL_CACHE_DIR / f"vworld_ned_{tx}_{ty}.json"
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, dict):
                    with self._lock:
                        self._vworld_ned_tiles[(tx, ty)] = cached
                    return cached
            except Exception:
                pass

        if os.environ.get("PUBLIC_DEPLOYMENT", "").strip().lower() in ("1", "true", "yes"):
            return {}

        min_lon = tx * self._CBND_TILE_LON
        max_lon = (tx + 1) * self._CBND_TILE_LON
        min_lat = ty * self._CBND_TILE_LAT
        max_lat = (ty + 1) * self._CBND_TILE_LAT
        # WFS 1.1.0 EPSG:4326 축 순서: (min_lat, min_lon, max_lat, max_lon)
        bbox_wfs = f"{min_lat:.6f},{min_lon:.6f},{max_lat:.6f},{max_lon:.6f},EPSG:4326"

        def _query_wfs(endpoint: str, typename: str) -> list[dict[str, Any]]:
            qs = urllib.parse.urlencode(
                {
                    "key": self.vworld_api_key,
                    "domain": self.vworld_domain,
                    "typename": typename,
                    "bbox": bbox_wfs,
                    "srsName": "EPSG:4326",
                    "output": "application/json",
                    "maxFeatures": "1000",
                }
            )
            try:
                res = _http_get_json(f"https://api.vworld.kr/ned/wfs/{endpoint}?{qs}", timeout=10.0)
                feats = res.get("features") or []
                return [f.get("properties") or {} for f in feats if isinstance(f, dict)]
            except Exception:
                return []

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_age = pool.submit(_query_wfs, "getBuildingAgeWFS", "dt_d196")
            f_pos = pool.submit(_query_wfs, "getPossessionWFS", "dt_d160")
            f_land = pool.submit(_query_wfs, "getLandCharacteristicsWFS", "dt_d194")
            age_rows = f_age.result()
            pos_rows = f_pos.result()
            land_rows = f_land.result()

        merged: dict[str, dict[str, Any]] = {}

        def _ensure(pnu: str) -> dict[str, Any]:
            rec = merged.get(pnu)
            if rec is None:
                rec = {"pnu": pnu, "enriched": True, "wfs_enriched": True, "sources": []}
                merged[pnu] = rec
            return rec

        # 1) 토지특성 (dt_d194)
        for r in land_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) != 19:
                continue
            rec = _ensure(pnu)
            if "VWorld 토지특성(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 토지특성(WFS)")
            if r.get("lndcgr_code_nm"):
                rec["jimok_nm"] = str(r["lndcgr_code_nm"]).strip()
            if r.get("lndpcl_ar"):
                try:
                    v = float(r["lndpcl_ar"])
                    if v > 0:
                        rec["land_area_m2"] = round(v, 2)
                except (TypeError, ValueError):
                    pass
            if r.get("pblntf_pclnd"):
                try:
                    v = int(float(r["pblntf_pclnd"]))
                    if v > 0:
                        rec["official_price_per_m2"] = v
                except (TypeError, ValueError):
                    pass
            zn = str(r.get("prpos_area_1_nm") or "").strip()
            if zn and zn != "지정되지않음":
                rec["zoning_name"] = zn
                if zn in KR_ZONING_NAME_TO_CODE:
                    rec["zoning_code"] = KR_ZONING_NAME_TO_CODE[zn]
            if r.get("lad_use_sittn_nm"):
                rec["land_use_status"] = str(r["lad_use_sittn_nm"]).strip()

        # 2) 토지소유정보 (dt_d160) — 도로 필지 지분쪼개기 공유인수 실시간 반영!
        for r in pos_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) != 19:
                continue
            rec = _ensure(pnu)
            if "VWorld 토지소유(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 토지소유(WFS)")
            lbl = str(r.get("lbl") or r.get("posesn_se_code_nm") or "").strip()
            if lbl:
                rec["posesn_se_nm"] = lbl
            cnrs = r.get("cnrs_psn_co")
            if cnrs is not None and str(cnrs).strip() != "":
                try:
                    rec["owner_count"] = max(1, int(float(str(cnrs))))
                except (TypeError, ValueError):
                    pass
            if "land_area_m2" not in rec and r.get("lndpcl_ar"):
                try:
                    v = float(r["lndpcl_ar"])
                    if v > 0:
                        rec["land_area_m2"] = round(v, 2)
                except (TypeError, ValueError):
                    pass

        # 3) 건축물연령 (dt_d196) — PNU별 복수 동 집계!
        blds_by_pnu: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in age_rows:
            pnu = str(r.get("pnu") or "").strip()
            if len(pnu) == 19:
                blds_by_pnu[pnu].append(r)

        for pnu, brows in blds_by_pnu.items():
            rec = _ensure(pnu)
            if "VWorld 건축물연령(WFS)" not in rec["sources"]:
                rec["sources"].append("VWorld 건축물연령(WFS)")
            rec["has_building"] = True
            rec["dong_count"] = len(brows)
            names = [
                str(r.get("buld_nm") or r.get("buld_dong_nm") or "").strip()
                for r in brows
                if (r.get("buld_nm") or r.get("buld_dong_nm"))
            ]
            if names:
                rec["bld_nm"] = names[0]
            purps = [
                str(r.get("main_prpos_code_nm") or "").strip()
                for r in brows
                if r.get("main_prpos_code_nm")
            ]
            if purps:
                rec["main_purps_cd_nm"] = purps[0]

            aprv_dates = [
                re.sub(r"[^0-9]", "", str(r.get("use_confm_de") or r.get("use_aprv_de") or ""))
                for r in brows
                if (r.get("use_confm_de") or r.get("use_aprv_de"))
            ]
            aprv_dates = [x for x in aprv_dates if len(x) >= 4]
            if aprv_dates:
                aprv_dates.sort()
                rec["use_apr_day"] = aprv_dates[0].ljust(8, "0")[:8]

            ages: list[int] = []
            for r in brows:
                ba = r.get("buld_age")
                if ba is not None and str(ba).strip() != "":
                    try:
                        ages.append(max(0, int(float(str(ba)))))
                    except (TypeError, ValueError):
                        pass
            if ages:
                rec["building_age"] = max(ages)

            tot_sum = 0.0
            far_est_sum = 0.0
            max_grnd = 0
            max_ugrnd = 0
            for r in brows:
                try:
                    t_ar = float(r.get("buld_totar") or 0.0)
                except (TypeError, ValueError):
                    t_ar = 0.0
                try:
                    g_fl = int(float(r.get("ground_floor_co") or 0))
                except (TypeError, ValueError):
                    g_fl = 0
                try:
                    u_fl = int(float(r.get("undgrnd_floor_co") or 0))
                except (TypeError, ValueError):
                    u_fl = 0
                tot_sum += t_ar
                if t_ar > 0:
                    # 지하층 면적 제외 근사치 (상세 클릭·분석 시 건축HUB 표제부 vlRatEstmTotArea로 정확 대체)
                    if g_fl > 0 and u_fl > 0:
                        far_est_sum += t_ar * (g_fl / float(g_fl + u_fl))
                    else:
                        far_est_sum += t_ar
                max_grnd = max(max_grnd, g_fl)
                max_ugrnd = max(max_ugrnd, u_fl)

            if tot_sum > 0:
                rec["tot_area_m2"] = round(tot_sum, 2)
                rec["far_calc_area_m2"] = round(far_est_sum, 2)
            if max_grnd > 0:
                rec["grnd_flr_cnt"] = max_grnd
            if max_ugrnd > 0:
                rec["ugrnd_flr_cnt"] = max_ugrnd

        if merged:
            try:
                cache_file.write_text(
                    json.dumps(merged, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
            except Exception:
                pass
        with self._lock:
            self._vworld_ned_tiles[(tx, ty)] = merged
        return merged

    def get_wfs_enrichment_for_bbox(
        self, min_lon: float, min_lat: float, max_lon: float, max_lat: float
    ) -> dict[str, dict[str, Any]]:
        """현재 뷰포트 BBOX의 모든 필지에 대한 V-World NED WFS 실속성을 타일 캐시/병렬 조회로 반환합니다."""
        if not self.has_vworld:
            return {}
        mid_lon = 0.5 * (min_lon + max_lon)
        mid_lat = 0.5 * (min_lat + max_lat)
        if (max_lon - min_lon) > 0.014 or (max_lat - min_lat) > 0.011:
            min_lon, max_lon = mid_lon - 0.0055, mid_lon + 0.0055
            min_lat, max_lat = mid_lat - 0.0042, mid_lat + 0.0042

        tx0 = int(math.floor(min_lon / self._CBND_TILE_LON))
        tx1 = int(math.floor(max_lon / self._CBND_TILE_LON))
        ty0 = int(math.floor(min_lat / self._CBND_TILE_LAT))
        ty1 = int(math.floor(max_lat / self._CBND_TILE_LAT))
        tiles = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
        if not tiles:
            return {}

        out: dict[str, dict[str, Any]] = {}
        if len(tiles) == 1:
            out.update(self._fetch_vworld_ned_tile(*tiles[0]))
            return out

        with ThreadPoolExecutor(max_workers=min(4, len(tiles))) as pool:
            futs = [pool.submit(self._fetch_vworld_ned_tile, tx, ty) for tx, ty in tiles]
            for fut in as_completed(futs):
                try:
                    out.update(fut.result())
                except Exception:
                    pass
        return out

    # -------------------------------------------------------------------------
    # C. 브이월드 NED(토지특성·토지소유/공유인수·건축물연한·GIS건물) + 건축HUB 실시간 속성 조회
    # -------------------------------------------------------------------------
    def get_cached_enrichment(self, pnu: str) -> dict[str, Any] | None:
        with self._lock:
            if pnu in self._enrichment_mem:
                return self._enrichment_mem[pnu]
        cf = PNU_CACHE_DIR / f"{pnu}.json"
        if cf.exists():
            try:
                d = json.loads(cf.read_text(encoding="utf-8"))
                with self._lock:
                    self._enrichment_mem[pnu] = d
                return d
            except Exception:
                pass
        return None

    def enrich_pnu_live(self, pnu: str, force: bool = False) -> dict[str, Any]:
        """단일 PNU에 대해 브이월드 국가중점데이터(NED) 및 공공데이터포털 건축물대장 실데이터 조회."""
        if not force:
            cached = self.get_cached_enrichment(pnu)
            if cached is not None:
                return cached

        info: dict[str, Any] = {
            "pnu": pnu,
            "enriched": False,
            "sources": [],
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        if self.has_vworld and len(pnu) == 19:
            # 1) 토지특성속성 (지목, 대장 면적, 개별공시지가, 용도지역)
            try:
                qs = urllib.parse.urlencode(
                    {
                        "key": self.vworld_api_key,
                        "domain": self.vworld_domain,
                        "pnu": pnu,
                        "format": "json",
                        "numOfRows": "10",
                        "pageNo": "1",
                    }
                )
                d = _http_get_json(f"https://api.vworld.kr/ned/data/getLandCharacteristics?{qs}", timeout=7.0)
                rows = (
                    d.get("landCharacteristicss", {}).get("field")
                    or d.get("landCharacteristics", {}).get("landCharacteristicss")
                    or d.get("response", {}).get("result", {}).get("landCharacteristicss")
                    or []
                )
                if isinstance(rows, dict):
                    rows = [rows]
                if rows:
                    # 가장 최근 기준연도(stdrYear) 레코드 선택
                    rows.sort(key=lambda r: str(r.get("stdrYear", "0")), reverse=True)
                    top = rows[0]
                    info["enriched"] = True
                    info["sources"].append("VWorld 토지특성(NED)")
                    if top.get("lndcgrCodeNm"):
                        info["jimok_nm"] = str(top["lndcgrCodeNm"]).strip()
                    if top.get("lndpclAr"):
                        try:
                            info["land_area_m2"] = round(float(top["lndpclAr"]), 2)
                        except ValueError:
                            pass
                    if top.get("pblntfPclnd"):
                        try:
                            info["official_price_per_m2"] = int(float(top["pblntfPclnd"]))
                        except ValueError:
                            pass
                    if top.get("prposArea1CodeNm"):
                        zn = str(top["prposArea1CodeNm"]).strip()
                        info["zoning_name"] = zn
                        if zn in KR_ZONING_NAME_TO_CODE:
                            info["zoning_code"] = KR_ZONING_NAME_TO_CODE[zn]
                    if top.get("ladUseSittnCodeNm"):
                        info["land_use_status"] = str(top["ladUseSittnCodeNm"]).strip()
            except Exception:
                pass

            # 2) 토지소유정보 (소유구분: 국·시·구유지 / 개인 / 법인 + 실제 공유인수 cnrsPsnCo!)
            try:
                qs = urllib.parse.urlencode(
                    {
                        "key": self.vworld_api_key,
                        "domain": self.vworld_domain,
                        "pnu": pnu,
                        "format": "json",
                        "numOfRows": "10",
                        "pageNo": "1",
                    }
                )
                d = _http_get_json(f"https://api.vworld.kr/ned/data/getPossessionAttr?{qs}", timeout=7.0)
                rows = (
                    d.get("possessions", {}).get("field")
                    or d.get("response", {}).get("result", {}).get("possessions")
                    or []
                )
                if isinstance(rows, dict):
                    rows = [rows]
                if rows:
                    top = rows[0]
                    info["enriched"] = True
                    info["sources"].append("VWorld 토지소유정보(NED)")
                    pos_nm = str(top.get("posesnSeCodeNm") or "").strip()
                    cnrs_raw = top.get("cnrsPsnCo")
                    owner_cnt = 1
                    if cnrs_raw is not None and str(cnrs_raw).strip() != "":
                        try:
                            owner_cnt = max(1, int(float(str(cnrs_raw))))
                        except ValueError:
                            owner_cnt = 1
                    info["owner_count"] = owner_cnt
                    info["posesn_se_nm"] = pos_nm
            except Exception:
                pass

            # 3) 건축물연령 및 GIS건물통합정보 (실제 건물명·사용승인일·건축면적·연면적·층수)
            try:
                qs = urllib.parse.urlencode(
                    {
                        "key": self.vworld_api_key,
                        "domain": self.vworld_domain,
                        "pnu": pnu,
                        "format": "json",
                        "numOfRows": "20",
                        "pageNo": "1",
                    }
                )
                d = _http_get_json(f"https://api.vworld.kr/ned/data/getBuildingAge?{qs}", timeout=7.0)
                rows = (
                    d.get("buildingAges", {}).get("field")
                    or d.get("response", {}).get("result", {}).get("buildingAges")
                    or []
                )
                if isinstance(rows, dict):
                    rows = [rows]
                if rows:
                    info["enriched"] = True
                    info["sources"].append("VWorld 건축물연령(NED)")
                    info["has_building"] = True
                    info["dong_count"] = len(rows)
                    names = [
                        str(r.get("buldNm") or r.get("buldDongNm") or "").strip()
                        for r in rows
                        if (r.get("buldNm") or r.get("buldDongNm"))
                    ]
                    if names:
                        info["bld_nm"] = names[0]
                    aprv_dates = [
                        re.sub(r"[^0-9]", "", str(r.get("useConfmDe") or r.get("useAprvDe") or ""))
                        for r in rows
                        if (r.get("useConfmDe") or r.get("useAprvDe"))
                    ]
                    aprv_dates = [x for x in aprv_dates if len(x) >= 4]
                    if aprv_dates:
                        aprv_dates.sort()
                        info["use_apr_day"] = aprv_dates[0].ljust(8, "0")[:8]
                    ages = []
                    for r in rows:
                        ba = r.get("buldAge")
                        if ba is not None and str(ba).strip() != "":
                            try:
                                ages.append(max(0, int(float(str(ba)))))
                            except ValueError:
                                pass
                    if ages:
                        info["building_age"] = max(ages)
                    purps = [str(r.get("mainPrposCodeNm") or r.get("buldPrposCodeNm") or "").strip() for r in rows]
                    purps = [x for x in purps if x]
                    if purps:
                        info["main_purps_cd_nm"] = purps[0]
                    arch_sum = sum(float(r.get("buldBildngAr") or 0) for r in rows)
                    tot_sum = sum(float(r.get("buldTotar") or r.get("totalAr") or 0) for r in rows)
                    max_flr = max((int(float(r.get("groundFloorCo") or r.get("grndFlrCnt") or 0)) for r in rows), default=0)
                    max_ugrnd = max((int(float(r.get("undgrndFloorCo") or r.get("ugrndFlrCnt") or 0)) for r in rows), default=0)
                    if arch_sum > 0:
                        info["arch_area_m2"] = round(arch_sum, 2)
                    if tot_sum > 0:
                        info["tot_area_m2"] = round(tot_sum, 2)
                    if max_flr > 0:
                        info["grnd_flr_cnt"] = max_flr
                    if max_ugrnd > 0:
                        info["ugrnd_flr_cnt"] = max_ugrnd
            except Exception:
                pass

        # 4) 공공데이터포털 건축HUB 건축물대장 표제부 (용적률산정연면적 vlRatEstmTotArea 정밀 보강!)
        if self.public_data_api_key and len(pnu) == 19:
            try:
                sigungu = pnu[:5]
                bjdong = pnu[5:10]
                plat_gb = "0" if pnu[10] == "1" else "1"
                bun = pnu[11:15]
                ji = pnu[15:19]
                key_enc = (
                    self.public_data_api_key
                    if "%" in self.public_data_api_key
                    else urllib.parse.quote(self.public_data_api_key, safe="")
                )
                url = (
                    "https://apis.data.go.kr/1613000/BldRgstHubService/getBrTitleInfo"
                    f"?serviceKey={key_enc}&sigunguCd={sigungu}&bjdongCd={bjdong}"
                    f"&platGbCd={plat_gb}&bun={bun}&ji={ji}&numOfRows=50&pageNo=1&_type=json"
                )
                d = _http_get_json(url, timeout=8.0)
                items = (
                    d.get("response", {})
                    .get("body", {})
                    .get("items", {})
                    .get("item", [])
                )
                if isinstance(items, dict):
                    items = [items]
                if items:
                    info["enriched"] = True
                    info["sources"].append("국토부 건축HUB 표제부")
                    info["has_building"] = True
                    info["dong_count"] = len(items)
                    bld_names = [str(it.get("bldNm") or "").strip() for it in items if it.get("bldNm")]
                    if bld_names:
                        info["bld_nm"] = bld_names[0]
                    purps = [str(it.get("mainPurpsCdNm") or "").strip() for it in items if it.get("mainPurpsCdNm")]
                    if purps:
                        info["main_purps_cd_nm"] = purps[0]
                    plat_areas = [float(it.get("platArea") or 0) for it in items if float(it.get("platArea") or 0) > 0]
                    if plat_areas:
                        info["land_area_m2"] = round(max(plat_areas), 2)
                    arch_sum = sum(float(it.get("archArea") or 0) for it in items)
                    tot_sum = sum(float(it.get("totArea") or 0) for it in items)
                    far_sum = sum(float(it.get("vlRatEstmTotArea") or 0) for it in items)
                    if arch_sum > 0:
                        info["arch_area_m2"] = round(arch_sum, 2)
                    if tot_sum > 0:
                        info["tot_area_m2"] = round(tot_sum, 2)
                    if far_sum > 0:
                        info["far_calc_area_m2"] = round(far_sum, 2)
                    grnd_max = max((int(float(it.get("grndFlrCnt") or 0)) for it in items), default=0)
                    ugrnd_max = max((int(float(it.get("ugrndFlrCnt") or 0)) for it in items), default=0)
                    if grnd_max > 0:
                        info["grnd_flr_cnt"] = grnd_max
                    if ugrnd_max >= 0:
                        info["ugrnd_flr_cnt"] = ugrnd_max
                    aprs = [
                        re.sub(r"[^0-9]", "", str(it.get("useAprDay") or ""))
                        for it in items
                        if it.get("useAprDay")
                    ]
                    aprs = [x for x in aprs if len(x) >= 4]
                    if aprs:
                        aprs.sort()
                        info["use_apr_day"] = aprs[0].ljust(8, "0")[:8]
            except Exception:
                pass

        if info["enriched"]:
            try:
                (PNU_CACHE_DIR / f"{pnu}.json").write_text(
                    json.dumps(info, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
            except Exception:
                pass
            with self._lock:
                self._enrichment_mem[pnu] = info
        return info

    def enrich_pnus_batch(self, pnus: list[str], max_count: int = 80) -> dict[str, dict[str, Any]]:
        """구역 내 선택 필지들의 건축물대장·소유인수를 병렬로 조회합니다."""
        out: dict[str, dict[str, Any]] = {}
        to_fetch: list[str] = []
        for pnu in pnus[:max_count]:
            c = self.get_cached_enrichment(pnu)
            if c is not None:
                out[pnu] = c
            elif self.has_vworld or self.public_data_api_key:
                to_fetch.append(pnu)

        if to_fetch:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futs = {pool.submit(self.enrich_pnu_live, pnu): pnu for pnu in to_fetch}
                for fut in as_completed(futs):
                    pnu = futs[fut]
                    try:
                        out[pnu] = fut.result()
                    except Exception:
                        pass
        return out

    # -------------------------------------------------------------------------
    # C-2. 국토부 건축HUB 표제부 본번(bun) 단위 일괄 자동 보강 & 영구 디스크 캐시
    #      (1회 요청으로 해당 본번 전체 부번을 일괄 조회 -> API 호출량 15~20배 절감 & HTTP 429 방지!)
    # -------------------------------------------------------------------------
    @staticmethod
    def _pnu_to_bun_key(pnu: str) -> str | None:
        if not pnu or len(pnu) != 19 or not pnu.isdigit():
            return None
        sigungu = pnu[:5]
        bjdong = pnu[5:10]
        plat_gb = "0" if pnu[10] == "1" else "1"
        bun = pnu[11:15]
        return f"{sigungu}_{bjdong}_{plat_gb}_{bun}"

    @staticmethod
    def _parse_hub_items_by_pnu(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if not isinstance(it, dict):
                continue
            sg = str(it.get("sigunguCd") or "").strip().zfill(5)
            bj = str(it.get("bjdongCd") or "").strip().zfill(5)
            pg = str(it.get("platGbCd") or "0").strip()
            bun = str(it.get("bun") or "").strip().zfill(4)
            ji = str(it.get("ji") or "0").strip().zfill(4)
            if len(sg) == 5 and len(bj) == 5 and bun.isdigit() and ji.isdigit():
                land_gb = "1" if pg == "0" else "2"
                pnu = f"{sg}{bj}{land_gb}{bun}{ji}"
                grouped[pnu].append(it)

        parsed: dict[str, dict[str, Any]] = {}
        for pnu, g_items in grouped.items():
            rec: dict[str, Any] = {
                "pnu": pnu,
                "enriched": True,
                "hub_enriched": True,
                "has_building": True,
                "dong_count": len(g_items),
                "sources": ["국토부 건축HUB 표제부"],
            }
            bld_names = [
                str(it.get("bldNm") or "").strip()
                for it in g_items
                if str(it.get("bldNm") or "").strip()
            ]
            if bld_names:
                rec["bld_nm"] = bld_names[0]
            purps = [
                str(it.get("mainPurpsCdNm") or "").strip()
                for it in g_items
                if str(it.get("mainPurpsCdNm") or "").strip()
            ]
            if purps:
                rec["main_purps_cd_nm"] = purps[0]
            plat_areas = [
                float(it.get("platArea") or 0)
                for it in g_items
                if float(it.get("platArea") or 0) > 0
            ]
            if plat_areas:
                rec["land_area_m2"] = round(max(plat_areas), 2)
            arch_sum = sum(float(it.get("archArea") or 0) for it in g_items)
            tot_sum = sum(float(it.get("totArea") or 0) for it in g_items)
            far_sum = sum(float(it.get("vlRatEstmTotArea") or 0) for it in g_items)
            if arch_sum > 0:
                rec["arch_area_m2"] = round(arch_sum, 2)
            if tot_sum > 0:
                rec["tot_area_m2"] = round(tot_sum, 2)
            if far_sum > 0:
                rec["far_calc_area_m2"] = round(far_sum, 2)
            grnd_max = max((int(float(it.get("grndFlrCnt") or 0)) for it in g_items), default=0)
            ugrnd_max = max((int(float(it.get("ugrndFlrCnt") or 0)) for it in g_items), default=0)
            if grnd_max > 0:
                rec["grnd_flr_cnt"] = grnd_max
            if ugrnd_max >= 0:
                rec["ugrnd_flr_cnt"] = ugrnd_max
            aprs = [
                re.sub(r"[^0-9]", "", str(it.get("useAprDay") or ""))
                for it in g_items
                if it.get("useAprDay")
            ]
            aprs = [x for x in aprs if len(x) >= 4]
            if aprs:
                aprs.sort()
                rec["use_apr_day"] = aprs[0].ljust(8, "0")[:8]
            parsed[pnu] = rec
        return parsed

    def _is_hub_atch_done(self, bun_key: str) -> bool:
        with self._lock:
            if bun_key in self._hub_atch_done_mem:
                return True
        if (HUB_ATCH_DONE_DIR / f"{bun_key}.json").exists():
            with self._lock:
                self._hub_atch_done_mem.add(bun_key)
            return True
        return False

    def _save_hub_atch_links(self) -> None:
        try:
            with self._lock:
                snapshot = dict(self._hub_atch_links)
            HUB_ATCH_LINKS_FILE.write_text(
                json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except Exception:
            pass

    def get_cached_hub_for_pnu(self, pnu: str) -> tuple[bool, dict[str, Any] | None]:
        """
        해당 PNU의 본번 그룹이 국토부 건축HUB(표제부 + 부속지번)에 이미 조회·캐시되었는지 반환합니다.
        반환값: (조회완료여부, 건축물대장 레코드 또는 부속지번 연계 레코드 또는 None)
        """
        bun_key = self._pnu_to_bun_key(pnu)
        if not bun_key:
            return (False, None)

        bun_data: dict[str, dict[str, Any]] | None = None
        with self._lock:
            if bun_key in self._hub_bun_mem:
                bun_data = self._hub_bun_mem[bun_key]
        if bun_data is None:
            cf = HUB_BUN_CACHE_DIR / f"{bun_key}.json"
            if cf.exists():
                try:
                    data = json.loads(cf.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        with self._lock:
                            self._hub_bun_mem[bun_key] = data
                        bun_data = data
                except Exception:
                    pass

        if bun_data is not None and pnu in bun_data:
            return (True, bun_data[pnu])

        # 다필지 아파트·건물의 부속지번(getBrAtchJibunInfo) 연계 레코드 확인!
        with self._lock:
            atch_rec = self._hub_atch_links.get(pnu)
        if atch_rec is not None:
            return (True, atch_rec)

        if bun_data is not None and self._is_hub_atch_done(bun_key):
            return (True, None)
        return (False, None)

    def _hub_throttled_get(self, url: str, timeout: float = 9.0) -> tuple[str, dict[str, Any] | None]:
        with self._hub_rate_lock:
            cur_t = time.monotonic()
            if cur_t < self._hub_cooldown_until:
                return ("RATE_LIMITED", None)
            wait_s = 0.22 - (cur_t - self._hub_last_req_ts)
            if wait_s > 0:
                time.sleep(wait_s)
            self._hub_last_req_ts = time.monotonic()
        try:
            return ("OK", _http_get_json(url, timeout=timeout))
        except urllib.error.HTTPError as he:
            if he.code == 429:
                self._hub_cooldown_until = time.monotonic() + 8.0
                return ("RATE_LIMITED", None)
            return ("ERROR", None)
        except Exception:
            return ("ERROR", None)

    def _fetch_hub_bun_group(
        self, bun_key: str
    ) -> tuple[str, dict[str, dict[str, Any]] | None, list[str]]:
        """
        본번 단위(sigungu_bjdong_platGb_bun)로 건축HUB 표제부(getBrTitleInfo)와
        부속지번(getBrAtchJibunInfo)을 안전 속도 제한하에 조회해 다필지 아파트·건물까지 연계합니다.
        """
        if not self.public_data_api_key:
            return ("NO_KEY", None, [])

        # 1) 표제부(getBrTitleInfo) 캐시 확인 또는 조회
        parsed_map: dict[str, dict[str, Any]] | None = None
        with self._lock:
            if bun_key in self._hub_bun_mem:
                parsed_map = self._hub_bun_mem[bun_key]
        cf = HUB_BUN_CACHE_DIR / f"{bun_key}.json"
        if parsed_map is None and cf.exists():
            try:
                data = json.loads(cf.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    with self._lock:
                        self._hub_bun_mem[bun_key] = data
                    parsed_map = data
            except Exception:
                pass

        sigungu, bjdong, plat_gb, bun = bun_key.split("_")
        key_enc = (
            self.public_data_api_key
            if "%" in self.public_data_api_key
            else urllib.parse.quote(self.public_data_api_key, safe="")
        )

        if parsed_map is None:
            all_items: list[dict[str, Any]] = []
            page_no = 1
            while page_no <= 3:
                url = (
                    "https://apis.data.go.kr/1613000/BldRgstHubService/getBrTitleInfo"
                    f"?serviceKey={key_enc}&sigunguCd={sigungu}&bjdongCd={bjdong}"
                    f"&platGbCd={plat_gb}&bun={bun}&numOfRows=500&pageNo={page_no}&_type=json"
                )
                st, d = self._hub_throttled_get(url, timeout=9.0)
                if st != "OK" or d is None:
                    return (st, None, [])
                body = d.get("response", {}).get("body", {})
                items_obj = body.get("items")
                items = items_obj.get("item", []) if isinstance(items_obj, dict) else []
                if isinstance(items, dict):
                    items = [items]
                elif not isinstance(items, list):
                    items = []
                all_items.extend(items)
                total_cnt = int(body.get("totalCount") or 0)
                if len(all_items) >= total_cnt or len(items) < 500:
                    break
                page_no += 1

            parsed_map = self._parse_hub_items_by_pnu(all_items)
            try:
                cf.write_text(
                    json.dumps(parsed_map, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
            except Exception:
                pass
            with self._lock:
                self._hub_bun_mem[bun_key] = parsed_map

        # 2) 부속지번(getBrAtchJibunInfo) 조회 -> 다필지 아파트·대형건물 부속필지를 대표지번과 연계!
        newly_linked_pnus: list[str] = []
        if not self._is_hub_atch_done(bun_key):
            if parsed_map:
                url_a = (
                    "https://apis.data.go.kr/1613000/BldRgstHubService/getBrAtchJibunInfo"
                    f"?serviceKey={key_enc}&sigunguCd={sigungu}&bjdongCd={bjdong}"
                    f"&platGbCd={plat_gb}&bun={bun}&numOfRows=500&pageNo=1&_type=json"
                )
                st_a, d_a = self._hub_throttled_get(url_a, timeout=9.0)
                if st_a == "RATE_LIMITED":
                    return ("RATE_LIMITED", parsed_map, [])
                if st_a == "OK" and d_a is not None:
                    body_a = d_a.get("response", {}).get("body", {})
                    it_obj = body_a.get("items")
                    a_items = it_obj.get("item", []) if isinstance(it_obj, dict) else []
                    if isinstance(a_items, dict):
                        a_items = [a_items]
                    elif not isinstance(a_items, list):
                        a_items = []

                    links_changed = False
                    for it in a_items:
                        if not isinstance(it, dict):
                            continue
                        m_sg = str(it.get("sigunguCd") or sigungu).strip().zfill(5)
                        m_bj = str(it.get("bjdongCd") or bjdong).strip().zfill(5)
                        m_pg = str(it.get("platGbCd") or plat_gb).strip()
                        m_bun = str(it.get("bun") or bun).strip().zfill(4)
                        m_ji = str(it.get("ji") or "0").strip().zfill(4)
                        a_sg = str(it.get("atchSigunguCd") or m_sg).strip().zfill(5)
                        a_bj = str(it.get("atchBjdongCd") or m_bj).strip().zfill(5)
                        a_pg = str(it.get("atchPlatGbCd") or m_pg).strip()
                        a_bun = str(it.get("atchBun") or "").strip().zfill(4)
                        a_ji = str(it.get("atchJi") or "0").strip().zfill(4)
                        if not (a_bun.isdigit() and a_ji.isdigit() and int(a_bun) > 0):
                            continue
                        main_pnu = f"{m_sg}{m_bj}{'1' if m_pg == '0' else '2'}{m_bun}{m_ji}"
                        atch_pnu = f"{a_sg}{a_bj}{'1' if a_pg == '0' else '2'}{a_bun}{a_ji}"
                        if atch_pnu == main_pnu or atch_pnu in parsed_map:
                            continue
                        main_rec = parsed_map.get(main_pnu)
                        if not main_rec:
                            continue
                        main_jibun = f"{int(m_bun)}-{int(m_ji)}" if int(m_ji) > 0 else f"{int(m_bun)}"
                        bld_nm = str(main_rec.get("bld_nm") or it.get("bldNm") or "").strip()
                        atch_rec: dict[str, Any] = {
                            "pnu": atch_pnu,
                            "enriched": True,
                            "hub_enriched": True,
                            "hub_checked": True,
                            "has_building": True,
                            "is_attached_parcel": True,
                            "main_parcel_pnu": main_pnu,
                            "main_parcel_jibun": main_jibun,
                            "dong_count": main_rec.get("dong_count", 1),
                            "sources": [f"국토부 건축HUB 부속지번 (대표 {main_jibun})"],
                        }
                        if bld_nm:
                            atch_rec["bld_nm"] = bld_nm
                        if main_rec.get("main_purps_cd_nm"):
                            atch_rec["main_purps_cd_nm"] = main_rec["main_purps_cd_nm"]
                        if main_rec.get("use_apr_day"):
                            atch_rec["use_apr_day"] = main_rec["use_apr_day"]
                        if main_rec.get("grnd_flr_cnt"):
                            atch_rec["grnd_flr_cnt"] = main_rec["grnd_flr_cnt"]
                        if main_rec.get("ugrnd_flr_cnt") is not None:
                            atch_rec["ugrnd_flr_cnt"] = main_rec["ugrnd_flr_cnt"]

                        with self._lock:
                            self._hub_atch_links[atch_pnu] = atch_rec
                        newly_linked_pnus.append(atch_pnu)
                        links_changed = True

                    if links_changed:
                        self._save_hub_atch_links()

            try:
                (HUB_ATCH_DONE_DIR / f"{bun_key}.json").write_text(
                    json.dumps(newly_linked_pnus, ensure_ascii=False), encoding="utf-8"
                )
            except Exception:
                pass
            with self._lock:
                self._hub_atch_done_mem.add(bun_key)

        return ("OK", parsed_map, newly_linked_pnus)

    def enrich_hub_for_pnus_by_bun(
        self, pnus: list[str], max_buns: int = 8
    ) -> dict[str, Any]:
        """
        화면 내 미조회/노란 필지 목록을 본번(bun) 단위로 묶어 국토부 건축HUB(표제부+부속지번)에서 자동 보강합니다.
        """
        if not self.public_data_api_key:
            return {
                "ok": False,
                "reason": "NO_PUBLIC_DATA_KEY",
                "fetched_buns": 0,
                "remaining_buns": 0,
                "rate_limited": False,
                "checked_bun_keys": [],
                "newly_linked_pnus": [],
            }

        unique_uncached_buns: list[str] = []
        seen_buns: set[str] = set()
        for pnu in pnus:
            bk = self._pnu_to_bun_key(pnu)
            if not bk or bk in seen_buns:
                continue
            seen_buns.add(bk)
            checked, _ = self.get_cached_hub_for_pnu(pnu)
            if not checked:
                unique_uncached_buns.append(bk)

        batch = unique_uncached_buns[:max_buns]
        remaining = max(0, len(unique_uncached_buns) - len(batch))
        fetched_buns = 0
        rate_limited = False
        checked_bun_keys: list[str] = []
        newly_linked_pnus: list[str] = []

        for bk in batch:
            status, _, linked = self._fetch_hub_bun_group(bk)
            if status in ("OK", "CACHED"):
                fetched_buns += 1
                checked_bun_keys.append(bk)
                newly_linked_pnus.extend(linked)
            elif status == "RATE_LIMITED":
                rate_limited = True
                remaining = len(unique_uncached_buns) - fetched_buns
                break

        return {
            "ok": True,
            "fetched_buns": fetched_buns,
            "remaining_buns": remaining,
            "rate_limited": rate_limited,
            "checked_bun_keys": checked_bun_keys,
            "newly_linked_pnus": list(dict.fromkeys(newly_linked_pnus)),
        }

    # -------------------------------------------------------------------------
    # D. 공식 연속지적도 SHP(.zip / .shp+.dbf+.prj) & GeoJSON 로컬 로드·업로드
    # -------------------------------------------------------------------------
    def _index_local_parcel(self, rec: dict[str, Any]) -> None:
        idx = len(self._local_parcels)
        self._local_parcels.append(rec)
        ring = rec["ring_4326"]
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
        if self._local_bounds is None:
            self._local_bounds = (minx, miny, maxx, maxy)
        else:
            b0, b1, b2, b3 = self._local_bounds
            self._local_bounds = (min(b0, minx), min(b1, miny), max(b2, maxx), max(b3, maxy))
        gx0 = int(math.floor(minx / 0.002))
        gx1 = int(math.floor(maxx / 0.002))
        gy0 = int(math.floor(miny / 0.002))
        gy1 = int(math.floor(maxy / 0.002))
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                self._local_grid[(gx, gy)].append(idx)

    def _load_shp_dbf_prj_bytes(
        self, label: str, shp_bytes: bytes, dbf_bytes: bytes, prj_text: str = ""
    ) -> int:
        geoms = _parse_shp_polygon_bytes(shp_bytes)
        attrs = _parse_dbf_bytes(dbf_bytes) if dbf_bytes else [{} for _ in geoms]
        if not geoms:
            return 0

        # 샘플 좌표로 좌표계(EPSG:5186 / 5179 / 5174 / 4326 등) 자동 판별
        sample_pt = None
        for g in geoms:
            if g and g[0]:
                sample_pt = g[0][0]
                break
        if sample_pt is None:
            return 0
        crs = detect_crs_from_prj_and_coords(prj_text, sample_pt[0], sample_pt[1])

        loaded_cnt = 0
        for i, rings_raw in enumerate(geoms):
            if not rings_raw:
                continue
            row = attrs[i] if i < len(attrs) else {}
            row_up = {k.upper(): v for k, v in row.items()}
            pnu = str(row_up.get("PNU") or row_up.get("A1") or f"LOCAL{loaded_cnt:014d}").strip()
            jibun_raw = str(row_up.get("JIBUN") or row_up.get("A5") or row_up.get("LNBR") or "").strip()
            addr = str(row_up.get("ADDR") or row_up.get("A2") or "").strip()
            explicit_jimok = str(row_up.get("JIMOK") or row_up.get("LNDCGR_NM") or "").strip()
            bonbun, bubun, jimok_nm, short_jibun = parse_jibun_and_jimok(
                jibun_raw, pnu, explicit_jimok
            )

            rings_4326 = [
                [
                    [round(pt[0], 7), round(pt[1], 7)]
                    for pt in (transform_xy_to_wgs84(px, py, crs) for px, py in r)
                ]
                for r in rings_raw
                if len(r) >= 3
            ]
            if not rings_4326:
                continue
            primary_ring = max(rings_4326, key=lambda r: len(r))
            jiga_val = 0
            for jk in ("JIGA", "PBLNTF_PCLND", "A9"):
                if row_up.get(jk):
                    try:
                        jiga_val = int(float(str(row_up[jk]).replace(",", "")))
                        break
                    except ValueError:
                        pass

            dong_nm = str(row_up.get("EMD_NM") or row_up.get("LD_NM") or "").strip()
            if not dong_nm and addr:
                for tk in addr.split():
                    if tk.endswith(("동", "가", "읍", "면", "리")):
                        dong_nm = tk

            rec = {
                "pnu": pnu,
                "addr": addr or f"{dong_nm} {jibun_raw}".strip(),
                "dong_nm": dong_nm or "법정동",
                "bonbun": bonbun,
                "bubun": bubun,
                "jibun_raw": jibun_raw,
                "short_jibun": short_jibun,
                "jimok_nm": jimok_nm,
                "is_road": jimok_nm == "도",
                "jiga": jiga_val,
                "gosi_ym": str(row_up.get("GOSI_YEAR") or row_up.get("SGG_OID") or ""),
                "ring_4326": primary_ring,
                "all_rings_4326": rings_4326,
                "data_source": f"LOCAL_SHP:{label} ({crs})",
            }
            self._index_local_parcel(rec)
            loaded_cnt += 1
        return loaded_cnt

    def _load_geojson_bytes(self, label: str, raw_bytes: bytes) -> int:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="ignore"))
        feats = data.get("features") if isinstance(data, dict) else []
        if not feats:
            return 0

        loaded_cnt = 0
        for f in feats:
            geom = f.get("geometry") or {}
            props = f.get("properties") or {}
            props_up = {k.upper(): v for k, v in props.items()}
            rings_raw = _extract_outer_rings_4326(geom)
            if not rings_raw:
                continue
            sample_pt = rings_raw[0][0]
            crs = detect_crs_from_prj_and_coords("", sample_pt[0], sample_pt[1])
            rings_4326 = [
                [
                    [round(pt[0], 7), round(pt[1], 7)]
                    for pt in (transform_xy_to_wgs84(px, py, crs) for px, py in r)
                ]
                for r in rings_raw
            ]
            primary_ring = max(rings_4326, key=lambda r: len(r))
            pnu = str(props_up.get("PNU") or props_up.get("ID") or f"GEOJ{loaded_cnt:015d}").strip()
            jibun_raw = str(props_up.get("JIBUN") or props_up.get("SHORT_JIBUN") or "").strip()
            addr = str(props_up.get("ADDR") or "").strip()
            explicit_jimok = str(props_up.get("JIMOK_NM") or props_up.get("JIMOK") or "").strip()
            bonbun, bubun, jimok_nm, short_jibun = parse_jibun_and_jimok(
                jibun_raw, pnu, explicit_jimok
            )
            dong_nm = str(props_up.get("DONG_NM") or props_up.get("EMD_NM") or "").strip()
            if not dong_nm and addr:
                for tk in addr.split():
                    if tk.endswith(("동", "가", "읍", "면", "리")):
                        dong_nm = tk
            jiga_val = 0
            for jk in ("JIGA", "OFFICIAL_PRICE_PER_M2"):
                if props_up.get(jk):
                    try:
                        jiga_val = int(float(str(props_up[jk]).replace(",", "")))
                        break
                    except ValueError:
                        pass

            rec = {
                "pnu": pnu,
                "addr": addr or f"{dong_nm} {jibun_raw}".strip(),
                "dong_nm": dong_nm or "법정동",
                "bonbun": bonbun,
                "bubun": bubun,
                "jibun_raw": jibun_raw,
                "short_jibun": short_jibun,
                "jimok_nm": jimok_nm,
                "is_road": jimok_nm == "도",
                "jiga": jiga_val,
                "gosi_ym": str(props_up.get("GOSI_YEAR") or ""),
                "ring_4326": primary_ring,
                "all_rings_4326": rings_4326,
                "data_source": f"LOCAL_GEOJSON:{label}",
            }
            self._index_local_parcel(rec)
            loaded_cnt += 1
        return loaded_cnt

    def import_uploaded_file(self, filename: str, file_bytes: bytes) -> dict[str, Any]:
        """사용자가 업로드한 공식 연속지적도 .zip(.shp+.dbf+.prj) 또는 .geojson 파일을 data/raw/에 저장하고 즉시 색인합니다."""
        safe_name = re.sub(r"[^a-zA-Z0-9._가-힣-]", "_", Path(filename).name)
        if not safe_name:
            return {"ok": False, "error": "유효한 파일명이 아닙니다."}
        dest = RAW_DATA_DIR / safe_name
        dest.write_bytes(file_bytes)
        self.scan_and_load_local_files()
        return {
            "ok": True,
            "filename": safe_name,
            "total_local_parcels": len(self._local_parcels),
            "bounds": list(self._local_bounds) if self._local_bounds else None,
            "status": self.get_status(),
        }

    def scan_and_load_local_files(self) -> int:
        with self._lock:
            self._local_parcels.clear()
            self._local_grid.clear()
            self._local_files_loaded.clear()
            self._local_bounds = None

            if not RAW_DATA_DIR.exists():
                return 0

            # 1) ZIP 아카이브 내부의 .shp + .dbf + .prj 로드
            for zpath in sorted(RAW_DATA_DIR.glob("*.zip")):
                try:
                    with zipfile.ZipFile(zpath, "r") as zf:
                        names = zf.namelist()
                        shp_names = [n for n in names if n.lower().endswith(".shp")]
                        for sn in shp_names:
                            stem = sn[:-4]
                            dbf_match = next(
                                (n for n in names if n[:-4].lower() == stem.lower() and n.lower().endswith(".dbf")),
                                None,
                            )
                            prj_match = next(
                                (n for n in names if n[:-4].lower() == stem.lower() and n.lower().endswith(".prj")),
                                None,
                            )
                            shp_b = zf.read(sn)
                            dbf_b = zf.read(dbf_match) if dbf_match else b""
                            prj_t = zf.read(prj_match).decode("utf-8", errors="ignore") if prj_match else ""
                            cnt = self._load_shp_dbf_prj_bytes(f"{zpath.name}/{Path(sn).name}", shp_b, dbf_b, prj_t)
                            if cnt > 0:
                                self._local_files_loaded.append(f"{zpath.name} ({cnt:,}필지)")
                except Exception:
                    continue

            # 2) 폴더에 풀려 있는 .shp + .dbf + .prj 로드
            for spath in sorted(RAW_DATA_DIR.glob("*.shp")):
                try:
                    dbf_p = spath.with_suffix(".dbf")
                    prj_p = spath.with_suffix(".prj")
                    shp_b = spath.read_bytes()
                    dbf_b = dbf_p.read_bytes() if dbf_p.exists() else b""
                    prj_t = prj_p.read_text(encoding="utf-8", errors="ignore") if prj_p.exists() else ""
                    cnt = self._load_shp_dbf_prj_bytes(spath.name, shp_b, dbf_b, prj_t)
                    if cnt > 0:
                        self._local_files_loaded.append(f"{spath.name} ({cnt:,}필지)")
                except Exception:
                    continue

            # 3) .geojson / .json 파일 로드
            for gpath in sorted(list(RAW_DATA_DIR.glob("*.geojson")) + list(RAW_DATA_DIR.glob("*.json"))):
                try:
                    cnt = self._load_geojson_bytes(gpath.name, gpath.read_bytes())
                    if cnt > 0:
                        self._local_files_loaded.append(f"{gpath.name} ({cnt:,}필지)")
                except Exception:
                    continue

            return len(self._local_parcels)

    # -------------------------------------------------------------------------
    # E. 뷰포트 BBOX 기준 실제 필지 통합 조회 (로컬 SHP/GeoJSON 우선 + 브이월드 실시간 보완)
    # -------------------------------------------------------------------------
    def get_real_raw_parcels_in_bbox(
        self,
        min_lon: float,
        min_lat: float,
        max_lon: float,
        max_lat: float,
        max_parcels: int = 2500,
    ) -> list[dict[str, Any]]:
        results_by_pnu: dict[str, dict[str, Any]] = {}

        # 1) 로컬 공식 SHP/GeoJSON 인덱스 조회
        if self.has_local_cadastral:
            gx0 = int(math.floor(min_lon / 0.002))
            gx1 = int(math.floor(max_lon / 0.002))
            gy0 = int(math.floor(min_lat / 0.002))
            gy1 = int(math.floor(max_lat / 0.002))
            seen_idx: set[int] = set()
            with self._lock:
                for gx in range(gx0, gx1 + 1):
                    for gy in range(gy0, gy1 + 1):
                        for idx in self._local_grid.get((gx, gy), ()):
                            if idx in seen_idx:
                                continue
                            seen_idx.add(idx)
                            rec = self._local_parcels[idx]
                            ring = rec["ring_4326"]
                            cx = sum(p[0] for p in ring) / len(ring)
                            cy = sum(p[1] for p in ring) / len(ring)
                            if (min_lon - 0.0005) <= cx <= (max_lon + 0.0005) and (
                                min_lat - 0.0005
                            ) <= cy <= (max_lat + 0.0005):
                                results_by_pnu[rec["pnu"]] = rec

        # 2) 브이월드 연속지적도 실시간 타일 조회 (로컬 파일이 해당 뷰포트를 덮지 않는 전국 모든 지역!)
        if self.has_vworld and len(results_by_pnu) < 5:
            # 뷰포트가 너무 광역(> 1.8km)이면 중심 주변으로 클램프하여 API 과부하 방지
            mid_lon = 0.5 * (min_lon + max_lon)
            mid_lat = 0.5 * (min_lat + max_lat)
            if (max_lon - min_lon) > 0.014 or (max_lat - min_lat) > 0.011:
                min_lon, max_lon = mid_lon - 0.0055, mid_lon + 0.0055
                min_lat, max_lat = mid_lat - 0.0042, mid_lat + 0.0042

            tx0 = int(math.floor(min_lon / self._CBND_TILE_LON))
            tx1 = int(math.floor(max_lon / self._CBND_TILE_LON))
            ty0 = int(math.floor(min_lat / self._CBND_TILE_LAT))
            ty1 = int(math.floor(max_lat / self._CBND_TILE_LAT))

            tiles_to_fetch = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]
            if len(tiles_to_fetch) == 1:
                tile_lists = [self._fetch_vworld_cbnd_tile(*tiles_to_fetch[0])]
            else:
                tile_lists = []
                with ThreadPoolExecutor(max_workers=min(6, len(tiles_to_fetch))) as pool:
                    futs = [pool.submit(self._fetch_vworld_cbnd_tile, tx, ty) for tx, ty in tiles_to_fetch]
                    for fut in as_completed(futs):
                        try:
                            tile_lists.append(fut.result())
                        except Exception:
                            pass

            for tlist in tile_lists:
                for rec in tlist:
                    ring = rec["ring_4326"]
                    cx = sum(p[0] for p in ring) / len(ring)
                    cy = sum(p[1] for p in ring) / len(ring)
                    if (min_lon - 0.0004) <= cx <= (max_lon + 0.0004) and (
                        min_lat - 0.0004
                    ) <= cy <= (max_lat + 0.0004):
                        results_by_pnu[rec["pnu"]] = rec

        out = list(results_by_pnu.values())
        if len(out) > max_parcels:
            mid_lon = 0.5 * (min_lon + max_lon)
            mid_lat = 0.5 * (min_lat + max_lat)
            out.sort(
                key=lambda r: (
                    (sum(p[0] for p in r["ring_4326"]) / len(r["ring_4326"]) - mid_lon) ** 2
                    + (sum(p[1] for p in r["ring_4326"]) / len(r["ring_4326"]) - mid_lat) ** 2
                )
            )
            return out[:max_parcels]
        return out

    # -------------------------------------------------------------------------
    # F. 브이월드 공식 지명·도로명·지번 검색 (예술의전당 삼성빌라 등 전국 즉시 검색!)
    # -------------------------------------------------------------------------
    def search_vworld(self, query: str) -> dict[str, Any] | None:
        if not self.has_vworld:
            return None
        q = query.strip()
        if not q:
            return None
        for search_type, category in (("place", ""), ("address", "ROAD"), ("address", "PARCEL")):
            params_d = {
                "service": "search",
                "request": "search",
                "version": "2.0",
                "crs": "EPSG:4326",
                "size": "5",
                "page": "1",
                "query": q,
                "type": search_type,
                "format": "json",
                "errorformat": "json",
                "key": self.vworld_api_key,
                "domain": self.vworld_domain,
            }
            if category:
                params_d["category"] = category
            url = f"https://api.vworld.kr/req/search?{urllib.parse.urlencode(params_d)}"
            try:
                res = _http_get_json(url, timeout=6.0)
                resp = res.get("response", {})
                if resp.get("status") == "OK":
                    items = resp.get("result", {}).get("items", [])
                    if items:
                        top = items[0]
                        pt = top.get("point", {})
                        title = top.get("title") or top.get("address", {}).get("road") or top.get("address", {}).get("parcel") or q
                        return {
                            "found": True,
                            "lat": float(pt["y"]),
                            "lon": float(pt["x"]),
                            "display_name": title,
                            "source": "VWORLD_SEARCH",
                        }
            except Exception:
                continue
        return None


REAL_PROVIDER = RealCadastralProvider()
