from __future__ import annotations

import re
from typing import Any

from advisor.grader import normalize_symbol
from advisor.llm_client import LLMClient, LLMQuotaExceededError
from advisor.models import Direction, ParsedSignal

_TICKER_HINT_RE = re.compile(
    r"(?i)(\$?[A-Z]{2,10}(?:/?USDT|\.P|-PERP)?|\b(?:bitcoin|ethereum|solana|ripple|chainlink)\b)"
)
_SETUP_CUE_RE = re.compile(
    r"(?i)\b(long|short|buy|sell|entry|entries|sl|stop|tp|target|lev|leverage|cross|isolated)\b"
)

_SIGNAL_SYSTEM_PROMPT = (
    "You are a strict financial signal parser. Return ONLY a JSON object with keys: "
    "is_trade_signal (bool), ticker (string|null), direction ('LONG'|'SHORT'|null), "
    "entry_low (number|null), entry_high (number|null), stop_loss (number|null), "
    "take_profit (number|null), leverage (number|null), confidence (number 0..1), notes (string). "
    "If the text is not a concrete crypto perpetual trade setup, set is_trade_signal=false and confidence=0.0."
)

_DIR_RE = re.compile(r"(?i)\b(long|short|buy|sell)\b")
_TICKER_TOKEN_RE = re.compile(
    r"(?i)(?:\$([A-Z0-9]{2,12})\b|\b([A-Z0-9]{2,12})(?:/USDT|USDT\.P|USDT|-PERP)\b|\b(BTC|ETH|SOL|BNB|XRP|LINK|DOGE|PEPE|1000PEPE|ZEC|AVAX|ADA|SUI)\b)"
)
_ENTRY_RANGE_RE = re.compile(
    r"(?i)(?:entry(?:\s+points?)?(?:\s+at)?|enter|zone|@)\s*[:=]?\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:-|to)\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)"
)
_ENTRY_SINGLE_RE = re.compile(
    r"(?i)(?:entry(?:\s+points?)?(?:\s+at)?|enter|@)\s*[:=]?\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)"
)
_SL_RE = re.compile(r"(?i)(?:sl|stop\s*loss|stop)\s*[:=]?\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)")
_TP_RE = re.compile(r"(?i)(?:tp1?|take\s*profit|target)\s*[:=]?\s*\$?([0-9][0-9,]*(?:\.[0-9]+)?)")
_LEV_RE = re.compile(r"(?i)(?:lev(?:erage)?\s*[:=]?\s*)?([0-9]{1,3})\s*x\b")


def passes_signal_prefilter(text: str) -> bool:
    """Cheap deterministic pre-filter to drop non-signal group chatter before calling any LLM."""
    if not text or len(text.strip()) < 6:
        return False
    return bool(_TICKER_HINT_RE.search(text) and _SETUP_CUE_RE.search(text))


def _to_pos_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        cleaned = str(val).replace(",", "").strip() if isinstance(val, str) else val
        num = float(cleaned)
        return num if num > 0.0 and num == num else None
    except (TypeError, ValueError):
        return None


def validate_signal_payload(raw: dict[str, Any]) -> ParsedSignal:
    """Fail-closed schema validator for LLM JSON signal payloads."""
    if not isinstance(raw, dict):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)
    is_sig = raw.get("is_trade_signal")
    if not isinstance(is_sig, bool) or not is_sig:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    raw_dir = str(raw.get("direction") or "").strip().upper()
    if raw_dir not in ("LONG", "SHORT"):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)
    direction: Direction = "LONG" if raw_dir == "LONG" else "SHORT"

    raw_ticker = str(raw.get("ticker") or "").strip()
    norm_sym = normalize_symbol(raw_ticker)
    if norm_sym is None:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    try:
        conf = float(raw.get("confidence", 0.0))
    except (TypeError, ValueError):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)
    if not (0.0 <= conf <= 1.0):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    entry_low = _to_pos_float(raw.get("entry_low"))
    entry_high = _to_pos_float(raw.get("entry_high"))
    if entry_low is not None and entry_high is not None and entry_low > entry_high:
        entry_low, entry_high = entry_high, entry_low

    return ParsedSignal(
        is_trade_signal=True,
        raw_ticker=raw_ticker,
        symbol=norm_sym,
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=_to_pos_float(raw.get("stop_loss")),
        take_profit=_to_pos_float(raw.get("take_profit")),
        leverage=_to_pos_float(raw.get("leverage")),
        confidence=conf,
        notes=str(raw.get("notes") or "")[:240],
    )


def parse_signal_deterministic_fallback(text: str) -> ParsedSignal:
    """Regex fallback parser used when Gemini API key is omitted or offline CLI grading is run."""
    dir_m = _DIR_RE.search(text)
    tick_m = _TICKER_TOKEN_RE.search(text)
    if not dir_m or not tick_m:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    raw_dir = dir_m.group(1).upper()
    direction: Direction = "LONG" if raw_dir in ("LONG", "BUY") else "SHORT"
    raw_ticker = next((g for g in tick_m.groups() if g), "")
    symbol = normalize_symbol(raw_ticker)
    if not symbol:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    entry_low: float | None = None
    entry_high: float | None = None
    er_m = _ENTRY_RANGE_RE.search(text)
    if er_m:
        a = float(er_m.group(1).replace(",", ""))
        b = float(er_m.group(2).replace(",", ""))
        entry_low, entry_high = min(a, b), max(a, b)
    else:
        es_m = _ENTRY_SINGLE_RE.search(text)
        if es_m:
            v = float(es_m.group(1).replace(",", ""))
            entry_low = entry_high = v

    sl_m = _SL_RE.search(text)
    tp_m = _TP_RE.search(text)
    lev_m = _LEV_RE.search(text)

    sl_val = _to_pos_float(sl_m.group(1)) if sl_m else None
    tp_val = _to_pos_float(tp_m.group(1)) if tp_m else None
    lev_val = _to_pos_float(lev_m.group(1)) if lev_m else None

    score = 0.72
    if entry_low is not None:
        score += 0.10
    if sl_val is not None:
        score += 0.10
    if tp_val is not None:
        score += 0.05

    return ParsedSignal(
        is_trade_signal=True,
        raw_ticker=raw_ticker,
        symbol=symbol,
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=sl_val,
        take_profit=tp_val,
        leverage=lev_val,
        confidence=min(0.99, round(score, 2)),
        notes="deterministic_regex_parser",
    )


def extract_trade_signal(
    text: str,
    *,
    llm_client: LLMClient | None = None,
    allow_deterministic_fallback: bool = True,
    reraise_quota_error: bool = False,
) -> ParsedSignal:
    """Extract and validate a structured trade signal from raw Telegram/CLI text."""
    if not passes_signal_prefilter(text):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    if llm_client is not None:
        try:
            raw = llm_client.extract_json(_SIGNAL_SYSTEM_PROMPT, text, max_chars=2000)
            return validate_signal_payload(raw)
        except LLMQuotaExceededError:
            if reraise_quota_error:
                raise
            if not allow_deterministic_fallback:
                return ParsedSignal(is_trade_signal=False, confidence=0.0)
        except Exception:
            if not allow_deterministic_fallback:
                return ParsedSignal(is_trade_signal=False, confidence=0.0)

    return (
        parse_signal_deterministic_fallback(text)
        if allow_deterministic_fallback
        else ParsedSignal(is_trade_signal=False, confidence=0.0)
    )
