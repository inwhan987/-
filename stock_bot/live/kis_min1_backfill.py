"""과거 1분봉(09:01~11:00) 소급 수집 — 09:05 섹터 선별 1년 재검증용 (조회 전용, 매매 비간섭).

KIS 일별분봉 FHKST03010230 은 모의에서 1년 전까지 받아진다(2026-12-06 kis_ts_probe 실측).
전 종목을 다 받으면 호출이 너무 많아, 날마다 '시가 갭 평균' 상위 K 개 테마의 구성종목만
받는다(야후 58일 검증: 09:05 1등 테마가 갭 상위 10 안에 86%). 종목-일당 1회 호출
(11:00 기준 역순 120개 = 09:01~11:00). 종가는 data/swing/daily 일봉으로 따로 붙인다.

결과: data/research/min1/YYYY-MM-DD.csv.gz (code,hhmm,o,h,l,c,vol,acml_value)
이미 있는 날짜는 건너뛰므로 끊겨도 다시 돌리면 이어서 받는다. 평일 08:20~20:30 에는
장중 매매·15:45 swing_nightly(모의 1건/s 로 ~3.5h)와 KIS 한도를 나누지 않도록 쉬었다가 이어 받는다.
모의 한도 초당 1건(공유 게이트) → 1년·상위 10테마 약 3.7만 건 ≈ 10시간+.

실행 (파이, 별도 일회용 컨테이너 — 커밋 푸시로 leader-bot 이 재시작돼도 안 끊김):
  docker compose run -d --rm --name min1-backfill -w /app leader-bot sh -c \\
    "python -m stock_bot.live.kis_min1_backfill >> /app/data/research/min1_backfill.log 2>&1"
옵션: --days 365 --top 10
"""
from __future__ import annotations

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
import gzip
import io
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

_KST = ZoneInfo("Asia/Seoul")
_ROOT = Path(__file__).resolve().parents[2]
_DAILY = _ROOT / "data" / "swing" / "daily"
_OUT = _ROOT / "data" / "research" / "min1"
_PATH = "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice"


def _quiet_hours(now: datetime, real: bool = False) -> bool:
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    if real:
        # 실전 시세 채널도 장중·02시 prefetch 때는 쉰다: 같은 키 한도(신규 3일 3/s, 이후 18/s)를 봇들에게 양보.
        return 820 <= hm <= 1540 or 155 <= hm <= 300
    # 01:55~03:00 쉼: 02:00 대장주 거래대금5일·업종 prefetch(KIS 순차, 타임아웃 90분)를 늦추지 않게.
    return 820 <= hm <= 2030 or 155 <= hm <= 300


def _read_daily(path: Path) -> dict[str, tuple[float, float]]:
    out = {}
    with gzip.open(path, "rt", encoding="utf-8") as fp:
        for r in csv.DictReader(fp):
            try:
                out[r["code"].zfill(6)] = (float(r["open"]), float(r["close"]))
            except (KeyError, ValueError):
                continue
    return out


def plan(days: int, top: int) -> list[tuple[str, list[str]]]:
    themes = json.loads((_ROOT / "data" / "leader_theme_cache.json").read_text(encoding="utf-8"))["themes"]
    since = (datetime.now(tz=_KST) - timedelta(days=days)).strftime("%Y-%m-%d")
    lead = (datetime.now(tz=_KST) - timedelta(days=days + 10)).strftime("%Y-%m-%d")
    files = [f for f in sorted(_DAILY.glob("*.csv.gz")) if f.name[:10] >= lead]  # 전일 종가용 며칠 여유
    out = []
    prev = None
    for f in files:
        d = f.name[:10]
        cur = _read_daily(f)
        if prev is not None and d >= since:
            scores = []
            for no, cs in themes.items():
                g = [cur[c][0] / prev[c][1] - 1 for c in cs
                     if c in cur and c in prev and prev[c][1] > 0 and cur[c][0] > 0]
                if len(g) >= 5:
                    scores.append((sum(g) / len(g), no))
            scores.sort(reverse=True)
            codes = sorted({c for _, no in scores[:top] for c in themes[no] if c in cur})
            out.append((d, codes))
        prev = cur
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--workers", type=int, default=4, help="실전 채널일 때 동시 요청 수")
    a = ap.parse_args()

    from stock_bot.config.settings import settings
    assert settings.is_paper, "모의(paper) 전용"
    from stock_bot.broker.kis import KISBroker

    _OUT.mkdir(parents=True, exist_ok=True)
    print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] 일봉 읽어 대상 계산 중…", flush=True)
    jobs = [(d, cs) for d, cs in plan(a.days, a.top) if not (_OUT / f"{d}.csv.gz").exists()]
    total = sum(len(cs) for _, cs in jobs)
    print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] 남은 {len(jobs)}일 / 종목-일 {total}", flush=True)
    b = KISBroker()
    from stock_bot.broker.kis import quote_channel
    real_quotes = quote_channel() is not None  # 실전 시세 채널이면 모의 키 한도와 무관 → 쉬는 시간 불필요
    workers = max(1, a.workers) if real_quotes else 1
    print(f"시세 키: {'실전(시세 전용 채널)' if real_quotes else '모의'} · 동시 {workers}", flush=True)
    done = 0
    for d, codes in jobs:
        if _quiet_hours(datetime.now(tz=_KST), real_quotes):
            print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] 장중·nightly·02시 prefetch 시간대 — 대기", flush=True)
            while _quiet_hours(datetime.now(tz=_KST), real_quotes):
                time.sleep(60)
            print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] 재개", flush=True)
        ymd = d.replace("-", "")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["code", "hhmm", "o", "h", "l", "c", "vol", "acml_value"])
        ok = 0

        def fetch(c: str, ymd: str = ymd, d: str = d) -> list | None:
            try:
                j = b._get_with_retry(_PATH, "FHKST03010230", {
                    "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": c, "FID_INPUT_HOUR_1": "110000",
                    "FID_INPUT_DATE_1": ymd, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""},
                    label=f"min1 {c}", attempts=3).json()
            except Exception as exc:
                print(f"  {d} {c} 실패: {type(exc).__name__}", flush=True)
                return None
            return [r for r in (j.get("output2") or []) if r.get("stck_bsop_date") == ymd]

        # 실전 채널이면 동시 요청(응답 대기 시간이 병목, 한도는 채널 게이트가 지킨다). 모의면 1개씩.
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(fetch, codes))
        # 실패한 종목은 잠깐 쉬고 1개씩 다시. 그래도 실패가 남으면 이 날은 저장하지 않는다
        # (저장된 날은 다음 실행에서 건너뛰므로, 빠진 채로 저장하면 영영 안 채워진다).
        bad = [i for i, r in enumerate(results) if r is None]
        if bad:
            time.sleep(5)
            for i in bad:
                results[i] = fetch(codes[i])
            left = sum(r is None for r in results)
            if left:
                print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] {d} 실패 {left}종목 남음 — 저장 안 함(다음 실행에서 재시도)", flush=True)
                done += len(codes)
                continue
        for c, rows in zip(codes, results):
            for r in reversed(rows):
                w.writerow([c, r.get("stck_cntg_hour", "")[:4], r.get("stck_oprc"), r.get("stck_hgpr"),
                            r.get("stck_lwpr"), r.get("stck_prpr"), r.get("cntg_vol"), r.get("acml_tr_pbmn")])
            ok += bool(rows)
        with gzip.open(_OUT / f"{d}.csv.gz", "wt", encoding="utf-8") as fp:
            fp.write(buf.getvalue())
        done += len(codes)
        print(f"[{datetime.now(tz=_KST):%m-%d %H:%M}] {d} {ok}/{len(codes)}종목 · 누적 {done}/{total}", flush=True)
    print("완료", flush=True)


if __name__ == "__main__":
    sys.exit(main())
