"""
한국투자증권(KIS) REST API 클라이언트 — 미국 주식 자동매매용

기본 사용:
    from live_trading.kis_client import KISClient
    cli = KISClient.from_config()
    print(cli.get_balance())
    print(cli.get_price("AAPL"))
    cli.place_order("AAPL", qty=1, side="BUY", order_type="LIMIT", price=180.0)

CLI 검증:
    python -m live_trading.kis_client --test-auth
    python -m live_trading.kis_client --test-balance
    python -m live_trading.kis_client --test-price AAPL
    python -m live_trading.kis_client --test-order AAPL 1
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests
import yaml


CONFIG_PATH    = Path(__file__).parent.parent / "config_live.yaml"
TOKEN_CACHE    = Path(__file__).parent / ".kis_token.json"
TOKEN_HISTORY  = Path(__file__).parent / ".kis_last_issued.txt"   # 캐시 삭제와 무관하게 발급 시각 보존
MIN_REISSUE_HOURS = 2.0   # 최근 N시간 이내 발급된 적 있으면 신규 발급 거부
LOG_DIR        = Path(__file__).parent.parent / "logs"


# ── 로거 설정 ──────────────────────────────────────────────────────────────
def _build_logger() -> logging.Logger:
    LOG_DIR.mkdir(exist_ok=True)
    logger = logging.getLogger("kis")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fh = logging.FileHandler(LOG_DIR / f"kis_api_{datetime.now():%Y%m%d}.log",
                             encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


log = _build_logger()


# ── 토큰 캐시 ──────────────────────────────────────────────────────────────
class OrderNotSent(RuntimeError):
    """주문 요청 자체를 보내지 못했다 (예: hashkey 발급 실패). 접수됐을 가능성이 없으므로 확정 실패 — 다시 시도해도 안전."""


class OrderOutcomeUnknown(RuntimeError):
    """주문 요청은 보냈는데 결과(접수/거부)를 확인하지 못했다 — 타임아웃, 연결 끊김, 5xx, 응답 해석 실패,
    접수 성공인데 주문번호 없음. 접수됐을 수 있으므로 호출측은 실패로 처리해 재전송하면 안 된다."""


@dataclass
class Token:
    access_token: str
    expires_at:   str   # ISO datetime
    mode:         str = "mock"
    issued_at:    str = ""   # ISO datetime; 빈 문자열이면 expires_at - 24h 로 추정 (구 캐시 호환)

    def is_expired(self, margin_min: int = 60) -> bool:
        exp = datetime.fromisoformat(self.expires_at)
        return datetime.now() >= exp - timedelta(minutes=margin_min)

    def issued_datetime(self) -> datetime:
        if self.issued_at:
            try:
                return datetime.fromisoformat(self.issued_at)
            except Exception:
                pass
        return datetime.fromisoformat(self.expires_at) - timedelta(hours=24)


def _load_token() -> Token | None:
    if not TOKEN_CACHE.exists():
        return None
    try:
        return Token(**json.loads(TOKEN_CACHE.read_text(encoding="utf-8")))
    except Exception:
        return None


def _save_token(t: Token) -> None:
    TOKEN_CACHE.write_text(json.dumps(asdict(t), indent=2), encoding="utf-8")


def _read_last_issued() -> datetime | None:
    """캐시 파일과 별개로 유지되는 발급 이력 — 캐시 삭제 후에도 가드 동작."""
    if not TOKEN_HISTORY.exists():
        return None
    try:
        return datetime.fromisoformat(TOKEN_HISTORY.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _write_last_issued(t: datetime) -> None:
    TOKEN_HISTORY.write_text(t.isoformat(), encoding="utf-8")


# ── 거래코드(tr_id) 테이블 ────────────────────────────────────────────────
# 키 형식: "{mode}_{market}" — mode = mock|prod, market = us|kr
# 미국 주식: V*** = 모의(VTS), T*** = 실(prod)
# 국내 주식: V*** = 모의, T*** = 실
TR_IDS = {
    # 미국 주식 (overseas-stock)
    "mock_us": {
        "buy":      "VTTT1002U",      # 미국 매수
        "sell":     "VTTT1001U",      # 미국 매도
        "balance":  "VTTS3012R",      # 잔고
        "psamount": "VTTS3007R",      # 매수가능금액
        "ccnl":     "VTTS3035R",      # 체결내역
        "cancel":   "VTTT1004U",      # 정정·취소
        "price":    "HHDFS00000300",  # 현재가 (모의/실 동일)
    },
    "prod_us": {
        "buy":      "TTTT1002U",
        "sell":     "TTTT1001U",
        "balance":  "TTTS3012R",
        "psamount": "TTTS3007R",
        "ccnl":     "TTTS3035R",
        "cancel":   "TTTT1004U",
        "price":    "HHDFS00000300",
    },
    # 국내 주식 (domestic-stock)
    "mock_kr": {
        "buy":      "VTTC0802U",      # 현금 매수
        "sell":     "VTTC0801U",      # 현금 매도
        "balance":  "VTTC8434R",      # 주식 잔고
        "psamount": "VTTC8908R",      # 매수가능 조회
        "ccnl":     "VTTC0081R",      # 주문 체결 조회 (당일)
        "cancel":   "VTTC0803U",      # 정정·취소
        "price":    "FHKST01010100",  # 현재가
    },
    "prod_kr": {
        "buy":      "TTTC0802U",
        "sell":     "TTTC0801U",
        "balance":  "TTTC8434R",
        "psamount": "TTTC8908R",
        "ccnl":     "TTTC0081R",
        "cancel":   "TTTC0803U",
        "price":    "FHKST01010100",
    },
}

# 거래소 코드 — KIS는 시세 API와 거래 API에서 코드 체계가 다름 (미국)
# 시세 (EXCD, 3자리): NAS / NYS / AMS
# 거래 (OVRS_EXCG_CD, 4자리): NASD / NYSE / AMEX
PRICE_EXCD = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}


# ── 메인 클라이언트 ────────────────────────────────────────────────────────
class KISClient:
    def __init__(self, cfg: dict, allow_prod: bool = False, market: str = "us"):
        self.market = market.lower()
        if self.market not in ("us", "kr"):
            raise ValueError(f"market must be 'us' or 'kr', got {market!r}")

        kis = cfg["kis"]
        # mode 는 시장별로 분리 지원: us_mode / kr_mode / mode (기존 호환)
        mode_key = f"{self.market}_mode"
        self.mode = (kis.get(mode_key) or kis.get("mode") or "mock").lower()
        if self.mode not in ("mock", "prod"):
            raise ValueError(f"mode must be 'mock' or 'prod', got {self.mode!r}")
        if self.mode == "prod" and not allow_prod:
            raise RuntimeError(
                f"[!] 실계좌(prod) 모드 진입 차단 (market={self.market}) — "
                "KISClient(cfg, allow_prod=True) 명시 호출 필요."
            )

        # 시장별 키/계좌 분리 지원 (기존 호환: 단일 app_key/app_secret 도 허용)
        self.app_key     = kis.get(f"{self.market}_app_key")    or kis["app_key"]
        self.app_secret  = kis.get(f"{self.market}_app_secret") or kis["app_secret"]

        self.base_url    = kis["base_url_mock"] if self.mode == "mock" else kis["base_url_prod"]

        # 계좌번호 — {market}_{mode}_account_no 우선, 없으면 {mode}_account_no (US 기존 호환)
        acct = (
            kis.get(f"{self.market}_{self.mode}_account_no")
            or kis.get(f"{self.mode}_account_no_{self.market}")   # alt naming
            or kis.get(f"{self.mode}_account_no")
        )
        if not acct:
            raise ValueError(
                f"계좌번호 미설정 (market={self.market}, mode={self.mode}). "
                f"config_live.yaml 의 kis.{self.market}_{self.mode}_account_no 확인."
            )
        if acct == "12345678-01":
            raise ValueError(
                f"{self.market}_{self.mode}_account_no 가 placeholder('12345678-01') 입니다. "
                f"config_live.yaml에 실제 계좌번호를 입력하세요."
            )
        self.cano        = acct.split("-")[0]
        self.acnt_prdt   = acct.split("-")[1] if "-" in acct else "01"
        self.exchange    = kis.get("exchange", "NASD")   # US 전용 (KR 은 무시)
        self.tr          = TR_IDS[f"{self.mode}_{self.market}"]

        # 토큰 캐시: app_key 가 시장별 동일하면 통합 (.kis_token_{mode}.json)
        #            시장별 다르면 분리 (.kis_token_{mode}_{market}.json)
        kr_app = kis.get(f"{self.market}_app_key") or ""
        common_app = kis.get("app_key") or ""
        market_key = self.market if kr_app and kr_app != common_app else "shared"
        suffix = f"{self.mode}_{market_key}" if market_key != "shared" else self.mode
        self._token_cache_path   = Path(__file__).parent / f".kis_token_{suffix}.json"
        self._token_history_path = Path(__file__).parent / f".kis_last_issued_{suffix}.txt"
        self._token: Token | None = self._load_token_local()

    def _load_token_local(self) -> "Token | None":
        if not self._token_cache_path.exists():
            return None
        try:
            return Token(**json.loads(self._token_cache_path.read_text(encoding="utf-8")))
        except Exception:
            return None

    def _save_token_local(self, t: "Token") -> None:
        self._token_cache_path.write_text(json.dumps(asdict(t), indent=2), encoding="utf-8")

    def _read_last_issued_local(self) -> "datetime | None":
        if not self._token_history_path.exists():
            return None
        try:
            return datetime.fromisoformat(self._token_history_path.read_text(encoding="utf-8").strip())
        except Exception:
            return None

    def _write_last_issued_local(self, t: datetime) -> None:
        self._token_history_path.write_text(t.isoformat(), encoding="utf-8")

    @classmethod
    def from_config(cls, path: Path = CONFIG_PATH, allow_prod: bool = False,
                    market: str = "us") -> "KISClient":
        if not path.exists():
            raise FileNotFoundError(
                f"{path} 가 없습니다. config_live.example.yaml 을 복사·수정하세요."
            )
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        return cls(cfg, allow_prod=allow_prod, market=market)

    # ── 인증 ────────────────────────────────────────────────────────────
    def _ensure_token(self) -> str:
        if self._token and not self._token.is_expired() and self._token.mode == self.mode:
            return self._token.access_token

        # KIS '1일 1회 발급 원칙' 가드 — 최근 N시간 내 발급 이력 있으면 거부
        now = datetime.now()
        last_issued_candidates = []
        if self._token and self._token.mode == self.mode:
            try:
                last_issued_candidates.append(self._token.issued_datetime())
            except Exception:
                pass
        hist = self._read_last_issued_local()
        if hist is not None:
            last_issued_candidates.append(hist)

        if last_issued_candidates:
            last_issued = max(last_issued_candidates)
            elapsed = now - last_issued
            if elapsed < timedelta(hours=MIN_REISSUE_HOURS):
                minutes_ago = elapsed.total_seconds() / 60
                wait_min    = MIN_REISSUE_HOURS * 60 - minutes_ago
                raise RuntimeError(
                    f"[auth] 토큰 발급 가드 발동 - 최근 {minutes_ago:.0f}분 전 발급 이력 존재 "
                    f"(market={self.market}). "
                    f"KIS '1일 1회 발급 원칙' 보호로 신규 발급 차단. "
                    f"{wait_min:.0f}분 후 재시도하거나, 강제 발급 시 "
                    f"{self._token_cache_path.name} + {self._token_history_path.name} 삭제."
                )

        log.info(f"[auth] 새 토큰 발급 (mode={self.mode}, market={self.market})")
        url = f"{self.base_url}/oauth2/tokenP"
        body = {
            "grant_type": "client_credentials",
            "appkey":     self.app_key,
            "appsecret":  self.app_secret,
        }
        r = requests.post(url, json=body, timeout=10)
        if r.status_code != 200:
            log.error(f"[auth] HTTP {r.status_code}: {r.text}")
            raise RuntimeError(
                f"KIS 토큰 발급 실패 ({r.status_code}). "
                f"확인사항:\n"
                f"  1) mode={self.mode} 와 AppKey/AppSecret 환경 일치 여부 (모의/실전 키 다름)\n"
                f"  2) AppKey/AppSecret 오타·공백\n"
                f"  3) 모의투자 신청 완료 여부 (mode=mock인 경우)\n"
                f"응답: {r.text}"
            )
        d = r.json()
        # KIS는 expires_in 초 단위 반환 (보통 86400 = 24h)
        issued = datetime.now()
        exp    = issued + timedelta(seconds=int(d.get("expires_in", 86400)))
        self._token = Token(
            access_token=d["access_token"],
            expires_at=exp.isoformat(),
            mode=self.mode,
            issued_at=issued.isoformat(),
        )
        self._save_token_local(self._token)
        self._write_last_issued_local(issued)
        log.info(f"[auth] 토큰 발급 완료, 만료 {exp:%Y-%m-%d %H:%M}")
        return self._token.access_token

    def _headers(self, tr_id: str, custtype: str = "P") -> dict:
        return {
            "content-type":  "application/json; charset=utf-8",
            "authorization": f"Bearer {self._ensure_token()}",
            "appkey":        self.app_key,
            "appsecret":     self.app_secret,
            "tr_id":         tr_id,
            "custtype":      custtype,
        }

    def _hashkey(self, body: dict) -> str:
        """KIS POST 주문 필수 — hashkey 헤더 값 발급."""
        url = f"{self.base_url}/uapi/hashkey"
        headers = {
            "content-type": "application/json; charset=utf-8",
            "appkey":       self.app_key,
            "appsecret":    self.app_secret,
        }
        # 주문 전 단계 — 여기서 실패하면 주문은 나가지 않았다. 일시 오류(5xx)는 한 번 더 시도하고,
        # 그래도 안 되면 OrderNotSent 로 올린다 (2026-11-26: hashkey 500 을 '접수 불명' 으로 처리해
        # SPY 주문이 나가지도 않았는데 그 주 재시도가 막혔다)
        last = None
        for attempt in range(2):
            try:
                r = requests.post(url, headers=headers, data=json.dumps(body), timeout=10)
                r.raise_for_status()
                h = r.json().get("HASH", "")
                if h:
                    return h
                last = RuntimeError("HASH 없음")
            except Exception as e:
                last = e
            time.sleep(1.0)
        # hashkey 는 KIS 필수값이 아니다 (공식 kis_auth.py: "hash key 필수 사항아님, 생략가능").
        # 2026-11-26·12-02 SPY 주문이 hashkey 500 으로 두 번 막혔다 → 실패하면 헤더 없이 주문한다.
        log.warning(f"[hashkey] 발급 실패 — hashkey 없이 주문: {last}")
        return ""

    # ── 시세 조회 ───────────────────────────────────────────────────────
    def get_price(self, symbol: str) -> dict:
        """주식 현재가 조회. 반환: {symbol, last, open, high, low, prev_close, volume}"""
        if self.market == "kr":
            return self._get_price_kr(symbol)
        return self._get_price_us(symbol)

    # 종목별 exchange 캐시 — 첫 매칭 후 재사용
    _symbol_exchange_cache: dict = {}   # {symbol: "NAS"|"NYS"|"AMS"}

    def _get_price_us(self, symbol: str) -> dict:
        """US 현재가 조회 — NASD/NYSE/AMEX 순으로 fallback (종목별 exchange 자동 매핑)."""
        # 캐시된 exchange 있으면 그것부터
        cached_excd = KISClient._symbol_exchange_cache.get(symbol)
        excd_order = [cached_excd] if cached_excd else []
        for excd in ["NAS", "NYS", "AMS"]:
            if excd not in excd_order:
                excd_order.append(excd)

        for excd in excd_order:
            url    = f"{self.base_url}/uapi/overseas-price/v1/quotations/price"
            params = {"AUTH": "", "EXCD": excd, "SYMB": symbol}
            try:
                r = requests.get(url, headers=self._headers(self.tr["price"]),
                                 params=params, timeout=10)
                r.raise_for_status()
                d = r.json()
            except Exception as e:
                log.debug(f"[price] {symbol} EXCD={excd} HTTP 실패: {e}")
                continue
            if d.get("rt_cd") != "0":
                continue   # 다음 exchange 시도
            out = d.get("output", {})
            last = float(out.get("last", 0) or 0)
            if last <= 0:
                continue   # 응답은 OK 지만 가격 0 → 다른 exchange
            # 성공 — 캐시
            KISClient._symbol_exchange_cache[symbol] = excd
            return {
                "symbol":     symbol,
                "exchange":   excd,
                "last":       last,
                "open":       float(out.get("open", 0) or 0),
                "high":       float(out.get("high", 0) or 0),
                "low":        float(out.get("low", 0) or 0),
                "prev_close": float(out.get("base", 0) or 0),
                "volume":     int(float(out.get("tvol", 0) or 0)),
            }
        log.error(f"[price] {symbol} 조회 실패 — 모든 exchange (NAS/NYS/AMS) 시도")
        return {}

    def get_symbol_exchange(self, symbol: str) -> str:
        """종목의 KIS exchange code (주문용 OVRS_EXCG_CD). 캐시 우선, 없으면 get_price 로 채움."""
        cached = KISClient._symbol_exchange_cache.get(symbol)
        if cached:
            # 시세 EXCD (NAS/NYS/AMS) → 주문 EXCG_CD (NASD/NYSE/AMEX)
            return {"NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX"}.get(cached, "NASD")
        # get_price 호출하여 자동 매핑
        info = self._get_price_us(symbol)
        if info and info.get("exchange"):
            return {"NAS": "NASD", "NYS": "NYSE", "AMS": "AMEX"}.get(info["exchange"], "NASD")
        return self.exchange   # fallback 기본값

    def get_fundamentals_kr(self, symbol: str) -> dict:
        """국내 주식 현재가 조회 1회로 PER/PBR/EPS/BPS/시가총액까지 함께 추출.

        pykrx 는 KRX 로그인이 필요해 2026-08 KW SV 리밸런싱이 통째로 실패했다
        (KRX가 로그인 폼에 클라이언트 측 비밀번호 암호화를 추가했는데 pykrx 가
        이를 구현 안 해 평문 비밀번호를 보내 CD006 거부됨 — 어떤 비밀번호를
        넣어도 로그인 불가). KIS 는 이미 인증돼 있고 이 한 엔드포인트
        (inquire-price) 응답에 per/pbr/eps/bps/상장주식수가 전부 포함돼 있어
        pykrx·KRX 로그인 의존을 완전히 제거할 수 있다.
        """
        url    = f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-price"
        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD":         symbol.zfill(6),
        }
        r = requests.get(url, headers=self._headers(self.tr["price"]),
                         params=params, timeout=10)
        r.raise_for_status()
        d = r.json()
        if d.get("rt_cd") != "0":
            log.warning(f"[fundamentals_kr] {symbol} 조회 실패: {d.get('msg1')}")
            return {}
        out = d.get("output", {})
        close  = float(out.get("stck_prpr", 0) or 0)
        shares = float(out.get("lstn_stcn", 0) or 0)
        per = float(out.get("per", 0) or 0)
        pbr = float(out.get("pbr", 0) or 0)
        eps = float(out.get("eps", 0) or 0)
        bps = float(out.get("bps", 0) or 0)
        return {
            "symbol": symbol,
            "close":  close,
            "per":    per if per > 0 else float("nan"),
            "pbr":    pbr if pbr > 0 else float("nan"),
            "eps":    eps,
            "bps":    bps,
            "shares": shares,
            "mcap":   close * shares,
        }

    def _get_price_kr(self, symbol: str) -> dict:
        """국내 주식 현재가 조회 (KOSPI/KOSDAQ 6자리 종목코드)."""
        url    = f"{self.base_url}/uapi/domestic-stock/v1/quotations/inquire-price"
        params = {
            "FID_COND_MRKT_DIV_CODE": "J",     # 주식
            "FID_INPUT_ISCD":         symbol.zfill(6),
        }
        r = requests.get(url, headers=self._headers(self.tr["price"]),
                         params=params, timeout=10)
        r.raise_for_status()
        d = r.json()
        if d.get("rt_cd") != "0":
            log.error(f"[price] {symbol} (KR) 조회 실패: {d.get('msg1')}")
            return {}
        out = d.get("output", {})
        return {
            "symbol":     symbol,
            "last":       float(out.get("stck_prpr", 0) or 0),         # 현재가
            "open":       float(out.get("stck_oprc", 0) or 0),
            "high":       float(out.get("stck_hgpr", 0) or 0),
            "low":        float(out.get("stck_lwpr", 0) or 0),
            "prev_close": float(out.get("stck_sdpr", 0) or 0),         # 기준가 (전일종가)
            "volume":     int(float(out.get("acml_vol", 0) or 0)),
            "upper_limit": float(out.get("stck_mxpr", 0) or 0),        # 상한가
            "lower_limit": float(out.get("stck_llam", 0) or 0),        # 하한가
        }

    # ── 잔고 조회 ───────────────────────────────────────────────────────
    def get_balance(self) -> dict:
        """
        주식 잔고 + 매수가능금액. market 으로 분기.
        US 반환: {cash_usd, positions[...], total_pnl_usd, fx_rate}
        KR 반환: {cash_krw, positions[...], total_pnl_krw, fx_rate=0}
        cash_* 는 inquire-psamount 의 주문가능액 (실주문가능).
        """
        if self.market == "kr":
            return self._get_balance_kr()
        return self._get_balance_us()

    def _get_balance_us(self) -> dict:
        url    = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-balance"
        params = {
            "CANO":          self.cano,
            "ACNT_PRDT_CD":  self.acnt_prdt,
            "OVRS_EXCG_CD":  self.exchange,
            "TR_CRCY_CD":    "USD",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        # 만료 토큰 (EGW00123) 또는 5xx 일시적 에러 자동 재시도
        r = None
        for attempt in range(3):
            r = requests.get(url, headers=self._headers(self.tr["balance"]),
                             params=params, timeout=10)
            # 만료 토큰 감지 — KIS 가 500 + EGW00123 으로 응답
            if r.status_code >= 500:
                try:
                    body = r.json()
                    if body.get("msg_cd") == "EGW00123":
                        log.warning(f"[balance] 토큰 만료 (EGW00123) — 캐시 무효화 + 재발급")
                        # 캐시 파일 삭제 + 메모리 토큰 초기화
                        if self._token_cache_path.exists():
                            self._token_cache_path.unlink()
                        if self._token_history_path.exists():
                            self._token_history_path.unlink()
                        self._token = None
                        # 다음 _headers 호출 시 자동 재발급
                        continue
                except Exception:
                    pass
                wait_s = 2 ** attempt
                log.warning(f"[balance] HTTP {r.status_code} 재시도 {attempt+1}/3 — {wait_s}초 대기")
                time.sleep(wait_s)
            else:
                break
        if not r.ok:
            log.error(f"[balance] HTTP {r.status_code}: {r.text}")
        r.raise_for_status()
        d = r.json()
        if d.get("rt_cd") != "0":
            log.error(f"[balance] 실패: {d.get('msg1')}")
            # _failed: 빈 positions 를 "전량 매도됨" 으로 오판하지 않도록 표시
            return {"cash_usd": 0.0, "positions": [], "total_pnl_usd": 0.0, "fx_rate": 0.0,
                    "_failed": True}

        positions = []
        for it in d.get("output1", []):
            qty = int(float(it.get("ovrs_cblc_qty", 0) or 0))
            if qty == 0:
                continue
            positions.append({
                "symbol":    it.get("ovrs_pdno"),
                "qty":       qty,
                "avg_price": float(it.get("pchs_avg_pric", 0) or 0),
                "cur_price": float(it.get("now_pric2", 0) or 0),
                "eval_amt":  float(it.get("ovrs_stck_evlu_amt", 0) or 0),
            })
        out2 = d.get("output2", {})

        import time as _t; _t.sleep(0.5)
        cash_usd, fx = self._get_psamount()

        out = {
            "cash_usd":       cash_usd if cash_usd is not None else 0.0,
            "total_pnl_usd":  float(out2.get("ovrs_tot_pfls", 0) or 0),
            "fx_rate":        fx or 0.0,
            "positions":      positions,
        }
        if cash_usd is None:
            # 현금 조회 실패는 "현금 0" 이 아니다. 그대로 두면 NAV 가 현금만큼 줄어든 채 기록된다
            # (평가 $5,000 + 현금 $5,000 계좌가 $5,000 으로). 보유 목록은 유효하므로 남기되
            # 잔고 전체를 실패로 표시해 NAV 기록·체결 확정·매수를 보류시킨다.
            log.error("[balance] 현금(주문가능금액) 조회 실패 — 잔고를 실패로 표시 (_failed, _cash_failed)")
            out["_failed"] = True
            out["_cash_failed"] = True
        return out

    def _get_balance_kr(self) -> dict:
        """국내 주식 잔고 조회."""
        url    = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-balance"
        params = {
            "CANO":            self.cano,
            "ACNT_PRDT_CD":    self.acnt_prdt,
            "AFHR_FLPR_YN":    "N",   # 시간외단일가포함여부
            "OFL_YN":          "",
            "INQR_DVSN":       "02",  # 조회구분 (01: 대출일별, 02: 종목별)
            "UNPR_DVSN":       "01",  # 단가구분
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN":       "01",  # 처리구분 (00: 전일매매포함, 01: 전일매매미포함)
            "CTX_AREA_FK100":  "",
            "CTX_AREA_NK100":  "",
        }
        # 만료 토큰 (EGW00123) 또는 5xx 일시적 에러 자동 재시도
        r = None
        for attempt in range(3):
            r = requests.get(url, headers=self._headers(self.tr["balance"]),
                             params=params, timeout=10)
            if r.status_code >= 500:
                try:
                    body = r.json()
                    if body.get("msg_cd") == "EGW00123":
                        log.warning(f"[balance KR] 토큰 만료 — 캐시 무효화 + 재발급")
                        if self._token_cache_path.exists():
                            self._token_cache_path.unlink()
                        if self._token_history_path.exists():
                            self._token_history_path.unlink()
                        self._token = None
                        continue
                except Exception:
                    pass
                wait_s = 2 ** attempt
                log.warning(f"[balance KR] HTTP {r.status_code} 재시도 {attempt+1}/3 — {wait_s}초 대기")
                time.sleep(wait_s)
            else:
                break
        if not r.ok:
            log.error(f"[balance KR] HTTP {r.status_code}: {r.text}")
        r.raise_for_status()
        d = r.json()
        if d.get("rt_cd") != "0":
            log.error(f"[balance KR] 실패: {d.get('msg1')}")
            return {"cash_krw": 0.0, "positions": [], "total_pnl_krw": 0.0, "fx_rate": 0.0}

        positions = []
        for it in d.get("output1", []):
            qty = int(float(it.get("hldg_qty", 0) or 0))
            if qty == 0:
                continue
            positions.append({
                "symbol":    it.get("pdno", "").strip(),
                "qty":       qty,
                "avg_price": float(it.get("pchs_avg_pric", 0) or 0),
                "cur_price": float(it.get("prpr", 0) or 0),
                "eval_amt":  float(it.get("evlu_amt", 0) or 0),
            })
        out2_list = d.get("output2", [])
        out2 = out2_list[0] if out2_list else {}

        # 매수가능 현금
        import time as _t; _t.sleep(0.5)
        cash_krw = self._get_psamount_kr()

        return {
            "cash_krw":       cash_krw,
            "total_pnl_krw":  float(out2.get("evlu_pfls_smtl_amt", 0) or 0),
            "fx_rate":        0.0,
            "positions":      positions,
        }

    def get_order_fills_us(self, start: str, end: str) -> dict[str, dict]:
        """
        해외주식 주문체결내역 (inquire-ccnl). start/end = "YYYYMMDD".
        반환: {order_no: {symbol, side, ord_qty, filled_qty, filled_price, unfilled_qty}}
        실패 시 예외 — 호출측이 체결가 폴백 여부를 결정한다 (조용히 빈 dict 반환 금지).
        """
        if self.market != "us":
            raise RuntimeError("get_order_fills_us 는 US 전용")
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-ccnl"
        params = {
            "CANO":            self.cano,
            "ACNT_PRDT_CD":    self.acnt_prdt,
            "PDNO":            "%",
            "ORD_STRT_DT":     start,
            "ORD_END_DT":      end,
            "SLL_BUY_DVSN":    "00",    # 전체
            "CCLD_NCCS_DVSN":  "00",    # 체결+미체결
            "OVRS_EXCG_CD":    "%",
            "SORT_SQN":        "DS",
            "ORD_DT":          "",
            "ORD_GNO_BRNO":    "",
            "ODNO":            "",
            "CTX_AREA_NK200":  "",
            "CTX_AREA_FK200":  "",
        }
        out: dict[str, dict] = {}
        for page in range(10):
            headers = self._headers(self.tr["ccnl"])
            if page > 0:
                headers["tr_cont"] = "N"
            r = requests.get(url, headers=headers, params=params, timeout=10)
            r.raise_for_status()
            d = r.json()
            if d.get("rt_cd") != "0":
                raise RuntimeError(f"[ccnl] 실패: {d.get('msg1')} / {d.get('msg_cd')}")
            for it in d.get("output", []) or []:
                odno = (it.get("odno") or "").lstrip("0")
                if not odno:
                    continue
                out[odno] = {
                    "symbol":       it.get("pdno", ""),
                    "side":         "SELL" if it.get("sll_buy_dvsn_cd") == "01" else "BUY",
                    "ord_qty":      int(float(it.get("ft_ord_qty", 0) or 0)),
                    "filled_qty":   int(float(it.get("ft_ccld_qty", 0) or 0)),
                    "filled_price": float(it.get("ft_ccld_unpr3", 0) or 0),
                    "unfilled_qty": int(float(it.get("nccs_qty", 0) or 0)),
                }
            # 연속조회: tr_cont 헤더 F/M 이면 다음 페이지
            if r.headers.get("tr_cont", "") not in ("F", "M"):
                break
            params["CTX_AREA_NK200"] = d.get("ctx_area_nk200", "")
            params["CTX_AREA_FK200"] = d.get("ctx_area_fk200", "")
            time.sleep(0.5)
        return out

    def _get_psamount(self) -> tuple[float | None, float | None]:
        """해외주식 매수가능금액 조회. 반환: (orderable_usd, fx_rate). 초당 한도 시 1회 재시도.
        **조회 실패는 (None, None)** — 실제 현금 0 과 구별한다."""
        import time as _t
        url = f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-psamount"
        params = {
            "CANO":            self.cano,
            "ACNT_PRDT_CD":    self.acnt_prdt,
            "OVRS_EXCG_CD":    self.exchange,
            "OVRS_ORD_UNPR":   "1",
            "ITEM_CD":         "AAPL",   # 임의 종목 (매수가능액 계산용)
        }
        for attempt in (1, 2):
            try:
                r = requests.get(url, headers=self._headers(self.tr["psamount"]),
                                 params=params, timeout=10)
                d = r.json() if r.ok else {}
                msg = d.get("msg1", "")
                if r.status_code in (429, 500) or "초당 거래건수" in msg:
                    if attempt == 1:
                        log.warning("[psamount] 초당 한도 - 1초 후 재시도")
                        _t.sleep(1.0)
                        continue
                r.raise_for_status()
                if d.get("rt_cd") != "0":
                    log.warning(f"[psamount] 실패: {msg}")
                    return None, None
                out = d.get("output", {}) or {}
                return (
                    float(out.get("ord_psbl_frcr_amt", 0) or 0),
                    float(out.get("exrt", 0) or 0),
                )
            except Exception as e:
                if attempt == 1:
                    log.warning(f"[psamount] 예외 - 재시도: {e}")
                    _t.sleep(1.0)
                    continue
                log.warning(f"[psamount] 최종 실패: {e}")
                return None, None
        return None, None

    def _get_psamount_kr(self, item_cd: str = "005930", ord_unpr: int = 1) -> float:
        """국내 매수가능 현금 조회. 반환: ord_psbl_cash (KRW)."""
        import time as _t
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-psbl-order"
        params = {
            "CANO":                 self.cano,
            "ACNT_PRDT_CD":         self.acnt_prdt,
            "PDNO":                 item_cd.zfill(6),
            "ORD_UNPR":             str(ord_unpr),
            "ORD_DVSN":             "00",       # 00=지정가
            "CMA_EVLU_AMT_ICLD_YN": "N",
            "OVRS_ICLD_YN":         "N",
        }
        for attempt in (1, 2):
            try:
                r = requests.get(url, headers=self._headers(self.tr["psamount"]),
                                 params=params, timeout=10)
                d = r.json() if r.ok else {}
                msg = d.get("msg1", "")
                if r.status_code in (429, 500) or "초당 거래건수" in msg:
                    if attempt == 1:
                        log.warning("[psamount KR] 초당 한도 - 1초 후 재시도")
                        _t.sleep(1.0)
                        continue
                r.raise_for_status()
                if d.get("rt_cd") != "0":
                    log.warning(f"[psamount KR] 실패: {msg}")
                    return 0.0
                out = d.get("output", {}) or {}
                return float(out.get("ord_psbl_cash", 0) or 0)
            except Exception as e:
                if attempt == 1:
                    log.warning(f"[psamount KR] 예외 - 재시도: {e}")
                    _t.sleep(1.0)
                    continue
                log.warning(f"[psamount KR] 최종 실패: {e}")
                return 0.0
        return 0.0

    # ── 주문 ───────────────────────────────────────────────────────────
    def place_order(
        self,
        symbol: str,
        qty: int,
        side: str,                     # "BUY" | "SELL"
        order_type: str = "LIMIT",     # "LIMIT" | "MARKET"
        price: float = 0.0,
    ) -> dict:
        """주식 주문. market 으로 분기. 반환: {order_no, raw}"""
        if side not in ("BUY", "SELL"):
            raise ValueError(f"side must be BUY|SELL, got {side}")
        if self.market == "kr":
            return self._place_order_kr(symbol, qty, side, order_type, price)
        return self._place_order_us(symbol, qty, side, order_type, price)

    def _place_order_us(self, symbol, qty, side, order_type, price) -> dict:
        tr_id = self.tr["buy"] if side == "BUY" else self.tr["sell"]
        ord_dvsn = "00"
        ord_unpr = f"{price:.2f}"
        if order_type == "MARKET":
            ord_dvsn = "00"
            log.warning("[order] 미국주식은 MARKET 직접 미지원 - LIMIT으로 전환 필요")

        # 종목별 exchange 자동 매핑 (NASD/NYSE/AMEX)
        ovrs_excg = self.get_symbol_exchange(symbol)
        url  = f"{self.base_url}/uapi/overseas-stock/v1/trading/order"
        body = {
            "CANO":          self.cano,
            "ACNT_PRDT_CD":  self.acnt_prdt,
            "OVRS_EXCG_CD":  ovrs_excg,
            "PDNO":          symbol,
            "ORD_QTY":       str(qty),
            "OVRS_ORD_UNPR": ord_unpr,
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN":      ord_dvsn,
        }
        hashkey = self._hashkey(body)
        time.sleep(0.5)
        headers = self._headers(tr_id)
        if hashkey:
            headers["hashkey"] = hashkey
        log.info(f"[order US] {side} {symbol} x{qty} @{ord_unpr} (tr_id={tr_id})")
        # 여기부터는 요청이 브로커에 닿았을 수 있다. "거부" 로 확인된 것(4xx, rt_cd != 0)만 실패로 돌려주고
        # 나머지는 전부 OrderOutcomeUnknown — 호출측이 재전송하지 않고 잔고로 확정한다.
        try:
            r = requests.post(url, headers=headers,
                              data=json.dumps(body), timeout=10)
        except requests.exceptions.RequestException as e:
            raise OrderOutcomeUnknown(f"주문 요청 중 통신 오류: {e}") from e
        if not r.ok:
            log.error(f"[order US] HTTP {r.status_code}: {r.text}")
            if r.status_code >= 500:
                raise OrderOutcomeUnknown(f"HTTP {r.status_code}")
            r.raise_for_status()
        try:
            d = r.json()
            if not isinstance(d, dict):
                raise ValueError("응답이 객체가 아님")
        except ValueError as e:
            raise OrderOutcomeUnknown(f"주문 응답 해석 실패: {e}") from e
        # 거부로 인정하는 것은 "rt_cd 가 문자열이고 0 이 아닌" 응답뿐이다. rt_cd 가 없거나 형식이 다르면
        # 접수 여부를 말해 주지 않는 응답이므로 불명으로 둔다 (예: {} 를 거부로 읽으면 재전송된다).
        rt_cd = d.get("rt_cd")
        if not isinstance(rt_cd, str) or not rt_cd.strip():
            raise OrderOutcomeUnknown(f"주문 응답에 rt_cd 없음/형식 오류: {str(d)[:120]}")
        if rt_cd != "0":
            log.error(f"[order US] 실패: {d.get('msg1')} / {d.get('msg_cd')}")
            return {"order_no": "", "raw": d}

        out = d.get("output")
        if not isinstance(out, dict):
            raise OrderOutcomeUnknown(f"접수 성공 응답인데 output 형식 오류: {str(out)[:120]}")
        order_no = out.get("ODNO", "")
        if not isinstance(order_no, str) or not order_no.strip():
            raise OrderOutcomeUnknown("접수 성공 응답인데 주문번호가 없음")
        log.info(f"[order US] 성공 order_no={order_no}")
        return {
            "order_no":     order_no,
            "ksd_order_no": out.get("KRX_FWDG_ORD_ORGNO", ""),
            "raw":          d,
        }

    # KIS 가 2024 년 TR 코드를 개편 — 구코드가 막히면 신코드로 재시도
    _KR_OPEN_ORDERS_TR = {"prod": ("TTTC8036R", "TTTC0084R"), "mock": ("VTTC8036R", "VTTC0084R")}

    def get_open_orders_kr(self) -> list[dict]:
        """국내 정정·취소 가능 주문(미체결) 조회. 실패 시 예외."""
        if self.market != "kr":
            raise RuntimeError("get_open_orders_kr 는 KR 전용")
        url = f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl"
        params = {
            "CANO": self.cano, "ACNT_PRDT_CD": self.acnt_prdt,
            "CTX_AREA_FK100": "", "CTX_AREA_NK100": "",
            "INQR_DVSN_1": "0", "INQR_DVSN_2": "0",
        }
        last_err = ""
        for tr_id in self._KR_OPEN_ORDERS_TR[self.mode]:
            r = requests.get(url, headers=self._headers(tr_id), params=params, timeout=10)
            d = r.json() if r.ok else {}
            if r.ok and d.get("rt_cd") == "0":
                return [{
                    "symbol":    it.get("pdno", ""),
                    "order_no":  it.get("odno", ""),
                    "orgno":     it.get("ord_gno_brno", ""),
                    "side":      "SELL" if it.get("sll_buy_dvsn_cd") == "01" else "BUY",
                    "open_qty":  int(float(it.get("psbl_qty", 0) or 0)),
                    "price":     float(it.get("ord_unpr", 0) or 0),
                } for it in d.get("output", []) or []]
            last_err = f"{tr_id}: HTTP {r.status_code} {d.get('msg1', r.text[:200])}"
            time.sleep(0.5)
        raise RuntimeError(f"[open_orders KR] 실패 — {last_err}")

    _KR_RVSE_TR = {"prod": ("TTTC0803U", "TTTC0013U"), "mock": ("VTTC0803U", "VTTC0013U")}

    def revise_order_to_market_kr(self, orgno: str, order_no: str) -> dict:
        """미체결 지정가 주문 잔량 전부를 시장가로 정정. 반환: {order_no, raw}"""
        url  = f"{self.base_url}/uapi/domestic-stock/v1/trading/order-rvsecncl"
        body = {
            "CANO": self.cano, "ACNT_PRDT_CD": self.acnt_prdt,
            "KRX_FWDG_ORD_ORGNO": orgno, "ORGN_ODNO": order_no,
            "ORD_DVSN": "01",            # 시장가
            "RVSE_CNCL_DVSN_CD": "01",   # 정정
            "ORD_QTY": "0", "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",       # 잔량 전부
        }
        d = {}
        for tr_id in self._KR_RVSE_TR[self.mode]:
            hashkey = self._hashkey(body)
            time.sleep(0.5)
            headers = self._headers(tr_id)
            if hashkey:
                headers["hashkey"] = hashkey
            log.info(f"[revise KR] {order_no} → 시장가 (tr_id={tr_id})")
            r = requests.post(url, headers=headers, data=json.dumps(body), timeout=10)
            d = r.json() if r.ok else {"msg1": r.text[:200]}
            if d.get("rt_cd") == "0":
                out = d.get("output", {})
                log.info(f"[revise KR] 성공 order_no={out.get('ODNO', '')}")
                return {"order_no": out.get("ODNO", ""), "raw": d}
            log.warning(f"[revise KR] {tr_id} 실패: {d.get('msg1')} / {d.get('msg_cd')}")
        return {"order_no": "", "raw": d}

    def _place_order_kr(self, symbol, qty, side, order_type, price) -> dict:
        """국내 주식 주문 (현금 매수/매도). KOSPI/KOSDAQ 6자리 종목코드."""
        from src.markets.tick_size import round_buy_to_tick, round_sell_to_tick

        tr_id = self.tr["buy"] if side == "BUY" else self.tr["sell"]
        # 호가 단위 라운딩 (미준수 시 KIS 주문 거부)
        if order_type == "MARKET":
            ord_dvsn = "01"   # 시장가
            ord_unpr = "0"
        else:
            ord_dvsn = "00"   # 지정가
            adj = round_buy_to_tick(price, "kr") if side == "BUY" else round_sell_to_tick(price, "kr")
            ord_unpr = str(int(adj))

        url  = f"{self.base_url}/uapi/domestic-stock/v1/trading/order-cash"
        body = {
            "CANO":          self.cano,
            "ACNT_PRDT_CD":  self.acnt_prdt,
            "PDNO":          symbol.zfill(6),
            "ORD_DVSN":      ord_dvsn,
            "ORD_QTY":       str(int(qty)),
            "ORD_UNPR":      ord_unpr,
        }
        hashkey = self._hashkey(body)
        time.sleep(0.5)
        headers = self._headers(tr_id)
        if hashkey:
            headers["hashkey"] = hashkey
        log.info(f"[order KR] {side} {symbol} x{qty} @{ord_unpr}원 (tr_id={tr_id})")
        r = requests.post(url, headers=headers,
                          data=json.dumps(body), timeout=10)
        if not r.ok:
            log.error(f"[order KR] HTTP {r.status_code}: {r.text}")
            r.raise_for_status()
        d = r.json()
        if d.get("rt_cd") != "0":
            log.error(f"[order KR] 실패: {d.get('msg1')} / {d.get('msg_cd')}")
            return {"order_no": "", "raw": d}

        out = d.get("output", {})
        order_no = out.get("ODNO", "")
        log.info(f"[order KR] 성공 order_no={order_no}")
        return {
            "order_no":     order_no,
            "krx_fwdg_ord": out.get("KRX_FWDG_ORD_ORGNO", ""),
            "raw":          d,
        }


# ── CLI ────────────────────────────────────────────────────────────────
def _cli():
    p = argparse.ArgumentParser()
    p.add_argument("--market",       choices=["us", "kr"], default="us")
    p.add_argument("--test-auth",    action="store_true", help="토큰 발급 테스트")
    p.add_argument("--test-balance", action="store_true", help="잔고 조회 테스트")
    p.add_argument("--test-price",   metavar="SYMBOL",    help="현재가 조회 테스트")
    p.add_argument("--test-order",   nargs=2, metavar=("SYMBOL", "QTY"),
                   help="지정가 매수 테스트 (현재가 -5% LIMIT)")
    args = p.parse_args()

    cli = KISClient.from_config(allow_prod=True, market=args.market)
    print(f"market={cli.market}, mode={cli.mode}, account={cli.cano}-{cli.acnt_prdt}")

    if args.test_auth:
        cli._ensure_token()
        print("[OK] 인증 OK")

    if args.test_balance:
        b = cli.get_balance()
        if cli.market == "kr":
            print(f"예수금(KRW): {b['cash_krw']:,.0f}원")
            print(f"평가손익:    {b['total_pnl_krw']:,.0f}원")
        else:
            print(f"예수금(USD): ${b['cash_usd']:,.2f}")
            print(f"평가손익:    ${b['total_pnl_usd']:,.2f}")
        print(f"보유 {len(b['positions'])}종목")
        sym_c = "₩" if cli.market == "kr" else "$"
        for pos in b["positions"]:
            print(f"  {pos['symbol']:6s} {pos['qty']:>4d}주 @{sym_c}{pos['avg_price']:,.2f} -> {sym_c}{pos['cur_price']:,.2f}")

    if args.test_price:
        px = cli.get_price(args.test_price)
        print(px)

    if args.test_order:
        sym, qty = args.test_order[0], int(args.test_order[1])
        px = cli.get_price(sym)
        if not px:
            print("[FAIL] 가격 조회 실패")
            return
        if cli.market == "kr":
            order_px = int(px["last"] * 0.95)   # KR 은 정수 가격, 호가단위는 place_order 내부에서 적용
            sym_c = "₩"
        else:
            order_px = round(px["last"] * 0.95, 2)
            sym_c = "$"
        print(f"테스트 매수: {sym} {qty}주 @{sym_c}{order_px} (현재가 {sym_c}{px['last']})")
        r = cli.place_order(sym, qty, side="BUY", order_type="LIMIT", price=order_px)
        print(r)


if __name__ == "__main__":
    _cli()
