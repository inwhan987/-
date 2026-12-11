"""09:05 대장 섹터 관측 기록기 (관측 전용 — 매매·09:30 선별 비간섭, 2026-12-07).

배경: 09:05 테마 평균상승률 1등이 그날 주도 섹터를 잘 맞히고(야후 58일 종가 상위3 69%),
그 안에서 첫 5분 자금이 확 들어온 종목은 09:10~10:30 청산이 양수였다(체결손실 미반영).
실전 시세 키(초당 15건)로 앞으로 매일 실측을 쌓아 1년치 소급 결과와 맞춰 본다.

1) 09:05 snapshot  — 네이버 테마 전부(약 260개) 구성종목 등락·거래대금(병렬 크롤) →
   섹터 판별 기준 5종을 모두 기록:
     c2_0   평균상승률 1등(구성 5종목↑)
     c2_20  테마 대금합 ≥20억 중 평균상승률 1등
     c2_50  테마 대금합 ≥50억 중 평균상승률 1등
     c1_80  현행 대장주 게이트(등락5~25·시총1000억·대금≥80억·평소대비2배) 자격 3종목↑ 테마 중 자격수·대금 최대
     c1_20  위와 같고 대금 하한 20억
   종목별 자금강도 flow = 09:05 누적대금 / 평소 하루 대금(leader_avgval_cache 5일 평균).
2) 09:06~09:40 매분 — 선정 테마들의 추적 종목(자금 강한 순 최대 30)에 대해
   현재가·누적대금, 프로그램 순매수, 외국계 창구, 호가 10단을 KIS 로 받는다(장중에만 받을 수 있는 값).
3) 15:50 장 마감 후 — 추적 종목의 09:05 체결강도·최우선 매도/매수호가(시간대별체결
   FHPST01060000, 실측으로 소급 정확 확인)와 09:01~11:00 1분봉(일별분봉 FHKST03010230),
   종가를 붙인다.

파일: data/leader_picks/<날짜>_0905.json (+ 매분 _0905_min.jsonl). 일별 백업으로 git 에 올라간다.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from loguru import logger

_ROOT = Path(__file__).resolve().parents[2]
_DIR = _ROOT / "data" / "leader_picks"
_Q = "/uapi/domestic-stock/v1/quotations/"
_LIST_API = "https://m.stock.naver.com/api/stocks/theme"
_STOCK_API = "https://stock.naver.com/api/domestic/market/theme/{no}/stocklist"
_HDR = {"User-Agent": "Mozilla/5.0", "Accept": "application/json",
        "Referer": "https://finance.naver.com/sise/theme.naver"}
_MAX_TRACK = 30


def _f(v: Any) -> float | None:
    try:
        s = str(v).replace(",", "").replace("%", "").strip()
        return float(s) if s not in ("", "-") else None
    except Exception:
        return None


def _path(day: str, suffix: str = "_0905.json") -> Path:
    return _DIR / f"{day}{suffix}"


def _load_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


# ── 1) 09:05 스냅샷 ─────────────────────────────────────────────────
def _theme_list() -> list[dict]:
    out, page = [], 1
    while page <= 10:
        g = (requests.get(_LIST_API, params={"page": page, "pageSize": 100}, headers=_HDR, timeout=10)
             .json() or {}).get("groups") or []
        out += [{"no": str(x.get("no")), "name": x.get("name"),
                 "naver_chg": _f(x.get("changeRate")), "total": x.get("totalCount")} for x in g]
        if len(g) < 100:
            break
        page += 1
    return out


def _members(no: str) -> list[dict]:
    items = (requests.get(_STOCK_API.format(no=no), params={"size": 100}, headers=_HDR, timeout=10)
             .json() or {}).get("items") or []
    out = []
    for it in items:
        k = it.get("krx") or {}
        chg, px, val = _f(k.get("changeRate")), _f(k.get("currentPrice")), _f(k.get("tradingValue"))
        if chg is None or not px:
            continue
        out.append({"code": it.get("itemCode"), "name": it.get("itemName"),
                    "chg": chg, "px": px, "val_eok": round((val or 0) / 1e8, 2)})
    return out


def snapshot(now: datetime) -> dict:
    t0 = time.time()
    themes = _theme_list()
    with ThreadPoolExecutor(max_workers=8) as ex:
        mem = list(ex.map(lambda t: (t, _safe_members(t["no"])), themes))
    caps = _load_json(_ROOT / "data" / "leader_mktcap_cache.json").get("caps", {})
    avg = _load_json(_ROOT / "data" / "leader_avgval_cache.json")
    frac = 0.02  # leader_finder _session_fraction 하한(09:05 는 하한에 걸림)
    rows = []
    for t, ms in mem:
        for m in ms:
            a = (avg.get(m["code"]) or {}).get("avg") or 0
            cap = (caps.get(m["code"]) or 0) / 1e8
            m["cap_eok"] = round(cap)
            m["flow"] = round(m["val_eok"] * 1e8 / a, 4) if a > 0 else None
            m["vr"] = round(m["val_eok"] * 1e8 / (a * frac), 2) if a > 0 else None
        n = len(ms)
        if n < 5:
            continue
        val = sum(m["val_eok"] for m in ms)

        def qual(floor: float) -> list[dict]:
            return [m for m in ms if 5 <= m["chg"] <= 25 and m["val_eok"] >= floor
                    and (m["cap_eok"] >= 1000 or m["cap_eok"] == 0) and (m["vr"] or 0) >= 2]
        q80, q20 = qual(80), qual(20)
        rows.append({**t, "n": n, "avg_chg": round(sum(m["chg"] for m in ms) / n, 3),
                     "val_eok": round(val, 1), "q80": len(q80), "q20": len(q20),
                     "q80_val": round(sum(m["val_eok"] for m in q80), 1),
                     "q20_val": round(sum(m["val_eok"] for m in q20), 1), "_m": ms})

    def top(cands: list[dict], key) -> dict | None:
        return max(cands, key=key) if cands else None
    sel = {
        "c2_0": top(rows, lambda r: r["avg_chg"]),
        "c2_20": top([r for r in rows if r["val_eok"] >= 20], lambda r: r["avg_chg"]),
        "c2_50": top([r for r in rows if r["val_eok"] >= 50], lambda r: r["avg_chg"]),
        "c1_80": top([r for r in rows if r["q80"] >= 3], lambda r: (r["q80"], r["q80_val"])),
        "c1_20": top([r for r in rows if r["q20"] >= 3], lambda r: (r["q20"], r["q20_val"])),
    }
    chosen = {r["no"]: r for r in sel.values() if r}
    track: dict[str, dict] = {}
    for r in chosen.values():
        for m in r["_m"]:
            track.setdefault(m["code"], m)
    strong = sorted([m for m in track.values() if (m["flow"] or 0) >= 0.10 and m["chg"] > 0],
                    key=lambda m: -(m["flow"] or 0))
    rest = sorted([m for m in track.values() if m not in strong], key=lambda m: -m["val_eok"])
    def brief(r: dict) -> dict:
        return {k: v for k, v in r.items() if k != "_m"}
    ranked = sorted(rows, key=lambda r: -r["avg_chg"])[:20]
    try:
        shadow = shadow_picks(mem)
    except Exception as e:  # 관측 전용 — 실패해도 스냅샷은 남긴다
        logger.warning("0905 shadow 실패: {}", e)
        shadow = {}
    # 2026-12-11: 그림자 종목(섹터 1~3등 × 1~3등)은 매분 수급·호가를 반드시 받도록 맨 앞에 둔다.
    sh_codes = list(dict.fromkeys(c for r in shadow.values() for sec in (r.get("sectors") or [])
                                  for c in (sec.get("rank_cur") or []) + (sec.get("rank_noval") or [])))
    poll = list(dict.fromkeys(sh_codes + [m["code"] for m in (strong + rest)]))[:_MAX_TRACK + len(sh_codes)]
    return {
        "date": f"{now:%Y-%m-%d}", "at": f"{now:%H:%M:%S}", "took_sec": round(time.time() - t0, 1),
        "themes_seen": len(rows),
        "top20_by_avg": [brief(r) for r in ranked],
        "selections": {k: (brief(r) if r else None) for k, r in sel.items()},
        "selected_members": {no: r["_m"] for no, r in chosen.items()},
        "strong": [m["code"] for m in strong],
        "poll_codes": poll,
        "shadow": shadow,
    }


# ── 1-b) 그림자 규칙 (기록만 — 매매·선별 비간섭) ─────────────────────
# 1년 09:05 소급(2026-12-07)에서 남은 후보. 워크포워드 미통과라 실측으로 검증한다.
#   섹터: 아래 게이트 통과 종목이 hot개↑인 테마 → (자격수, 평균등락) 순 → 후보집합 50% 겹침 제거
#         → 섹터점수 = 상위3 평균 × (0.65 + 0.35 × 평균/최대) 최대 (현행 leader_finder 와 같은 구조)
#   섹터 안 순위: cur = 현행 가중치(대금.45 등락.10 회전.15 배수.20, 절대앵커)
#                 noval = 같은 점수에서 대금 항목만 0 (09:05 5분 대금엔 현행 대금 눈금이 안 맞음)
#   cap5000: cur 1등 시총이 5000억 미만이면 건너뜀(소급에서 1등<5000억은 두 조합 모두 음수)
#   배수 vr = 09:05 누적대금 / (평소 하루대금 × 5/390), 회전율 = 누적대금 / 시총 × 100
SHADOW_GATES = {
    "G1": dict(rise=7.0, val=20.0, vr=7.0, maxchg=12.0, hot=4),
    "G2": dict(rise=6.0, val=10.0, vr=7.0, maxchg=12.0, hot=5),
}
_W = {"val": 0.45 / 0.9, "chg": 0.10 / 0.9, "to": 0.15 / 0.9, "vr": 0.20 / 0.9}


def _clip01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _parts(m: dict) -> dict:
    import math
    val = m["val_eok"] * 1e8
    to = min(m["to"], 200.0)
    return {"val": _clip01((math.log10(max(val, 1)) - 10) / 1.699),
            "chg": _clip01((m["chg"] - 5) / 25),
            "to": _clip01(to / 30),
            "vr": _clip01(math.log10(max(m["vr5"], 1)) / math.log10(30))}


def shadow_picks(mem: list) -> dict:
    """mem: [(theme dict, members)] — snapshot 의 크롤 결과 그대로."""
    frac = 5 / 390
    avg = _load_json(_ROOT / "data" / "leader_avgval_cache.json")
    stocks: dict[str, dict] = {}
    themes: list[tuple[str, str, list[str]]] = []
    for t, ms in mem:
        codes = []
        for m in ms:
            c = m["code"]
            if c not in stocks:
                a = (avg.get(c) or {}).get("avg") or 0
                cap = m.get("cap_eok") or 0
                s = {"code": c, "name": m["name"], "chg": m["chg"], "px": m["px"], "val_eok": m["val_eok"],
                     "cap_eok": cap, "vr5": (m["val_eok"] * 1e8 / (a * frac)) if a > 0 else 0.0,
                     "to": (m["val_eok"] / cap * 100) if cap > 0 else 0.0}
                p = _parts(s)
                s["sc_cur"] = round(sum(_W[k] * p[k] for k in _W), 4)
                s["sc_noval"] = round(sum(_W[k] * p[k] for k in _W if k != "val"), 4)
                s["vr5"] = round(s["vr5"], 2); s["to"] = round(s["to"], 3)
                stocks[c] = s
            codes.append(c)
        if len(codes) >= 2:
            themes.append((t["no"], t["name"], codes))
    out = {}
    for g, P in SHADOW_GATES.items():
        # 2026-12-11: 섹터 없음인 날도 왜 없었는지 남긴다(진단 기록 — 판정 로직 무변경).
        #   fail: 테마 소속 전 종목의 첫 탈락 관문 집계 / near: 자격 종목 많은 테마 상위 5
        fail = {"시총": 0, "대금": 0, "등락": 0, "배수": 0, "통과": 0}
        ok = set()
        for c, s in stocks.items():
            if not (s["cap_eok"] == 0 or s["cap_eok"] >= 1000):
                fail["시총"] += 1
            elif s["val_eok"] < P["val"]:
                fail["대금"] += 1
            elif s["chg"] < P["rise"]:
                fail["등락"] += 1
            elif s["vr5"] < P["vr"]:
                fail["배수"] += 1
            else:
                fail["통과"] += 1
                ok.add(c)
        why: dict[str, str] = {}
        pool = []
        for no, name, codes in themes:
            memb = [c for c in codes if c in ok]
            if len(memb) < P["hot"]:
                why[no] = f"자격 {len(memb)} < {P['hot']}"
                continue
            cand = [c for c in memb if stocks[c]["chg"] < P["maxchg"]]
            pool.append((len(memb), sum(stocks[c]["chg"] for c in memb) / len(memb), no, name, memb, cand))
        pool.sort(key=lambda z: (z[0], z[1]), reverse=True)
        acc, seen = [], []
        for n, ac, no, name, memb, cand in pool:
            if not cand:
                why[no] = f"자격 {n}개 전부 등락 {P['maxchg']:g}%↑"
                continue
            cs = set(cand)
            if any(len(cs & s) / min(len(cs), len(s)) >= 0.5 for s in seen):
                why[no] = "앞 섹터와 후보 50%↑ 겹침"
                continue
            why[no] = "채택 후보"
            v = sorted((stocks[c]["sc_cur"] for c in memb), reverse=True)[:3]
            mn, mx = sum(v) / len(v), max(v)
            acc.append((mn * (0.65 + 0.35 * (mn / mx if mx > 0 else 1)), no, name, n, cand))
            seen.append(cs)
        near = []
        for no, name, codes in sorted(themes, key=lambda z: (-sum(c in ok for c in z[2]),
                                                              -max(stocks[c]["chg"] for c in z[2])))[:5]:
            q = sorted((c for c in codes if c in ok), key=lambda c: -stocks[c]["chg"])
            near.append({"no": no, "name": name, "members": len(codes), "qual": len(q), "why": why.get(no, ""),
                         "qual_stocks": [{k: stocks[c][k] for k in ("code", "name", "chg", "val_eok", "vr5")}
                                         for c in q[:8]],
                         "top_chg": [{k: stocks[c][k] for k in ("code", "name", "chg", "val_eok", "vr5")}
                                     for c in sorted(codes, key=lambda c: -stocks[c]["chg"])[:3]]})
        diag = {"fail_first": fail, "near": near}
        if not acc:
            out[g] = {"sector": None, "gate": P, "diag": diag}
            continue
        acc.sort(key=lambda z: z[0], reverse=True)
        # 2026-12-11: 섹터 1~3등 × 섹터 안 1~3등(현행·대금제외)을 모두 기록 → 성적도 전부 붙인다.
        sectors = []
        for i, (ss_i, no_i, name_i, n_i, cand_i) in enumerate(acc[:3], 1):
            rc = sorted(cand_i, key=lambda c: -stocks[c]["sc_cur"])
            rn = sorted(cand_i, key=lambda c: -stocks[c]["sc_noval"])
            sectors.append({"rank": i, "no": no_i, "name": name_i, "score": round(ss_i, 4), "qual": n_i,
                            "rank_cur": rc[:3], "rank_noval": rn[:3],
                            "cands": [stocks[c] for c in dict.fromkeys(rc[:3] + rn[:3])]})
        ss, no, name, n, cand = acc[0]
        by_cur = sorted(cand, key=lambda c: -stocks[c]["sc_cur"])
        by_nov = sorted(cand, key=lambda c: -stocks[c]["sc_noval"])
        top = stocks[by_cur[0]]
        out[g] = {
            "gate": P, "sector": {"no": no, "name": name, "score": round(ss, 4), "qual": n},
            "runner_up": [{"no": z[1], "name": z[2], "score": round(z[0], 4)} for z in acc[1:3]],
            "cands": [stocks[c] for c in by_cur],
            "pick_cur": by_cur[0], "pick_cur2": by_cur[1] if len(by_cur) > 1 else None,
            "pick_noval": by_nov[0],
            "cap5000_skip": bool(0 < top["cap_eok"] < 5000),
            "sectors": sectors,
            "diag": diag,
        }
    return out


def _safe_members(no: str) -> list[dict]:
    try:
        return _members(no)
    except Exception:
        return []


def record_snapshot(now: datetime) -> Path:
    snap = snapshot(now)
    p = _path(snap["date"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    s = snap["selections"]
    logger.info("0905 snapshot {}초: 테마 {} · c2_20={} c2_50={} c1_80={} · 강한종목 {} · 추적 {}",
                snap["took_sec"], snap["themes_seen"],
                (s.get("c2_20") or {}).get("name"), (s.get("c2_50") or {}).get("name"),
                (s.get("c1_80") or {}).get("name"), len(snap["strong"]), len(snap["poll_codes"]))
    for g, r in (snap.get("shadow") or {}).items():
        sec = r.get("sector")
        logger.info("0905 shadow {}: {} · 현행1등 {} · 대금제외1등 {} · 5000억건너뜀 {}",
                    g, (sec or {}).get("name"), r.get("pick_cur"), r.get("pick_noval"), r.get("cap5000_skip"))
        if not sec:
            d = r.get("diag") or {}
            logger.info("0905 shadow {} 섹터 없음 — 관문 첫탈락 {} · 근접 {}", g, d.get("fail_first"),
                        [f"{n['name']}({n['qual']}·{n['why']})" for n in (d.get("near") or [])[:3]])
    return p


def _shadow_codes(snap: dict) -> set[str]:
    out = set()
    for r in (snap.get("shadow") or {}).values():
        out |= {c for c in (r.get("pick_cur"), r.get("pick_cur2"), r.get("pick_noval")) if c}
        for sec in r.get("sectors") or []:
            out |= set(sec.get("rank_cur") or []) | set(sec.get("rank_noval") or [])
    return out


def _bar_close(m1: list, hhmm: str) -> float | None:
    """m1 [[hhmm,o,h,l,c,...]] 에서 hhmm 이하 마지막 봉 종가."""
    px = None
    for r in m1:
        if r[0] and r[0] <= hhmm and r[4]:
            px = r[4]
    return px


def shadow_result(snap: dict) -> dict:
    """그림자 픽 성적(09:05 크롤 가격 진입, 수수료·세금 0.23% 차감, 슬리피지 미반영)."""
    post = snap.get("post") or {}

    def one(c: str, cands: dict) -> dict | None:
        if not c or c not in cands or c not in post:
            return None
        e, pp = cands[c]["px"], post[c]
        ret = lambda x: round((x / e - 1) * 100 - 0.23, 3) if (x and e) else None
        return {"code": c, "name": cands[c]["name"], "entry": e,
                "r0930": ret(_bar_close(pp.get("m1") or [], "0930")),
                "r1100": ret(_bar_close(pp.get("m1") or [], "1100")),
                "rclose": ret(pp.get("close"))}
    res = {}
    for g, r in (snap.get("shadow") or {}).items():
        cands = {s["code"]: s for s in r.get("cands") or []}
        row = {}
        for k in ("pick_cur", "pick_cur2", "pick_noval"):
            x = one(r.get(k), cands)
            if x:
                row[k] = x
        secs = []
        for sec in r.get("sectors") or []:
            sc = {s["code"]: s for s in sec.get("cands") or []}
            secs.append({"rank": sec["rank"], "name": sec["name"],
                         "cur": [one(c, sc) for c in sec.get("rank_cur") or []],
                         "noval": [one(c, sc) for c in sec.get("rank_noval") or []]})
        res[g] = {"cap5000_skip": r.get("cap5000_skip"), **row, "sectors": secs}
    return res


# ── 2) 09:06~09:40 매분 ─────────────────────────────────────────────
def _get(b, path: str, tr: str, params: dict) -> dict:
    try:
        j = b._get_with_retry(_Q + path, tr, params, label=f"0905 {tr}", attempts=2).json()
        return j if str(j.get("rt_cd")) == "0" else {}
    except Exception:
        return {}


def _one(o: Any) -> dict:
    if isinstance(o, list):
        return o[0] if o else {}
    return o or {}


def poll_minute(now: datetime, broker=None) -> int:
    snap = _load_json(_path(f"{now:%Y-%m-%d}"))
    codes = snap.get("poll_codes") or []
    if not codes:
        return 0
    from stock_bot.broker import KISBroker
    b = broker or KISBroker()
    recs = []
    try:
        for c in codes:
            J = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": c}
            pr = _one(_get(b, "inquire-price", "FHKST01010100", J).get("output"))
            pg = _one(_get(b, "program-trade-by-stock", "FHPPG04650101", J).get("output"))
            mb = _one(_get(b, "inquire-member", "FHKST01010600", J).get("output"))
            ob = _one(_get(b, "inquire-asking-price-exp-ccn", "FHKST01010200", J).get("output1"))
            recs.append({
                "code": c, "px": _f(pr.get("stck_prpr")), "chg": _f(pr.get("prdy_ctrt")),
                "acml_val": _f(pr.get("acml_tr_pbmn")), "acml_vol": _f(pr.get("acml_vol")),
                "prog_hour": pg.get("bsop_hour"), "prog_ntby_qty": _f(pg.get("whol_smtn_ntby_qty")),
                "prog_ntby_won": _f(pg.get("whol_smtn_ntby_tr_pbmn")),
                "glob_ntby": _f(mb.get("glob_ntby_qty")), "glob_buy": _f(mb.get("glob_total_shnu_qty")),
                "glob_sell": _f(mb.get("glob_total_seln_qty")),
                "book_hour": ob.get("aspr_acpt_hour"),
                "ask": [[_f(ob.get(f"askp{i}")), _f(ob.get(f"askp_rsqn{i}"))] for i in range(1, 11)],
                "bid": [[_f(ob.get(f"bidp{i}")), _f(ob.get(f"bidp_rsqn{i}"))] for i in range(1, 11)],
                "ask_tot": _f(ob.get("total_askp_rsqn")), "bid_tot": _f(ob.get("total_bidp_rsqn")),
            })
    finally:
        if broker is None:
            b.close()
    p = _path(f"{now:%Y-%m-%d}", "_0905_min.jsonl")
    with p.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps({"at": f"{now:%H:%M:%S}", "rows": recs}, ensure_ascii=False) + "\n")
    return len(recs)


# ── 3) 장 마감 후 ───────────────────────────────────────────────────
_LLM_SYS = ("너는 한국 주식 단타 트레이더 관점의 뉴스 분류기다. 오직 JSON 만 출력한다. "
            "설명·마크다운 펜스 금지.")
_LLM_KINDS = ["실적", "수주·계약", "신사업·기술", "정책·테마", "증권사 리포트", "자본·지배구조",
              "수급", "시황·업종", "특징주(사후)", "무관", "기타"]


# 기사에서 다르게 쓰는 회사 이름(영문↔한글)
_NAME_ALIAS = {"S-Oil": ["에쓰오일", "S-OIL"], "NAVER": ["네이버"], "KT&G": ["케이티앤지"],
               "LG": ["엘지"], "SK": ["에스케이"], "POSCO홀딩스": ["포스코홀딩스", "포스코"],
               "HD현대": ["에이치디현대"]}


def news_llm_tag(news: dict, model: str = "sonnet", chunk: int = 8) -> int:
    """장 전 기사를 AI 로 분류해 news[code]['llm'] 에 붙인다(2026-12-11, 기록 전용).

    기사별: rel(직접/업종/무관), kind(_LLM_KINDS), tone(-2~+2, 이 종목 주가 기준), fresh(새 정보 여부).
    종목별: material(이 종목만의 새 재료가 있었나), tone(종합), why(한 줄).
    실패해도 기존 키워드 기록은 그대로 둔다. 구독 CLI(LLM_BACKEND=claude_code)일 때만 동작.
    """
    from stock_bot import llm_cli
    if not llm_cli.use_cli():
        return 0
    todo = [(c, v) for c, v in news.items()
            if c != "_window" and isinstance(v, dict) and any(x[3] == "pre" for x in (v.get("items") or []))]
    done = 0
    for i in range(0, len(todo), chunk):
        part = todo[i:i + chunk]
        blocks = []
        for c, v in part:
            arts = [x for x in v["items"] if x[3] == "pre"][-10:]
            lines = "\n".join(
                f"  {j}. [{x[0]} {x[1]}]{' (제목에 종목명)' if x[4] else ''} {x[2]}"
                + (f"\n      요약: {x[6]}" if len(x) > 6 and x[6] else "")
                for j, x in enumerate(arts))
            blocks.append(f"종목 {c} {v.get('name') or ''}\n{lines}")
        prompt = (
            "아래는 종목별로 '전일 장 마감 ~ 당일 09:05' 사이에 그 종목 뉴스 목록에 걸린 기사 제목이다.\n"
            "각 기사가 그 종목 주가에 어떤 의미인지 분류하라. 제목과 요약만 근거로 하고 추측하지 마라.\n"
            "- rel: '직접' = 그 회사가 기사의 주인공(제목이나 요약에 그 회사 이름이 주체로 나옴). "
            "'업종' = 업종·테마·시장 기사에 여러 종목 중 하나로 걸림(회사 이름이 안 보여도 같은 업종 이야기면 업종). "
            "'무관' = 그 회사·업종과 관계없는 기사. 회사 이름이 제목·요약에 없으면 절대 '직접'으로 두지 마라. "
            "같은 기사는 종목이 달라도 같은 기준으로 판단하라.\n"
            f"- kind: {_LLM_KINDS} 중 하나. '[특징주]'·'급등'처럼 가격이 오른 뒤 쓴 기사는 '특징주(사후)'\n"
            "- tone: 그 종목 주가 기준 -2(강한 악재) -1 0(중립·정보없음) +1 +2(강한 호재). 업종 기사는 업종 방향을 약하게(±1까지)\n"
            "- fresh: 시장이 처음 접하는 새 사실(공시·계약·실적·신제품·리포트 발표 등)이면 true, "
            "여러 종목 묶음 소개·전망 기사·재탕·시황 요약·사후 기사면 false\n"
            "- 종목 종합: tone(-2~+2, 이 종목에 대한 장 전 뉴스의 종합 방향), why(20자 이내)\n"
            "출력 형식(JSON 객체, 키=종목코드):\n"
            '{"005930": {"arts": [{"i":0,"rel":"직접","kind":"실적","tone":2,"fresh":true}], '
            '"tone": 2, "why": "분기 최대 실적"}}\n\n'
            + "\n\n".join(blocks))
        raw = llm_cli.call_cli(prompt, system=_LLM_SYS, model=model, timeout=180)
        if not raw:
            logger.warning("0905 뉴스 AI 분류 실패(응답 없음) {}~", i)
            continue
        try:
            txt = raw.strip()
            txt = txt[txt.find("{"): txt.rfind("}") + 1]
            res = json.loads(txt)
        except Exception as e:
            logger.warning("0905 뉴스 AI 분류 파싱 실패: {} | {}", e, raw[:200])
            continue
        for c, v in part:
            r = res.get(c)
            if not isinstance(r, dict):
                continue
            arts = [x for x in v["items"] if x[3] == "pre"][-10:]
            tags = {}
            nm = (v.get("name") or "").strip()
            alias = [nm, c] + _NAME_ALIAS.get(nm, []) + ([nm[:4]] if len(nm) >= 6 else [])
            for a in r.get("arts") or []:
                try:
                    x = arts[int(a["i"])]
                    rel = a.get("rel")
                    # AI 가 묶음 기사를 '직접'으로 올리는 오류 방지: 제목·요약에 회사명이 없으면 업종으로 강등
                    _txt = x[2] + " " + (x[6] if len(x) > 6 else "")
                    if rel == "직접" and (not nm or not any(a_ and a_ in _txt for a_ in alias)):
                        rel = "업종"
                    tags[x[2]] = [rel, a.get("kind"), a.get("tone"), a.get("fresh")]
                except Exception:
                    pass
            _mat_kinds = {"실적", "수주·계약", "신사업·기술", "증권사 리포트", "자본·지배구조", "정책·테마"}
            mats = [t for t in tags.values() if t[0] == "직접" and t[3] is True and t[1] in _mat_kinds]
            v["llm"] = {"material": bool(mats), "mat_tone": max((t[2] or 0 for t in mats), key=abs, default=0),
                        "tone": r.get("tone"), "why": r.get("why"), "model": model}
            v["llm_items"] = tags   # 제목 → [rel, kind, tone, fresh]
            done += 1
    logger.info("0905 뉴스 AI 분류: {}/{}종목", done, len(todo))
    return done


def news_for(snap: dict, now: datetime) -> dict:
    """장 마감 후, 추적·그림자·09:30 선별 종목의 '장 전 뉴스'를 기록(2026-12-11, 관측 전용).

    창: 직전 평일 15:30 ~ 당일 09:05 = pre(09:05 판단 때 알 수 있던 뉴스),
        09:05 ~ 09:30 = early(선별 전 추가 뉴스). 발행 시각으로 나누므로 미래참조 없음.
    '특징주' 기사는 가격이 오른 뒤 쓰는 사후 기사라 따로 센다(재료 뉴스와 구분).
    감성은 기존 키워드 사전(score_sentiment_keyword) — LLM 비용 없음.
    """
    from datetime import timedelta

    import httpx

    import html as _html

    from stock_bot.news.crawler import USER_AGENT, fetch_naver_news
    from stock_bot.news.sentiment import score_sentiment_keyword
    try:
        from stock_bot.names import get_name
    except Exception:
        get_name = lambda c: ""
    day = now.replace(tzinfo=None)
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    t_from = prev.replace(hour=15, minute=30, second=0, microsecond=0)
    t_0905 = day.replace(hour=9, minute=5, second=0, microsecond=0)
    t_0930 = day.replace(hour=9, minute=30, second=0, microsecond=0)
    codes = list(dict.fromkeys(list(_shadow_codes(snap)) + list(snap.get("poll_codes") or [])))
    try:
        pk = _load_json(_path(f"{now:%Y-%m-%d}", ".json"))
        codes += [l["code"] for l in (pk.get("leaders") or []) if l.get("code") not in codes]
    except Exception:
        pass
    snap_names: dict[str, str] = {}

    def _walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("code"), str) and isinstance(o.get("name"), str) and o["name"].strip():
                snap_names.setdefault(o["code"], o["name"].strip())
            for x in o.values():
                _walk(x)
        elif isinstance(o, list):
            for x in o:
                _walk(x)
    _walk(snap)
    try:
        _walk(_load_json(_path(f"{now:%Y-%m-%d}", ".json")))
    except Exception:
        pass
    out: dict[str, dict] = {"_window": {"from": f"{t_from:%m-%d %H:%M}", "pre_to": "09:05", "early_to": "09:30"}}
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=10.0) as cli:
        for c in codes:
            try:
                items = fetch_naver_news(c, pages=3, delay_sec=0.3, client=cli, since=t_from)
            except Exception as e:
                out[c] = {"err": str(e)[:80]}
                continue
            for it in items:
                it.title = _html.unescape(it.title)
            # 스냅샷에 이미 있는 이름 우선(네이버 이름 조회가 리다이렉트로 실패한 일 있음 12/10 058610)
            nm = snap_names.get(c, "")
            if not nm:
                try:
                    nm = (get_name(c) or "").strip()
                except Exception:
                    nm = ""
            # 제목에 종목명이 있으면 '직접' 기사, 없으면 시장·업종 기사에 언급된 것
            direct = (lambda it: bool(nm) and nm in it.title)
            pre = [it for it in items if t_from <= it.published_at < t_0905]
            early = [it for it in items if t_0905 <= it.published_at < t_0930]
            feat = lambda xs: [it for it in xs if "특징주" in it.title]
            mat = [it for it in pre if "특징주" not in it.title and direct(it)]
            s = score_sentiment_keyword(" ".join(it.title for it in mat)) if mat else None
            out[c] = {"name": nm, "n_pre": len(pre), "n_pre_direct": sum(map(direct, pre)),
                      "n_pre_feat": len(feat(pre)), "n_early": len(early),
                      "n_early_direct": sum(map(direct, early)), "n_early_feat": len(feat(early)),
                      "sent_pre": round(s.score, 3) if s else None,
                      "pos": (s.positives if s else [])[:6], "neg": (s.negatives if s else [])[:6],
                      "items": [[f"{it.published_at:%m-%d %H:%M}", it.publisher, it.title[:90],
                                 "pre" if it.published_at < t_0905 else "early", int(direct(it)), it.url,
                                 (_html.unescape(it.summary or ""))[:160]]
                                for it in sorted(pre + early, key=lambda x: x.published_at)][-15:]}
            time.sleep(0.2)
    logger.info("0905 뉴스 기록: {}종목 · 장전 직접 기사 있는 종목 {}", len(codes),
                sum(1 for c in codes if (out.get(c) or {}).get("n_pre_direct")))
    return out


def attach_post(now: datetime, broker=None) -> int:
    day = f"{now:%Y-%m-%d}"
    p = _path(day)
    snap = _load_json(p)
    if not snap:
        return 0
    codes = sorted({m["code"] for ms in (snap.get("selected_members") or {}).values() for m in ms}
                   | _shadow_codes(snap))
    from stock_bot.broker import KISBroker
    b = broker or KISBroker()
    post: dict[str, dict] = {}
    try:
        for c in codes:
            J = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": c}
            tic = (_get(b, "inquire-time-itemconclusion", "FHPST01060000",
                        {**J, "FID_INPUT_HOUR_1": "090500"}).get("output2") or [])
            t0 = next((r for r in tic if str(r.get("stck_cntg_hour", "")) <= "090500"), tic[0] if tic else {})
            bars = (_get(b, "inquire-time-dailychartprice", "FHKST03010230",
                         {**J, "FID_INPUT_HOUR_1": "110000", "FID_INPUT_DATE_1": now.strftime("%Y%m%d"),
                          "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""}).get("output2") or [])
            bars = [r for r in bars if r.get("stck_bsop_date") == now.strftime("%Y%m%d")]
            pr = _one(_get(b, "inquire-price", "FHKST01010100", J).get("output"))
            post[c] = {
                "t0905": {"hour": t0.get("stck_cntg_hour"), "px": _f(t0.get("stck_prpr")),
                          "ask1": _f(t0.get("askp")), "bid1": _f(t0.get("bidp")),
                          "cttr": _f(t0.get("tday_rltv")), "acml_vol": _f(t0.get("acml_vol"))},
                "m1": [[r.get("stck_cntg_hour", "")[:4], _f(r.get("stck_oprc")), _f(r.get("stck_hgpr")),
                        _f(r.get("stck_lwpr")), _f(r.get("stck_prpr")), _f(r.get("cntg_vol")),
                        _f(r.get("acml_tr_pbmn"))] for r in reversed(bars)],
                "close": _f(pr.get("stck_prpr")), "close_chg": _f(pr.get("prdy_ctrt")),
            }
    finally:
        if broker is None:
            b.close()
    snap["post"] = post
    snap["post_at"] = f"{now:%H:%M:%S}"
    try:
        snap["news"] = news_for(snap, now)
        news_llm_tag(snap["news"])
    except Exception as e:  # 관측 전용 — 뉴스 실패해도 나머지는 남긴다
        logger.warning("0905 뉴스 기록 실패: {}", e)
    try:
        snap["shadow_result"] = shadow_result(snap)
        logger.info("0905 shadow 결과: {}", snap["shadow_result"])
    except Exception as e:
        logger.warning("0905 shadow 결과 계산 실패: {}", e)
    p.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    return len(post)


if __name__ == "__main__":  # 수동 확인: python -m stock_bot.live.leader_0905 [snap|poll|post]
    import sys
    from zoneinfo import ZoneInfo
    _now = datetime.now(tz=ZoneInfo("Asia/Seoul"))
    mode = sys.argv[1] if len(sys.argv) > 1 else "snap"
    if mode == "snap":
        s = snapshot(_now)
        print("took", s["took_sec"], "themes", s["themes_seen"])
        for k, v in s["selections"].items():
            print(k, (v or {}).get("name"), (v or {}).get("avg_chg"), (v or {}).get("val_eok"))
        print("strong", len(s["strong"]), "poll", len(s["poll_codes"]))
    elif mode == "poll":
        print(poll_minute(_now))
    else:
        print(attach_post(_now))
