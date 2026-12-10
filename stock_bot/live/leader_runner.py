"""대장주 눌림목 전략 전용 러너 (leader-bot 컨테이너).

기존 앙상블 러너(run_live)와 프로세스를 분리해 운용한다:
  · 이 프로세스 장애·재시작이 메인 봇에 영향 없음 (자본·전략·로그 모두 분리)
  · 9:30~13:00 10분 간격 대장주 선별(leader_finder) + 평일 장중 매분 매매 tick
  · KIS 토큰은 .kis_tokens 파일 캐시를 메인 봇·웹과 공유 (재발급 충돌 없음)

스케줄 판정 헬퍼(_is_trading_day 등)와 env 핫리로드 워처는 runner 모듈 것을
그대로 재사용한다 — _HOT_FIELDS 의 LEADER_* 키도 동일하게 반영된다.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from loguru import logger

import stock_bot.live.runner as _runner
from stock_bot.broker import KISBroker
from stock_bot.config import settings
from stock_bot.live.leader_trader import LeaderTrader
from stock_bot.live.runner import _is_market_open, _is_trading_day, _start_env_watcher
from stock_bot.market_calendar import KST as _KST
from stock_bot.notify import notify
from stock_bot.storage import init_db

_ROOT = Path(__file__).resolve().parents[2]


def _selection_args() -> list[str]:
    """대장주 선별 기준을 leader_finder CLI 인자로 변환.

    settings 값(웹 파라미터탭에서 조정·핫리로드)을 그대로 subprocess 에 넘긴다.
    선별 로직(leader_finder)은 무변경 — 임계값만 주입. 정본 선별(--)과 재선별
    (--reval) 모두 동일 인자를 써야 공정 비교가 되므로 한 곳에서 만든다.
    기본값은 leader_finder argparse 기본과 동일 → 값 미변경 시 동작 불변.
    """
    return [
        "--top", str(int(settings.leader_sel_top)),
        "--rise-min", str(float(settings.leader_sel_rise_min)),
        "--hot-min", str(int(settings.leader_sel_hot_min)),
        "--vol-mult", str(float(settings.leader_sel_vol_mult)),
        "--min-value", str(float(settings.leader_sel_min_value_eok)),
        "--min-value-anchor-hhmm", str(settings.leader_sel_min_value_anchor_hhmm),
        "--max-value", str(float(settings.leader_sel_max_value_eok)),
        "--min-value-floor", str(float(settings.leader_sel_min_value_floor_eok)),
        "--pick-window-end", str(settings.leader_switch_until),
        "--dyn-value-pct", str(float(settings.leader_sel_dyn_value_pct)),
        "--mf-clamp-low",    str(float(settings.leader_mf_clamp_low)),
        "--mf-clamp-high",   str(float(settings.leader_mf_clamp_high)),
        "--min-mktcap", str(float(settings.leader_sel_min_cap_eok)),
        "--max-change", str(float(settings.leader_sel_max_change)),
        "--turnover-cap-pct",    str(float(settings.leader_sel_turnover_cap_pct)),
    ]


def _prefetch_notify(label: str, ok: bool, detail: str) -> None:
    """캐시 프리페치 결과를 디스코드로 통지 (2026-08-19).

    프리페치는 새벽·장전에 조용히 도는 작업이라 실패해도 로그를 열어보기 전엔
    알 수 없었다. 선별 품질이 이 캐시들에 직결되므로 완료/실패를 모두 알린다.
    빈도가 낮아(하루 2~3회) 알림 소음 부담은 없다.
    """
    head = "✅" if ok else "⚠️"
    try:
        notify(f"👑 **대장주 캐시** {head} {label}\n{detail}")
    except Exception as e:  # 알림 실패가 프리페치 결과를 삼키면 안 됨
        logger.warning("prefetch notify 실패({}): {}", label, e)


def run_leader() -> None:
    init_db()
    _start_env_watcher("leader")
    broker = KISBroker()
    _runner._holiday_broker = broker  # 휴장일 판정을 KIS 달력 기준으로

    mode = "시뮬레이션" if settings.trade_dry_run else (
        "실전" if settings.kis_env == "real" else "모의투자"
    )
    notify(
        f"👑 **대장주봇 기동** [{mode}]\n"
        f"매매 {'ON' if settings.leader_trade_enabled else 'OFF·관전(가상매매 로그)'} · "
        f"예산 {settings.leader_budget_krw:,.0f}원 · {settings.leader_interval_min}분봉 · "
        f"손절 -{settings.leader_stop_buf_pct:g}% / 익절 +{settings.leader_tp_pct:g}%"
    )
    logger.info(
        "leader runner started (trade_enabled={}, budget={:,.0f})",
        settings.leader_trade_enabled, settings.leader_budget_krw,
    )

    scheduler = BlockingScheduler(timezone="Asia/Seoul")

    # ── market_flow 백필: 매 영업일 08:30, pykrx KRX-only 로 20일 top-N 거래대금 합
    # 캐시 갱신. 09:30 첫 pick tick 전에 완료되어야 배수 계산이 유효해진다.
    def _leader_prefetch_market_flow():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        cmd = [sys.executable, str(_ROOT / "leader_finder.py"),
               "--prefetch-market-flow",
               "--top", str(int(settings.leader_sel_top))]
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=600, cwd=str(_ROOT),
            )
            # 요약 + 최근 5일 kospi/kosdaq 만 표시 (캐시 전체 날짜를 다 찍으면 로그가 너무 길다)
            body = (r.stdout or r.stderr or "").strip()
            # leader_finder 출력의 "[prefetch_market_flow] " 프리픽스 이후만 취함
            head = [ln for ln in body.splitlines() if "[prefetch_market_flow]" in ln]
            days = [ln for ln in body.splitlines() if ln.lstrip().startswith("·")]
            _SHOW = 5
            lines = head + days[:_SHOW]
            if len(days) > _SHOW:
                lines.append(f"· … 이전 {len(days) - _SHOW}일 생략")
            detail = "\n  ".join(lines) if lines else body
            logger.info(
                "leader market_flow prefetch [{:%H:%M}] (exit={})\n  {}",
                now, r.returncode, detail,
            )
        except subprocess.TimeoutExpired:
            logger.warning("leader market_flow prefetch 타임아웃 (600초)")
        except Exception as e:
            logger.warning("leader market_flow prefetch 실패: {}", e)

    scheduler.add_job(
        _leader_prefetch_market_flow,
        CronTrigger(day_of_week="mon-fri", hour=8, minute=30),
        id="leader_prefetch_market_flow",
        max_instances=1,
        coalesce=True,
    )
    logger.info("leader market_flow prefetch scheduled: mon-fri 08:30 (pykrx KRX × 어제 r, 20d top-N)")

    # ── avg_value_nd 프리페치: 매 영업일 02:00, 매경 시총 캐시에서 시총≥1000억
    # 종목 전부(상한 없음, 다움 교집합 없음)를 KIS KRX 순차 호출로 디스크 캐시에 채운다.
    # 새벽엔 09:30까지 7시간 이상 여유가 있어 상한을 두지 않는다(2026-08-12).
    # 09:30 첫 pick tick 이 avg_value_nd() 캐시 히트로 즉시 반환되어 선별
    # 타임아웃(540초) 여유를 크게 확보한다.
    # (다움 top-600 교집합 방식은 그날 거래대금 순위가 낮은 종목이 누락되는
    #  문제로 2026-08-15 폐기 — 시총 조건만으로 전수 프리페치)
    def _leader_prefetch_avgval(sectors_only: bool = False, label: str = "02:00 정기"):
        """거래대금 5일평균 + 업종 캐시 프리페치.

        sectors_only=True 면 업종 캐시만 채운다 — avgval 은 당일 날짜 키라
        비영업일에 채워봐야 다음 영업일 첫 조회에서 통째로 버려지기 때문.
        """
        now = datetime.now(tz=_KST)
        # 오늘이 영업일이 아니면 (공휴일) 스킵 — 어차피 그날 pick 안 함
        # (업종 캐시는 영구값이라 sectors_only 경로는 휴일에도 의미가 있다)
        if not sectors_only and not _is_trading_day(now):
            return
        cmd = [sys.executable, str(_ROOT / "leader_finder.py")]
        cmd += (["--prefetch-sectors"] if sectors_only else
                ["--prefetch-avgval", "--prefetch-fetch-n", "600"])
        cmd += ["--prefetch-min-cap-eok", str(float(settings.leader_sel_min_cap_eok))]
        if not sectors_only:
            # 실전 시세 채널이면 채널 게이트(15/s)가 한도를 지키므로 간격을 줄인다. 모의면 1/s 유지.
            from stock_bot.broker.kis import quote_channel
            cmd += ["--prefetch-pace-sec", "0.1" if quote_channel() is not None else "1.0"]
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=5400, cwd=str(_ROOT),
            )
            lines = (r.stdout or r.stderr or "").strip().splitlines()
            # 요약 라인만 (진행 % 라인 제외) — 유니버스/대상/캐시hit/완료 + 업종
            summary = [ln for ln in lines
                       if ("[prefetch_avgval]" in ln or "[prefetch_sectors]" in ln)
                       and " 진행 " not in ln]
            logger.info(
                "leader avgval prefetch [{:%H:%M}] (exit={})\n  {}",
                now, r.returncode, "\n  ".join(summary) if summary else "(no output)",
            )
            # 시총 캐시는 avgval 안에서 부수적으로 갱신된다 — 별도 알림으로 분리
            mkcap = [ln.strip() for ln in lines
                     if "[시총 캐시" in ln or "시총 유니버스" in ln]
            if mkcap:
                _prefetch_notify(
                    f"시총 캐시 ({label})",
                    any("신규 크롤링" in ln for ln in mkcap),
                    "\n".join(mkcap),
                )
            done = [ln for ln in summary if " 완료:" in ln or "— 종료" in ln]
            _prefetch_notify(
                ("업종" if sectors_only else "거래대금5일+업종") + f" ({label})",
                r.returncode == 0 and bool(done),
                "\n".join(done) if done else f"exit={r.returncode} · 요약 라인 없음",
            )
        except subprocess.TimeoutExpired:
            logger.warning("leader avgval prefetch 타임아웃 (5400초)")
            _prefetch_notify(f"거래대금5일+업종 ({label})", False, "타임아웃 (5400초)")
        except Exception as e:
            logger.warning("leader avgval prefetch 실패: {}", e)
            _prefetch_notify(f"거래대금5일+업종 ({label})", False, f"실패: {e}")

    scheduler.add_job(
        _leader_prefetch_avgval,
        CronTrigger(day_of_week="mon-fri", hour=2, minute=0),
        id="leader_prefetch_avgval",
        max_instances=1,
        coalesce=True,
    )
    logger.info("leader avgval prefetch scheduled: mon-fri 02:00 (시총≥1000억 전수(매경캐시, 다움교집합없음) → KIS KRX 순차 + 업종 캐시 이어서)")

    # ── 테마 구성종목 프리페치: 매 영업일 09:05 ─────────────────────────────
    # 선별 소요의 최대 병목은 네이버 테마 상세 263페이지 재크롤(약 80~120초)이었다.
    # leader_finder 는 tick 마다 새 서브프로세스라 모듈 전역 캐시가 매번 비어,
    # 09:28:30 에 시작해도 종료가 09:31 을 넘고 미선별 재시도마다 같은 크롤을 반복했다.
    # → 09:05 에 한 번 긁어 날짜 키 디스크 캐시(leader_theme_cache.json)에 적재.
    # 08:30 이 아니라 개장 후인 이유: 테마 편입/제외가 개장 무렵 반영될 수 있어
    # 장전 스냅샷은 그날 구성과 어긋날 수 있다. 09:30 까지 25분 여유.
    def _leader_prefetch_themes():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        cmd = [sys.executable, str(_ROOT / "leader_finder.py"), "--prefetch-themes"]
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=600, cwd=str(_ROOT),
            )
            lines = [ln for ln in (r.stdout or r.stderr or "").strip().splitlines()
                     if "[prefetch_themes]" in ln]
            logger.info(
                "leader theme prefetch [{:%H:%M}] (exit={}) {}",
                now, r.returncode, lines[-1] if lines else "(no output)",
            )
            done = [ln for ln in lines if " 완료:" in ln]
            # 2026-09-11: 실패 시 마지막 [prefetch_themes] 라인을 그대로 싣는다.
            # 네이버 테마 페이지가 바뀌어 "테마 목록 0 — 종료" 로 끝난 날, 알림엔
            # "요약 라인 없음" 만 찍혀 원인을 알 수 없었다.
            if done:
                detail = done[-1]
            elif lines:
                detail = (f"{lines[-1]} (exit={r.returncode})"
                          + ("\n→ 네이버 테마 페이지/API 변경 의심 — 선별 전부 미선별 됨"
                             if "테마 목록 0" in lines[-1] else ""))
            else:
                detail = f"exit={r.returncode} · 요약 라인 없음"
            _prefetch_notify("테마 구성종목 (09:05)",
                             r.returncode == 0 and bool(done), detail)
        except subprocess.TimeoutExpired:
            logger.warning("leader theme prefetch 타임아웃 (600초) — 선별이 직접 크롤(느림)")
            _prefetch_notify("테마 구성종목 (09:05)", False,
                             "타임아웃 (600초) — 선별이 직접 크롤(느림)")
        except Exception as e:
            logger.warning("leader theme prefetch 실패: {}", e)
            _prefetch_notify("테마 구성종목 (09:05)", False, f"실패: {e}")

    scheduler.add_job(
        _leader_prefetch_themes,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=5),
        id="leader_prefetch_themes",
        max_instances=1,
        coalesce=True,
        # 기본 grace 1초 → 09:05 직전 재기동 시 부팅 백필이 메인스레드를 잡고
        # 있으면 scheduler.start() 가 09:05:01 로 밀려 통째로 미스파이어된다
        # (실측 2026-08-20: 09:03 배포 → 테마 프리페치 스킵 → 픽이 263테마
        #  직접 크롤 47.6초). 픽(09:30)까지는 어차피 여유가 있으니 넉넉히.
        misfire_grace_time=1800,
    )
    logger.info("leader theme prefetch scheduled: mon-fri 09:05 (네이버 테마 263개 구성종목 → 디스크 캐시)")

    # ── 공개 테마순위 스냅샷: 매 영업일 09:02~19:32, 30분 간격 (2026-12-03) ──
    # 16:00~20:00 은 KRX 애프터마켓(2026-09-14~, 연속매매 ±30%) 구간 — 시간외에
    # 오른 종목이 다음날 어떻게 되는지 보려는 관측분.
    # 관측 전용(매매·선별 비간섭). 네이버 공개 테마순위 상위 10개와 테마별 등락·대금
    # 1위를 data/leader_picks/날짜_public.jsonl 에 남겨, 우리 선별이 외부에서 보는
    # 주도 테마·대장과 시각별로 맞는지 나중에 대조한다.
    def _leader_public_theme_log():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        try:
            from stock_bot.live.public_theme_log import record
            path = record(_ROOT, now)
            logger.info("public theme snapshot [{:%H:%M}] → {}", now, path.name)
        except Exception as e:
            logger.warning("public theme snapshot 실패(무시): {}", e)

    scheduler.add_job(
        _leader_public_theme_log,
        CronTrigger(day_of_week="mon-fri", hour="9-19", minute="2,32"),
        id="leader_public_theme_log",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    logger.info("public theme snapshot scheduled: mon-fri 09:02~19:32 every 30min (관측 전용, 16시 이후는 애프터마켓)")

    # ── 09:05 대장 섹터 관측 (2026-12-07, 관측 전용 — 매매·09:30 선별 비간섭) ──
    # 09:05 스냅샷(섹터 기준 5종) → 09:06~09:40 매분 수급·호가 → 15:50 체결강도·1분봉.
    # 시세는 실전 시세 전용 채널(KIS_QUOTE_ENV=real)로 나간다. 상세: leader_0905.py
    def _leader_0905(stage: str):
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        try:
            from stock_bot.live import leader_0905 as L
            if stage == "snap":
                L.record_snapshot(now)
            elif stage == "poll":
                L.poll_minute(now)
            else:
                n = L.attach_post(now)
                logger.info("0905 장 마감 후 체결강도·1분봉 첨부 {}종목", n)
        except Exception as e:
            logger.warning("0905 {} 실패(무시): {}", stage, e)

    scheduler.add_job(_leader_0905, CronTrigger(day_of_week="mon-fri", hour=9, minute=5, second=3),
                      args=["snap"], id="leader_0905_snap", max_instances=1, coalesce=True,
                      misfire_grace_time=120)
    scheduler.add_job(_leader_0905, CronTrigger(day_of_week="mon-fri", hour=9, minute="6-40", second=5),
                      args=["poll"], id="leader_0905_poll", max_instances=1, coalesce=True,
                      misfire_grace_time=40)
    scheduler.add_job(_leader_0905, CronTrigger(day_of_week="mon-fri", hour=15, minute=50),
                      args=["post"], id="leader_0905_post", max_instances=1, coalesce=True,
                      misfire_grace_time=1800)
    logger.info("0905 sector observer scheduled: 09:05 snap · 09:06~09:40 매분 수급 · 15:50 사후 첨부 (관측 전용)")

    # ── 부팅 직후 캐시 백필 1회 (2026-08-19) ─────────────────────────────
    # 재시작·초기화(볼륨 리셋, 캐시 파일 삭제) 후에는 avgval/업종 디스크 캐시가
    # 비어 있어 선별이 콜드 경로(210초)를 타고, 02:00 크론은 다음 날에나 온다.
    # → 기동 시 캐시 상태를 보고 비어 있으면 그 자리에서 한 번 다 채운다.
    #
    # 장중(_is_market_open)이면 실행하지 않는다: avgval 전수는 KIS 1건/초 ×
    # 1200종목 ≈ 20분, 업종은 네이버 크롤 ≈ 6분이라 장중에 돌리면 매매 tick 과
    # KIS 유량을 다투고 선별 tick 과도 겹친다. 장중에 캐시가 비어 있으면 선별이
    # 스스로 조회하고 결과를 캐시에 적재하므로(run_once → _save_*_cache) 자가치유된다.
    #
    # 테마 캐시는 여기서 채우지 않는다 — 개장 무렵 편입/제외를 반영해야 해서
    # 09:05 크론이 개장 후에 긁는 설계이고, 장전에 미리 채워두면 09:05 프리페치가
    # 캐시 히트로 no-op 이 되어 장전 스냅샷이 그날 하루 굳어버린다.
    def _leader_boot_cache_backfill():
        now = datetime.now(tz=_KST)
        if _is_market_open(now):
            logger.info("leader 캐시 부팅 백필 스킵: 장중")
            return
        today = f"{now:%Y%m%d}"
        n_avg = n_sec = 0
        try:
            raw = json.loads((_ROOT / "data" / "leader_avgval_cache.json")
                             .read_text(encoding="utf-8"))
            n_avg = sum(1 for v in raw.values()
                        if isinstance(v, dict) and v.get("date") == today
                        and float(v.get("avg") or 0) > 0)
        except Exception:
            n_avg = 0
        try:
            raw = json.loads((_ROOT / "data" / "leader_sector_cache.json")
                             .read_text(encoding="utf-8"))
            n_sec = len(raw.get("codes") or {})
        except Exception:
            n_sec = 0
        need_avg = _is_trading_day(now) and n_avg == 0
        need_sec = n_sec == 0
        if not (need_avg or need_sec):
            logger.info("leader 캐시 부팅 백필 스킵: avgval(오늘자) {}건 · 업종 {}건",
                        n_avg, n_sec)
            return
        logger.info("leader 캐시 부팅 백필 시작: avgval(오늘자) {}건 · 업종 {}건 "
                    "→ {} 실행", n_avg, n_sec,
                    "avgval+업종" if need_avg else "업종만")
        # need_avg 면 avgval 전수 → 그 끝에서 업종 프리페치가 이어서 돈다.
        _leader_prefetch_avgval(sectors_only=not need_avg, label="부팅 백필")

    # 기동 직후 스케줄러 스레드풀에서 실행 — run_leader() 를 20~30분 블로킹하면
    # 매매 tick·선별 크론 등록이 그만큼 늦어지므로 인라인 호출하지 않는다.
    scheduler.add_job(
        _leader_boot_cache_backfill,
        DateTrigger(run_date=datetime.now(tz=_KST) + timedelta(seconds=20)),
        id="leader_boot_cache_backfill",
        max_instances=1,
        coalesce=True,
        # 기본 misfire_grace_time=1초 — 등록~start() 사이가 20초를 넘으면
        # 백필이 통째로 스킵된다. 부팅 1회짜리라 유예를 넉넉히 준다.
        misfire_grace_time=3600,
    )
    logger.info("leader 캐시 부팅 백필 예약: 기동 +20초 (장중이면 자동 스킵)")

    # ── 부팅 직후 백필 1회 (무조건).
    # 낮에 라이브 run_once 가 max 로 기록한 부분값(13:00 부근) 을 pykrx close 로
    # 덮어써 최근 5영업일 정확화. 08:30 크론 기다리지 않고 배포/재기동 즉시 갱신.
    # (2026-08-11: 스키마·일수 조건 제거 — 매 부팅마다 5일창 강제 재확정.)
    try:
        logger.info("leader market_flow 부팅 직후 백필 1회 실행 (최근 5영업일 강제 덮어쓰기)")
        _leader_prefetch_market_flow()
    except Exception as e:
        logger.warning("leader market_flow 부팅 백필 실패: {}", e)

    # ── 대장주 선별 (테마 모드): 9:30 첫 시도 → 미선별 시 10분 간격, 13:00 마지막 ──
    # 선별 성공(data/leader_picks/날짜.json 생성) 시 그날은 중지.
    # 디스코드 알림은 leader_finder.py 가 매 시도마다 직접 발송('없음' 포함).
    def _pick_log_block(tail: list[str], limit: int = 80) -> str:
        """선별 subprocess stdout 을 로그 한 덩어리로 정리 (2026-08-19).

        예전엔 성공 시 tail[-1] 한 줄, 미선별 시 "조건 충족 대장주 없음" 이후
        30줄만 남겼다. 둘 다 위치 기반이라 출력이 한 줄만 늘어도 남는 내용이
        바뀐다 — 실제로 _summary_text 가 수십 줄짜리 블록이라 성공 로그엔
        바스켓 끝자락 한 줄만 찍히고 있었고, [단계별 소요] 를 덧붙이자 그 한
        줄마저 계측으로 바뀌었다. --summary-only 는 출력이 30~50줄이라 전량을
        남겨도 부담이 없고, 잘려 나가던 [시총 캐시]·[시간비례]·계측이 전부
        진단에 쓰는 값이다. 그래서 위치로 자르지 않고 전량 + 상한만 둔다.
        """
        lines = [ln.rstrip() for ln in tail]
        if len(lines) <= limit:
            return "\n".join(lines)
        # 상한 초과 시에도 머리(환경·캐시 상태)와 꼬리(요약·계측)는 보존한다.
        head, foot = lines[:10], lines[-(limit - 11):]
        return "\n".join(head + [f"  … 중략 {len(lines) - len(head) - len(foot)}줄 …"] + foot)

    _theme_zero_alerted: dict[str, str] = {"date": ""}  # 테마 0 경고 발송일(하루 1회)

    def _leader_pick_tick():
        # 2026-08-28: 크론(second=0) 발화~완료 벽시계가 매 회차 :47.9초로
        # 일정한데 서브프로세스가 보고하는 기동+단계 합계는 11초뿐이었다.
        # 37초가 계측 밖이라 러너 쪽에서 셋으로 쪼갠다 — 발화지연(스레드풀
        # 큐 대기) · 준비(spawn 전) · 서브프로세스(왕복). 서브프로세스에서
        # 내부 보고분을 빼면 인터프리터 부팅 비용이 남는다.
        # 2026-12-11: 정시 20초 전(:x9:40)에 미리 띄운다. 서브프로세스 기동(파이썬·pandas
        # 임포트 9~12초)을 정시 전에 끝내고, leader_finder 가 --at 으로 정시까지 기다렸다가
        # 선별한다 → 선별 시각은 그대로 정시, 결과는 기동 시간만큼 빨리 나온다.
        _t_enter = time.time()
        _fire = datetime.now(tz=_KST)
        now = (_fire + timedelta(minutes=1)).replace(second=0, microsecond=0)  # 목표 정시
        if not _is_trading_day(now):
            return
        t = now.time()
        # 2026-08-19: 09:30:00 정시로 환원. 예전 9:28:30 은 선별이 ~210초 걸려서
        # 9:30 에 picks 가 완성되도록 앞당긴 보정이었는데, 테마·업종 디스크 캐시
        # 도입으로 실측 7.8초가 되어 보정이 불필요해졌다(계측: 210.6→7.8초).
        if t < dtime(9, 30) or t > dtime(13, 0):
            return
        picks = _ROOT / "data" / "leader_picks" / f"{now:%Y-%m-%d}.json"
        if picks.exists():
            return  # 오늘 선별 완료 → 종료
        # --ignore-hours: 거래일 판정은 위에서 러너가 이미 했다. 서브프로세스 쪽
        # 판정(exchange_calendars XKRX 달력 생성)이 파이에서 30초+ 걸려 09:30 선별
        # 왕복 61초 중 33초를 차지했다(2026-12-11 실측). 선별 내용은 무변경.
        cmd = [sys.executable, str(_ROOT / "leader_finder.py"),
               "--at", f"{now:%H:%M}", "--ignore-hours", "--theme", "--summary-only",
               *_selection_args()]
        # 미선별 '없음' 알림은 마지막 시도(13:00 직전)에만 — 그 전 재시도는 억제해
        # 디스코드 스팸 방지. 다음 발화(+10분)가 13:00 을 넘으면 이번이 마지막 시도.
        if (now + timedelta(minutes=10)).time() <= dtime(13, 0):
            cmd.append("--suppress-empty-alert")
        _t_ready = time.time()
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=540, cwd=str(_ROOT),
            )
            _t_done = time.time()
            # 크론은 :40 초 발화 → 그 뒤 초가 곧 스레드풀 큐 대기시간.
            _lag = max(0.0, _fire.second + _fire.microsecond / 1e6 - 40)
            _wall = (f"  [벽시계] 발화지연 {_lag:.1f}s · 준비 {_t_ready - _t_enter:.1f}s"
                     f" · 서브프로세스 {_t_done - _t_ready:.1f}s (정시 전 기동 포함)"
                     f" · 정시~완료 {_t_done - now.timestamp():.1f}s")
            tail = (r.stdout or r.stderr or "").strip().splitlines() + [_wall]
            if picks.exists():
                logger.info(
                    "leader pick [{:%H:%M}] 선별 완료 — 오늘 스케줄 종료 (exit={})\n{}",
                    now, r.returncode, _pick_log_block(tail),
                )
                # 2026-08-26: 선별 성공 즉시 매매 tick 을 한 번 당겨 돌린다.
                # 예전엔 다음 분 크론(:00)을 기다려서 바스켓 적재가 최대 60초
                # 늦었다(08-26: 선별 09:30:54 → 적재 09:31:00). 진입 판정은
                # 3분 확정봉 기준이라 타점 이득은 크지 않지만, 바스켓·대시보드가
                # 비어 보이는 구간이 사라진다. 선별 성공은 하루 1회뿐이고
                # (다음 회차는 picks.exists() 에서 return) tick 은 자체 락으로
                # 정식 크론·exit_fast 와 상호배제되므로 중복 실행 위험이 없다.
                _leader_trade_tick()
                # 2026-10-03: 1등 섹터 top3 의 체결강도·호가·프로그램·외국계 창구를
                # 기록만 한다(leader_flow_probe). 매매 tick 과 broker 를 공유하지
                # 않도록 별도 인스턴스로, 스케줄러 잡으로 5초 뒤 따로 돈다.
                scheduler.add_job(
                    _leader_flow_snapshot,
                    DateTrigger(run_date=datetime.now(tz=_KST) + timedelta(seconds=5)),
                    args=[f"{now:%Y-%m-%d}"], id="leader_flow_snapshot",
                    replace_existing=True, misfire_grace_time=300,
                )
            else:
                # 미선별: 성공과 같은 규칙으로 stdout 전량(상한 내) 을 남긴다.
                # 예전엔 "조건 충족 대장주 없음" 마커 이후만 잡아 그 앞의 거래대금
                # 하한 산출·시총 캐시 상태가 빠졌는데, 미선별 원인 판정엔 오히려
                # 그쪽이 필요했다.
                logger.info(
                    "leader pick [{:%H:%M}] 미선별 — 10분 후 재시도 (exit={})\n{}",
                    now, r.returncode, _pick_log_block(tail),
                )
                # 2026-09-11: 테마 목록 자체가 0 이면 "조건 미달" 이 아니라 데이터
                # 소스 장애(네이버 페이지 변경 등)다. 13:00 까지 조용히 재시도하면
                # 하루를 통째로 놓치므로, 그날 첫 발생 때 1회만 즉시 경고한다.
                if (any("핫테마 목록 0" in ln for ln in tail)
                        and _theme_zero_alerted["date"] != f"{now:%Y-%m-%d}"):
                    _theme_zero_alerted["date"] = f"{now:%Y-%m-%d}"
                    try:
                        notify(f"👑 **대장주 선별** ⚠️ [{now:%H:%M}] 테마 목록 0 — "
                               "네이버 테마 API/페이지 변경 의심. 데이터 소스 복구 전엔 "
                               "매 회차 미선별로 끝납니다 (오늘 1회만 알림).")
                    except Exception as e:
                        logger.warning("theme-zero notify 실패: {}", e)
        except subprocess.TimeoutExpired:
            logger.warning("leader pick 타임아웃 (540초) — 다음 회차에 재시도")
        except Exception as e:
            logger.warning("leader pick 실패: {}", e)

    def _leader_flow_snapshot(date: str):
        from stock_bot.live.leader_flow_probe import snapshot
        b = None
        try:
            b = KISBroker()
            snapshot(b, date)
        except Exception as e:
            logger.warning("flow_probe snapshot 실패: {}", e)
        finally:
            if b is not None:
                b.close()

    scheduler.add_job(
        _leader_pick_tick,
        # :x9:40 발화 → 목표 정시 9:30, 9:40, ... 13:00 (12:59:40 → 13:00).
        # 목표 9:00·9:10·9:20 은 위 게이트(< 9:30)가 막아 첫 실행은 9:29:40(목표 9:30:00).
        CronTrigger(day_of_week="mon-fri", hour="9-12", minute="9-59/10", second=40),
        id="leader_pick",
        max_instances=1,
        coalesce=True,
    )
    logger.info("leader pick scheduled: mon-fri 9:30:00 → 10min retry until 13:00 (theme mode)")

    # ── 섹터 전환용 재선별(--reval): 전환 토글 ON 일 때만, 정본 선별 후 주기 실행 ──
    # 선별 로직은 정본과 동일(leader_finder 무변경). 결과는 <날짜>_reval.json 으로
    # 분리 저장하고 디스코드는 생략한다(전환 확정 알림은 leader_trader 가 발송).
    # 정본과 동일한 KIS 통합 거래대금을 쓴다(공정 비교 위해) → 재선별마다 KIS
    # UN 재조회 ~20콜. 매매봇과 파일락 게이트 공유하므로 interval 을 너무 짧게 두지 말 것.
    _last_reval: dict[str, datetime | None] = {"t": None}
    # 직전 재선별 스냅샷(날짜, [(섹터, 점수100, [(종목명, rank), ...]), ...]) —
    # 로그에 "어디서 어디로 바뀌었는지"를 찍기 위한 비교 기준.
    _reval_snap: dict[str, Any] = {"date": "", "snap": None}

    def _reval_shape(leaders: list) -> list:
        """재선별 결과를 비교용 최소 형태로 축약."""
        return [
            (L.get("sector", "?"),
             float(L.get("sector_score_100", 0) or 0),
             [(m.get("name", "?"), int(m.get("rank", j + 1) or j + 1))
              for j, m in enumerate(
                  sorted((L.get("top3") or []), key=lambda x: x.get("rank", 9))[:3])])
            for L in leaders[:3]
        ]

    def _reval_diff(cur: list, prev: list | None) -> str:
        """이전 스냅샷 대비 섹터 순위·섹터내 종목 순위 변동을 사람이 읽는 문장으로."""
        cur_names = {c[0] for c in cur}
        prev_rank = {sec: i for i, (sec, _, _) in enumerate(prev or [])}
        prev_stk = {sec: dict(st) for sec, _, st in (prev or [])}

        sec_parts = []
        for i, (sec, sc, _st) in enumerate(cur):
            if prev is None:
                tag = ""
            elif sec not in prev_rank:
                tag = " 신규"
            else:
                d = prev_rank[sec] - i
                tag = f" ↑{d}" if d > 0 else (f" ↓{-d}" if d < 0 else " -")
            sec_parts.append(f"{i + 1}위 {sec}({sc:.1f}{tag})")
        lines = ["섹터: " + " · ".join(sec_parts)]
        gone = [sec for sec in prev_rank if sec not in cur_names]
        if gone:
            lines.append("섹터 이탈: " + ", ".join(gone))

        for sec, _sc, st in cur:
            pv = prev_stk.get(sec)
            parts = []
            for name, rk in st:
                if pv is None or name not in pv:
                    parts.append(f"{rk}등 {name}" + ("" if pv is None else "(신규)"))
                elif pv[name] != rk:
                    parts.append(f"{rk}등 {name}({pv[name]}등→{rk}등)")
                else:
                    parts.append(f"{rk}등 {name}")
            line = f"  {sec}: " + " · ".join(parts)
            dropped = [n for n in (pv or {}) if n not in {x[0] for x in st}]
            if dropped:
                line += " | 빠짐: " + ", ".join(dropped)
            lines.append(line)
        return (chr(10) + "    ").join(lines)

    def _leader_reval_tick():
        # 2026-10-03: 전환 OFF 여도 재선별은 돈다 — 매수는 09:30 1등 섹터만
        # 하기로 했지만(LEADER_SWITCH_ENABLED=false), 장중 1등 섹터가 언제·얼마나
        # 바뀌었는지는 리뷰(_reval_history.jsonl) 재료로 계속 남긴다. 매매 비간섭:
        # reval.json 을 읽어 감시를 바꾸는 _maybe_switch 는 leader_trader 에서
        # leader_switch_enabled 로 따로 막혀 있다.
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        try:
            uh, um = (int(x) for x in settings.leader_switch_until.split(":")[:2])
        except Exception:
            uh, um = 13, 0
        t = now.time()
        if t < dtime(9, 40) or (now.hour, now.minute) > (uh, um):
            return
        canonical = _ROOT / "data" / "leader_picks" / f"{now:%Y-%m-%d}.json"
        if not canonical.exists():
            return  # 정본 선별 전엔 재선별 무의미
        # 2026-08-18(37be9e4) 엔 "슬롯 만석이면 재선별 무의미"라며 여기서 막았다.
        # 당시엔 reval 을 매매에만 썼으니 맞는 판단이었다 — 만석이면 leader_trader
        # 의 _maybe_switch 가 slots_open 게이트(leader_trader.py:654)에 막혀 도달
        # 자체를 못 하므로 결과를 쓸 데가 없었다.
        #
        # 2026-08-24: 용도가 하나 늘어 게이트를 뺀다. 보유하는 동안 섹터 판도가
        # 어떻게 움직였는지가 장마감 리뷰의 '보유 중 전환 반사실'(leader_review.py
        # 5단계) 재료인데, 재선별이 멈추면 _reval_history.jsonl 이 진입 시점에서
        # 얼어붙어 그 구간이 통째로 사라진다. 웹 섹터 순위가 진입 시각에 고정되는
        # 혼동도 같은 원인이었다.
        #
        # 매매 비간섭은 무조건 성립한다 — 만석일 때 _maybe_switch 는 도달 불가이고,
        # 슬롯 여유가 있을 때는 이 게이트가 원래 통과 상태였다. 즉 게이트 제거로
        # _maybe_switch 가 새로 도는 상태는 존재하지 않는다(leader_max_positions
        # 값과 무관). 늘어나는 건 만석 구간의 서브프로세스 비용뿐이다.
        iv = max(5, settings.leader_switch_interval_min)
        last = _last_reval["t"]
        if last is None:
            # 기동 후 첫 재선별 — 정본 선별 직후에 곧바로 도는 걸 막는다.
            # 정본 저장 시각을 '마지막 재선별'로 간주해 interval 만큼 대기
            # (실측 2026-08-20: 09:40 선별 완료 09:41 → 09:42 재선별 → 09:43
            #  섹터 재정렬. 90초 전 결과를 KIS 20콜 + 서브프로세스 28초를 더
            #  써서 다시 뽑은 셈).
            try:
                last = datetime.fromtimestamp(canonical.stat().st_mtime, tz=_KST)
            except Exception:
                last = None
        # 관용 10초: 크론은 매분 :00 에 발화하지만 now 는 job 진입 시각(ms 지터)이라
        # 경계가 iv*60 에 딱 걸리면 elapsed 가 299.99초로 계산돼 한 번 건너뛰고
        # 다음 분에 실행된다 → 5분 주기가 6분으로 드리프트. (2026-08-19 수정)
        if last is not None and (now - last).total_seconds() < iv * 60 - 10:
            return
        _last_reval["t"] = now
        cmd = [sys.executable, str(_ROOT / "leader_finder.py"),
               "--once", "--ignore-hours", "--theme", "--summary-only", "--reval", *_selection_args()]
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=540, cwd=str(_ROOT),
            )
            # 결과 내용까지 로깅 → '재선별만 뜨고 뭘 했는지 모른다' 방지.
            reval_path = _ROOT / "data" / "leader_picks" / f"{now:%Y-%m-%d}_reval.json"
            today = f"{now:%Y-%m-%d}"
            head = ""
            # leader_finder._save_picks 는 선별이 0종목이면 파일을 아예 쓰지
            # 않는다(`if not leaders: return`). 그래서 '결과 없음'을 파일 내용
            # 으로는 구분할 수 없다 —
            #   · 그날 첫 재선별이 0종목 → 파일 자체가 없음 → 읽기 예외
            #   · 이후 재선별이 0종목   → 낡은 파일이 남아 '방금 계산한 순위'
            #     처럼 찍히고 diff 는 '변동 없음'으로 나온다
            # 2026-08-28 10:46~11:01 4회가 전자로 "(결과 파일 읽기 실패)" 를
            # 찍었다(실제론 핫섹터 미형성). mtime 을 이번 틱 시작 시각과 비교해
            # '이번 실행이 쓴 파일인지'로 판정한다.
            fresh = False
            try:
                fresh = reval_path.stat().st_mtime >= now.timestamp()
            except OSError:
                fresh = False
            if not fresh:
                # exit!=0 이면 결과 없음이 아니라 재선별 자체가 실패한 것이다.
                head = (" | 재선별 결과 없음(핫섹터 미형성)" if r.returncode == 0
                        else " | 재선별 실패 — 결과 미기록")
                # 스냅샷은 비우지 않는다 — 비우면 다음 성공 재선별이 전부
                # '신규'로 찍혀 실제 순위 변동을 못 읽는다.
            else:
                try:
                    payload = json.loads(reval_path.read_text(encoding="utf-8"))
                    leaders = payload.get("leaders", []) or []
                    cur = _reval_shape(leaders)
                    prev = _reval_snap["snap"] if _reval_snap["date"] == today else None
                    head = (chr(10) + "    ") + _reval_diff(cur, prev)
                    _reval_snap["date"], _reval_snap["snap"] = today, cur
                except Exception as exc:
                    head = f" | (결과 파일 읽기 실패: {exc})"
            logger.info(
                "leader reval [{:%H:%M}] 순위계산 완료(exit={}){}"
                "{}",
                now, r.returncode, head,
                (" — 전환/추가는 leader_trader 🔄 섹터 재정렬 로그 참고"
                 if settings.leader_switch_enabled else " — 기록 전용(전환 매수 OFF)"),
            )
        except subprocess.TimeoutExpired:
            logger.warning("leader reval 타임아웃 (540초)")
        except Exception as e:
            logger.warning("leader reval 실패: {}", e)

    scheduler.add_job(
        _leader_reval_tick,
        CronTrigger(day_of_week="mon-fri", hour="9-13", minute="*"),
        id="leader_reval",
        max_instances=1,
        coalesce=True,
    )
    logger.info("leader reval scheduled: mon-fri 9-13 every minute (gated by interval; switch OFF = record only)")

    # ── 눌림목 매매: 평일 장중 매분 tick ──
    # LEADER_TRADE_ENABLED=off 여도 tick 은 항상 돈다 — 관전 모드(2026-07-16):
    # 분봉 조회·차트 스냅샷·신호 판정은 동일하게 수행하고 주문만 가상으로
    # 로그/알림에 남긴다(실주문·DB기록 없음). 정상 동작 여부 검증용.
    leader_trader = LeaderTrader(broker)

    def _leader_trade_tick():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now) or not _is_market_open(now):
            return
        try:
            leader_trader.tick()
        except Exception as e:
            logger.exception("leader_trader tick 실패: {}", e)

    scheduler.add_job(
        _leader_trade_tick,
        CronTrigger(day_of_week="mon-fri", hour="9-15", minute="*"),
        id="leader_trade",
        max_instances=1,
        coalesce=True,
    )
    logger.info(
        "leader trade scheduled: mon-fri 9-15 every minute (enabled={})",
        settings.leader_trade_enabled,
    )

    # ── 보유 중 손절/익절 초단위 체크(2026-08-15, 5초로 단축) ──
    # 정식 tick(1분)은 entry 스캔(3분봉 확정)까지 겸하느라 주기를 못 줄이지만,
    # 청산 판단(price vs stop/tp)은 실시간 시세만 있으면 되므로 5초 주기로
    # 별도 실행 — 최대 청산 지연이 1분→5초로 줄어든다. leader_trader.py 의
    # threading.Lock 이 정식 tick 과의 동시 실행을 막고, get_quote(priority=True)
    # 로 KIS 유량 게이트에서 다른 일반 호출보다 먼저 통과한다.
    def _leader_exit_fast_tick():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now) or not _is_market_open(now):
            return
        try:
            leader_trader.check_exit_fast()
        except Exception as e:
            logger.exception("leader_trader check_exit_fast 실패: {}", e)

    scheduler.add_job(
        _leader_exit_fast_tick,
        CronTrigger(day_of_week="mon-fri", hour="9-15", second="*/5"),
        id="leader_exit_fast",
        max_instances=1,
        coalesce=True,
    )
    logger.info("leader exit-fast scheduled: mon-fri 9-15 every 5s (holding 시 stop/tp 체크, priority gate)")

    # 15:35 마감 캐시 스냅샷 제거(2026-08-11) — 다음날 08:30 pykrx 백필이
    # 어제(=오늘) 값을 정확히 다시 채워 완전 중복. baseline 은 오직 pykrx
    # 소스로만 통일해 스케일 일관성↑.

    # ── 대장주 전용 장마감 리뷰: 평일 15:40 ──────────────────────────
    # 스톡봇(앙상블) 리뷰는 stock-bot 컨테이너가 15:35 에 따로 돈다. 두 전략은
    # 유니버스·지표·파라미터가 분리돼 있어 한 리뷰로 묶으면 매일 한쪽이 표본 0 이
    # 되고 제안이 서로 오염된다(08-24 리뷰가 대표 사례) → 주체별로 분리한다.
    # 15:40 인 이유: 마감청산 체결과 그날 마지막 tick 로그가 전부 떨어진 뒤여야
    # 깔때기 카운트가 온전하다. broker 를 넘겨 MFE/MAE 분봉 조회에 재사용한다.
    def _leader_review_tick():
        now = datetime.now(tz=_KST)
        if not _is_trading_day(now):
            return
        try:
            # 외인·기관 추정가집계는 날짜 입력이 없어 당일에만 받을 수 있다 — 기록 전용.
            from stock_bot.live.leader_flow_probe import attach_estimate
            attach_estimate(broker, f"{now:%Y-%m-%d}")
        except Exception as e:
            logger.warning("flow_probe 추정가집계 실패: {}", e)
        try:
            from stock_bot.live.leader_review import run_leader_review
            run_leader_review(broker=broker)
        except Exception as e:
            logger.exception("leader review 실패: {}", e)

    scheduler.add_job(
        _leader_review_tick,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=40),
        id="leader_review",
        max_instances=1,
        coalesce=True,
    )
    logger.info(
        "leader review scheduled: mon-fri 15:40 (enabled={}, llm_min_trades={})",
        settings.leader_review_enabled, settings.leader_review_llm_min_trades,
    )

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("leader runner shutting down")
    finally:
        broker.close()


if __name__ == "__main__":
    run_leader()
