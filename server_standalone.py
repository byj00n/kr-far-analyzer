"""
Windows 애플리케이션 제어 정책(Smart App Control) 환경에서도 C-확장(.pyd) 의존성 없이
http://127.0.0.1:8000 에서 100% 실제 국토교통부 연속지적도(V-World / 공식 SHP·GeoJSON) 기반
공간 분석, 실시간 필지 속성 조회, 브이월드 지도 프록시, 자동 갱신 API를 서빙하는 서버 모듈입니다.
"""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import urllib.parse
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.pure_gis_engine import LIVE_STORE, analyze_zone_pure_5179
from app.services.real_cadastral_provider import REAL_PROVIDER
from app.services.sync_manager import SYNC_MANAGER

STATIC_HTML = PROJECT_ROOT / "app" / "static" / "index.html"


def is_public_deployment() -> bool:
    """클라우드 공개 배포 환경 여부 (외부 방문자가 서버 API 키/로컬 파일을 덮어쓰지 못하도록 잠금)."""
    flag = os.environ.get("PUBLIC_DEPLOYMENT", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(
        os.environ.get("RAILWAY_ENVIRONMENT")
        or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        or os.environ.get("RENDER")
        or os.environ.get("FLY_APP_NAME")
    )

# 주요 지역 빠른 이동 좌표 + V-World 공식 검색 API 우선 연동
QUICK_PLACES: dict[str, tuple[float, float, str]] = {
    "삼성빌라": (37.47955, 127.00920, "서울 서초구 서초동 예술의전당 앞 (삼성빌라 일대)"),
    "예술의전당": (37.47955, 127.00920, "서울 서초구 서초동 예술의전당 앞 (삼성빌라 일대)"),
    "서초동": (37.4840, 127.0145, "서울 서초구 서초동 일대"),
    "성내3동": (37.53225, 127.13635, "서울 강동구 성내3동 (해가든·일심아파트 일대)"),
    "일심아파트": (37.53141, 127.13625, "서울 강동구 성내동 396-10 일심아파트"),
    "해가든아파트": (37.53253, 127.13765, "서울 강동구 성내동 387-48 해가든아파트"),
    "천호동": (37.5405, 127.1265, "서울 강동구 천호동 일대"),
    "역삼동": (37.5005, 127.0365, "서울 강남구 역삼동 일대"),
    "청담동": (37.5240, 127.0480, "서울 강남구 청담동 일대"),
    "성수동": (37.5445, 127.0560, "서울 성동구 성수동2가 일대"),
    "합정동": (37.5495, 126.9145, "서울 마포구 합정동 일대"),
}


def geocode_query(query: str) -> dict:
    q = query.strip()
    if not q:
        return {"found": False, "detail": "검색어를 입력해 주세요."}

    # 1) 브이월드 공식 지명·도로명·지번 검색 최우선 (전국 건물·빌라·지번 정확 매칭)
    vw_res = REAL_PROVIDER.search_vworld(q)
    if vw_res is not None:
        return vw_res

    # 2) 내장 빠른 좌표 사전
    for k, (lat, lon, label) in QUICK_PLACES.items():
        if k in q:
            return {"found": True, "lat": lat, "lon": lon, "display_name": label}

    # 3) Nominatim 보조 검색
    try:
        search_q = q if ("서울" in q or "시" in q or "구" in q) else f"서울 {q}"
        url = (
            "https://nominatim.openstreetmap.org/search?format=json&limit=1&q="
            + urllib.parse.quote(search_q)
        )
        req = urllib.request.Request(url, headers={"User-Agent": "kr-far-analyzer/5.0"})
        res = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
        if res:
            return {
                "found": True,
                "lat": float(res[0]["lat"]),
                "lon": float(res[0]["lon"]),
                "display_name": res[0].get("display_name", q),
            }
    except Exception:
        pass

    return {"found": False, "detail": f"'{q}' 위치를 찾을 수 없습니다."}


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        sys.stdout.write(f"[HTTP] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw else {}

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return

    def _proxy_binary(self, url: str, fallback_mime: str = "image/png") -> None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "kr-far-analyzer/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", fallback_mime)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return
        except Exception:
            try:
                self.send_response(204)
                self.end_headers()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            html_bytes = STATIC_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)
        elif parsed.path == "/health":
            st = REAL_PROVIDER.get_status()
            if is_public_deployment():
                st["vworld_key_masked"] = "환경변수 보호됨" if st.get("vworld_configured") else ""
                st["public_data_key_masked"] = "환경변수 보호됨" if st.get("public_data_configured") else ""
                st["config_locked"] = True
            self._send_json(
                {
                    "status": "ok",
                    "engine": "EPSG:5179 Real Cadastral Engine (VWorld LP_PA_CBND_BUBUN + Official SHP/GeoJSON)",
                    "datasource": st,
                    "auto_sync": SYNC_MANAGER.auto_scheduler_enabled,
                }
            )
        elif parsed.path == "/api/v1/datasource/status":
            st = REAL_PROVIDER.get_status()
            if is_public_deployment():
                st["vworld_key_masked"] = "환경변수 보호됨" if st.get("vworld_configured") else ""
                st["public_data_key_masked"] = "환경변수 보호됨" if st.get("public_data_configured") else ""
                st["config_locked"] = True
                if REAL_PROVIDER.has_vworld:
                    st["client_vworld_direct"] = True
                    st["vworld_client_key"] = REAL_PROVIDER.vworld_api_key
                    st["vworld_client_domain"] = REAL_PROVIDER.vworld_domain
            else:
                st["config_locked"] = False
                st["client_vworld_direct"] = False
            self._send_json(st)
        elif parsed.path == "/api/v1/analyze/parcels":
            bbox_str = qs.get("bbox", [None])[0]
            prefix = qs.get("bjdong_prefix", [None])[0]
            inc_roads_q = qs.get("include_roads", ["true"])[0].lower() not in ("false", "0", "no")
            parsed_bbox = None
            if bbox_str:
                try:
                    parts = [float(x) for x in bbox_str.split(",")]
                    if len(parts) == 4:
                        parsed_bbox = (parts[0], parts[1], parts[2], parts[3])
                except ValueError:
                    parsed_bbox = None
            fc = LIVE_STORE.to_geojson_collection(
                bjdong_prefix=prefix, bbox=parsed_bbox, include_roads=inc_roads_q
            )
            if is_public_deployment() and REAL_PROVIDER.has_vworld and parsed_bbox is not None:
                fc["missing_vworld_tiles"] = REAL_PROVIDER.get_missing_vworld_tiles_for_bbox(*parsed_bbox)
                if "meta" in fc and isinstance(fc["meta"], dict):
                    fc["meta"]["config_locked"] = True
                    fc["meta"]["client_vworld_direct"] = True
                    fc["meta"]["vworld_client_key"] = REAL_PROVIDER.vworld_api_key
                    fc["meta"]["vworld_client_domain"] = REAL_PROVIDER.vworld_domain
                    fc["meta"]["vworld_key_masked"] = "환경변수 보호됨"
                    fc["meta"]["public_data_key_masked"] = "환경변수 보호됨"
            self._send_json(fc)
        elif parsed.path.startswith("/api/v1/analyze/parcel/"):
            pnu = parsed.path.rsplit("/", 1)[-1].strip()
            enriched_props = LIVE_STORE.enrich_single_parcel_now(pnu)
            if enriched_props is None:
                self._send_json({"detail": "Parcel not found"}, status=404)
            else:
                self._send_json({"ok": True, "properties": enriched_props})
        elif parsed.path.startswith("/api/v1/tiles/vworld/"):
            # 브이월드 공식 한국 정밀 지도 WMTS 프록시 (API 키 서버 측 안전 보관)
            # 형식: /api/v1/tiles/vworld/{Base|Satellite|Hybrid}/{z}/{y}/{x}
            if not REAL_PROVIDER.has_vworld:
                self.send_response(204)
                self.end_headers()
                return
            parts = parsed.path.strip("/").split("/")
            if len(parts) == 8:
                layer_nm, z_s, y_s, x_s = parts[4], parts[5], parts[6], parts[7]
                if layer_nm in ("Base", "Satellite", "Hybrid", "gray", "midnight"):
                    ext = "jpeg" if layer_nm == "Satellite" else "png"
                    tile_url = (
                        f"https://api.vworld.kr/req/wmts/1.0.0/{REAL_PROVIDER.vworld_api_key}"
                        f"/{layer_nm}/{z_s}/{y_s}/{x_s}.{ext}"
                    )
                    self._proxy_binary(tile_url, "image/jpeg" if ext == "jpeg" else "image/png")
                    return
            self.send_response(404)
            self.end_headers()
        elif parsed.path == "/api/v1/wms/vworld":
            # 브이월드 공식 연속지적도 WMS 이미지 레이어 프록시
            if not REAL_PROVIDER.has_vworld:
                self.send_response(204)
                self.end_headers()
                return
            fwd_params = {k: v[0] for k, v in qs.items()}
            fwd_params["key"] = REAL_PROVIDER.vworld_api_key
            fwd_params["domain"] = REAL_PROVIDER.vworld_domain
            wms_url = f"https://api.vworld.kr/req/wms?{urllib.parse.urlencode(fwd_params)}"
            self._proxy_binary(wms_url, "image/png")
        elif parsed.path == "/api/v1/geocode":
            q = qs.get("q", [""])[0]
            self._send_json(geocode_query(q))
        elif parsed.path == "/api/v1/sync/status":
            self._send_json(SYNC_MANAGER.get_status())
        else:
            self._send_json({"detail": "Not Found"}, status=404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            payload = self._read_json_body()
        except Exception as exc:
            self._send_json({"detail": f"Invalid JSON: {exc}"}, status=400)
            return

        if parsed.path == "/api/v1/datasource/test-vworld":
            if is_public_deployment():
                self._send_json({"ok": False, "error": "공개 배포 환경에서는 서버 관리자가 API 키를 관리합니다."}, status=403)
                return
            res = REAL_PROVIDER.test_vworld_connection(
                api_key=str(payload.get("vworld_api_key") or REAL_PROVIDER.vworld_api_key),
                domain=str(payload.get("vworld_domain") or REAL_PROVIDER.vworld_domain),
            )
            self._send_json(res)
        elif parsed.path == "/api/v1/datasource/config":
            if is_public_deployment():
                self._send_json({"ok": False, "error": "공개 배포 환경에서는 API 키 설정을 변경할 수 없습니다."}, status=403)
                return
            vk = payload.get("vworld_api_key")
            vd = payload.get("vworld_domain")
            pk = payload.get("public_data_api_key")
            # 빈 문자열이 아닌 값만 갱신(명시적 초기화 제외)
            status = REAL_PROVIDER.update_credentials(
                vworld_api_key=vk if vk is not None else None,
                vworld_domain=vd if vd is not None else None,
                public_data_api_key=pk if pk is not None else None,
            )
            LIVE_STORE.reset()
            self._send_json({"ok": True, "status": status})
        elif parsed.path == "/api/v1/datasource/upload":
            if is_public_deployment():
                self._send_json({"ok": False, "error": "공개 배포 환경에서는 서버 파일 업로드를 제한하고 있습니다."}, status=403)
                return
            fname = str(payload.get("filename") or "")
            b64 = str(payload.get("content_base64") or "")
            if not fname or not b64:
                self._send_json({"ok": False, "error": "파일명과 파일 데이터가 필요합니다."}, status=400)
                return
            try:
                raw_bytes = base64.b64decode(b64)
                res = REAL_PROVIDER.import_uploaded_file(fname, raw_bytes)
                LIVE_STORE.reset()
                self._send_json(res)
            except Exception as exc:
                self._send_json({"ok": False, "error": f"파일 파싱 오류: {exc}"}, status=400)
        elif parsed.path == "/api/v1/datasource/rescan":
            if is_public_deployment():
                self._send_json({"ok": False, "error": "공개 배포 환경에서는 관리자 전용 기능입니다."}, status=403)
                return
            cnt = REAL_PROVIDER.scan_and_load_local_files()
            LIVE_STORE.reset()
            self._send_json({"ok": True, "local_parcel_count": cnt, "status": REAL_PROVIDER.get_status()})
        elif parsed.path == "/api/v1/cache/ingest-vworld":
            res = REAL_PROVIDER.ingest_client_vworld_payload(payload)
            self._send_json(res)
        elif parsed.path == "/api/v1/analyze/enrich-hub-viewport":
            pnus = payload.get("pnus") or []
            max_buns = max(1, min(20, int(payload.get("max_buns", 8))))
            self._send_json(LIVE_STORE.enrich_viewport_hub_now(pnus, max_buns=max_buns))
        elif parsed.path == "/api/v1/analyze/zone":
            result = analyze_zone_pure_5179(
                zone_name=payload.get("zone_name", "사용자 자유 지정 구역"),
                geometry_dict=payload.get("geometry"),
                selected_pnu_override=payload.get("selected_pnu_list"),
                min_overlap_ratio=float(payload.get("min_overlap_ratio", 0.50)),
                aging_threshold_years=int(payload.get("aging_threshold_years", 30)),
                include_roads=bool(payload.get("include_roads", True)),
            )
            self._send_json(result)
        elif parsed.path == "/api/v1/sync/run":
            target = str(payload.get("target", "all"))
            self._send_json(SYNC_MANAGER.run_manual_sync(target))
        elif parsed.path == "/api/v1/sync/simulate":
            event_type = str(payload.get("event_type", "RESET"))
            self._send_json(SYNC_MANAGER.simulate_change_event(event_type))
        elif parsed.path == "/api/v1/sync/policy":
            self._send_json(SYNC_MANAGER.update_policy(payload))
        else:
            self._send_json({"detail": "Not Found"}, status=404)

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/v1/sync/policy":
            payload = self._read_json_body()
            self._send_json(SYNC_MANAGER.update_policy(payload))
        else:
            self._send_json({"detail": "Not Found"}, status=404)


if __name__ == "__main__":
    st = REAL_PROVIDER.get_status()
    pub_mode = is_public_deployment()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST") or ("0.0.0.0" if (pub_mode or "PORT" in os.environ) else "127.0.0.1")
    print(f"INFO:     Real cadastral datasource mode = {st['mode']} | public_deployment = {pub_mode}", flush=True)
    ThreadingHTTPServer.allow_reuse_address = bool(pub_mode or "PORT" in os.environ)
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print(f"INFO:     kr-far-analyzer running on http://{host}:{port}", flush=True)
    server.serve_forever()
