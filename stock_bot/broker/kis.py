"""한국투자증권 KIS OpenAPI 클라이언트.

참고 문서: https://apiportal.koreainvestment.com/apiservice
TR ID 는 모의투자(paper) / 실전(real)에서 다르므로 분기 처리한다.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from stock_bot.config import settings

try:
    import fcntl  # Linux 전용. 두 봇 프로세스 간 유량 조율(파일락)에 사용.
except ImportError:  # Windows 로컬/테스트 → 프로세스 내부 게이트로 폴백
    fcntl = None

# 환경별로 토큰이 다르므로 paper/real 분리 캐시
TOKEN_CACHE_DIR = Path(".kis_tokens")


@dataclass
class Quote:
    symbol: str
    price: float
    change_pct: float


class OrderRejectedError(RuntimeError):
    """KIS 주문이 거부됨 (rt_cd != 0). 영업일 아님·증거금 부족 등."""


# ── 실전 키 시세 전용 채널 (2026-12-07) ─────────────────────────────────
# 사용자 결정: 조회·데이터 수집은 실전 키(한도 20/s), 주문·계좌는 모의 키만.
# 이 채널은 '시세 GET' 외에는 아무것도 보낼 수 없게 만든다:
#   - 허용 경로: 아래 접두사의 GET 뿐 (주문 order-cash, 계좌 inquire-balance 등은
#     /trading/ 아래라 원천 차단). POST 메서드는 토큰 발급 외에 아예 없다.
#   - 계좌번호(CANO/ACNT_PRDT_CD) 파라미터가 섞이면 즉시 예외.
#   - 실전 계좌번호는 설정 어디에도 없다 → 설령 우회해도 주문 요청을 만들 수 없다.
_QC_DOWN_UNTIL = 0.0
# 모의 키로 나눠 보낸 시세 조회 수(이 프로세스) — 실전 통계 줄에 같이 찍는다
_SHARE_STAT = {"ok": 0, "fail": 0}
# 웹 파라미터 저장 시 web 이 쓰는 실행 중 설정 파일 {"rps": 실전 상한, "paper_share": bool}.
# 모든 컨테이너가 몇 초 안에 읽어 재시작 없이 반영한다.
QUOTE_RUNTIME_PATH = "/app/data/.kis_quote_runtime.json"
_RT_CACHE: dict[str, Any] = {"mtime": None, "checked": 0.0, "val": {}}


def quote_runtime() -> dict[str, Any]:
    """웹에서 바꾼 실전 시세 상한·모의 같이쓰기 값(없으면 {}). 3초마다 파일 변경만 확인."""
    now = time.monotonic()
    if now - _RT_CACHE["checked"] < 3.0:
        return _RT_CACHE["val"]
    _RT_CACHE["checked"] = now
    try:
        m = os.stat(QUOTE_RUNTIME_PATH).st_mtime
        if m != _RT_CACHE["mtime"]:
            import json as _json
            with open(QUOTE_RUNTIME_PATH, encoding="utf-8") as fp:
                v = _json.load(fp)
            _RT_CACHE["val"] = v if isinstance(v, dict) else {}
            _RT_CACHE["mtime"] = m
    except (OSError, ValueError):
        _RT_CACHE["val"], _RT_CACHE["mtime"] = {}, None
    return _RT_CACHE["val"]


def ws_quote_channel():
    """웹소켓을 실전 키로 받을지: KIS_WS_ENV=real 이고 실전 시세 채널이 켜져 있을 때만."""
    if settings.kis_ws_env != "real":
        return None
    return quote_channel()


def ws_dual_enabled() -> bool:
    v = quote_runtime().get("ws_dual")
    return bool(settings.kis_ws_dual if v is None else v)


def mirror_ws_target():
    """보조 웹소켓 (url, 승인키 함수) — 주 연결의 반대쪽 키. 실전 시세 채널이 없으면 None."""
    from stock_bot.broker.kis_ws import WS_URL_PAPER, WS_URL_REAL
    qc = quote_channel()
    if qc is None:
        return None
    if ws_quote_channel() is not None:          # 주 = 실전 → 보조 = 모의

        def _paper_key() -> str:
            b = KISBroker()
            try:
                return b.paper_approval_key()
            finally:
                b.close()
        return WS_URL_PAPER, _paper_key
    return WS_URL_REAL, qc.get_approval_key     # 주 = 모의 → 보조 = 실전


def paper_quote_share() -> bool:
    v = quote_runtime().get("paper_share")
    return bool(settings.kis_paper_quote_share if v is None else v)  # 실전 시세 채널 장애 시 이 시각(monotonic)까지 모의로 조회

_QUOTE_PREFIXES = (
    "/uapi/domestic-stock/v1/quotations/",
    "/uapi/domestic-stock/v1/ranking/",
)
_REAL_BASE = "https://openapi.koreainvestment.com:9443"


def _is_quote_path(path: str) -> bool:
    return any(path.startswith(p) for p in _QUOTE_PREFIXES)


class RealQuoteChannel:
    """실전 키로 시세 GET 만 보내는 채널. 주문·계좌 호출 수단이 없다."""

    def __init__(self, app_key: str, app_secret: str, rps: float) -> None:
        self.app_key = app_key
        self._secret = app_secret
        self._rps = max(1.0, float(rps))
        self._rps_max = self._rps  # 설정 상한
        # 하한 3/s: KIS 신규 키 3일 제한값. 실측(12/07)상 초과 응답은 한도 아래서도 섞여 나온다
        # (KIS "서버 분산 정책상 일부 미통과 → 즉시 재호출") → 초과 1건마다 깎으면 1/s 까지 무너진다.
        self._rps_min = min(3.0, self._rps)
        self._win_t0 = time.monotonic()   # 2초 창 단위로 초과 비율을 보고 속도 조정
        self._win_ok = 0
        self._win_over = 0
        self._stat_t0 = time.monotonic()
        self._stat_ok = 0
        self._stat_over = 0
        # 감속된 속도를 같은 키를 쓰는 모든 컨테이너가 공유(한 봇만 느려지고 다른 봇이 한도를 채우는 것 방지)
        self._rps_path = "/app/data/.kis_quote_rps" if os.path.isdir("/app/data") else None
        self._client = httpx.Client(base_url=_REAL_BASE, timeout=30.0)
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._lock = threading.Lock()
        self._last_ts = 0.0
        self._wait_lock = threading.Lock()
        self._waiting = 0  # 이 프로세스에서 실전 게이트에 줄 선 스레드 수
        self._gate_fd: int | None = None
        if fcntl is not None and os.path.isdir("/app/data"):
            try:
                self._gate_fd = os.open("/app/data/.kis_quote_rate_gate", os.O_RDWR | os.O_CREAT, 0o644)
            except OSError:
                self._gate_fd = None

    # 토큰: swing collector DataBroker(real) 와 같은 캐시 파일을 공유 → 컨테이너마다
    # 새로 발급받지 않는다(KIS 토큰 발급은 분당 1회 제한).
    _TOKEN_PATH = TOKEN_CACHE_DIR / "data_real.json"

    def _load_token(self) -> None:
        try:
            d = json.loads(self._TOKEN_PATH.read_text(encoding="utf-8"))
            if d.get("app_key") == self.app_key and time.time() < float(d.get("expires_at", 0)) - 300:
                self._token, self._token_expires_at = d["access_token"], float(d["expires_at"])
        except Exception:
            pass

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        with self._lock:
            self._load_token()
            if self._token and time.time() < self._token_expires_at - 60:
                return self._token
            lock_fd = None
            try:
                if fcntl is not None:
                    TOKEN_CACHE_DIR.mkdir(exist_ok=True)
                    lock_fd = os.open(str(self._TOKEN_PATH) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                    self._load_token()  # 다른 컨테이너가 방금 받았을 수 있다
                    if self._token and time.time() < self._token_expires_at - 60:
                        return self._token
                resp = self._client.post("/oauth2/tokenP", json={
                    "grant_type": "client_credentials", "appkey": self.app_key, "appsecret": self._secret})
                resp.raise_for_status()
                data = resp.json()
                self._token = data["access_token"]
                self._token_expires_at = time.time() + int(data.get("expires_in", 86400))
                TOKEN_CACHE_DIR.mkdir(exist_ok=True)
                self._TOKEN_PATH.write_text(json.dumps({
                    "app_key": self.app_key, "access_token": self._token,
                    "expires_at": self._token_expires_at}), encoding="utf-8")
                logger.info("KIS 실전 시세 전용 토큰 발급 (주문 불가 채널)")
                return self._token
            finally:
                if lock_fd is not None:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    finally:
                        os.close(lock_fd)

    def _apply_cap(self) -> None:
        """웹에서 바꾼 실전 상한(1~18/s)을 반영. 하한은 min(3, 상한)."""
        try:
            cap = float(quote_runtime().get("rps") or 0)
        except (TypeError, ValueError):
            cap = 0.0
        if 1.0 <= cap <= 18.0 and cap != self._rps_max:
            self._rps_max = cap
            self._rps_min = min(3.0, cap)
            self._rps = max(self._rps_min, min(cap, self._rps))
            logger.info("실전 시세 상한 변경(웹) → {:.1f}/s", cap)

    def _shared_rps(self) -> float:
        """공유 파일의 현재 속도(없거나 깨지면 자기 값). 설정 상한을 넘지 않는다."""
        self._apply_cap()
        if self._rps_path:
            try:
                with open(self._rps_path) as fp:
                    v = float(fp.read().strip() or 0)
                if v >= 1.0:
                    self._rps = max(self._rps_min, min(self._rps_max, v))
            except (OSError, ValueError):
                pass
        return self._rps

    def _set_rps(self, v: float) -> None:
        self._rps = max(self._rps_min, min(self._rps_max, v))
        if self._rps_path:
            try:
                tmp = f"{self._rps_path}.{os.getpid()}"
                with open(tmp, "w") as fp:
                    fp.write(f"{self._rps:.3f}")
                os.replace(tmp, self._rps_path)
            except OSError:
                pass

    def busy(self) -> bool:
        """지금 호출하면 실전 게이트에서 기다려야 하나(혼잡). 락 없이 엿보기만 한다."""
        gap = 1.0 / self._rps
        try:
            if self._gate_fd is not None:
                raw = os.pread(self._gate_fd, 64, 0).strip()
                last = float(raw) if raw else 0.0
                return last + gap > time.time()
        except (OSError, ValueError):
            return False
        return self._last_ts + gap > time.monotonic()

    def queue_wait(self) -> float:
        """이 프로세스에서 지금 실전 게이트에 줄 서면 대략 몇 초 뒤 나가나(엿보기, 추정)."""
        gap = 1.0 / self._rps
        try:
            if self._gate_fd is not None:
                raw = os.pread(self._gate_fd, 64, 0).strip()
                head = (float(raw) if raw else 0.0) + gap - time.time()
            else:
                head = self._last_ts + gap - time.monotonic()
        except (OSError, ValueError):
            head = 0.0
        return max(0.0, head) + self._waiting * gap

    def _throttle(self) -> None:
        gap = 1.0 / self._shared_rps()
        with self._wait_lock:
            self._waiting += 1
        try:
            self._throttle_inner(gap)
        finally:
            with self._wait_lock:
                self._waiting -= 1

    def _throttle_inner(self, gap: float) -> None:
        with self._lock:
            if self._gate_fd is not None:
                try:
                    fcntl.flock(self._gate_fd, fcntl.LOCK_EX)
                    try:
                        os.lseek(self._gate_fd, 0, os.SEEK_SET)
                        raw = os.read(self._gate_fd, 64).strip()
                        try:
                            last = float(raw) if raw else 0.0
                        except ValueError:
                            last = 0.0
                        wait = last + gap - time.time()
                        if 0 < wait <= 2:
                            time.sleep(wait)
                        p = f"{time.time():.6f}".encode()
                        os.lseek(self._gate_fd, 0, os.SEEK_SET)
                        os.write(self._gate_fd, p)
                        os.ftruncate(self._gate_fd, len(p))
                        return
                    finally:
                        fcntl.flock(self._gate_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            wait = self._last_ts + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_ts = time.monotonic()

    def get(self, path: str, tr_id: str, params: dict[str, Any]) -> httpx.Response:
        if not _is_quote_path(path):
            raise PermissionError(f"실전 시세 채널은 시세 조회만 허용: {path}")
        if any(k.upper() in ("CANO", "ACNT_PRDT_CD") for k in params):
            raise PermissionError("실전 시세 채널에 계좌번호 파라미터 금지")
        if tr_id[:1] in ("T", "V") and tr_id[1:4] in ("TTC", "TTT"):
            raise PermissionError(f"실전 시세 채널에 주문·계좌 TR 금지: {tr_id}")
        # KIS 는 유량 초과를 HTTP 500 + EGW00201 로 돌려준다. 공지대로 곧바로 다시 부른다(0.1~0.5초).
        # 속도는 2초 창마다: 초과가 성공보다 많으면 20% 감속(하한 3/s), 초과 10% 미만이면 10% 가속(설정 상한).
        # 유량 초과는 모의 폴백으로 넘기지 않는다(호출측 _get_with_retry 참고).
        for attempt in range(5):
            self._throttle()
            headers = {
                "content-type": "application/json; charset=utf-8",
                "authorization": f"Bearer {self._ensure_token()}",
                "appkey": self.app_key, "appsecret": self._secret,
                "tr_id": tr_id, "custtype": "P",
            }
            resp = self._client.get(path, headers=headers, params=params)
            over = resp.status_code >= 500 and "EGW00201" in resp.text[:300]
            if over or resp.status_code < 500:
                self._account(over)
            if over:
                time.sleep(0.1 * (attempt + 1))
                continue
            if resp.status_code < 500:
                with self._lock:
                    el = time.monotonic() - self._stat_t0
                    if el >= 60:
                        sh = _SHARE_STAT["ok"]
                        logger.info("실전 시세 최근 {:.0f}초: 성공 {:.1f}건/s · 초과 {}건 · 설정 {:.1f}/s"
                                    " · 모의 나눠쓰기 {:.1f}건/s(실패 {}) · 합계 {:.1f}건/s",
                                    el, self._stat_ok / el, self._stat_over, self._rps,
                                    sh / el, _SHARE_STAT["fail"], (self._stat_ok + sh) / el)
                        self._stat_t0, self._stat_ok, self._stat_over = time.monotonic(), 0, 0
                        _SHARE_STAT["ok"] = _SHARE_STAT["fail"] = 0
            return resp
        return resp

    def _account(self, over: bool) -> None:
        """성공/초과 집계 + 2초 창 단위 속도 조정."""
        msg = None
        with self._lock:
            if over:
                self._stat_over += 1
                self._win_over += 1
            else:
                self._stat_ok += 1
                self._win_ok += 1
            now = time.monotonic()
            if now - self._win_t0 >= 2.0:
                ok, ov = self._win_ok, self._win_over
                old = self._rps
                if ov > ok and self._rps > self._rps_min:
                    self._set_rps(self._rps * 0.8)
                elif ok and ov * 10 < ok and self._rps < self._rps_max:
                    self._set_rps(self._rps * 1.1)
                if self._rps < old:
                    msg = f"실전 시세 초과 많음(2초 성공 {ok}·초과 {ov}) → {self._rps:.1f}/s 로 낮춤"
                self._win_t0, self._win_ok, self._win_over = now, 0, 0
        if msg:
            logger.info(msg)

    def get_approval_key(self) -> str:
        """웹소켓 실시간 시세(H0STCNT0) 승인키 — 실전 서버. 승인키는 시세 수신 전용이라
        주문 수단이 아니다(주문은 REST order-cash 뿐이고 그 경로는 이 채널에서 막혀 있다)."""
        resp = self._client.post("/oauth2/Approval", json={
            "grant_type": "client_credentials", "appkey": self.app_key, "secretkey": self._secret})
        resp.raise_for_status()
        return resp.json()["approval_key"]

    def reset_client(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
        self._client = httpx.Client(base_url=_REAL_BASE, timeout=30.0)

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
        if self._gate_fd is not None:
            try:
                os.close(self._gate_fd)
            except OSError:
                pass
            self._gate_fd = None


_QUOTE_CHANNEL: RealQuoteChannel | None = None
_QUOTE_CHANNEL_INIT = False
_QUOTE_CHANNEL_LOCK = threading.Lock()


def quote_channel() -> RealQuoteChannel | None:
    """KIS_QUOTE_ENV=real 이고 키가 있으면 프로세스 공용 실전 시세 채널, 아니면 None(모의 사용)."""
    global _QUOTE_CHANNEL, _QUOTE_CHANNEL_INIT
    if _QUOTE_CHANNEL_INIT:
        return _QUOTE_CHANNEL
    with _QUOTE_CHANNEL_LOCK:
        if not _QUOTE_CHANNEL_INIT:
            if settings.kis_quote_env == "real":
                k, s = settings.kis_data_app_key.strip(), settings.kis_data_app_secret.strip()
                if k and s:
                    _QUOTE_CHANNEL = RealQuoteChannel(k, s, settings.kis_quote_rps)
                    logger.info("KIS 시세 조회: 실전 키 전용 채널 ({}/s) · 주문·계좌는 모의 키", settings.kis_quote_rps)
                else:
                    logger.warning("KIS_QUOTE_ENV=real 인데 KIS_DATA_APP_KEY/SECRET 이 없다 — 시세도 모의 키로 폴백")
            _QUOTE_CHANNEL_INIT = True
    return _QUOTE_CHANNEL


class KISBroker:
    def __init__(self) -> None:
        self.base_url = settings.kis_base_url
        self.app_key = settings.kis_app_key
        self.app_secret = settings.kis_app_secret
        self.account_no = settings.kis_account_no
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._client = httpx.Client(base_url=self.base_url, timeout=30.0)
        # 분봉 캐시: symbol → 마지막 정상 응답 데이터 (5xx 완전 실패 시 폴백용)
        self._minute_ohlcv_cache: dict[str, list] = {}
        # 오늘 분봉(페이지네이션+resample) 캐시: "symbol_interval" → (bar_key, result)
        self._minute_today_cache: dict[str, tuple[Any, list]] = {}
        # 증분 캐싱용 원본 1분봉 누적: symbol → (날짜, {time: bar}).
        # 확정된 과거 1분봉은 다시 안 받고, 최신 구간만 받아 덮어쓴다.
        self._minute_raw_accum: dict[str, tuple[Any, dict[str, dict[str, Any]]]] = {}
        # 능동 유량 게이트(RateLimiter): 호출이 한도에 걸리기 전 간격을 띄운다.
        self._req_lock = threading.Lock()
        # priority=True 호출(청산 손절/익절 체크)이 대기 중인 일반 호출보다
        # 먼저 게이트를 통과하도록 하는 프로세스 내 우선순위 큐(2026-08-15).
        self._req_cond = threading.Condition(self._req_lock)
        self._priority_waiting = 0
        self._throttle_busy = False
        self._last_req_ts: float = 0.0
        # 프로세스 간 유량 조율용 공유 락 파일 fd. 두 봇이 같은 앱키를 쓰므로
        # 이 파일의 '마지막 호출 시각'을 flock 으로 상호배제해 합산 한도를 지킨다.
        # close() 전용 락. _gate_fd 를 '꺼내고 None 으로 바꾸는' 동작을
        # 원자화해 두 스레드가 같은 fd 를 두 번 닫는 것을 막는다(2026-09-09).
        self._close_lock = threading.Lock()
        self._gate_fd: int | None = self._open_gate_fd()
        # 개장일 캐시: "YYYYMMDD" → 개장 여부(True/False). 일 1회 조회.
        self._holiday_cache: dict[str, bool] = {}
        # 휴장일 API가 데이터를 못 준 날짜(모의 도메인 미지원 등) → 재조회 안 함
        self._holiday_unavailable: set[str] = set()

    @staticmethod
    def _code(symbol: str) -> str:
        """'005930.KS' → '005930' (KIS API는 6자리 코드만 허용)."""
        return symbol.split(".")[0]

    # ---------- Auth ----------
    @property
    def _token_cache_path(self) -> Path:
        return TOKEN_CACHE_DIR / f"{settings.kis_env}.json"

    def _load_cached_token(self) -> None:
        """디스크 캐시에서 유효 토큰 로드. 실패/만료 시 무시."""
        p = self._token_cache_path
        if not p.exists():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("app_key") != self.app_key:
                return  # 키가 바뀌면 캐시 무효
            if time.time() < float(data.get("expires_at", 0)) - 300:
                self._token = data["access_token"]
                self._token_expires_at = float(data["expires_at"])
        except Exception as exc:
            logger.debug("token cache load failed: {}", exc)

    def _save_token_cache(self) -> None:
        try:
            TOKEN_CACHE_DIR.mkdir(exist_ok=True)
            self._token_cache_path.write_text(
                json.dumps(
                    {
                        "app_key": self.app_key,
                        "access_token": self._token,
                        "expires_at": self._token_expires_at,
                    }
                ),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("token cache save failed: {}", exc)

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        # 인스턴스마다 재생성되는 경우를 위해 디스크 캐시 먼저 확인
        self._load_cached_token()
        if self._token and time.time() < self._token_expires_at - 60:
            return self._token
        resp = self._client.post(
            "/oauth2/tokenP",
            json={
                "grant_type": "client_credentials",
                "appkey": self.app_key,
                "appsecret": self.app_secret,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = data["access_token"]
        self._token_expires_at = time.time() + int(data.get("expires_in", 86400))
        self._save_token_cache()
        logger.info("KIS access token issued (env={}, cached)", settings.kis_env)
        return self._token

    def _headers(self, tr_id: str) -> dict[str, str]:
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self._ensure_token()}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    def _open_gate_fd(self) -> int | None:
        """프로세스 간 공유 게이트 파일 fd 를 연다(없으면 None → 내부 게이트만)."""
        if fcntl is None:
            return None  # Windows: 파일락 미지원 → 내부 게이트로 폴백
        path = settings.kis_gate_path
        if not path:
            return None
        try:
            return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as exc:
            logger.warning("KIS 유량 게이트 파일 열기 실패({}) — 내부 게이트만 사용", exc)
            return None

    def _throttle(self, priority: bool = False) -> None:
        """능동 유량 게이트. 마지막 호출로부터 최소 간격(1/한도초)이 지나도록 대기.

        한도에 '걸린 뒤 백오프'가 아니라 '걸리기 전에' 호출을 평탄화한다.
        공유 락 파일이 있으면 두 봇(별 프로세스) 합산까지 같은 키 한도로 조율하고,
        없으면(Windows 등) 프로세스 내부 간격만 강제한다.

        priority=True(청산 손절/익절 시세조회 등)는 같은 프로세스 내에서 대기 중인
        일반 호출보다 먼저 게이트를 통과한다(2026-08-15). 프로세스 간(다른 봇)
        우선순위까지는 보장 못 함 — flock 순서는 커널이 정함. 다만 청산체크가
        차지하는 호출량 자체가 작아(5초 주기) 그 영향은 제한적.
        """
        rate = settings.kis_rate_limit
        if rate <= 0:
            return
        min_interval = 1.0 / rate
        with self._req_cond:
            if priority:
                self._priority_waiting += 1
            try:
                while self._throttle_busy or (not priority and self._priority_waiting > 0):
                    self._req_cond.wait(timeout=0.5)
                self._throttle_busy = True
            finally:
                if priority:
                    self._priority_waiting -= 1
        try:
            if self._gate_fd is not None:
                self._throttle_cross(min_interval)
            else:
                wait = self._last_req_ts + min_interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._last_req_ts = time.monotonic()
        finally:
            with self._req_cond:
                self._throttle_busy = False
                self._req_cond.notify_all()

    def _paper_wait(self) -> float | None:
        """모의 게이트가 몇 초 뒤 비나(엿보기). 같은 프로세스에서 대기·우선 호출 중이면 None."""
        if self._throttle_busy or self._priority_waiting > 0:
            return None
        min_idle = 1.0 / max(0.1, settings.kis_rate_limit) + 0.05
        try:
            fd = self._gate_fd
            if fd is not None:
                raw = os.pread(fd, 64, 0).strip()
                return max(0.0, (float(raw) if raw else 0.0) + min_idle - time.time())
        except (OSError, ValueError):
            return None
        return max(0.0, self._last_req_ts + min_idle - time.monotonic())

    def _try_paper_slot(self, min_idle: float | None = None) -> bool:
        """모의 키 게이트가 min_idle 초 이상 비어 있으면 그 자리를 잡고 True (기다리지 않음).

        실전 채널이 붐빌 때 시세 조회를 모의 키로 나눠 보내는 용도. 주문·계좌 호출이
        모의 1/s 를 쓰므로, 최근 min_idle 초 안에 누가 썼거나 같은 프로세스에서 대기 중이면 양보한다.
        """
        if min_idle is None:
            # 모의 한도(1/s) 간격이 비었으면 바로 쓴다 → 실전 + 모의 합산(신규 키 3+1, 이후 18+1).
            min_idle = 1.0 / max(0.1, settings.kis_rate_limit) + 0.05
        with self._req_cond:
            if self._throttle_busy or self._priority_waiting > 0:
                return False
            self._throttle_busy = True
        try:
            fd = self._gate_fd
            if fd is None:
                if time.monotonic() - self._last_req_ts < min_idle:
                    return False
                self._last_req_ts = time.monotonic()
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False  # 다른 프로세스가 게이트 사용 중
            try:
                raw = os.pread(fd, 64, 0).strip()
                try:
                    last = float(raw) if raw else 0.0
                except ValueError:
                    return False
                now = time.time()
                if now - last < min_idle:
                    return False
                payload = f"{now:.6f}".encode()
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, payload)
                os.ftruncate(fd, len(payload))
                return True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with self._req_cond:
                self._throttle_busy = False
                self._req_cond.notify_all()

    def _throttle_cross(self, min_interval: float) -> None:
        """공유 파일의 '마지막 호출 시각'을 flock 으로 상호배제하며 간격을 강제.

        두 컨테이너가 같은 호스트 파일(같은 inode)을 보므로 한쪽이 락+sleep 하는
        동안 다른 쪽은 대기 → 합산 호출이 키 한도를 넘지 않는다. 벽시계(time.time)
        를 써야 프로세스 간 비교가 가능하다(monotonic 은 프로세스별로 기준이 다름).
        """
        fd = self._gate_fd
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 64).strip()
                try:
                    last = float(raw) if raw else 0.0
                except ValueError:
                    # 게이트 파일 손상. 0 으로 두면 아래 write+ftruncate 가
                    # 정상값으로 덮어써 자가복구된다.
                    # 여기서 안 잡으면 ValueError 는 OSError 도 httpx 예외도
                    # 아니라 _get_with_retry 의 모든 except 절을 그대로
                    # 빠져나간다 → 이 파일을 공유하는 세 컨테이너의 KIS 호출이
                    # 파일을 손으로 고칠 때까지 영구 실패한다.
                    # 2026-09-08 15:21 실제 발생(close_notify 혼입, close() 주석 참조).
                    logger.warning(
                        "KIS 유량 게이트 파일 손상({!r}) — 초기화하고 진행", raw[:32]
                    )
                    last = 0.0
                now = time.time()
                wait = last + min_interval - now
                if 0 < wait <= 5:  # 비정상적으로 큰 대기는 무시(시계 역행/손상 방지)
                    time.sleep(wait)
                    now = time.time()
                payload = f"{now:.6f}".encode()
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, payload)
                os.ftruncate(fd, len(payload))
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            # 파일락 실패 시 내부 게이트로 폴백(틱을 죽이지 않음)
            logger.warning("KIS 유량 게이트 파일락 실패({}) — 내부 간격으로 폴백", exc)
            wait = self._last_req_ts + min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()

    def _get_with_retry(
        self, path: str, tr_id: str, params: dict[str, Any], *, label: str = "",
        attempts: int = 5, priority: bool = False,
    ) -> httpx.Response:
        """KIS GET + 5xx 지수백오프 재시도. 모의서버의 간헐적 500 을 흡수.

        재시도마다 게이트(_throttle)를 다시 통과해 재시도 폭주도 억제한다.

        시세 경로는 실전 시세 전용 채널(설정 시)로 먼저 보낸다. 실전 쪽이 장애(망·5xx·토큰)면
        같은 요청을 모의 키로 한 번만 다시 보내고, 60초간은 모의로 바로 간다.
        한 요청은 항상 한 키로만 나간다(두 키 동시 호출·중복 없음). 주문·계좌 경로는 채널을 절대 안 탄다.
        """
        global _QC_DOWN_UNTIL
        qc = quote_channel() if _is_quote_path(path) else None
        if qc is None or time.monotonic() < _QC_DOWN_UNTIL:
            return self._get_loop(path, tr_id, params, label=label, attempts=attempts,
                                  priority=priority, qc=None)
        # 나눠 쓰기: 실전 게이트가 붐비고 모의 게이트가 2초 이상 비어 있으면 이 요청은 모의 키로.
        # 청산용 우선 조회(priority)는 항상 실전(빠른 쪽). 모의 쪽 실패 시 아래 실전 경로로 계속.
        # (모의 도메인 클라이언트일 때만 — 스윙 DataBroker(real) 같은 하위 클래스는 제외)
        # 실전 줄이 모의 빈자리보다 길면 모의 빈자리까지 기다렸다 모의로 보낸다
        # (예전엔 '지금 당장 비었을 때'만 써서 스레드가 실전 줄에 묶이면 모의 1/s 를 60%만 썼다).
        pw = None
        if (not priority and "openapivts" in self.base_url and paper_quote_share()
                and qc.busy()):
            pw = self._paper_wait()
            if pw is not None and pw > qc.queue_wait():
                pw = None
            elif pw:
                time.sleep(pw)
        if pw is not None and self._try_paper_slot():
            try:
                resp = self._client.get(path, headers=self._headers(tr_id), params=params)
                resp.raise_for_status()
                _SHARE_STAT["ok"] += 1
                return resp
            except Exception:
                _SHARE_STAT["fail"] += 1
        try:
            return self._get_loop(path, tr_id, params, label=label, attempts=min(attempts, 2),
                                  priority=priority, qc=qc)
        except PermissionError:
            raise  # 채널 안전장치 위반은 코드 버그 — 폴백으로 가리지 않는다
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code < 500 and code not in (401, 403, 429):
                raise  # 요청 자체 문제(파라미터 등)는 모의로 보내도 같다
            if "EGW00201" in exc.response.text[:300]:
                raise  # 실전 유량 초과 — 채널이 이미 속도를 낮췄다. 모의(주문 몫)로 몰지 않는다
            err: Exception = exc
        except Exception as exc:  # 망·타임아웃·토큰 발급 실패 등
            err = exc
        _QC_DOWN_UNTIL = time.monotonic() + 60.0
        logger.warning("실전 시세 채널 실패 → 60초간 모의 키로 조회: {} ({})",
                       label or path, type(err).__name__)
        return self._get_loop(path, tr_id, params, label=label, attempts=attempts,
                              priority=priority, qc=None)

    def _get_loop(
        self, path: str, tr_id: str, params: dict[str, Any], *, label: str,
        attempts: int, priority: bool, qc: "RealQuoteChannel | None",
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                if qc is not None:
                    resp = qc.get(path, tr_id, params)
                else:
                    self._throttle(priority=priority)
                    resp = self._client.get(path, headers=self._headers(tr_id), params=params)
                resp.raise_for_status()
                return resp
            except httpx.RemoteProtocolError as exc:
                # KIS 서버가 keep-alive 연결을 닫은 후 재사용 시 발생 → 클라이언트 재생성 후 재시도
                last_exc = exc
                if attempt == attempts - 1:
                    logger.warning(
                        "KIS {} 연결 끊김 (RemoteProtocolError) — {}회 재시도 모두 실패",
                        label or path, attempts - 1,
                    )
                    raise
                # 중간 재시도는 대부분 곧 복구되므로 로그 미출력 (최종 실패에만 WARNING)
                if qc is not None:
                    qc.reset_client()
                else:
                    try:
                        self._client.close()  # 미close 시 keep-alive 소켓 fd 누수 (Errno 24)
                    except Exception:
                        pass
                    self._client = httpx.Client(base_url=self.base_url, timeout=30.0)
                time.sleep(0.5)
            except httpx.TimeoutException as exc:
                # 읽기/연결 타임아웃 (KIS 모의서버 간헐 지연) → 지수백오프 재시도.
                # GET 시세조회는 멱등이라 재시도 안전. 미재시도 시 단발 지연이
                # 곧장 틱 실패로 이어졌음(예: get_minute_ohlcv_today ReadTimeout).
                last_exc = exc
                if attempt == attempts - 1:
                    logger.warning(
                        "KIS {} 타임아웃 — {}회 재시도 모두 실패",
                        label or path, attempts - 1,
                    )
                    raise
                time.sleep(1.0 * (2 ** attempt))
            except httpx.NetworkError as exc:
                # DNS 조회 실패/연결 거부 등 (예: "No address associated with hostname").
                # 서버에 닿기도 전에 끊긴 일시적 망 장애라 잠시 뒤 재시도하면 대부분 복구.
                # 미재시도 시 단발 DNS 끊김이 틱 전체를 중단시켰음.
                last_exc = exc
                if attempt == attempts - 1:
                    logger.warning(
                        "KIS {} 연결/DNS 실패 ({}) — {}회 재시도 모두 실패",
                        label or path, type(exc).__name__, attempts - 1,
                    )
                    raise
                time.sleep(1.0 * (2 ** attempt))
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                code = exc.response.status_code
                if code < 500:
                    raise  # 4xx: 비재시도 → 호출측에서 처리
                if attempt == attempts - 1:
                    logger.warning(
                        "KIS {} returned {} — {}회 재시도 모두 실패",
                        label or path, code, attempts - 1,
                    )
                    raise
                wait = 1.5 * (2 ** attempt)
                # 모의서버 간헐 500 은 보통 재시도로 흡수되므로 로그 미출력
                time.sleep(wait)
        if last_exc:
            raise last_exc
        raise RuntimeError("unreachable")

    # ---------- Market data ----------
    def get_quote(self, symbol: str, *, priority: bool = False) -> Quote:
        """현재가 조회 (국내주식 현재가). priority=True 는 유량 게이트 1순위(청산 체크용)."""
        params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": self._code(symbol)}
        resp = self._get_with_retry(
            "/uapi/domestic-stock/v1/quotations/inquire-price",
            "FHKST01010100", params, label=f"quote {symbol}", priority=priority,
        )
        output = resp.json()["output"]
        return Quote(
            symbol=symbol,
            price=float(output["stck_prpr"]),
            change_pct=float(output["prdy_ctrt"]),
        )

    def get_index_quote(self, code: str = "0001") -> dict[str, float]:
        """국내 업종지수 현재가 조회.

        code: 0001=코스피, 1001=코스닥, 2001=코스피200.
        반환: {"price": 현재지수, "change_pct": 전일대비율}
        실패 시 호출측에서 best-effort 처리(try/except) 가정.
        """
        params = {
            "FID_COND_MRKT_DIV_CODE": "U",
            "FID_INPUT_ISCD": code,
        }
        resp = self._get_with_retry(
            "/uapi/domestic-stock/v1/quotations/inquire-index-price",
            "FHPUP02100000", params, label=f"index {code}",
        )
        output = resp.json().get("output", {}) or {}
        return {
            "price": float(output.get("bstp_nmix_prpr") or 0),
            "change_pct": float(output.get("bstp_nmix_prdy_ctrt") or 0),
        }

    def get_minute_ohlcv(
        self, symbol: str, interval_min: int = 5, count: int = 120
    ) -> list[dict[str, Any]]:
        """당일 분봉 조회 (국내주식 당일분봉).

        interval_min: 1/5/10/30/60 분봉. KIS 는 `FID_INPUT_HOUR_1` 기준 역순 반환.
        5xx 완전 실패 시 이전 캐시 데이터로 폴백해 틱 스킵을 방지한다.
        """
        from datetime import datetime as _dt
        cache_key = f"{symbol}_{interval_min}_{count}"
        params = {
            "FID_ETC_CLS_CODE": "",
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": self._code(symbol),
            "FID_INPUT_HOUR_1": _dt.now().strftime("%H%M%S"),
            "FID_PW_DATA_INCU_YN": "N",
        }
        try:
            resp = self._get_with_retry(
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                "FHKST03010200", params, label=f"minute {symbol}",
            )
        except httpx.HTTPStatusError as exc:
            # 5회 재시도 후에도 5xx → 이전 캐시 반환 (틱 스킵 방지)
            if exc.response.status_code >= 500 and cache_key in self._minute_ohlcv_cache:
                logger.warning(
                    "KIS minute OHLCV 완전 실패 ({}), 이전 캐시 데이터로 대체",
                    symbol,
                )
                return self._minute_ohlcv_cache[cache_key]
            raise
        rows = resp.json().get("output2", [])[:count]
        result = [
            {
                "date": r.get("stck_bsop_date", ""),   # 영업일자 (YYYYMMDD)
                "time": r.get("stck_cntg_hour") or r.get("stck_bsop_hour"),
                "open": float(r["stck_oprc"]),
                "high": float(r["stck_hgpr"]),
                "low": float(r["stck_lwpr"]),
                "close": float(r["stck_prpr"]),
                "volume": int(r.get("cntg_vol", 0) or 0),
            }
            for r in rows
            if r.get("stck_prpr")
        ]
        if result:
            self._minute_ohlcv_cache[cache_key] = result
        return result

    # ---------- 오늘 분봉 페이지네이션 (1분 → N분 실 OHLC) ----------
    _MINUTE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice"

    def _fetch_minute_page(self, code: str, hour1: str) -> list[dict[str, Any]]:
        """hour1(HHMMSS) 기준 과거 30개 1분봉 1페이지. 실패 시 []."""
        params = {
            "FID_ETC_CLS_CODE": "",
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": code,
            "FID_INPUT_HOUR_1": hour1,
            "FID_PW_DATA_INCU_YN": "N",
        }
        try:
            resp = self._get_with_retry(
                self._MINUTE_PATH, "FHKST03010200", params, label=f"minute-page {code}",
            )
        except httpx.HTTPStatusError:
            return []
        rows = resp.json().get("output2", [])
        out: list[dict[str, Any]] = []
        for r in rows:
            t = r.get("stck_cntg_hour") or r.get("stck_bsop_hour")
            if not t or not r.get("stck_prpr"):
                continue
            out.append({
                "date": r.get("stck_bsop_date", ""),
                "time": t,
                "open": float(r["stck_oprc"]),
                "high": float(r["stck_hgpr"]),
                "low": float(r["stck_lwpr"]),
                "close": float(r["stck_prpr"]),
                "volume": int(r.get("cntg_vol", 0) or 0),
            })
        return out

    @staticmethod
    def _resample_minute(bars_asc: list[dict[str, Any]], interval: int) -> list[dict[str, Any]]:
        """1분봉(오름차순) → N분봉 실 OHLC, newest-first 반환. origin=start_day(09:00 정렬)."""
        from datetime import datetime as _dt

        import pandas as pd

        if not bars_asc:
            return []
        today = _dt.now().date()
        date_str = today.strftime("%Y%m%d")
        if interval <= 1:
            return list(reversed(bars_asc))
        idx = [_dt.combine(today, _dt.strptime(b["time"], "%H%M%S").time()) for b in bars_asc]
        df = pd.DataFrame(bars_asc, index=pd.DatetimeIndex(idx))
        dfn = (
            df.resample(f"{interval}min", label="left", closed="left", origin="start_day")
            .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
            .dropna(subset=["close"])
        )
        out: list[dict[str, Any]] = []
        for ts, r in dfn.iterrows():
            out.append({
                "date": date_str,
                "time": ts.strftime("%H%M%S"),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": int(r["volume"]),
            })
        out.reverse()  # newest-first (get_minute_ohlcv 와 동일 정렬)
        return out

    def get_minute_ohlcv_today(
        self,
        symbol: str,
        interval_min: int = 5,
        *,
        market_open: str = "090000",
        max_pages: int = 20,
        page_sleep: float = 0.12,
    ) -> list[dict[str, Any]]:
        """오늘 1분봉 전체를 페이지네이션으로 모아 N분봉 실 OHLC 로 변환(newest-first).

        KIS 당일분봉 TR 은 한 호출에 30개·오늘치 1분봉만 준다. `FID_INPUT_HOUR_1`
        을 과거로 옮겨가며 09:00 까지 모은 뒤 N분봉으로 resample 한다.
        같은 N분봉 구간 내 재호출은 캐시(bar_key)로 페이지네이션을 생략한다.

        증분 캐싱: 확정된 과거 1분봉은 종목별로 누적 보관하고, 다음 호출에선
        최신 구간만 받아 덮어쓴다. 최신부터 받다가 '이미 아는 페이지'(new_cnt==0)를
        만나면 멈추므로 후장에도 보통 1~2페이지면 끝난다. 누적분 + 최신 재취득이라
        반환 결과는 매번 09:00~현재 전체를 다시 받았을 때와 동일하다.
        """
        from datetime import datetime as _dt, timedelta as _td

        now = _dt.now()
        if interval_min >= 60:
            bar_key = now.replace(minute=0, second=0, microsecond=0)
        else:
            bar_key = now.replace(
                minute=(now.minute // interval_min) * interval_min,
                second=0, microsecond=0,
            )
        ck = f"{symbol}_{interval_min}"
        cached = self._minute_today_cache.get(ck)
        if cached and cached[0] == bar_key:
            return cached[1]

        code = self._code(symbol)
        day_key = now.date()
        # 증분: 같은 날 누적해 둔 1분봉이 있으면 이어쓰고, 날 바뀌면 새로 시작.
        acc = self._minute_raw_accum.get(symbol)
        if acc and acc[0] == day_key:
            by_time = acc[1]
        else:
            by_time = {}
        anchor = now.strftime("%H%M%S")
        for _ in range(max_pages):
            try:
                rows = self._fetch_minute_page(code, anchor)
            except httpx.HTTPError as exc:
                # 페이지 호출 실패(타임아웃/프로토콜 등). 이미 모은 페이지가 있으면
                # 그걸로 진행(최신부터 모아 현재 봉은 확보됨), 없으면 폴백 경로로.
                logger.warning(
                    "KIS 당일분봉 {} 페이지 실패 — 수집분 {}개로 진행 ({})",
                    code, len(by_time), exc,
                )
                break
            if not rows:
                break
            oldest = min(r["time"] for r in rows)
            # 최신 구간(형성 중 봉 포함)은 항상 덮어써 갱신 → 결과 동일성 유지.
            new_cnt = sum(1 for r in rows if r["time"] not in by_time)
            for r in rows:
                by_time[r["time"]] = r
            # new_cnt==0 = 이번 페이지는 전부 이미 아는 것(증분 종료점).
            if oldest <= market_open or new_cnt == 0:
                break
            nxt = _dt.strptime(oldest, "%H%M%S") - _td(minutes=1)
            anchor = nxt.strftime("%H%M%S")
            # 호출 간격은 _throttle(유량 게이트)가 책임지므로 별도 sleep 불필요.

        # 누적분 보관(같은 dict 객체를 계속 사용). 날 바뀐 경우 새 dict 로 갱신.
        if by_time:
            self._minute_raw_accum[symbol] = (day_key, by_time)

        if not by_time:
            # 페이지네이션 전부 실패 → 직전 캐시라도 반환
            return cached[1] if cached else []
        bars_asc = [by_time[t] for t in sorted(by_time)]
        result = self._resample_minute(bars_asc, interval_min)
        if result:
            self._minute_today_cache[ck] = (bar_key, result)
        return result

    def get_approval_key(self) -> str:
        """WebSocket 실시간 접속용 승인키 발급.

        실전 시세 채널이 켜져 있으면 실전 승인키(kis_ws.ws_url 도 같은 판단으로 실전 :21000).
        웹소켓은 H0STCNT0 체결 시세만 구독한다 — 체결통보 등 계좌 TR 은 쓰지 않는다.
        """
        qc = ws_quote_channel()
        if qc is not None:
            return qc.get_approval_key()
        return self.paper_approval_key()

    def paper_approval_key(self) -> str:
        """모의(주문용) 키의 웹소켓 승인키. 시세 수신 전용."""
        resp = self._client.post(
            "/oauth2/Approval",
            json={
                "grant_type": "client_credentials",
                "appkey": self.app_key,
                "secretkey": self.app_secret,
            },
        )
        resp.raise_for_status()
        return resp.json()["approval_key"]

    def get_daily_ohlcv(self, symbol: str, count: int = 100) -> list[dict[str, Any]]:
        """일봉 조회 (최근 count 일).

        구 `inquire-daily-price` 는 30일만 돌려줘서 MACD(35+) 계산이 안 됨.
        신 `inquire-daily-itemchartprice` 는 기간 지정이 가능해 최대 100일치를 받아온다.
        모의서버의 간헐적 5xx 를 위해 최대 3회 재시도.
        """
        from datetime import datetime, timedelta

        end = datetime.now().strftime("%Y%m%d")
        # 주말/공휴일 고려해 여유롭게 1.6배 달력일수
        start = (datetime.now() - timedelta(days=int(count * 1.6) + 10)).strftime("%Y%m%d")
        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": self._code(symbol),
            "FID_INPUT_DATE_1": start,
            "FID_INPUT_DATE_2": end,
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "0",
        }
        resp = self._get_with_retry(
            "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            "FHKST03010100", params, label=f"daily {symbol}",
        )
        # output2 에 일별 배열이 담김 (신 엔드포인트)
        rows = resp.json().get("output2", [])[:count]
        out: list[dict[str, Any]] = []
        for r in rows:
            # 비거래일 빈 행 스킵
            if not r.get("stck_bsop_date") or not r.get("stck_clpr"):
                continue
            out.append({
                "date": r["stck_bsop_date"],
                "open": float(r.get("stck_oprc") or 0),
                "high": float(r.get("stck_hgpr") or 0),
                "low": float(r.get("stck_lwpr") or 0),
                "close": float(r["stck_clpr"]),
                "volume": int(r.get("acml_vol") or 0),
            })
        return out

    # ---------- Orders ----------
    def _order_tr_id(self, side: str) -> str:
        # 모의투자: VTTC, 실전: TTTC. 매수 0802 / 매도 0801.
        prefix = "VTTC" if settings.is_paper else "TTTC"
        suffix = "0802U" if side == "buy" else "0801U"
        return f"{prefix}{suffix}"

    def is_open_day(self, date_str: str | None = None) -> bool:
        """KIS 국내휴장일조회(CTCA0903R) 기준 '개장일' 여부.

        date_str: YYYYMMDD (기본 오늘). 주문 서버와 동일한 KRX 달력을 쓰므로
        exchange_calendars 가 모르는 임시공휴일(선거일 등)까지 정확히 반영된다.
        조회 실패(모의 도메인 미지원 등) 시 예외를 던져 호출측이 폴백하게 한다.
        """
        from datetime import datetime as _dt
        date_str = date_str or _dt.now().strftime("%Y%m%d")
        if date_str in self._holiday_cache:
            return self._holiday_cache[date_str]
        # 모의투자 도메인은 휴장일 API 미지원 → 호출 자체를 스킵(불필요한 500 방지)
        if settings.is_paper:
            raise RuntimeError("KIS 휴장일 API 모의 도메인 미지원")
        # 직전에 데이터 없음으로 확인된 날짜는 재조회 안 함(로그·500 스팸 방지)
        if date_str in self._holiday_unavailable:
            raise RuntimeError(f"KIS 휴장일 정보 없음 (BASS_DT={date_str}, 캐시)")
        params = {"BASS_DT": date_str, "CTX_AREA_NK": "", "CTX_AREA_FK": ""}
        resp = self._get_with_retry(
            "/uapi/domestic-stock/v1/quotations/chk-holiday",
            "CTCA0903R", params, label="holiday", attempts=3,
        )
        rows = resp.json().get("output", []) or []
        opened: bool | None = None
        for row in rows:
            if row.get("bass_dt") == date_str:
                opened = (str(row.get("opnd_yn", "")).strip().upper() == "Y")
                break
        if opened is None:
            self._holiday_unavailable.add(date_str)  # 다음부터 재조회 안 함
            raise RuntimeError(f"KIS 휴장일 정보 없음 (BASS_DT={date_str})")
        self._holiday_cache[date_str] = opened
        return opened

    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: int,
        price: float = 0.0,
        order_type: str = "market",
    ) -> dict[str, Any]:
        """주식 주문.

        order_type: "market" -> 시장가(01), "limit" -> 지정가(00).
        TRADE_DRY_RUN=true 면 실제 주문을 보내지 않고 로깅만 한다.
        """
        if settings.trade_dry_run:
            logger.warning(
                "[DRY-RUN] would place {} {} x{} @ {}", side, symbol, quantity, price or "market"
            )
            return {"dry_run": True, "side": side, "symbol": symbol, "qty": quantity}

        cano, acnt_prdt = self.account_no.split("-")
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt,
            "PDNO": self._code(symbol),
            "ORD_DVSN": "01" if order_type == "market" else "00",
            "ORD_QTY": str(quantity),
            "ORD_UNPR": "0" if order_type == "market" else str(int(price)),
        }
        import time as _time
        for attempt in range(5):
            self._throttle()
            resp = self._client.post(
                "/uapi/domestic-stock/v1/trading/order-cash",
                headers=self._headers(self._order_tr_id(side)),
                json=body,
            )
            if resp.is_success:
                break
            err = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            # 초당 호출 초과 → 지수 백오프 재시도 (최대 5회: 2,4,6,8,10초)
            if err.get("msg_cd") == "EGW00201" and attempt < 4:
                wait = (attempt + 1) * 2
                logger.warning("KIS 초당 호출 초과, {}초 후 재시도 ({}/5)", wait, attempt + 1)
                _time.sleep(wait)
                continue
            logger.error("order failed: {} {} body={}", resp.status_code, resp.text, body)
            resp.raise_for_status()
        data = resp.json()
        _msg = str(data.get("msg1", "")).strip()
        # rt_cd "0" 만 정상. 그 외(영업일 아님·증거금 부족 등)는 주문 거부 → 예외로 알림.
        if str(data.get("rt_cd", "0")) != "0":
            # 영업일이 아니라는 거부면 오늘을 휴장으로 캐시 → 이후 틱에서 진입 자체를 스킵
            if "영업일" in _msg:
                from datetime import datetime as _dt
                self._holiday_cache[_dt.now().strftime("%Y%m%d")] = False
            logger.error(
                "order rejected: {} {} x{} -> [{}] {}",
                side, symbol, quantity, data.get("msg_cd"), _msg,
            )
            raise OrderRejectedError(f"[{data.get('msg_cd')}] {_msg}")
        logger.info("order: {} {} {} -> {}", side, symbol, quantity, _msg)
        return data

    def get_order_fill(
        self, symbol: str, order_resp: dict[str, Any], *,
        attempts: int = 3, wait: float = 1.0, until_complete: bool = False,
    ) -> dict[str, Any] | None:
        """주문번호 기준 체결 조회 (일별주문체결조회).

        Args:
            order_resp: place_order() 가 돌려준 응답 dict (ODNO 등 포함).

        Returns:
'            {"ord_qty": 주문수량, "filled_qty": 총체결수량, "avg_price": 체결평균가,
             "rmn_qty": 잔여수량(None=필드 없음, 판정 불가)}
            조회 실패·주문번호 없음이면 None (= 판단 보류. 절대 0 으로 뭉개지 않는다).

        시장가 주문도 체결 반영에 약간의 지연이 있어, 총체결 0 이면 wait 초 뒤
        재조회한다(최대 attempts 회). 그래도 0 이면 진짜 미체결이다.

        잔여수량(rmn_qty)이 남아있으면 시장가·지정가 가리지 않고 wait 초 뒤
        재조회한다 — 주문이 아직 살아있는데 그 시점 체결량을 '최종'으로
        확정하면 호출측이 잔량을 죽은 것으로 오인해 이중 주문을 낸다.

        until_complete: (구) 지정가 전용 대기 플래그. 위 rmn_qty 판정이
        시장가·지정가 모두를 포괄하므로 사실상 흡수됐다 — 잔량이 0 인데
        부분체결이면 더 기다릴 것이 없다. 호출측 호환을 위해 남겨둔다.
        2026-08-28 003350: 지정가 3401주를 3초 뒤 한 번만 조회해 그 시점 체결
        30주를 '최종'으로 확정하고 나머지 3371주를 취소했다 — 의도한 5천만원
        진입이 44만원이 됐다.
        """
        out = order_resp.get("output") or {}
        odno = str(out.get("ODNO", "") or "").strip()
        if not odno or order_resp.get("dry_run"):
            return None  # 주문번호 없음(DRY-RUN 등) — 확인 불가
        org_no = str(out.get("KRX_FWDG_ORD_ORGNO", "") or "").strip()
        from datetime import datetime as _dt
        today = _dt.now().strftime("%Y%m%d")
        tr_id = "VTTC0081R" if settings.is_paper else "TTTC0081R"
        params = {
            "CANO": self.account_no.split("-")[0],
            "ACNT_PRDT_CD": self.account_no.split("-")[1],
            "INQR_STRT_DT": today,
            "INQR_END_DT": today,
            "SLL_BUY_DVSN_CD": "00",   # 전체
            "INQR_DVSN": "00",          # 역순
            "PDNO": self._code(symbol),
            "CCLD_DVSN": "00",          # 전체(체결+미체결)
            "ORD_GNO_BRNO": org_no,
            "ODNO": odno,
            "INQR_DVSN_3": "00",
            "INQR_DVSN_1": "",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }
        import time as _time
        for attempt in range(attempts):
            try:
                resp = self._get_with_retry(
                    "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
                    tr_id, params, label="ccld",
                )
                data = resp.json()
                if str(data.get("rt_cd", "0")) != "0":
                    raise RuntimeError(
                        f"[{data.get('msg_cd')}] {str(data.get('msg1', '')).strip()}"
                    )
                rows = [r for r in (data.get("output1") or [])
                        if str(r.get("odno", "")).strip() == odno]
            except Exception as exc:
                logger.warning("체결 조회 실패 {} ODNO={} — {}", symbol, odno, exc)
                return None
            if not rows:
                # 주문이 아직 조회에 안 잡힘 — 잠시 뒤 재조회
                if attempt < attempts - 1:
                    _time.sleep(wait)
                    continue
                return None
            r = rows[0]
            filled = int(float(r.get("tot_ccld_qty") or 0))
            ord_qty = int(float(r.get("ord_qty") or 0))
            # rmn_qty(잔여수량) = 아직 호가창에 살아있는 미체결 물량.
            # 0 이면 주문 종결(전량체결이든 잔량취소든 확정), >0 이면 진행 중.
            # tot_ccld_qty 만 보면 '부분취소로 끝난 것'과 '아직 체결 중'을
            # 구분할 수 없다 — 2026-08-31 096770: 81주 시장가를 2.4초 뒤
            # 조회해 14주를 최종으로 단정하고 부족분 67주를 재주문했는데
            # 원주문 81주도 그대로 다 체결돼 148주(목표의 1.8배)를 샀다.
            # "시장가 잔량은 즉시 취소된다"는 가정이 틀렸던 것이다.
            # 필드가 아예 없으면 None(판정 불가). 0 으로 뭉개면 '잔량 사망'과
            # 구분이 안 돼 호출측이 부족분을 재주문한다 — 모의투자가 이 필드를
            # 안 채워줄 가능성이 있으므로 반드시 구분한다.
            raw_rmn = r.get("rmn_qty")
            rmn = None if raw_rmn in (None, "") else int(float(raw_rmn))
            if filled <= 0 and not rmn and attempt < attempts - 1:
                _time.sleep(wait)  # 조회 반영 지연 — 재조회
                continue
            if rmn and rmn > 0 and attempt < attempts - 1:
                _time.sleep(wait)  # 주문이 아직 살아있다 — 결론이 안 났다
                continue
            return {
                "ord_qty": ord_qty,
                "filled_qty": filled,
                "avg_price": float(r.get("avg_prvs") or 0),
                "rmn_qty": rmn,
            }
        return None

    def cancel_order(self, order_resp: dict[str, Any]) -> bool:
        """접수된 주문의 미체결 잔량 전량 취소 (주문정정취소).

        지정가든 **시장가든** 미체결 잔량은 호가창에 남는다(시장가 잔량은 그
        시점 최우선 상대호가의 지정가로 전환된다 — 2026-08-31 096770). 부분체결
        상태로 방치하면 몇 초 뒤 체결돼 유령 잔량이 생기므로, 진입이 대기
        예산을 다 쓰고도 결론이 안 나면 잔량을 취소해 주문을 마감시킨다.
        성공/이미 없음 → True, 그 외 → False (호출측이 알림만 띄우고 진행).
        """
        out = order_resp.get("output") or {}
        odno = str(out.get("ODNO", "") or "").strip()
        if not odno or order_resp.get("dry_run"):
            return True
        cano, acnt_prdt = self.account_no.split("-")
        tr_id = "VTTC0803U" if settings.is_paper else "TTTC0803U"
        body = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt,
            "KRX_FWDG_ORD_ORGNO": str(out.get("KRX_FWDG_ORD_ORGNO", "") or "").strip(),
            "ORGN_ODNO": odno,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",   # 01=정정, 02=취소
            "ORD_QTY": "0",              # QTY_ALL_ORD_YN=Y 이면 무시됨
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",       # 잔량 전부
        }
        try:
            self._throttle()
            resp = self._client.post(
                "/uapi/domestic-stock/v1/trading/order-rvsecncl",
                headers=self._headers(tr_id), json=body,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("주문취소 실패 ODNO={} — {}", odno, exc)
            return False
        msg = str(data.get("msg1", "")).strip()
        if str(data.get("rt_cd", "0")) != "0":
            # 이미 전량 체결·이미 취소된 주문이면 취소할 것이 없다 = 목적 달성.
            if "잔량" in msg or "취소" in msg or "없" in msg:
                logger.info("주문취소 불필요 ODNO={} — {}", odno, msg)
                return True
            logger.warning("주문취소 거부 ODNO={} [{}] {}", odno, data.get("msg_cd"), msg)
            return False
        logger.info("주문취소 ODNO={} -> {}", odno, msg)
        return True

    def get_account_total(self) -> float:
        """계좌 총평가금액 (원). 실패하면 0."""
        summary = self.get_account_summary()
        return summary.get("total_eval", 0.0)

    def get_account_summary(self) -> dict[str, float]:
        """계좌 잔고 요약 (원 단위).

        반환 키:
          - deposit:       예수금 (dnca_tot_amt)
          - stock_eval:    주식 평가금액 (scts_evlu_amt)
          - total_eval:    총 평가금액 (tot_evlu_amt) = 예수금 + 주식 평가
          - purchase:      매입금액 합계 (pchs_amt_smtl_amt)
          - pnl:           평가손익 (evlu_pfls_smtl_amt)
          - pnl_pct:       평가손익률 (%)
        실패 시 모든 값 0.
        """
        cano, acnt_prdt = self.account_no.split("-")
        tr_id = "VTTC8434R" if settings.is_paper else "TTTC8434R"
        params = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt,
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "02",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }
        blank = {
            "deposit": 0.0,
            "stock_eval": 0.0,
            "total_eval": 0.0,
            "purchase": 0.0,
            "pnl": 0.0,
            "pnl_pct": 0.0,
        }
        try:
            resp = self._get_with_retry(
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                tr_id, params, label="balance",
            )
            data = resp.json()
            out2 = data.get("output2", [])
            if not out2:
                return blank
            r = out2[0]
            deposit = float(r.get("dnca_tot_amt") or 0)
            stock_eval = float(r.get("scts_evlu_amt") or 0)
            total_eval = float(r.get("tot_evlu_amt") or 0)
            purchase = float(r.get("pchs_amt_smtl_amt") or 0)
            pnl = float(r.get("evlu_pfls_smtl_amt") or 0)
            pnl_pct = (pnl / purchase * 100.0) if purchase > 0 else 0.0
            return {
                "deposit": deposit,
                "stock_eval": stock_eval,
                "total_eval": total_eval,
                "purchase": purchase,
                "pnl": pnl,
                "pnl_pct": pnl_pct,
            }
        except Exception as exc:
            logger.warning("account summary fetch failed: {}", exc)
        return blank

    def get_positions(self) -> list[dict[str, Any]]:
        """주식 잔고 조회."""
        cano, acnt_prdt = self.account_no.split("-")
        tr_id = "VTTC8434R" if settings.is_paper else "TTTC8434R"
        params = {
            "CANO": cano,
            "ACNT_PRDT_CD": acnt_prdt,
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "02",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }
        resp = self._get_with_retry(
            "/uapi/domestic-stock/v1/trading/inquire-balance",
            tr_id, params, label="positions",
        )
        data = resp.json()
        # rt_cd != "0" 이면 output1 이 아예 없다. 예전엔 .get(..., []) 로 뭉개져
        # '조회 실패'가 '보유 0주'와 구분되지 않았다 — leader_trader._broker_qty 가
        # 이 값을 보고 매도 거부 종목을 '잔고 0'으로 단정해 살아있는 포지션을
        # 종료 처리할 수 있다. 실패는 예외로 올려 호출측이 판단을 보류하게 한다.
        if str(data.get("rt_cd", "0")) != "0":
            raise RuntimeError(
                f"잔고 조회 실패 [{data.get('msg_cd')}] {str(data.get('msg1', '')).strip()}"
            )
        return data.get("output1", [])

    def get_orderbook(self, symbol: str) -> dict[str, Any]:
        """호가창 조회 (매도/매수 각 10단계).

        Returns:
            {
              "asks": [{"price": float, "qty": int}, ...],  # 매도호가 [0]=1위(최우선)
              "bids": [{"price": float, "qty": int}, ...],  # 매수호가 [0]=1위(최우선)
              # 10단계까지 준다. 5단계만 읽으면 고가주(호가당 잔량이 적다)에서
              # 스윕이 살 수 있는 물량을 과소평가해 불필요하게 수량을 줄인다.
              "total_ask_qty": int,
              "total_bid_qty": int,
            }
        """
        params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": self._code(symbol)}
        try:
            resp = self._get_with_retry(
                "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                "FHKST01010200", params, label=f"orderbook {symbol}",
            )
        except Exception as exc:
            logger.debug("orderbook 조회 실패 ({}): {}", symbol, exc)
            return {}
        output = resp.json().get("output1", {})
        if not output:
            return {}
        asks: list[dict[str, Any]] = []
        bids: list[dict[str, Any]] = []
        for i in range(1, 11):   # KIS 는 askp1~askp10 / bidp1~bidp10 을 준다
            ap = output.get(f"askp{i}", "0") or "0"
            aq = output.get(f"askp_rsqn{i}", "0") or "0"
            bp = output.get(f"bidp{i}", "0") or "0"
            bq = output.get(f"bidp_rsqn{i}", "0") or "0"
            try:
                if float(ap) > 0:
                    asks.append({"price": float(ap), "qty": int(aq)})
            except (ValueError, TypeError):
                pass
            try:
                if float(bp) > 0:
                    bids.append({"price": float(bp), "qty": int(bq)})
            except (ValueError, TypeError):
                pass
        try:
            total_ask = int(output.get("total_askp_rsqn", 0) or 0)
            total_bid = int(output.get("total_bidp_rsqn", 0) or 0)
        except (ValueError, TypeError):
            total_ask = total_bid = 0
        return {
            "asks": asks,
            "bids": bids,
            "total_ask_qty": total_ask,
            "total_bid_qty": total_bid,
        }

    def close(self) -> None:
        """httpx 소켓·게이트 파일 fd 정리. 인스턴스 폐기 전 반드시 호출 —
        _gate_fd 는 raw os fd 라 GC 로도 안 닫혀 방치 시 누수(Errno 24).

        2026-09-09: fd 를 락 안에서 먼저 꺼내고 None 으로 바꾼 뒤 닫는다.
        예전엔 "None 검사 → os.close → None 대입"이 원자적이지 않아, 두
        스레드가 동시에 close() 하면 같은 fd 번호를 두 번 닫았다. 두 번째
        close 는 그 사이 재사용된 남의 fd(대개 갓 열린 TLS 소켓)를 죽이고,
        번호가 풀리면 다음 _open_gate_fd() 가 그 번호를 물려받는다. 그러면
        fd 를 빼앗긴 TLS 연결이 종료하며 쓰는 close_notify 레코드가 게이트
        파일에 그대로 기록된다 — 2026-09-08 15:21 실제로 그렇게 깨졌다
        (타임스탬프 17B 뒤에 24B TLS application_data 가 붙어 있었다)."""
        with self._close_lock:
            fd, self._gate_fd = self._gate_fd, None
        try:
            self._client.close()
        except Exception:
            pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
