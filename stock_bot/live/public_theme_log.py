"""공개 테마순위 스냅샷 기록 — 대장주 선별과 외부(네이버 공개 테마순위) 대조용.

매매·선별에는 전혀 쓰지 않는 관측 전용 모듈. 네이버 모바일 테마 목록(사람들이
보는 테마 등락 순위, 단순평균)의 상위 N개와, 각 테마 안에서 등락률 1·2위와
거래대금 1위 종목을 data/leader_picks/YYYY-MM-DD_public.jsonl 에 한 줄씩 남긴다.
우리 선별(YYYY-MM-DD.json, _reval_history.jsonl)과 같은 폴더라 git 백업에 같이 실리고,
나중에 "우리 1등 섹터·1위가 공개 순위의 1등 테마·대장과 같았나"를 시각별로 비교한다.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import requests

_LIST_API = "https://m.stock.naver.com/api/stocks/theme"
_STOCK_API = "https://stock.naver.com/api/domestic/market/theme/{no}/stocklist"
_HDR = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
    "Referer": "https://finance.naver.com/sise/theme.naver",
}


def _f(v) -> float | None:
    try:
        return float(str(v).replace(",", "").replace("%", ""))
    except Exception:
        return None


def snapshot(top_n: int = 10) -> dict:
    r = requests.get(_LIST_API, params={"page": 1, "pageSize": top_n}, headers=_HDR, timeout=10)
    groups = (r.json() or {}).get("groups") or []
    themes = []
    for i, g in enumerate(groups[:top_n], 1):
        no = str(g.get("no") or "")
        row = {"rank": i, "no": no, "name": g.get("name"), "change_pct": _f(g.get("changeRate")),
               "rise": g.get("riseCount"), "total": g.get("totalCount")}
        try:
            s = requests.get(_STOCK_API.format(no=no), params={"size": 100}, headers=_HDR, timeout=10)
            items = []
            for it in (s.json() or {}).get("items") or []:
                k = it.get("krx") or {}
                n = it.get("nxt") or {}
                chg, val = _f(k.get("changeRate")), _f(k.get("tradingValue"))
                if chg is None:
                    continue
                items.append({"code": it.get("itemCode"), "name": it.get("itemName"),
                              "chg": chg, "px": _f(k.get("currentPrice")),
                              "nxt_chg": _f(n.get("changeRate")),
                              "value_eok": round((val or 0) / 1e8)})
            by_chg = sorted(items, key=lambda x: x["chg"], reverse=True)
            row["top_chg"] = by_chg[:3]
            row["top_value"] = max(items, key=lambda x: x["value_eok"]) if items else None
        except Exception as exc:  # 테마 하나 실패해도 나머지는 기록
            row["error"] = str(exc)[:120]
        themes.append(row)
        time.sleep(0.2)
    return {"themes": themes}


def record(root: Path, now: datetime, top_n: int = 10) -> Path:
    snap = snapshot(top_n)
    snap = {"at": f"{now:%H:%M:%S}", **snap}
    path = root / "data" / "leader_picks" / f"{now:%Y-%m-%d}_public.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(snap, ensure_ascii=False) + "\n")
    return path


if __name__ == "__main__":  # 수동 확인용: python -m stock_bot.live.public_theme_log
    s = snapshot(5)
    for t in s["themes"]:
        top = ", ".join(f"{x['name']} {x['chg']:+.1f}" for x in t.get("top_chg", [])[:2])
        tv = t.get("top_value") or {}
        print(f"{t['rank']:2d} {t['name']} {t['change_pct']:+.2f}% ({t['rise']}/{t['total']}) | {top} | 대금1위 {tv.get('name')} {tv.get('value_eok')}억")
