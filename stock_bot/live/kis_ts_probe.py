"""KIS 시세 TR 이 '시간대별(과거 시각) 데이터'를 주는지 모의계좌에서 확인하는 조회 전용 프로브.

09:05 선별 + 1분 기록 설계 전에, 각 데이터를 시각별로 받을 수 있는지 / 지나간 시각을
나중에 되살릴 수 있는지 / 모의 도메인에서 되는지를 실측한다. 주문·계좌 TR 은 쓰지 않는다.

실행 (파이):
    docker compose exec -w /app leader-bot python -m stock_bot.live.kis_ts_probe [YYYYMMDD]
날짜를 안 주면 직전 평일. 결과는 화면 + data/leader_picks/<오늘>_kisprobe.json.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

_KST = ZoneInfo("Asia/Seoul")
_ROOT = Path(__file__).resolve().parents[2]
_Q = "/uapi/domestic-stock/v1/quotations/"
_CODES = ["005930", "356680"]  # 대형주 1 + 코스닥 테마주 1
_TIME_KEYS = ("stck_cntg_hour", "bsop_hour", "stck_bsop_date", "bsop_hour_gb", "xymd", "stck_hour")


def _prev_weekday(now: datetime) -> str:
    d = now - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def _summ(j: dict) -> dict:
    out = {"rt_cd": j.get("rt_cd"), "msg": j.get("msg1")}
    for k in ("output", "output1", "output2"):
        v = j.get(k)
        if isinstance(v, list):
            rows = [r for r in v if any(str(x).strip() for x in r.values())]
            o = {"rows": len(rows), "keys": list(v[0].keys())[:40] if v else []}
            if rows:
                o["first"], o["last"] = rows[0], rows[-1]
                tk = next((t for t in _TIME_KEYS if t in rows[0]), None)
                if tk:
                    o["time_key"] = tk
                    o["time_range"] = [rows[-1].get(tk), rows[0].get(tk)]
            out[k] = o
        elif isinstance(v, dict):
            out[k] = {"keys": list(v.keys())[:40], "sample": {kk: v[kk] for kk in list(v)[:15]}}
    return out


def main() -> None:
    from stock_bot.config.settings import settings
    assert settings.is_paper, "모의(paper) 전용 프로브"
    from stock_bot.broker.kis import KISBroker

    now = datetime.now(tz=_KST)
    day = sys.argv[1] if len(sys.argv) > 1 else _prev_weekday(now)
    b = KISBroker()

    def tests(code: str):
        J = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
        return [
            ("당일분봉 1m (09:30 기준 30개)", "inquire-time-itemchartprice", "FHKST03010200",
             {"FID_ETC_CLS_CODE": "", **J, "FID_INPUT_HOUR_1": "093000", "FID_PW_DATA_INCU_YN": "N"}),
            ("일별분봉 (지정일 09:30 기준)", "inquire-time-dailychartprice", "FHKST03010230",
             {**J, "FID_INPUT_HOUR_1": "093000", "FID_INPUT_DATE_1": day,
              "FID_PW_DATA_INCU_YN": "Y", "FID_FAKE_TICK_INCU_YN": ""}),
            ("시간대별 체결 (09:10 기준)", "inquire-time-itemconclusion", "FHPST01060000",
             {**J, "FID_INPUT_HOUR_1": "091000"}),
            ("체결 최근틱(체결강도)", "inquire-ccnl", "FHKST01010300", J),
            ("프로그램 종목별(장중 추이)", "program-trade-by-stock", "FHPPG04650101", J),
            ("프로그램 종목별 일별", "program-trade-by-stock-daily", "FHPPG04650201",
             {**J, "FID_INPUT_DATE_1": day}),
            ("회원사(외국계 창구)", "inquire-member", "FHKST01010600", J),
            ("투자자(일별)", "inquire-investor", "FHKST01010900", J),
            ("외인기관 추정가집계", "investor-trend-estimate", "HHPTJ04160200", {"MKSC_SHRN_ISCD": code}),
            ("호가 10단", "inquire-asking-price-exp-ccn", "FHKST01010200", J),
            ("시간외 시간별체결(애프터)", "inquire-time-overtimeconclusion", "FHPST02310000",
             {**J, "FID_HOUR_CLS_CODE": "1"}),
            ("일자별 시세(매물대용 일봉)", "inquire-daily-price", "FHKST01010400",
             {**J, "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0"}),
        ]

    result: dict = {"run_at": now.strftime("%Y-%m-%d %H:%M:%S"), "day": day, "tests": {}}
    for code in _CODES:
        for name, path, tr, params in tests(code):
            key = f"{code} {name}"
            try:
                j = b._get_with_retry(_Q + path, tr, params, label=f"probe {tr}", attempts=2).json()
                s = _summ(j)
            except Exception as exc:
                s = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            result["tests"][key] = {"tr": tr, **s}
            line = s.get("error") or f"rt_cd={s.get('rt_cd')} {s.get('msg')}"
            rows = "; ".join(
                f"{k} {v.get('rows')}행 {v.get('time_key', '')}{v.get('time_range', '')}"
                for k, v in s.items() if isinstance(v, dict) and "rows" in v)
            print(f"[{tr}] {key}: {line} | {rows}", flush=True)
            time.sleep(1.0)
    out = _ROOT / "data" / "leader_picks" / f"{now:%Y-%m-%d}_kisprobe.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", out)


def depth() -> None:
    """2차: 일별분봉이 며칠 전까지 되는지 + 시간대별체결/일별분봉 필드 목록."""
    from stock_bot.config.settings import settings
    assert settings.is_paper, "모의(paper) 전용 프로브"
    from stock_bot.broker.kis import KISBroker
    b = KISBroker()
    now = datetime.now(tz=_KST)
    code = "356680"
    J = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
    for back in (7, 30, 60, 90, 180, 365, 730):
        d = now - timedelta(days=back)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        ds = d.strftime("%Y%m%d")
        try:
            j = b._get_with_retry(_Q + "inquire-time-dailychartprice", "FHKST03010230",
                                  {**J, "FID_INPUT_HOUR_1": "090500", "FID_INPUT_DATE_1": ds,
                                   "FID_PW_DATA_INCU_YN": "Y", "FID_FAKE_TICK_INCU_YN": ""},
                                  label="depth", attempts=2).json()
            rows = [r for r in (j.get("output2") or []) if str(r.get("stck_bsop_date", "")).strip()]
            dates = sorted({r.get("stck_bsop_date") for r in rows})
            print(f"일별분봉 {back}일 전({ds}) 09:05 기준: rt={j.get('rt_cd')} {len(rows)}행 날짜{dates[:1]}~{dates[-1:]} "
                  f"시각 {rows[-1].get('stck_cntg_hour') if rows else ''}~{rows[0].get('stck_cntg_hour') if rows else ''}", flush=True)
            if back == 7 and rows:
                print("  일별분봉 필드:", list(rows[0].keys()))
                print("  첫 행:", rows[0])
        except Exception as exc:
            print(f"일별분봉 {back}일 전: {type(exc).__name__} {str(exc)[:120]}")
        time.sleep(1.0)
    j = b._get_with_retry(_Q + "inquire-time-itemconclusion", "FHPST01060000",
                          {**J, "FID_INPUT_HOUR_1": "090500"}, label="tic", attempts=2).json()
    o1, o2 = j.get("output1") or {}, j.get("output2") or []
    print("시간대별체결 output1 필드:", list(o1.keys()) if isinstance(o1, dict) else o1)
    if o2:
        print("시간대별체결 output2 필드:", list(o2[0].keys()))
        print("  첫 행:", o2[0])


def verify() -> None:
    """3차: 시간대별체결의 체결강도·호가가 '그 시각 값'인지 교차검증.

    leader_flow_probe 가 장중에 실시간으로 찍어 둔 가장 최근 _flow.json(체결강도 cttr·시각
    cttr_hour·가격)과, 장 끝난 뒤 시간대별체결 TR 로 같은 시각을 되짚은 값을 나란히 찍는다.
    같으면 소급 가능, 다르면 TR 값은 '현재(마감) 값'이 섞인 것이다.
    """
    from stock_bot.config.settings import settings
    assert settings.is_paper, "모의(paper) 전용 프로브"
    from stock_bot.broker.kis import KISBroker
    b = KISBroker()
    fs = sorted((_ROOT / "data" / "leader_picks").glob("*_flow.json"))
    if not fs:
        print("flow 파일 없음"); return
    f = json.loads(fs[-1].read_text(encoding="utf-8"))
    print("기준 파일:", fs[-1].name, "(장중 실시간 기록)")
    for s in f.get("stocks", []):
        code, hh = s["code"], str(s.get("cttr_hour") or "").zfill(6)
        if not hh.strip("0"):
            continue
        j = b._get_with_retry(_Q + "inquire-time-itemconclusion", "FHPST01060000",
                              {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": hh},
                              label="verify", attempts=2).json()
        rows = j.get("output2") or []
        print(f"--- {s.get('name')} {code}: 실시간 기록 {hh} 체결강도 {s.get('cttr')} (선별가 {s.get('price')}, 매수/매도잔량비 {s.get('bid_ask_ratio')})")
        for r in rows[:4] + rows[-2:]:
            print(f"   TR {r.get('stck_cntg_hour')} 가 {r.get('stck_prpr')} 매도호가 {r.get('askp')} 매수호가 {r.get('bidp')} "
                  f"체결강도 {r.get('tday_rltv')} 누적량 {r.get('acml_vol')}")
        time.sleep(1.0)
        # 같은 종목 프로그램·회원사·호가가 지금(마감 후) 무엇을 주는지 — 시각 필드 확인
        for name, path, tr in (("프로그램", "program-trade-by-stock", "FHPPG04650101"),
                               ("회원사", "inquire-member", "FHKST01010600"),
                               ("호가", "inquire-asking-price-exp-ccn", "FHKST01010200")):
            jj = b._get_with_retry(_Q + path, tr, {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
                                   label="verify", attempts=2).json()
            o = jj.get("output") or jj.get("output1") or {}
            o = o[0] if isinstance(o, list) and o else o
            keep = {k: v for k, v in (o or {}).items() if any(x in k for x in ("hour", "glob", "ntby", "rsqn", "acpt"))}
            print(f"   [{name} 마감후 조회] {dict(list(keep.items())[:10])}")
            time.sleep(1.0)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "depth":
        depth()
    elif len(sys.argv) > 1 and sys.argv[1] == "verify":
        verify()
    else:
        main()
