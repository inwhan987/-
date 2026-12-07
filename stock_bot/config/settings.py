"""Environment-driven configuration."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 리포지토리 루트의 .env 를 절대 경로로 고정. 작업 디렉토리 바뀌어도 일관되게 읽힘.
_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILES = tuple(
    str(p) for p in (_ROOT / ".env", _ROOT / ".env.overrides") if p.exists()
) or (str(_ROOT / ".env"),)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    kis_app_key: str = Field(default="")
    kis_app_secret: str = Field(default="")
    kis_account_no: str = Field(default="")
    kis_env: Literal["paper", "real"] = Field(default="paper")
    # KIS 초당 호출 유량 한도. 0=환경별 자동(공식: 모의 1건/초, 실전 18건/초).
    # 한도에 걸리기 전에 호출 간격을 띄우는 능동 RateLimiter 가 이 값을 사용한다.
    kis_rate_per_sec: float = Field(default=0.0)
    # 두 봇(stock-bot/leader-bot)이 같은 앱키를 공유하므로, 프로세스 간 유량
    # 조율용 공유 락 파일. 빈값=자동(컨테이너 공유 마운트 /app/data 가 있으면 사용,
    # 없으면 프로세스 내부 게이트만). 두 컨테이너가 같은 호스트 경로를 봐야 한다.
    kis_gate_file: str = Field(default="")

    # ── 시세 조회 전용 실전 키 (2026-12-07, 사용자 결정) ──
    # KIS_QUOTE_ENV=real 이면 시세(quotations·ranking) GET 만 실전 서버로 보낸다.
    # 주문·계좌는 언제나 위 kis_app_key(KIS_ENV=paper 모의)로만 간다. 실전 계좌번호는
    # 어디에도 두지 않으므로(KIS 주문은 CANO 필수) 이 키로는 주문이 원천적으로 불가.
    # 키 두 개는 .env 에만 둔다(.env.overrides 금지). 키가 없으면 경고 후 모의로 폴백.
    kis_data_app_key: str = Field(default="")
    kis_data_app_secret: str = Field(default="")
    kis_quote_env: Literal["paper", "real"] = Field(default="paper")
    # 실전 시세 채널 초당 한도(공식 20). 모든 컨테이너 합산을 공유 게이트 파일로 조율.
    # KIS 공지: 실전 18/s(계좌 단위), 동시 호출은 100~150ms 간격 권장 → 10/s(100ms). 신규 키 3일 3/s 는 채널이 자동 감속.
    kis_quote_rps: float = Field(default=10.0)
    # 실전 채널이 붐빌 때 모의 키 1/s 도 시세 조회에 같이 쓴다(주문은 같은 게이트에서 최대 1초 대기). 웹 파라미터로 즉시 변경.
    kis_paper_quote_share: bool = Field(default=True)
    # 웹소켓 시세 키. 12/07 08:50 실전(신규 키)은 구독 3건만 받고 나머지 MAX SUBSCRIBE OVER → 모의(41건) 기본.
    # 신규 키 제한이 풀린 뒤(12/09~) real 로 바꿔 시험. REST 시세(KIS_QUOTE_ENV)와 별개.
    kis_ws_env: Literal["paper", "real"] = Field(default="paper")
    # 웹소켓 2연결 분할: 주 연결(KIS_WS_ENV)이 앞 41종목, 반대쪽 키 연결이 그 뒤(+주 연결이 거부한 종목)를 맡는다.
    # 종목이 겹치지 않아 합산 41+41=82건. 웹 파라미터로 즉시 on/off.
    kis_ws_dual: bool = Field(default=False)

    discord_webhook_url: str = Field(default="")

    # SYMBOLS(.env.overrides 스크리너 자동갱신) 과 TRADE_SYMBOLS(.env 기본값) 둘 다 허용
    # 우선순위: .env.overrides(SYMBOLS) > .env(TRADE_SYMBOLS)
    trade_symbols: str = Field(
        default="005930",
        validation_alias=AliasChoices("SYMBOLS", "TRADE_SYMBOLS"),
    )
    trade_cash_per_trade: int = Field(default=500_000)
    # ── 스톡봇 공용 슬롯(단타 + 스윙) ─────────────────────────────────────
    # 단타(앙상블)와 스윙은 같은 계좌·같은 매매법이라 보유 슬롯과 1건 금액을 공유한다(대장주는 독립).
    # 슬롯 판정은 position_owner 원장에서 owner∈{stock,swing} 건수로 센다(두 컨테이너가 파일락으로 공유).
    # 1슬롯 금액 = STOCK_BUDGET_KRW / STOCK_MAX_POSITIONS. STOCK_BUDGET_KRW=0 이면 TRADE_CASH_PER_TRADE 로 폴백.
    stock_max_positions: int = Field(default=5)
    stock_budget_krw: float = Field(default=50_000_000)  # = STOCK_CAPITAL_KRW (파라미터 저장 시 동기화)
    trade_stop_loss_pct: float = Field(default=5.0)
    trade_short_ma: int = Field(default=5)
    trade_long_ma: int = Field(default=20)

    # 주문을 실제로 내지 않고 로그만 남김 (실전 전환 전 필수 검증 단계)
    trade_dry_run: bool = Field(default=False)
    # 전략 선택
    trade_strategy: Literal[
        "ma_cross", "rsi", "macd", "bollinger", "ensemble", "news",
        "ema_cross", "momentum",
    ] = Field(default="ma_cross")

    # 앙상블 파라미터
    ensemble_weights: str = Field(default="0.25,0.22,0.20,0.18,0.15")  # vwap,supertrend,rsi,bollinger,daily_context
    ensemble_buy_threshold: float = Field(default=0.4)
    ensemble_sell_threshold: float = Field(default=-0.3)
    ensemble_min_buy_votes: int = Field(default=2)   # 5개 중 2개 동의
    ensemble_min_sell_votes: int = Field(default=2)
    # 1일 이상 보유 포지션 동적 매도 임계값 (당일 진입 제외)
    overnight_sell_threshold: float = Field(default=-0.15)
    overnight_min_sell_votes: int = Field(default=1)

    # VWAP 파라미터 (앙상블 서브전략 1)
    trade_vwap_band: float = Field(default=0.007)               # 매수 이탈 기준 (0.7%)
    trade_vwap_sell_band: float = Field(default=0.0)            # 매도 이탈 기준 (0.0=vwap_band와 동일)
    trade_vwap_st_bull_sell_band: float = Field(default=0.0)    # 슈퍼트렌드 상승추세 시 매도 기준 (0.0=vwap_sell_band와 동일)
    trade_vwap_warmup_bars: int = Field(default=12)             # 5분봉 1시간(12봉) — 동시호가 왜곡 방지

    # Supertrend 파라미터 (앙상블 서브전략 2)
    trade_supertrend_period: int = Field(default=5)
    trade_supertrend_mult: float = Field(default=3.0)

    # EMA 크로스 파라미터 (5분봉 기준 9/21)
    trade_ema_fast: int = Field(default=9)
    trade_ema_slow: int = Field(default=21)

    # RSI 파라미터
    trade_rsi_period: int = Field(default=21)
    trade_rsi_oversold: float = Field(default=30.0)
    trade_rsi_overbought: float = Field(default=72.0)

    # MACD 파라미터 (5분봉 최적: 5/13/4)
    trade_macd_fast: int = Field(default=5)
    trade_macd_slow: int = Field(default=13)
    trade_macd_signal: int = Field(default=4)

    # 앙상블 MACD 6번째 전략 (additive: 기존 가중치 그대로 + MACD 가중치 추가)
    ensemble_macd_enabled: bool = Field(default=False)
    ensemble_macd_weight: float = Field(default=0.225)
    ensemble_macd_fast: int = Field(default=12)
    ensemble_macd_slow: int = Field(default=26)
    ensemble_macd_signal: int = Field(default=9)

    # 앙상블 EMA 추세 방향 7번째 전략 (additive: EMA fast>slow 구간 내내 BUY)
    ensemble_ema_trend_enabled: bool = Field(default=False)
    ensemble_ema_trend_weight: float = Field(default=0.15)
    ensemble_ema_trend_fast: int = Field(default=9)
    ensemble_ema_trend_slow: int = Field(default=21)

    # 모멘텀(ROC) 파라미터
    trade_momentum_period: int = Field(default=10)
    trade_momentum_threshold: float = Field(default=0.0)

    # Bollinger 파라미터
    trade_bb_window: int = Field(default=20)
    trade_bb_k: float = Field(default=2.0)
    trade_bb_consec: int = Field(default=3)  # 꺾임 감지 연속 봉 수 (2 or 3)

    # 거래량 필터 (가짜 돌파 신호 차단 — 점수 가산/감산 모드)
    ensemble_volume_filter_enabled: bool = Field(default=False)
    ensemble_volume_ma_period: int = Field(default=20)
    ensemble_volume_high_ratio: float = Field(default=1.2)
    ensemble_volume_low_ratio: float = Field(default=0.7)
    ensemble_volume_score_boost: float = Field(default=0.10)
    ensemble_volume_score_penalty: float = Field(default=0.05)

    # 신규 진입 시간대 차단 (장초반 변동성 회피)
    # HH:MM 형식. 이 시간대 동안 BUY는 무조건 차단,
    # SELL은 수익률 ≥ entry_block_min_profit_to_sell_pct 일 때만 통과 (잡신호 회피).
    # 단, kind="stop_loss" SELL 은 항상 통과 (큰 손실 컷)
    entry_block_enabled: bool = Field(default=False)
    entry_block_start: str = Field(default="09:00")
    entry_block_end: str = Field(default="09:40")
    entry_block_min_profit_to_sell_pct: float = Field(default=3.0)
    # 강제매도 분할 비율 (0.5 = 50% 매도 후 잔량 유지, 1.0 = 전량 매도)
    entry_block_force_sell_fraction: float = Field(default=0.5)

    # 장마감 전 신규매수 차단 (예: 15:00~15:30 마감 30분 전부터 BUY 차단)
    # SELL/stop_loss 는 모두 통과.
    close_block_enabled: bool = Field(default=False)
    close_block_start: str = Field(default="15:00")

    # 분할 익절 (take-profit partial sell)
    # 보유 포지션 수익률이 take_profit_pct 이상이 되면 take_profit_fraction 만큼 부분 매도.
    # 하루 1회만 발동 (재진입 후 다시 발동 가능).
    take_profit_enabled: bool = Field(default=False)
    take_profit_pct: float = Field(default=5.0)       # 익절 발동 수익률 (%)
    take_profit_fraction: float = Field(default=0.30) # 매도 비율 (0.30 = 30%)

    # 포지션 사이징
    position_sizing: Literal["fixed", "fraction", "atr"] = Field(default="fixed")
    position_fraction: float = Field(default=0.4)   # 40% of account
    risk_per_trade_pct: float = Field(default=1.0)  # ATR 모드: 한 번에 계좌 1% 리스크
    atr_period: int = Field(default=14)
    atr_stop_multiplier: float = Field(default=2.0)
    atr_stop_max_pct: float = Field(default=5.0)   # ATR 손절 상한 캡 (%)
    # ATR 동적 손절 단독 활성화 (포지션 사이징 모드와 무관)
    atr_stop_loss_enabled: bool = Field(default=False)
    # 하드 손절: 앙상블 신호와 무관하게 진입가 대비 -N%면 무조건 강제 청산 (백테스트 engine.py의 hard_stop 로직을 실거래에도 적용)
    engine_hard_stop_enabled: bool = Field(default=True)
    engine_hard_stop_pct: float = Field(default=0.0)  # 0=미설정 → trade_stop_loss_pct 로 대체 (백테스트 hard_stop_pct=None 폴백과 동일)
    # 일일 최대 손실: 당일 스톡봇 격리 평가금액(runner._stock_bot_equity, 리더봇 손익 제외)이
    # 장 시작 대비 -N% 도달 시 당일 신규 매수 전면 차단(SELL은 통과). 0=비활성.
    daily_max_loss_pct: float = Field(default=0.0)
    max_position_pct: float = Field(default=30.0)   # 한 종목 최대 계좌 대비 %
    # 계좌 총액 (ATR/fraction 모드에서 쓰임). 0 이면 브로커 잔고에서 조회 시도.
    account_size_krw: float = Field(default=0.0)

    # 웹 대시보드
    web_host: str = Field(default="0.0.0.0")
    web_port: int = Field(default=8000)

    # ── 실시간 러너: 아래 두 값은 의미가 다르니 혼동 주의 ──
    # (1) 러너 틱 실행 주기 = 몇 분마다 _tick() 을 도는가 (스케줄 간격)
    live_interval_minutes: int = Field(default=15)
    # 캔들 소스: "daily" | "minute"
    live_candle: Literal["daily", "minute"] = Field(default="daily")
    # (2) 캔들 N분봉 간격 = minute 모드에서 몇 분봉을 쓰는가 (1/3/5/10/15/30/60)
    #     ※ live_interval_minutes(틱 주기) 와 다른 값! env: LIVE_CANDLE_MINUTES
    live_candle_minutes: int = Field(default=5)

    # Prometheus metrics 서버 포트 (0 이면 비활성)
    metrics_port: int = Field(default=0)

    # 뉴스 크롤링
    news_enabled: bool = Field(default=False)
    news_crawl_interval_minutes: int = Field(default=60)
    news_pages_per_symbol: int = Field(default=1)
    news_lookback_hours: int = Field(default=24)
    news_min_articles: int = Field(default=3)
    news_buy_threshold: float = Field(default=0.3)
    news_sell_threshold: float = Field(default=-0.3)
    news_prefer_llm: bool = Field(default=False)  # ANTHROPIC_API_KEY 있어야 동작
    news_relevance_filter: bool = Field(default=True)  # 제목에 종목명/코드 없는 기사 제외
    # 네이버 개발자 뉴스검색 API (백필용)
    naver_client_id: str = Field(default="")
    naver_client_secret: str = Field(default="")
    # 뉴스는 투표가 아닌 modulator (weighted_score 에 가산 + critical 게이트)
    ensemble_use_news: bool = Field(default=True)
    ensemble_news_weight: float = Field(default=0.3)
    # 뉴스 veto 임계값: 이 이하면 기술적 BUY 신호 거부. 기본 -0.4
    ensemble_news_veto_threshold: float = Field(default=-0.4)
    # 강한 부정 기사 비율 (sentiment_score <= veto_threshold 인 기사 비율) ≥ 이 값이면 매수 veto
    ensemble_news_strong_neg_ratio: float = Field(default=0.10)

    # 추가매수 파라미터 (포지션 보유 중 강한 신호 시 소량 추가)
    add_buy_enabled: bool = Field(default=True)
    add_buy_threshold: float = Field(default=0.60)       # 신규매수(0.40)보다 높게
    add_buy_min_votes: int = Field(default=3)            # 신규매수(2)보다 엄격
    add_buy_max_count: int = Field(default=1)            # 하루 최대 추가매수 횟수
    add_buy_fraction: float = Field(default=0.2)         # 계좌 20% (기본 40%의 절반)
    add_buy_max_position_pct: float = Field(default=0.70) # 계좌 70% 이상이면 추가매수 거부
    add_buy_require_trend_agree: bool = Field(default=True)  # ST 하락추세면 추가매수 차단
    add_buy_inherit_initial_stop: bool = Field(default=True) # 추가매수 시 초기 stop_pct 유지

    # 손절 후 재진입 쿨다운 (분 단위, 0이면 비활성)
    post_stoploss_cooldown_min: int = Field(default=30)

    # HTF 하락추세 매수 차단 (ADX 기반)
    htf_block_enabled: bool = Field(default=False)
    htf_block_tf_minutes: int = Field(default=30)       # 리샘플링 타임프레임 (분)
    htf_block_adx_period: int = Field(default=14)       # ADX 계산 기간
    htf_block_adx_threshold: float = Field(default=30.0) # ADX > 임계값 AND -DI > +DI 시 차단
    htf_ma_override_enabled: bool = Field(default=True)  # MA 근접 시 차단 해제
    htf_ma_override_span: int = Field(default=120)     # 5분봉 EMA 기간 (fallback 자동)
    htf_ma_override_pct: float = Field(default=1.5)    # MA 근접 임계값 (%)

    # 베어장 신규 미진입 게이트 (일봉 지수 레짐)
    # 종목 시장지수(.KS→코스피, .KQ→코스닥) 일봉이 N일MA아래 & M일모멘텀− 면 신규 BUY 차단.
    # 매도/손절/익절은 정상 동작. MA·모멘텀 기간은 파라미터(기본 20MA·10일).
    regime_block_enabled: bool = Field(default=True)
    regime_ma_period: int = Field(default=20)   # 지수 레짐 이동평균 기간(일). naver_index 기본값과 일치
    regime_mom_days: int = Field(default=10)    # 지수 레짐 모멘텀 룩백(일)

    # 종목 일봉 게이트 (개별 종목 하락추세 시 신규 미진입)
    # 그 종목 *자신*의 일봉이 50MA아래 AND 50MA가 N일새 기울기% 이상 하락 시 신규 BUY 차단.
    # 지수 레짐(시장 전체)과 별개 — "시장은 멀쩡한데 이 종목만 가파르게 빠짐"을 잡는다.
    # 매도/손절/익절은 정상 동작. 일봉은 당일 1회 캐시(KIS 유량 보호).
    stock_daily_gate_enabled: bool = Field(default=False)
    stock_daily_gate_ma: int = Field(default=50)          # 일봉 MA 기간
    stock_daily_gate_slope_days: int = Field(default=5)   # 기울기 룩백(일)
    stock_daily_gate_slope_pct: float = Field(default=1.0) # MA가 룩백새 이만큼(%) 이상 하락 시 차단

    # DailyContext (5번째 앙상블 전략: 1일 이상 보유 포지션 차익실현) 파라미터
    daily_context_profit_gate_pct: float = Field(default=1.5)   # 게이트: 수익 최소 %
    daily_context_avwap_pct: float = Field(default=1.5)         # 플로팅: 세션VWAP 대비 %
    daily_context_pdh_pct: float = Field(default=1.0)           # 플로팅: 전일고가 대비 %
    daily_context_pdc_pct: float = Field(default=1.5)           # 플로팅: 전일종가 대비 %
    daily_context_trend_bonus: float = Field(default=0.5)       # ST 상승 시 PCT 가산값

    # 매도 타이밍: true = 다음 봉 시가 지연 체결 (default), false = 즉시 시장가
    # 백테스트와 라이브 동일 적용. 손절/긴급매도는 무조건 즉시.
    sell_on_next_open: bool = Field(default=True)

    # 스톡봇 매매 킬스위치: false면 틱/신호판정/차트/로그는 그대로, 신규 매수 진입만 생략.
    # 기존 보유 종목 매도(익절/손절/청산)는 영향 없음. leader_trade_enabled와 별개.
    stock_trade_enabled: bool = Field(default=True)

    # ── 스윙봇 (stock_bot.swing) ─────────────────────────────────────────
    # 별도 .env.swing 없음 — 스톡봇·대장주와 같은 .env + .env.overrides 를 쓴다.
    # 실행 모드도 전역과 동기: TRADE_DRY_RUN=true → dryrun, 아니면 KIS_ENV(paper→모의, real→실전).
    # 시크릿 아님. 전략 조건·점수 산식은 bt_swing 이 갖고 여기엔 운영 파라미터만.
    swing_trade_enabled: bool = Field(default=True)       # false = 신규매수만 차단 (청산·손절·익절 계속)
    swing_strategies: str = Field(default="ALL")          # ALL 또는 FLOW_FORGN,NEWHIGH,... (콤마)
    swing_use_trend_filter: bool = Field(default=False)
    swing_data_kis_env: Literal["paper", "real"] = Field(default="paper")   # 일봉·수급 수집 계정 (real 은 .env 의 KIS_DATA_* 키)
    swing_watch_new: int = Field(default=30)              # 신규 감시 종목 수 (WS 한도 41 에 여유)
    swing_watch_hold: int = Field(default=10)             # 보유 감시 (공용 슬롯 10 = 30+10 ≤ WS 41)
    swing_watch_mode: Literal["even", "top"] = Field(default="even")
    swing_watch_pool: int = Field(default=50)             # 감시 후보 풀 = 종합점수 상위 N (0=전부). 풀 밖은 축 하한 탈락 자리를 채우지 않음
    swing_axis_min_each: float = Field(default=20.0)      # 축 하한 — 값이 있는 축 중 하나라도 이 점수 미만이면 감시 제외 (빈 축 무시, 0=끔)
    swing_pscore_min_n: int = Field(default=30)           # 전략 그날 신호 수가 이보다 적으면 최근 스캔일 점수를 합쳐 백분위 기준선 보강
    swing_pscore_pool_days: int = Field(default=20)       # 보강에 쓰는 최근 스캔일 수 (0=보강 끔)
    swing_bar_sec: int = Field(default=180)               # 판정 봉
    swing_bar_store_sec: int = Field(default=60)          # 저장 봉
    swing_regime_enabled: bool = Field(default=True)
    swing_regime_index: str = Field(default="0001")       # KIS 업종코드 (코스피 0001, 코스닥 1001)
    swing_regime_ma: int = Field(default=200)
    swing_bear_strategies: str = Field(default="")         # 지수<MA 일 때 쓸 전략(예 TREND,MEANREV). 비면 below_mult 로 차단
    swing_regime_below_mult: float = Field(default=0.0)   # 지수<MA 일 때 신규 사이즈 배수 (0=전면 중단)
    swing_entry_from: str = Field(default="09:30")        # 신규매수 시작 HH:MM (HHMMSS·HHMM 도 허용, 내부 HHMMSS 로 정규화)
    swing_entry_until: str = Field(default="15:15")       # 신규매수 마감 HH:MM
    swing_entry_min_value_eok: float = Field(default=30.0)
    swing_entry_min_cap_eok: float = Field(default=5000.0)   # 2026-09-23: 1000→5000 (백테스트 전 전략 공통 최대 레버)
    swing_entry_min_price: float = Field(default=1000.0)
    swing_entry_max_atr_pct: float = Field(default=0.15)
    swing_max_order_share: float = Field(default=0.01)
    swing_max_new_per_day: int = Field(default=3)         # 우선 3 / 일반 최대 1 (normal_max_ratio 0.5)
    swing_entry_min_score: float = Field(default=60.0)  # 종합점수(셋업+축) 이 값 미만이면 트리거 나도 보류(점수보류)
    # 전략별 원점수 하한 "NAME:컷,..." — 종합점수(swing_entry_min_score)와 다른 축. 빈 값이면 전역만 적용
    # 2026-09-30: 나머지 7전략에도 원점수 60 명시 — 그전엔 "전역 60"이 종합점수에만 걸려 원점수 하한이 없었다
    swing_entry_min_raw_by_strategy: str = Field(default="PULLBACK:80,FLOW_FORGN:70,GAPGO:80,VALUE_MOM:70,VALUE_PURE:70,NEWHIGH:60,MOMENTUM:60,FLOW_PULLBACK:60,FLOW_INST:60,FLOW_BOTH:60,MEANREV:60,BREAKOUT:60")
    swing_entry_batch_sec: int = Field(default=20)      # 같은 봉 트리거를 이 초 동안 모아 종합점수 높은 순으로 진입
    swing_priority_score: float = Field(default=80.0)   # 종합점수 이 값 이상 = 우선 등급(트리거 즉시 진입). 미만~entry_min_score = 일반 등급
    swing_priority_fallback_rank: int = Field(default=10)  # 감시 리스트에 우선 등급이 하나도 없으면 감시 순위 1~N 을 우선 등급으로
    swing_normal_confirm_bars: int = Field(default=1)   # 일반 등급은 트리거 후 이 수만큼 다음 봉에서도 조건 유지돼야 진입 (0=즉시)
    swing_normal_max_ratio: float = Field(default=0.5)  # 일반 등급 하루 신규 한도 = 하루 신규 상한 × 비율(내림, 최소 1). 우선 등급은 상한 전체
    swing_fill_block_sec: float = Field(default=20.0)   # 시장가 체결 확정 대기 예산(초) — 대장주 LEADER_ENTRY_BLOCK_SEC 와 같은 역할
    swing_stop_pct: float = Field(default=0.20)
    swing_tp_pct: float = Field(default=0.12)
    swing_trail_after: float = Field(default=0.08)
    swing_trail_pct: float = Field(default=0.05)
    swing_time_stop_days: int = Field(default=20)
    swing_exit_trend_break: bool = Field(default=False)   # 15:20 종가 < 20일선 청산
    # 전략별 청산 규칙 — `전략:키=값,...;전략:...` (키 stop tp trail_after trail time ma). 안 쓴 키는 공통값.
    # tp=0 익절 없음, trail=0 트레일링 없음, ma=n 15:20 종가<n일선 청산. 미지정 전략은 공통 규칙.
    # 값(2026-09-19, 백테스트 9,095건 전략별 그리드, train 23-01~24-06 / test 24-07~25-08 양쪽에서 공통 규칙보다
    # 나은 조합만 채택). VALUE_PURE 는 백테스트 표본 0 → 공통 규칙. 실거래 MFE/MAE(positions.mfe_pct/mae_pct) 쌓이면 재조정.
    swing_exit_by_strategy: str = Field(default=(
        "NEWHIGH:stop=0.07,tp=0,trail=0,ma=20;MOMENTUM:tp=0,trail=0,ma=5;"
        "BREAKOUT:tp=0,trail=0,ma=10;GAPGO:tp=0.08,trail=0,time=10;VALUE_MOM:stop=0.10,tp=0.08,trail=0,ma=5;"
        "PULLBACK:stop=0.15,tp=0,trail=0;FLOW_PULLBACK:tp=0.08,trail=0;MEANREV:tp=0.08,trail=0;"
        "FLOW_FORGN:tp=0.15,trail=0;FLOW_INST:tp=0.08,trail=0,time=10;FLOW_BOTH:tp=0,trail=0"))
    swing_collect_program: bool = Field(default=True)     # 야간 프로그램매매 수집
    swing_dart_enabled: bool = Field(default=False)       # 주간 DART 배치 on/off (기록용)
    swing_dart_budget_sec: int = Field(default=600)
    swing_db_path: str = Field(default="data/swing.db")

    # ── 대장주 눌림목 전략 (leader_trader) ──────────────────────────────
    # 9:30(재시도 시 그 시각) 선별 대장주 바스켓을 3분봉 감시, 스윙저점 확정 시
    # 하루 1종목 진입. 손절 = 스윙저점×(1-buf), 익절 +tp%, 14:55 마감청산.
    # 기존 앙상블 전략과 자본 분리: leader_budget_krw 고정 예산만 사용.
    leader_trade_enabled: bool = Field(default=False)
    leader_budget_krw: float = Field(default=1_000_000)   # 대장주 총 예산(원). leader_slot_budget_krw 미설정(0) 시 슬롯 수로 나눠 1건당 예산 산정.
    leader_max_positions: int = Field(default=1)          # 하루 동시진입 가능 종목 수(=슬롯). 1(기본)=기존 "하루 1종목 1회". >1: 보유 종목은 그대로 두고 남은 슬롯으로 다른 섹터 진입 계속.
    leader_slot_budget_krw: float = Field(default=0)      # 1회 진입 시 투입금액(원) 직접 지정. 0(기본)=미설정 → leader_budget_krw/leader_max_positions 로 자동 산정(기존 방식과 동일). >0 이면 이 값을 그대로 슬롯예산으로 사용(슬롯 수와 무관, 총예산 상한 체크 없음).
    leader_interval_min: int = Field(default=3)           # 감시 봉 간격 (분)
    leader_w: int = Field(default=2)                      # 스윙저점 좌우 확인 봉수
    leader_stop_buf_pct: float = Field(default=1.5)       # 손절 = 스윙저점 -N%
    leader_tp_pct: float = Field(default=4.0)             # 익절 +N% (leader_exit_mode=fixed 일 때 사용)
    # ── 진입 체결 방식: 호가 스윕 지정가 ───────────────────────────────
    # 시장가(ORD_DVSN 01)는 최우선 매도호가 잔량만큼만 체결되고 나머지는 취소된다.
    # 2026-08-27 HD현대일렉트릭 62주 주문이 1호가 잔량 31주에 막혀 절반만 체결 →
    # 상태(62)와 실제 보유(31)가 어긋나 청산이 유령 잔량을 팔려다 무한 거부됐다.
    # true(기본): 주문 직전 호가창을 읽어 요청 수량이 전부 채워지는 호가까지
    # 긁는 지정가로 보낸다(매수 지정가는 그 아래 호가부터 순서대로 체결되므로
    # 실제 평균단가는 계산한 상한가 이하). 호가 조회 실패 시 시장가로 폴백.
    # 2026-08-28 폐기: 호가 스윕 지정가(leader_sweep_*) 대신 시장가 + 부족분
    # 재주문으로 되돌렸다. 지정가는 미체결 잔량이 호가창에 남아 '확정 조회 →
    # 취소' 사이에 체결이 더 붙고, 그 차이가 감시 없는 유령 잔량이 된다
    # (003350: 30주로 확정했는데 실제 61주 체결 → 31주 방치).
    # 시장가는 잔량이 즉시 자동취소돼 체결수량이 조회 시점과 무관하게 확정된다.
    # 1호가 잔량에 막혀 모자라면 부족분만 이 횟수까지 다시 시장가로 친다.
    # 목표를 100% 채우면 즉시 중단, 끝까지 미달이면 채워진 만큼 진입한다.
    leader_entry_market_retry: int = Field(default=3)
    # ── 진입 체결 대기 중 상태락 양보 (기본 off) ─────────────────────
    # 진입 체결 대기는 tick 의 상태락을 쥔 채 흐른다. 그 시간만큼
    # check_exit_fast(보유 포지션 손절/익절 5초 체크)가 통째로 건너뛰어지므로
    # 대기 예산을 5초 위로 올릴 수 없었다(leader_trader 상단 주석 참조).
    # true 로 켜면 대기 구간에서만 상태락을 놓아 손절 체크가 계속 돌고,
    # 그 대신 다음 정식 틱이 진입이 끝날 때까지 밀린다(틱 게이트).
    # 실전 시장가는 즉시 체결돼 5초로 충분하므로 기본은 off. 모의투자처럼
    # 체결이 느린 환경에서 체결률을 끌어올려야 할 때만 켠다.
    leader_entry_yield_lock: bool = Field(default=False)
    # 위 스위치가 켜졌을 때만 적용되는 진입 대기 총예산(초).
    # off 면 무시되고 5초 고정 — 켜지 않은 채 이 값만 올려도 동작이 바뀌지 않는다.
    leader_entry_block_sec: float = Field(default=5.0)
    # 청산(매도) 체결 대기 총예산(초). 위 스위치가 켜졌을 때만 적용된다.
    # 시장가 미체결 잔량은 최우선 상대호가의 지정가로 전환돼 살아있으므로,
    # 5초 만에 취소하면 몇 초 뒤 체결됐을 물량까지 같이 날린다
    # (2026-09-07 067310 손절: 269주 주문이 0주 → 51주로 두 번 잘림).
    leader_sell_block_sec: float = Field(default=10.0)
    # ── 청산 방식 선택(display 아님, 실제 청산 로직) ──────────────────────
    # fixed(기본): leader_tp_pct 도달 즉시 전량 익절(기존 방식).
    # trail: leader_trail_activate_pct 도달해도 즉시 팔지 않고 "발동" 상태로 전환,
    #        이후 고점(peak) 대비 leader_trail_gap_pct% 밀리면 그때 전량 청산
    #        (stop 은 고점 추종으로만 올라가고 절대 내려가지 않음).
    # split: 2단계 분할익절. leader_split_tp1_pct 도달 시 물량의
    #        leader_split_tp1_ratio% 를 먼저 익절하고, 손절선을 그 가격으로
    #        올려 잔량 확정수익을 잠근다(본전확보). 이후 leader_split_tp2_pct
    #        도달 시 잔량 전량 청산, 그 전에 손절선(=1차 목표가) 밀리면 잔량도
    #        그 가격에서 청산.
    leader_exit_mode: str = Field(default="fixed")
    leader_trail_activate_pct: float = Field(default=4.0)  # [trail] 발동 수익률 %(기본 leader_tp_pct와 동일)
    leader_trail_gap_pct: float = Field(default=1.5)       # [trail] 발동 후 고점 대비 추종 갭 %
    leader_split_tp1_pct: float = Field(default=2.0)       # [split] 1차 익절 수익률 %
    leader_split_tp1_ratio: float = Field(default=50.0)    # [split] 1차 익절 물량 비율 %(반올림)
    leader_split_tp2_pct: float = Field(default=4.0)       # [split] 2차(잔량) 익절 수익률 %
    leader_entry_mode: str = Field(default="or_mode")     # 진입 방식(2026-08-10 default OR로 전환): or_mode=VWAP 먼저 시도→신호 있으면 vwap 사용, 없으면 스윙저점(눌림목)+RECLAIM 폴백 · vwap_touch=VWAP 단독(폴백 없음). 구값 'pullback' = or_mode 별칭(하위호환). OR 모드에서만 w·max_pull·phwin·fib·anchor·reclaim·volfilter 유효. tp·bar_range·close_time 동일.
    leader_vwap_tol: float = Field(default=0.3)            # vwap_touch 전용: VWAP 터치 허용오차 %. 이번봉 저가 ≤ VWAP×(1+tol%) 이면 '터치' 인정. 백테 최적 0.3(=0.3%). pullback 모드에선 무시. (기본 0.3)
    leader_vwap_pre_body_max_pct: float = Field(default=6.0)  # vwap_touch 한방급등컷: 선별 전(09:00~선별시각) 5분봉 중 몸통(종가/시가-1)이 N% 이상인 봉이 있으면 그 종목은 그날 VWAP 진입 안 함 (0=끔). 2026-10-03 검증(후보 187·34일): 한 번에 쭉 오른 종목은 VWAP 눌림을 기다리면 꺼지는 구간을 산다 — 몸통 <4% −0.33 / 4~6 −0.57 / ≥6 −0.91, 제외 시 전체 −0.52→−0.40, 두 반기 모두 개선.
    leader_vwap_max_pull_pct: float = Field(default=2.0)   # vwap_touch 전용 붕괴컷: 확정봉 종가가 당일 전고점 대비 -N% 보다 깊게 밀린 상태면 진입 차단 (0=끔). 2026-08-18 스윕(5종목×7거래일, 동시1종목 제약): 컷없음 16건 승률37.5%/누적-5.4% → -2% 13건 61.5%/+6.6%. 깊은 눌림은 눌림목이 아니라 추세붕괴라 반등 확률이 역전됨. or_mode 의 VWAP 분기에도 동일 적용(컷에 걸리면 스윙저점 폴백으로 넘어감).
    leader_vwap_min_slope_pct: float = Field(default=0.0)   # vwap_touch 전용 기울기컷: 최근 5확정봉(3분봉=15분) VWAP 상승률이 +N% 미만이면 진입 차단 (0=끔, 기본). VWAP 은 9시부터의 누적 거래량가중 평균이라 관성이 커서, 이게 올랐다는 건 신규 물량이 당일 평균가 위에서 체결됐다는 뜻(실매집). 2026-08-18 스윕: ≥+0.2% 승률 72.7%(n=11)·붕괴컷과 조합 시 85.7%(n=7) — 표본이 얇아 채택 보류, 기본 0 으로 두고 vwap_probe 로그만 적재해 사후 검증한다.
    leader_max_pull_pct: float = Field(default=5.0)       # 전고점 대비 최대 눌림 %(=붕괴컷 floor, 06-22 스윕: 7→5 얕은눌림만)
    leader_phwin_min: int = Field(default=0)              # ① 전고점 윈도우: 0=9:00~기준시각(현행) · >0=(기준시각−N분)~기준시각 롤링. 롤링은 늦은 첫선별·섹터전환의 시간종속(stale 전고점) 완화 — 기준시각이 전환 시 전환시각으로 갱신돼 항상 '직전 N분'을 봄. (기본 0=끔)
    leader_fib_pct: float = Field(default=0.0)            # ⛔기각·미사용(백테스트: 고정%가 이김, 노이즈)·웹숨김. 필드는 코드가 읽어 유지. 피보 되돌림 floor(0=끔·고정%유지). >0 이면 leader_max_pull_pct 대체
    leader_anchor: str = Field(default="off")             # 동적 앵커: off/ema/vwap/both — 스윙저점이 앵커 위에서 형성돼야 유효(섹터전환 대비 시간종속 없는 기준). both=EMA·VWAP 컨플루언스(둘 중 높은 쪽)
    leader_anchor_ema: int = Field(default=20)            # ema 앵커 기간(봉수)
    leader_anchor_tol: float = Field(default=0.0)         # 앵커 허용오차 %: 스윙저점 < 앵커×(1-tol/100) 이면 컷
    leader_volfilter: float = Field(default=0.0)          # ⛔기각·미사용(백테스트: off 최선)·웹숨김. 필드는 코드가 읽어 유지. 경량 거래량 필터: 스윙저점봉 거래량 ≤ 배수×아침임펄스 평균거래량 이어야 유효 (0=끔)
    leader_fib_dynamic: bool = Field(default=False)       # ⛔기각·미사용(백테스트: 강도로 승패 못 가름)·웹숨김. 필드는 코드가 읽어 유지. 동적 피보(관측용): 아침 임펄스다리 상승강도로 되돌림 깊이 자동결정(강도<10%→고정pull, 10~15%→0.382, ≥15%→0.5) + 깊게푼 밴드에 EMA 가드. 켜면 leader_fib_pct 무시. (4일표본 백테스트로 강도는 승패 못 갈랐음 — 검증된 엣지 아님, 관전 관찰용)
    leader_reclaim: bool = Field(default=True)            # 회복확인: 확정봉 종가 > 직전봉 고가일 때만 진입
    leader_band_ratio: float = Field(default=0.6)         # 60%룰 통일: 종목 basket·섹터 시딩·섹터 재정렬 모두 1등 stock_score/sector_score 대비 N 이상만 편입
    leader_bar_range_pct: float = Field(default=1.5)      # 장대양봉컷: 진입 확정봉 (고-저)/저 > N% 면 진입 차단 (0=비활성)
    leader_daily_trend_gate: bool = Field(default=False)  # 일봉추세 선별 게이트(2026-08-15 기능 활성화, 기본 False=끔). 켜면 섹터별 1등 후보의 일봉추세가 down(정배열 붕괴+MA60 하회)이면 건너뛰고 그 다음 순위 후보를 대장주로 채택(leader_finder.py). 상관 검증 전까지는 비활성 유지 권장.
    leader_close_time: str = Field(default="14:55")       # 강제 마감청산 시각
    # ── 대장주 선별 기준 (leader_finder 게이트 임계값 · 기본값=현행 하드코딩값) ──
    # leader_runner 가 leader_finder subprocess 에 CLI 인자로 주입한다. 선별 알고리즘
    # (4게이트·핫섹터·테마병합·정렬)은 그대로이고 임계값만 조절한다. 기본값은 현재
    # 운영값과 100% 동일 → 값을 안 바꾸면 동작 불변. 값을 바꾸면 선별 결과가 달라지는
    # 전략 변경이므로 백테스트 후 조정 권장.
    leader_sel_top: int = Field(default=100)              # 거래대금 상위 N(코스피·코스닥 각) → 통합 상위 2N
    leader_sel_rise_min: float = Field(default=5.0)       # 자격① 등락률 하한 %
    leader_sel_hot_min: int = Field(default=3)            # 자격 종목 N개↑ 섹터만 핫섹터로 인정
    leader_sel_vol_mult: float = Field(default=2.0)       # 자격④ 거래대금 평소(5일평균·세션보정)대비 배수 하한
    leader_sel_min_value_eok: float = Field(default=500.0)   # 자격② 거래대금 앵커값(억원). anchor_hhmm 시각에서의 목표 하한. pick_frac(t)/pick_frac(anchor)로 시간비례 스케일, intraday_flow 배수 적용, 마지막에 [floor, cap] 클립.
    leader_sel_min_value_anchor_hhmm: str = Field(default="11:00")    # 시간비례 앵커 시각(HH:MM). pick_frac(anchor)=0.5(=11:00) → 09:30=125억, 11:00=500억, 13:00=1000억 (mult 1.0 기준)
    leader_sel_max_value_eok: float = Field(default=800.0)   # 최종 하한 cap(억원). 오후 폭주 방지. mult·시간비례 적용 후 이 값을 넘지 않음.
    leader_sel_min_value_floor_eok: float = Field(default=150.0)     # 최종 하한 floor(억원). 09:30 저조장 극단 방어. mult·시간비례 적용 후 이 값 아래로 안 내려감.
    leader_sel_dyn_value_pct: float = Field(default=0.0)     # (deprecated) §2 유니버스합 비율. 0=미적용(권장), >0이면 intraday_flow 무시하고 이 방식 우선.
    # ── intraday_flow: 시각비례 자동 배수 ──────────────────────────────
    # 오늘 이 시각까지 top-N 거래대금 합 / 과거 같은 시각 baseline. 활황이면 배수>1로
    # min_value 상향, 조용하면 배수<1로 완화. clamp로 극단값 방어.
    # 정밀모드(캐시 ≥3일)와 폴백모드(하루완결 5d avg × frac) 자동 전환.
    leader_mf_clamp_low:    float = Field(default=0.5)       # 배수 하한 (조용한 날 방어)
    leader_mf_clamp_high:   float = Field(default=1.5)       # 배수 상한 (활황기 방어) — 2026-08-11 2.0→1.5 (스케일 매칭 후에도 활황 상한 완화)
    leader_sel_sector_top3: bool = Field(default=True)       # §4-1 섹터강도: 상위 3종목만으로 강도·균등도 계산(꼬리 제외+쏠림 페널티). 기본 ON.
    leader_sel_min_cap_eok: float = Field(default=1000.0)    # 자격③ 시가총액 최소(억원, 0이면 통과)
    leader_sel_max_change: float = Field(default=25.0)    # 과열컷: 등락률 상한 %(초과 종목은 대장주 후보 제외)
    # ── 회전율: 게이트 폐지(2026-08-11), 값은 섹터/종목강도 스코어링에만 사용 ──
    # 분모: 유통주식수(KIS lstn_stcn, Naver 는 market_cap/price 역산). cap 은 pctile 왜곡 방지.
    leader_sel_turnover_cap_pct:    float = Field(default=200.0) # pctile 입력값 캡(%), 0=무제한
    # ── 섹터 전환(관전 실험, 기본 off) ────────────────────────────────
    # 선별 로직(leader_finder 점수화)은 그대로. 장중 재선별(--reval)을 주기적으로
    # 돌려 '다른 섹터가 확실히 더 강해졌으면' 감시/매매 섹터를 갈아탄다.
    leader_switch_enabled: bool = Field(default=True)      # 섹터 전환 마스터 토글 (2026-08-08 기본 ON으로 승격)
    leader_switch_interval_min: int = Field(default=30)    # 재선별·전환 판정 주기(분)
    leader_switch_until: str = Field(default="13:00")      # 이 시각 이후엔 전환 중지
    leader_switch_watch_sectors: int = Field(default=3)    # 감시할 상위 섹터 수(각 1등, 차트+전환후보)
    leader_switch_hysteresis: int = Field(default=2)       # 새 섹터가 현 섹터보다 상승종목수 ≥N 앞설 때만 전환(근소차 무시)
    leader_switch_move_max_pct: float = Field(default=1.0) # 현 섹터 대장이 직전 판정 대비 >N% 오르면(작동중) 전환 보류
    leader_sector_switch_threshold: float = Field(default=0.10)  # 점수 기반 전환: 신섹터 점수 > 현섹터 × (1+N) 이어야 전환(기본 10%)
    leader_max_sectors: int = Field(default=3)             # 동시 감시 최대 섹터 수(섹터당 최대 3종목 = 최대 9종목)
    # ── 섹터 슬롯·60%룰 통일 (요구사항 §4·§5) ─────────────────────
    # 다중 섹터 슬롯·60%룰 항상 활성. 종목 basket·섹터 시딩·섹터 재정렬 모두 leader_band_ratio 사용.
    # 종목 점수 가중치: log거래대금·상승률·회전율·급증배율 (합=1.0 권장)
    # 2026-08-11: 수급(lead_st_w_flow) 제거 — KIS 개별종목 실시간 수급 미제공.
    # 예전 NF (수급실패시) 가중치가 이제 default. 예전 lead_st_nf_* 는 삭제.
    lead_st_w_value:    float = Field(default=0.40)
    # lead_st_w_flow:   deprecated (2026-08-11) — 수급 제거로 삭제됨
    lead_st_w_updn:     float = Field(default=0.40)
    lead_st_w_turnover: float = Field(default=0.11)
    lead_st_w_surge:    float = Field(default=0.09)
    # 섹터 점수 가중치: 강도(intensity)·균등도(breadth) — 합=1.0 권장
    # sector_score = mean(종목스코어) × (intensity + breadth × mean/max)
    lead_sc_w_intensity: float = Field(default=0.65)
    lead_sc_w_breadth:   float = Field(default=0.35)
    # ── 100점 표시 환산 (display-only) ────────────────────────────
    # raw stock_score/sector_score 는 선별·밴드룰·정렬에 계속 그대로 쓰인다.
    # 이 값들은 화면·로그 표시용 100점 환산(score/CEIL×100, clamp)의 CEIL 기준일 뿐,
    # 어떤 비교·필터 로직에도 관여하지 않는다.
    lead_score_disp_stock_ceil:  float = Field(default=0.65)
    lead_score_disp_sector_ceil: float = Field(default=0.45)
    lead_score_disp_max:         float = Field(default=100.0)
    # 스크리너 min_pos_ratio 하락장 완화값 (기본 0.3 — 상승장: 0.5 고정)
    screener_sector_pos_ratio_down: float = Field(default=0.3)
    # own-symbol 우선권: ON 이면 대장주봇이 스톡봇 종목(symbols)도 매매 가능.
    # 단 종목 점유락(position_owner)으로 상호배제 — 스톡봇이 비운 종목만 대장주가 잡고,
    # 대장주가 잡은 동안 스톡봇은 그 종목 매수·매도·판단 전부 정지. OFF=기존 완전분리.
    leader_own_symbol_priority: bool = Field(default=False)

    # LLM 호출 백엔드: "api"(Anthropic SDK, 기본) | "claude_code"(파이 구독 CLI, 사용료 0).
    # 리뷰봇·장전검수·뉴스감성이 이 값을 읽어 백엔드를 고른다. 파라미터탭에서 저장 시
    # 핫리로드로 다음 호출부터 즉시 반영(재시작 불필요). 문제 시 api 로 되돌리면 롤백.
    llm_backend: str = Field(default="api")

    # LLM 모델 선택 (claude_code 백엔드에서 각 기능이 쓸 Claude 모델 별칭).
    # haiku|sonnet|opus(=계열 최신, llm_cli.LATEST) 또는 전체 ID(claude-opus-5-5 등 버전 고정). fable 은 선택 불가.
    # 파라미터탭 저장 시 핫리로드로 다음 호출부터 반영. api 백엔드에선 각 모듈 기본 모델 사용.
    premarket_review_model: str = Field(default="sonnet")   # 장전 검수
    daily_review_model: str = Field(default="sonnet")       # 장마감 리뷰
    # 대장주 전용 장마감 리뷰(leader_review.py). 앙상블 리뷰와 분리해 15:40 에 별도 실행.
    # 대장주는 하루 체결 0~2건이라 매일 LLM 해석을 돌리면 단발 표본으로 규칙을
    # 만들자는 제안(=이미 기각된 시간손절류)이 반복된다 → 매일은 기계적 팩트시트만
    # 만들고, LLM 해석은 금요일이거나 미리뷰 체결이 N건 쌓였을 때만 호출한다.
    # 모델은 daily_review_model 을 공유한다.
    leader_review_enabled: bool = Field(default=True)        # 대장주 리뷰 마스터 토글
    leader_review_llm_min_trades: int = Field(default=5)     # LLM 해석 최소 누적 체결(금요일은 무조건 실행)
    leader_review_llm_min_signals: int = Field(default=8)   # LLM 해석 최소 당일 신호판정 건수(미진입·보류·신호스킵 합). 체결 0건이어도 깔때기에 이만큼 쌓였으면 '왜 안 샀나'를 해석할 표본은 충분하다. 0=끔(체결 기준만 사용)
    news_sentiment_model: str = Field(default="haiku")      # 뉴스 감성분석

    # Claude API 예산 (0이면 표시 안 함). A안: 이번 충전액만 입력.
    api_budget_usd: float = Field(default=0.0)
    # 마지막 충전(리셋) 시점 epoch UTC. 파라미터탭에서 예산 저장 시 자동 기록.
    # 잔여 = api_budget_usd − (이 시점 이후 누적 사용액). 0이면 전체 기간 집계.
    api_budget_reset_at: float = Field(default=0.0)

    # 성과 측정 기준 초기 자금 (0이면 수익률% 미표시). 전략별 원금의 합으로 운용.
    initial_capital_krw: float = Field(default=0.0)
    # 전략별 초기 자금(원금) — 각 전략 수익률%의 분모. 합 = initial_capital_krw.
    stock_capital_krw: float = Field(default=0.0)   # 스톡봇(단타+스윙 공용) 운용 원금 (0 = STOCK_BUDGET_KRW)
    leader_capital_krw: float = Field(default=0.0)  # 대장주 눌림목 운용 원금
    # 성과 계산 시작일 (YYYY-MM-DD, 빈 문자열이면 전체)
    perf_start_date: str = Field(default="")
    # 모의투자 신청일 (YYYY-MM-DD). KIS 모의계좌는 신청일+3개월에 초기화 → 그 기간을 한 시즌으로
    # 성적을 따로 저장하고, 마지막 거래일 마감 후 모든 봇 신규매수 정지 (stock_bot/live/paper_season.py)
    paper_apply_date: str = Field(default="")
    # 거래 수수료율 (실현손익 차감용)
    trade_fee_buy_pct: float = Field(default=0.00015)   # 매수: 0.015%
    trade_fee_sell_pct: float = Field(default=0.00195)  # 매도: 0.015% + 증권거래세 0.18%

    @property
    def symbols(self) -> list[str]:
        result = []
        for s in self.trade_symbols.split(","):
            s = s.strip()
            if not s:
                continue
            # .KS / .KQ suffix 제거 → 6자리 코드로 통일
            s = s.split(".")[0]
            result.append(s)
        return result

    @property
    def ensemble_weights_tuple(self) -> tuple[float, ...]:
        parts = [float(x) for x in self.ensemble_weights.split(",")]
        if len(parts) not in (4, 5):
            raise ValueError("ENSEMBLE_WEIGHTS must have 4 or 5 comma-separated floats")
        return tuple(parts)

    @property
    def kis_base_url(self) -> str:
        if self.kis_env == "paper":
            return "https://openapivts.koreainvestment.com:29443"
        return "https://openapi.koreainvestment.com:9443"

    @property
    def is_paper(self) -> bool:
        return self.kis_env == "paper"

    @property
    def kis_rate_limit(self) -> float:
        """초당 허용 호출 수. 0(자동)이면 공식 한도 모의 1 / 실전 18."""
        if self.kis_rate_per_sec and self.kis_rate_per_sec > 0:
            return self.kis_rate_per_sec
        return 1.0 if self.kis_env == "paper" else 18.0

    @property
    def kis_gate_path(self) -> str | None:
        """프로세스 간 유량 조율용 공유 락 파일 경로. 없으면 None(내부 게이트만)."""
        if self.kis_gate_file:
            return self.kis_gate_file
        import os
        # 두 봇 컨테이너가 공유 마운트하는 /app/data
        if os.path.isdir("/app/data"):
            return "/app/data/.kis_rate_gate"
        return None


settings = Settings()
