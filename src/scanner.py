# -*- coding: utf-8 -*-
"""
종목 스캔 엔진 (메인 스레드 + TRQueue 기반)

동작 흐름
─────────────────────────────────────────────────────────────────
Phase 1 (최초 or 탐색 조건 변경 후)
  ① opt10030 TR로 거래량 상위 top_n 종목 코드 수집
  ② 일봉 배치 조회 (TRQueue, 250ms 간격)
     - 캐시(15분 TTL) 있는 종목은 즉시 처리 (TR 호출 없음)
  ③ 상위 N종목 목록을 top_codes_cache.json 에 저장

Phase 2 (수동 재스캔)
  ① 저장된 상위 N종목만 일봉 갱신
  ② 조건 평가 → 결과 발행
─────────────────────────────────────────────────────────────────
TR 호출은 kiwoom.tr_queue(TRQueue) 를 통해 메인 스레드에서 순차 실행.
QThread 사용 없음.
"""

import json
import os
import time
from datetime import datetime

from PyQt5.QtCore import QTimer

from technical_analysis import TechnicalAnalysis

# ── 상수 ─────────────────────────────────────────────────────────────────────
_SCREEN_BASE       = 3000              # 실시간 등록 화면번호 시작
_MAX_PER_SCREEN    = 100               # 화면당 최대 등록 종목
_CANDLE_COUNT      = 400               # 일봉 사용 개수 (캐시 용량·메모리 절감. EMA 448 기능을 다시 쓰려면 600으로)
_CANDLE_TTL        = 900               # 메모리 캐시 유효 시간 (초, 15분)
_CANDLE_FILE_TTL   = 86400             # 파일 캐시 유효 시간 (초, 24시간)
_INVESTOR_TTL      = 900               # 수급 메모리 캐시 유효 시간 (초, 15분)
_INVESTOR_FILE_TTL = 86400             # 수급 파일 캐시 유효 시간 (초, 24시간)
_INVESTOR_COUNT    = 20                # 수급 조회 일수
_RT_FIDS           = "10;13"           # 현재가(10); 누적거래량(13)
_RT_EVAL_INTERVAL_MS = 1500            # 실시간 재평가 묶음 주기 (ms)
_TOP_CODES_FILE    = "top_codes_cache.json"
_CANDLE_CACHE_FILE = "candle_cache.json"
_INVESTOR_CACHE_FILE = "investor_cache.json"

# ── 모듈 레벨 공유 캐시 ───────────────────────────────────────────────────────
CANDLE_CACHE:   dict = {}   # code → {"data": list, "ts": float}
INVESTOR_CACHE: dict = {}   # code → {"data": list, "ts": float}
RT_CACHE:       dict = {}   # code → (price: int, cum_vol: int)
_candle_file_loaded   = False   # 파일 캐시 1회 로드 여부
_investor_file_loaded = False


# ── 캔들 캐시 파일 I/O ─────────────────────────────────────────────────────────
def _load_candle_cache_from_file():
    """프로그램 시작 시 파일에서 캔들 캐시를 메모리로 로드."""
    global CANDLE_CACHE
    try:
        if not os.path.exists(_CANDLE_CACHE_FILE):
            return
        with open(_CANDLE_CACHE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        now = time.time()
        loaded = 0
        for code, entry in raw.items():
            # 24시간 이내 데이터만 로드
            if now - entry.get("ts", 0) < _CANDLE_FILE_TTL:
                # 이전 버전(600봉) 캐시도 사용 개수만큼만 유지 → 메모리·다음 저장 용량 절감
                entry["data"] = (entry.get("data") or [])[:_CANDLE_COUNT]
                CANDLE_CACHE[code] = entry
                loaded += 1
        print(f"[캔들캐시] 파일에서 {loaded}개 로드 ({len(raw) - loaded}개 만료 제거)")
    except Exception as e:
        print(f"[캔들캐시] 파일 로드 실패: {e}")


def _save_candle_cache_to_file(top_codes: list):
    """상위 N 종목의 캔들만 파일로 저장 (재시작 후 재사용)."""
    try:
        to_save = {
            code: CANDLE_CACHE[code]
            for code in top_codes
            if code in CANDLE_CACHE
        }
        with open(_CANDLE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(to_save, f, ensure_ascii=False)
        print(f"[캔들캐시] {len(to_save)}개 파일 저장 완료")
    except Exception as e:
        print(f"[캔들캐시] 파일 저장 실패: {e}")


# ── 수급 캐시 파일 I/O ─────────────────────────────────────────────────────────
def _load_investor_cache_from_file():
    """프로그램 시작 시 파일에서 수급 캐시를 메모리로 로드."""
    global INVESTOR_CACHE, _investor_file_loaded
    try:
        if not os.path.exists(_INVESTOR_CACHE_FILE):
            return
        with open(_INVESTOR_CACHE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        now = time.time()
        loaded = 0
        for code, entry in raw.items():
            if now - entry.get("ts", 0) < _INVESTOR_FILE_TTL:
                INVESTOR_CACHE[code] = entry
                loaded += 1
        print(f"[수급캐시] 파일에서 {loaded}개 로드 ({len(raw) - loaded}개 만료 제거)")
    except Exception as e:
        print(f"[수급캐시] 파일 로드 실패: {e}")
    finally:
        _investor_file_loaded = True


def _save_investor_cache_to_file(top_codes: list):
    """상위 N 종목의 수급 데이터만 파일로 저장."""
    try:
        to_save = {
            code: INVESTOR_CACHE[code]
            for code in top_codes
            if code in INVESTOR_CACHE
        }
        with open(_INVESTOR_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(to_save, f, ensure_ascii=False)
        print(f"[수급캐시] {len(to_save)}개 파일 저장 완료")
    except Exception as e:
        print(f"[수급캐시] 파일 저장 실패: {e}")


# ── 조건 지문 (fingerprint) ────────────────────────────────────────────────────
def _get_fingerprint(conditions: dict) -> str:
    """랭킹에 영향을 주는 조건(시장·종목수)으로 지문 생성.

    EMA 하한밴드 모드에서는 top_n 대신 'emaband' 태그를 사용하여
    일반 top-N 캐시와 충돌하지 않도록 구분한다.
    """
    market = conditions.get("market", "both")
    # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
    # if conditions.get("ema_band_enabled"):
        # return f"{market}_emaband"
    # if conditions.get("ma_breakout_enabled"):
        # return f"{market}_mabreakout"
    # [EMA밴드·MA돌파 주석] END
    return f"{market}_{conditions.get('top_n', 300)}"


# ── 상위 종목 캐시 I/O ─────────────────────────────────────────────────────────
def _load_top_codes_cache() -> tuple:
    """(codes: list, fingerprint: str) 반환."""
    try:
        if os.path.exists(_TOP_CODES_FILE):
            with open(_TOP_CODES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("codes", []), data.get("fingerprint", "")
    except Exception:
        pass
    return [], ""


def _save_top_codes_cache(codes: list, fingerprint: str):
    try:
        with open(_TOP_CODES_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {"codes": codes, "ts": time.time(), "fingerprint": fingerprint},
                f, ensure_ascii=False,
            )
    except Exception:
        pass


def _make_row(code: str, name: str, price: int, ev: dict) -> dict:
    return {
        "code":                 code,
        "name":                 name,
        "price":                price,
        "rsi":                  ev.get("rsi"),
        "ma":                   ev.get("ma"),
        "ma_short":             ev.get("ma_short"),
        "volume_ratio":         ev.get("volume_ratio"),
        "breakout":             ev.get("breakout_ok", False),
        "rsi_ok":               ev.get("rsi_ok", False),
        "ma_ok":                ev.get("ma_ok", False),
        "volume_ok":            ev.get("volume_ok", False),
        "supply_ok":            ev.get("supply_ok", False),
        "supply_data_available": ev.get("supply_data_available", True),
        "trading_value":        ev.get("trading_value"),
        "trading_value_ratio":  ev.get("trading_value_ratio"),
        "trading_value_ok":     ev.get("trading_value_ok", False),
        "trend_ok":             ev.get("trend_ok", False),
        "pullback_ok":          ev.get("pullback_ok", False),
        "price_floor_ok":       ev.get("price_floor_ok", False),
        "strength_ok":          ev.get("strength_ok", False),
        "rebound_ok":           ev.get("rebound_ok", False),
        "ref_candle_ok":        ev.get("ref_candle_ok", False),
        "ref_candle_found":     ev.get("ref_candle_found", False),
        "close_above_prev_ok":  ev.get("close_above_prev_ok", False),
        "near_high_support_ok": ev.get("near_high_support_ok", False),
        # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
        # "ema_band":             ev.get("ema_band"),
        # "ema_val":              ev.get("ema_val"),
        # "ema_band_ok":          ev.get("ema_band_ok", False),
        # "ma_breakout_ok":       ev.get("ma_breakout_ok", False),
        # "ma_breakout_break224": ev.get("ma_breakout_break224", False),
        # "ma_breakout_break448": ev.get("ma_breakout_break448", False),
        # [EMA밴드·MA돌파 주석] END
    }


def _has_meaningful_investor_data(data: list) -> bool:
    if not data:
        return False
    return any(
        (row.get("foreign", 0) or row.get("institution", 0))
        for row in data
    )


# ─────────────────────────────────────────────────────────────────────────────
class Scanner:
    """
    메인 스레드 기반 종목 탐색 컨트롤러

    Callbacks (모두 선택)
    ─────────────────────
    log_cb(msg: str)
    progress_cb(phase: str, done: int, total: int, name: str)
    result_cb(results: list[dict])
    done_cb()          스캔 완료(평가 직후)
    """

    _file_cache_loaded = False            # 클래스 레벨 플래그 (프로세스 내 1회)

    def __init__(self, kiwoom, config,
                 log_cb=None, progress_cb=None, result_cb=None, done_cb=None):
        self.kiwoom       = kiwoom
        self.config       = config
        self._log_cb      = log_cb
        self._progress_cb = progress_cb
        self._result_cb   = result_cb
        self._done_cb     = done_cb

        self._is_running   = False
        self._is_scanning  = False
        self._cancelled    = False
        self._phase        = "idle"   # "phase1" | "phase2" | "phase3" | "idle"
        self._scan_started_at = None

        self._top_codes: list  = []
        self._avg_volumes: dict = {}
        self._tr_total = 0
        self._tr_done  = 0
        self._tr_failed = 0
        self._registered_screens: list = []
        self._registered_codes: set = set()
        self._watch_codes: list = []
        self._watch_set: set = set()
        self._results: dict = {}      # code → row (현재 조건 만족 종목)
        self._rt_dirty: set = set()   # 실시간 값이 바뀌어 재평가가 필요한 종목

        # opt10030 수집 상태
        self._opt10030_target = 0
        self._opt10030_params: dict = {}
        self._opt10030_codes: list = []
        self._opt10030_pages = 0

        # Phase3: 수급 조회 상태
        self._investor_total = 0
        self._investor_done  = 0

        self._rt_eval_timer = QTimer()
        self._rt_eval_timer.setSingleShot(True)
        self._rt_eval_timer.timeout.connect(self._reevaluate_realtime)

        self._ta = TechnicalAnalysis()
        self.kiwoom.on_real_data_callback = self._on_realtime

        # 프로세스 내 최초 1회: 파일 캐시 → 메모리 로드
        if not Scanner._file_cache_loaded:
            _load_candle_cache_from_file()
            _load_investor_cache_from_file()
            Scanner._file_cache_loaded = True

    # ── 외부 인터페이스 ────────────────────────────────────────────────────────
    def start(self):
        """자동탐색 시작.

        매번 서버에서 1차 선별(Phase1)을 다시 수행한다.
        """
        if self._is_running:
            return
        self._is_running = True
        self._cancelled = False

        self._log("[Phase1] 탐색 시작 -> 서버 1차 선별 실행")
        self._run_phase1()

    def stop(self):
        """자동탐색 중지."""
        self._is_running  = False
        self._is_scanning = False
        self._cancelled   = True
        self._phase       = "idle"
        self._scan_started_at = None
        self._rt_eval_timer.stop()
        self._rt_dirty.clear()
        self.kiwoom.tr_queue.clear()    # 대기 중인 TR 모두 제거
        self._unregister_realtime()
        self._log("자동탐색 중지")

    def is_running(self) -> bool:
        return self._is_running

    def is_scanning(self) -> bool:
        return self._is_scanning

    def get_scan_elapsed_seconds(self) -> int:
        if not self._is_scanning or self._scan_started_at is None:
            return 0
        return max(0, int(time.time() - self._scan_started_at))

    # ── Phase 1: 종목 수집 (거래량 상위 or 전체) ──────────────────────────────
    def _run_phase1(self):
        if not self._is_scanning:
            self._scan_started_at = time.time()
        self._phase       = "phase1"
        self._is_scanning = True
        self._avg_volumes = {}

        conditions = self.config.get_scan()
        # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
        # if conditions.get("ema_band_enabled") or conditions.get("ma_breakout_enabled"):
            # # 전체 종목 스캔 모드
            # self._start_all_codes_fetch()
        # else:
            # self._start_opt10030_fetch()
        # [EMA밴드·MA돌파 주석] END
        self._start_opt10030_fetch()

    # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
    # def _start_all_codes_fetch(self):
        # """EMA 하한밴드 모드 전용 — TR 없이 GetCodeListByMarket으로 전체 종목 수집.

        # 코스피(0) / 코스닥(10) 종목코드를 직접 읽어와 _top_codes에 저장한 뒤
        # Phase2(일봉 일괄 조회)로 즉시 진행한다.
        # """
        # market = self.config.get("scan", "market") or "both"
        # market_map = {
            # "kospi":  ["0"],
            # "kosdaq": ["10"],
            # "both":   ["0", "10"],
        # }
        # target_markets = market_map.get(market, ["0", "10"])

        # codes: list = []
        # for m in target_markets:
            # m_codes = self.kiwoom.get_code_list_by_market(m)
            # codes.extend(m_codes)

        # if self._progress_cb:
            # self._progress_cb("전체 종목 수집", len(codes), len(codes), "")

        # self._top_codes = codes
        # fp = _get_fingerprint(self.config.get_scan())
        # _save_top_codes_cache(self._top_codes, fp)
        # conds = self.config.get_scan()
        # mode_name = "EMA 하한밴드" if conds.get("ema_band_enabled") else "MA 상향 돌파"
        # self._log(
            # f"[Phase1] {mode_name} 모드 — 전체 종목 {len(self._top_codes)}개 수집"
            # f" (시장: {market}, 지문: {fp})"
        # )
        # self._run_phase2()
    # [EMA밴드·MA돌파 주석] END

    @staticmethod
    def _build_opt10030_params(market: str) -> dict:
        """market 설정 → opt10030 기본 파라미터 자동 생성."""
        market_code = {"kospi": "001", "kosdaq": "101"}.get(market, "000")
        return {
            "시장구분":     market_code,  # 000=전체, 001=코스피, 101=코스닥
            "정렬구분":     "1",          # 1=거래량순
            "관리종목포함": "1",          # 1=미포함
            "신용구분":     "0",          # 0=전체
            "거래량구분":   "5",          # 5만주 이상
            "종목조건":     "1",          # 1=관리종목 제외
            "대상":         "0",          # 0=전체
            "가격조건":     "0",          # 0=전체
            "거래대금조건": "0",          # 0=전체
        }

    def _start_opt10030_fetch(self):
        """opt10030로 거래량 상위 top_n 종목 코드 수집."""
        params = self.config.get("scan", "opt10030_params") or {}
        if not params:
            market = self.config.get("scan", "market") or "both"
            params = self._build_opt10030_params(market)
            self._log(f"[Phase1] opt10030_params 미설정 → market='{market}' 기본값 사용")

        self._opt10030_target = int(self.config.get("scan", "top_n") or 300)
        self._opt10030_params = params   # 결정된 params 저장 (다음 페이지에서 재사용)
        self._opt10030_codes = []
        self._opt10030_pages = 0
        self._request_opt10030_page(prev_next=0)

    def _request_opt10030_page(self, prev_next=0):
        if self._cancelled:
            return
        self._opt10030_pages += 1
        params = self._opt10030_params
        self.kiwoom.tr_queue.enqueue(
            self.kiwoom.get_volume_top_opt10030,
            lambda result, pn=prev_next: self._on_opt10030_page(result),
            params, prev_next,
        )

    def _on_opt10030_page(self, result: dict):
        if self._cancelled:
            return

        rows = (result or {}).get("rows", []) or []
        next_flag = str((result or {}).get("next", "")).strip().upper()

        for row in rows:
            code = (row.get("code") or "").strip()
            if code:
                self._opt10030_codes.append(code)

        done = min(len(self._opt10030_codes), self._opt10030_target)
        if self._progress_cb:
            name = rows[-1].get("name", "") if rows else ""
            self._progress_cb("거래량 상위 수집", done, self._opt10030_target, name)

        has_next = next_flag in ("Y", "2", "TRUE", "T", "1")
        if done < self._opt10030_target and has_next:
            self._request_opt10030_page(prev_next="Y")
            return

        # Phase1 완료 → 상위 N 확정 후 Phase2 진행
        self._top_codes = self._opt10030_codes[: self._opt10030_target]
        fp = _get_fingerprint(self.config.get_scan())
        _save_top_codes_cache(self._top_codes, fp)
        self._log(f"[Phase1] opt10030 완료 → 상위 {len(self._top_codes)}종목 저장 (지문 {fp})")

        self._run_phase2()

    # ── Phase 2: 상위 N종목 일봉 갱신 ────────────────────────────────────────
    def _run_phase2(self):
        if not self._is_scanning:
            self._scan_started_at = time.time()
        self._log(f"[Phase2] 상위 {len(self._top_codes)}종목 일봉 갱신")
        self._phase        = "phase2"
        self._is_scanning  = True
        self._avg_volumes  = {}
        self._start_fetch(self._top_codes)

    # ── 공통 fetch 로직 (TRQueue 기반) ───────────────────────────────────────
    def _start_fetch(self, codes: list):
        """
        일봉을 TRQueue 로 순차 조회.
        캐시(15분) 유효한 종목은 즉시 처리 (TR 호출 없음).
        """
        self._tr_done  = 0
        self._tr_failed = 0
        self._avg_volumes = {}

        now      = time.time()
        uncached = []
        for code in codes:
            entry = CANDLE_CACHE.get(code)
            if entry and (now - entry["ts"]) < _CANDLE_TTL:
                # 캐시 hit → 즉시 처리 (TR 없음)
                self._process_candle(code, entry["data"])
            else:
                uncached.append(code)

        cached_cnt = len(codes) - len(uncached)
        self._tr_total = len(uncached)
        self._log(
            f"[TR] 일봉 {len(uncached)}개 조회 예정"
            f" (캐시 재사용 {cached_cnt}개)"
        )

        if not uncached:
            self._on_all_fetched()
            return

        # TRQueue 에 일괄 enqueue (내부에서 250ms 간격 순차 실행)
        for code in uncached:
            self.kiwoom.tr_queue.enqueue(
                self.kiwoom.get_daily_candles,
                # lambda default-arg 캡처로 클로저 버그 방지
                lambda candles, c=code: self._on_tr_callback(c, candles),
                code, _CANDLE_COUNT,
            )

    def _on_tr_callback(self, code: str, candles):
        """TRQueue 콜백 — 일봉 TR 수신 후 호출됨 (메인 스레드)."""
        if self._cancelled:
            return

        if candles:
            CANDLE_CACHE[code] = {"data": candles, "ts": time.time()}
            self._process_candle(code, candles)
        else:
            # TR 실패(타임아웃·조회제한) → 이전 캐시가 있으면 그것으로 평가
            self._tr_failed += 1
            old = CANDLE_CACHE.get(code)
            self._process_candle(code, old["data"] if old else [])

        self._tr_done += 1
        name  = self.kiwoom.get_stock_name_from_cache(code) or code
        phase = "일봉 조회" if self._phase == "phase2" else "전체 스캔"
        if self._progress_cb:
            self._progress_cb(phase, self._tr_done, self._tr_total, name)

        if self._tr_done >= self._tr_total:
            self._on_all_fetched()

    def _process_candle(self, code: str, candles: list):
        """일봉에서 평균 거래량 추출 (랭킹용)."""
        if candles and len(candles) > 1:
            vols = [c.get("volume", 0) for c in candles[1:21]]
            self._avg_volumes[code] = sum(vols) / len(vols) if vols else 0
        else:
            self._avg_volumes[code] = 0

    def _on_all_fetched(self):
        """일봉 fetch 완료 후 — 수급 조건 활성 시 Phase3 진입, 아니면 바로 평가."""
        if self._cancelled:
            return

        if self._tr_failed:
            self._log(
                f"[경고] 일봉 조회 실패 {self._tr_failed}/{self._tr_total}종목"
                f" (응답 없음·조회제한) → 이전 캐시 또는 데이터 없음으로 평가"
            )

        # 캔들 캐시 파일 저장 (상위 N만)
        _save_candle_cache_to_file(self._top_codes)

        conditions = self.config.get_scan()
        if conditions.get("supply_enabled"):
            # Phase3: 수급 데이터 조회
            self._run_phase3()
        else:
            self._is_scanning = False
            self._phase       = "idle"
            self._scan_started_at = None
            self._evaluate_and_emit()
            if self._done_cb:
                self._done_cb()

    # ── Phase 3: 수급 데이터 조회 (opt10059) ──────────────────────────────
    def _run_phase3(self):
        self._phase = "phase3"
        self._log(f"[Phase3] {len(self._top_codes)}종목 수급 데이터 조회 시작")
        self._start_investor_fetch(self._top_codes)

    def _start_investor_fetch(self, codes: list):
        """
        수급 데이터(opt10059)를 TRQueue로 순차 조회.
        캐시(15분) 유효한 종목은 TR 호출 없음.
        """
        self._investor_done = 0
        now = time.time()
        uncached = []
        for code in codes:
            entry = INVESTOR_CACHE.get(code)
            if entry and (now - entry["ts"]) < _INVESTOR_TTL:
                pass  # 캐시 hit (데이터 유무 불문, TTL 내 수신된 응답이면 재사용)
            else:
                uncached.append(code)

        self._investor_total = len(uncached)
        cached_cnt = len(codes) - len(uncached)
        self._log(
            f"[TR] 수급 {len(uncached)}개 조회 예정"
            f" (캐시 재사용 {cached_cnt}개)"
        )

        if not uncached:
            self._on_all_investor_fetched()
            return

        for code in uncached:
            self.kiwoom.tr_queue.enqueue(
                self.kiwoom.get_investor_data,
                lambda data, c=code: self._on_investor_tr_callback(c, data),
                code, _INVESTOR_COUNT,
            )

    def _on_investor_tr_callback(self, code: str, data):
        """opt10059 TR 콜백."""
        if self._cancelled:
            return

        if data:  # 빈 응답이 아니면 항상 캐시 (0값 포함)
            INVESTOR_CACHE[code] = {"data": data, "ts": time.time()}

        self._investor_done += 1
        name  = self.kiwoom.get_stock_name_from_cache(code) or code
        if self._progress_cb:
            self._progress_cb("수급 조회", self._investor_done, self._investor_total, name)

        if self._investor_done >= self._investor_total:
            self._on_all_investor_fetched()

    def _on_all_investor_fetched(self):
        """수급 fetch 완료 후 조건 평가 및 결과 발행."""
        if self._cancelled:
            return

        _save_investor_cache_to_file(self._top_codes)
        cached_count = sum(1 for code in self._top_codes if code in INVESTOR_CACHE)
        meaningful_count = sum(
            1 for code in self._top_codes
            if _has_meaningful_investor_data((INVESTOR_CACHE.get(code) or {}).get("data") or [])
        )
        self._log(
            f"[Phase3] 수급 수신: {cached_count}종목 캐시됨"
            f" / 의미있는 데이터: {meaningful_count}종목"
            f" / 전체: {len(self._top_codes)}종목"
        )
        if self._top_codes and meaningful_count == 0:
            self._log("[경고] 수급 데이터가 전 종목에서 0으로 들어왔습니다. opt10059 필드명 또는 입력값 확인이 필요합니다.")
        elif meaningful_count > 0:
            # 외국인/기관 오늘(최신) 값 분포 요약
            f_pos = f_zero = f_neg = 0
            i_pos = i_zero = i_neg = 0
            for code in self._top_codes:
                data = (INVESTOR_CACHE.get(code) or {}).get("data") or []
                if not data:
                    continue
                fv = data[0].get("foreign", 0) or 0
                iv = data[0].get("institution", 0) or 0
                if fv > 0:   f_pos  += 1
                elif fv < 0: f_neg  += 1
                else:        f_zero += 1
                if iv > 0:   i_pos  += 1
                elif iv < 0: i_neg  += 1
                else:        i_zero += 1
            self._log(
                f"[수급분포] 외국인 순매수:{f_pos} / 순매도:{f_neg} / 없음(ETF등):{f_zero}  |"
                f"  기관 순매수:{i_pos} / 순매도:{i_neg} / 없음:{i_zero}"
            )

        self._is_scanning = False
        self._phase       = "idle"
        self._scan_started_at = None
        self._evaluate_and_emit()
        if self._done_cb:
            self._done_cb()

    def _evaluate_code(self, code: str, conditions: dict):
        """단일 종목 조건 평가 → (name, price, ev)"""
        name    = self.kiwoom.get_stock_name_from_cache(code) or code
        entry   = CANDLE_CACHE.get(code)
        candles = entry["data"] if entry else []
        rt      = RT_CACHE.get(code)
        price     = rt[0] if rt else (candles[0].get("close",  0) if candles else 0)
        today_vol = rt[1] if rt else (candles[0].get("volume", 0) if candles else 0)

        inv_entry     = INVESTOR_CACHE.get(code)
        investor_data = inv_entry["data"] if inv_entry else []

        ev = self._ta.evaluate(candles, price, today_vol, conditions,
                               investor_data=investor_data)
        return name, price, ev

    def _evaluate_and_emit(self):
        """전체 상위 N 종목 평가 (스캔 완료 / 조건 변경 시)."""
        conditions = self.config.get_scan()
        results    = []
        self._rt_eval_timer.stop()
        self._rt_dirty.clear()

        stat = {
            "rsi": 0, "ma": 0, "volume": 0, "breakout": 0,
            "supply": 0, "supply_foreign": 0, "supply_institution": 0,
            "trading_value": 0,
            "trend": 0, "pullback": 0, "price_floor": 0, "strength": 0, "rebound": 0,
            "ref_candle": 0, "close_above_prev": 0, "near_high_support": 0,
            # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
            # "ema_band": 0,
            # "ma_breakout": 0,
            # # EMA 하한밴드 세부 진단 카운터
            # "ema_no_data": 0,    # 데이터 부족 (band224 or EMA448 계산 불가)
            # "ema_bullish": 0,    # ① 양봉
            # "ema_between": 0,    # ② band224 ≤ close ≤ EMA448
            # "ema_prev": 0,       # ③ 이전 N봉 모두 기준밴드 아래
            # [EMA밴드·MA돌파 주석] END
        }

        for code in self._top_codes:
            name, price, ev = self._evaluate_code(code, conditions)
            if conditions.get("rsi_enabled")           and ev.get("rsi_ok"):               stat["rsi"]                += 1
            if conditions.get("ma_enabled")            and ev.get("ma_ok"):                stat["ma"]                 += 1
            if conditions.get("volume_enabled")        and ev.get("volume_ok"):            stat["volume"]             += 1
            if conditions.get("breakout_enabled")      and ev.get("breakout_ok"):          stat["breakout"]           += 1
            if conditions.get("supply_enabled"):
                if ev.get("supply_ok"):                                                     stat["supply"]             += 1
                if ev.get("supply_foreign_ok"):                                             stat["supply_foreign"]     += 1
                if ev.get("supply_institution_ok"):                                         stat["supply_institution"] += 1
            if conditions.get("trading_value_enabled") and ev.get("trading_value_ok"):     stat["trading_value"]      += 1
            if conditions.get("trend_enabled")       and ev.get("trend_ok"):              stat["trend"]              += 1
            if conditions.get("pullback_enabled")    and ev.get("pullback_ok"):           stat["pullback"]           += 1
            if conditions.get("price_floor_enabled") and ev.get("price_floor_ok"):        stat["price_floor"]        += 1
            if conditions.get("strength_enabled")    and ev.get("strength_ok"):           stat["strength"]           += 1
            if conditions.get("rebound_enabled")          and ev.get("rebound_ok"):           stat["rebound"]           += 1
            if conditions.get("ref_candle_pullback_enabled") and ev.get("ref_candle_ok"):    stat["ref_candle"]        += 1
            if conditions.get("close_above_prev_enabled")    and ev.get("close_above_prev_ok"): stat["close_above_prev"] += 1
            if conditions.get("near_high_support_enabled")   and ev.get("near_high_support_ok"): stat["near_high_support"] += 1
            # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
            # if conditions.get("ma_breakout_enabled")         and ev.get("ma_breakout_ok"):        stat["ma_breakout"]       += 1
            # if conditions.get("ema_band_enabled"):
                # if ev.get("ema_band_ok"):
                    # stat["ema_band"] += 1
                # # 세부 진단: 어느 조건에서 막히는지 추적
                # b224 = ev.get("ema_val")
                # e448 = ev.get("ema_band")
                # if b224 is None or e448 is None:
                    # stat["ema_no_data"] += 1
                # else:
                    # candles_ev = CANDLE_CACHE.get(code, {}).get("data") or []
                    # if candles_ev:
                        # cl = float(candles_ev[0].get("close", 0) or 0)
                        # op = float(candles_ev[0].get("open",  0) or 0)
                        # if cl > op:
                            # stat["ema_bullish"] += 1
                        # if b224 <= cl <= e448:
                            # stat["ema_between"] += 1
            # [EMA밴드·MA돌파 주석] END

            if ev["match"]:
                results.append(_make_row(code, name, price, ev))

        # 조건 만족 종목만 실시간 감시 (목록이 바뀐 경우에만 재등록)
        self._results = {r["code"]: r for r in results}
        self._watch_codes = [r["code"] for r in results]
        self._watch_set = set(self._watch_codes)
        self._register_realtime(self._watch_codes)

        total = len(self._top_codes)
        stat_parts = []
        if conditions.get("rsi_enabled"):           stat_parts.append(f"RSI:{stat['rsi']}/{total}")
        if conditions.get("ma_enabled"):            stat_parts.append(f"MA:{stat['ma']}/{total}")
        if conditions.get("volume_enabled"):        stat_parts.append(f"거래량:{stat['volume']}/{total}")
        if conditions.get("breakout_enabled"):      stat_parts.append(f"돌파:{stat['breakout']}/{total}")
        if conditions.get("supply_enabled"):
            sub = []
            foreign_days = int(conditions.get("foreign_consec_days", 3))
            if foreign_days > 0:
                sub.append(f"외국인{foreign_days}일:{stat['supply_foreign']}/{total}")
            if conditions.get("institution_turnover_enabled", True):
                sub.append(f"기관전환:{stat['supply_institution']}/{total}")
            sub_str = f"({', '.join(sub)})" if sub else ""
            stat_parts.append(f"수급:{stat['supply']}/{total} {sub_str}")
        if conditions.get("trading_value_enabled"): stat_parts.append(f"거래대금:{stat['trading_value']}/{total}")
        if conditions.get("trend_enabled"):        stat_parts.append(f"추세:{stat['trend']}/{total}")
        if conditions.get("pullback_enabled"):     stat_parts.append(f"눌림:{stat['pullback']}/{total}")
        if conditions.get("price_floor_enabled"):  stat_parts.append(f"하락방지:{stat['price_floor']}/{total}")
        if conditions.get("strength_enabled"):     stat_parts.append(f"힘유지:{stat['strength']}/{total}")
        if conditions.get("rebound_enabled"):            stat_parts.append(f"반등:{stat['rebound']}/{total}")
        if conditions.get("ref_candle_pullback_enabled"): stat_parts.append(f"기준봉눌림:{stat['ref_candle']}/{total}")
        if conditions.get("close_above_prev_enabled"):    stat_parts.append(f"전일종가초과:{stat['close_above_prev']}/{total}")
        if conditions.get("near_high_support_enabled"):   stat_parts.append(f"고점지지:{stat['near_high_support']}/{total}")
        # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
        # if conditions.get("ma_breakout_enabled"):          stat_parts.append(f"MA돌파:{stat['ma_breakout']}/{total}")
        # if conditions.get("ema_band_enabled"):
            # stat_parts.append(f"EMA밴드:{stat['ema_band']}/{total}")
        # [EMA밴드·MA돌파 주석] END
        if stat_parts:
            self._log(f"[평가] 조건별 통과: {', '.join(stat_parts)}")
        # [EMA밴드·MA돌파 주석] START ─ 사용 안 함 (주석 처리)
        # # EMA 하한밴드 세부 진단 로그 (활성화 시)
        # if conditions.get("ema_band_enabled"):
            # self._log(
                # f"[EMA밴드 진단] "
                # f"데이터부족:{stat['ema_no_data']} | "
                # f"양봉:{stat['ema_bullish']}/{total - stat['ema_no_data']} | "
                # f"밴드사이:{stat['ema_between']}/{total - stat['ema_no_data']} | "
                # f"최종통과:{stat['ema_band']}/{total}"
            # )
        # [EMA밴드·MA돌파 주석] END
        self._log(f"[평가] 조건 만족 {len(results)}개 / {total}개")
        if self._result_cb:
            self._result_cb(results)

    def apply_new_conditions(self):
        """설정 저장 후 호출 — 캐시 데이터로 조건 재평가.
        수급 조건이 활성화되어 있고 신선한 수급 데이터가 없는 종목이 있으면 Phase3를 실행.
        """
        if not self._is_running or self._is_scanning:
            return

        conditions = self.config.get_scan()
        if conditions.get("supply_enabled"):
            now = time.time()
            needs_fetch = any(
                not (
                    code in INVESTOR_CACHE
                    and (now - INVESTOR_CACHE[code].get("ts", 0)) < _INVESTOR_TTL
                    and _has_meaningful_investor_data(INVESTOR_CACHE[code].get("data") or [])
                )
                for code in self._top_codes
            )
            if needs_fetch:
                self._log("[설정] 수급 조건 활성화 → 수급 데이터 새로 조회")
                self._is_scanning = True
                self._scan_started_at = time.time()
                self._run_phase3()
                return

        self._log("[설정] 변경된 조건으로 캐시 데이터 재평가")
        self._evaluate_and_emit()
        if self._done_cb:
            self._done_cb()

    # ── 실시간 등록/해제 ───────────────────────────────────────────────────────
    def _register_realtime(self, codes=None):
        codes = codes or []
        # 감시 종목이 그대로면 해제/재등록하지 않음 (불필요한 API 호출·초기 시세 재전송 방지)
        if set(codes) == self._registered_codes and (self._registered_screens or not codes):
            return
        self._unregister_realtime()
        screens = []
        for i, start in enumerate(range(0, len(codes), _MAX_PER_SCREEN)):
            chunk = codes[start: start + _MAX_PER_SCREEN]
            sn    = str(_SCREEN_BASE + i)
            self.kiwoom.set_real_reg(sn, ";".join(chunk), _RT_FIDS, "0")
            screens.append(sn)
        self._registered_screens = screens
        self._registered_codes = set(codes)
        self._log(f"[실시간] {len(codes)}종목 등록 ({len(screens)}개 화면)")

    def _unregister_realtime(self):
        for sn in self._registered_screens:
            self.kiwoom.set_real_remove(sn, "ALL")
        self._registered_screens = []
        self._registered_codes = set()

    # ── 실시간 가격·거래량 수신 ──────────────────────────────────────────────
    def _on_realtime(self, code: str, price: int, cum_vol: int):
        RT_CACHE[code] = (price, cum_vol)
        if code not in self._watch_set:
            return
        self._rt_dirty.add(code)
        if not self._rt_eval_timer.isActive():
            self._rt_eval_timer.start(_RT_EVAL_INTERVAL_MS)

    def _reevaluate_realtime(self):
        """실시간 값이 바뀐 종목만 재평가 (TR 없음, 캐시 일봉 사용).

        전체 상위 N 종목을 매번 다시 계산하지 않고, 감시 종목 중
        시세가 들어온 종목만 평가해 결과 목록을 갱신한다.
        감시(실시간 등록) 목록은 전체 평가 때만 바뀌므로,
        잠시 조건에서 이탈한 종목도 다시 조건을 만족하면 재편입된다.
        """
        if not self._is_running or self._is_scanning or not self._rt_dirty:
            return

        dirty, self._rt_dirty = self._rt_dirty, set()
        conditions = self.config.get_scan()
        added = removed = 0
        for code in dirty:
            name, price, ev = self._evaluate_code(code, conditions)
            if ev["match"]:
                if code not in self._results:
                    added += 1
                self._results[code] = _make_row(code, name, price, ev)
            elif self._results.pop(code, None) is not None:
                removed += 1

        if added or removed:
            self._log(
                f"[실시간] 조건 변동: 편입 {added} / 이탈 {removed}"
                f" → 현재 {len(self._results)}종목"
            )
        if self._result_cb:
            self._result_cb(list(self._results.values()))

    # ── 유틸 ───────────────────────────────────────────────────────────────────
    def _log(self, msg: str):
        ts   = datetime.now().strftime("%H:%M:%S")
        full = f"[{ts}] {msg}"
        print(full)
        if self._log_cb:
            self._log_cb(full)
