from __future__ import annotations

import math
import re
from typing import Any

from advisor.grader import normalize_symbol
from advisor.llm_client import LLMClient, LLMQuotaExceededError
from advisor.models import Direction, ParsedSignal

_TICKER_HINT_RE = re.compile(
    r"(?i)(\$?[A-Z]{2,10}(?:/?USDT|\.P|-PERP)?|\b(?:bitcoin|ethereum|solana|ripple|chainlink)\b)"
)
_SETUP_CUE_RE = re.compile(
    r"(?i)\b(long(?:ing)?|short(?:ing)?|buy(?:ing)?|sell(?:ing)?|ep|entry|entries|entry_price|sl|stop|stoploss|stop_loss|tp|target|take_profit|lev|leverage|cross|isolated)\b"
)

_SIGNAL_SYSTEM_PROMPT = (
    "You are a strict financial signal parser. Return ONLY a JSON object with keys: "
    "is_trade_signal (bool), ticker (string|null), direction ('LONG'|'SHORT'|null), "
    "entry_low (number|null), entry_high (number|null), stop_loss (number|null), "
    "take_profit (number|null), leverage (number|null), confidence (number 0..1), notes (string). "
    "If the text is not a concrete crypto perpetual trade setup, set is_trade_signal=false and confidence=0.0."
)

_NUM_TOKEN = r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?k?)(?![A-Za-z0-9_%])"
_DIR_RE = re.compile(r"(?i)\b(long(?:ing)?|short(?:ing)?|buy(?:ing)?|sell(?:ing)?)\b")
_TICKER_TOKEN_RE = re.compile(
    r"(?i)(?:\$([A-Z0-9]{2,12})\b|\b([A-Z0-9]{2,12})(?:/USDT|USDT\.P|USDT|-PERP)\b|\b(BTC|ETH|SOL|BNB|XRP|LINK|DOGE|PEPE|1000PEPE|ZEC|AVAX|ADA|SUI)\b)"
)
_ENTRY_RANGE_RE = re.compile(
    rf"(?i)(?:\b(?:ep|entry_price|entry(?:\s+points?)?(?:\s+at)?|enter|zone)\b|(?<![A-Za-z0-9_])@)\s*[:=\s]?\s*\$?{_NUM_TOKEN}\s*(?:-|to)\s*\$?{_NUM_TOKEN}"
)
_ENTRY_SINGLE_RE = re.compile(
    rf"(?i)(?:\b(?:ep|entry_price|entry(?:\s+points?)?(?:\s+at)?|enter)\b|(?<![A-Za-z0-9_])@)\s*[:=\s]?\s*\$?{_NUM_TOKEN}"
)
_SL_RE = re.compile(rf"(?i)\b(?:sl|stop_loss|stoploss|stop\s+loss|stop)\b\s*[:=\s]?\s*\$?{_NUM_TOKEN}")
_TP_RE = re.compile(rf"(?i)\b(?:tp1?|take_profit|take\s+profit|target)\b\s*[:=\s]?\s*\$?{_NUM_TOKEN}")
_PLAIN_NUM_RE = re.compile(rf"(?i)(?<![A-Za-z0-9_.])\$?{_NUM_TOKEN}")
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
        if isinstance(val, str):
            cleaned = val.strip().lstrip("$").rstrip(".,").replace(",", "")
            mult = 1.0
            if cleaned.lower().endswith("k"):
                mult = 1000.0
                cleaned = cleaned[:-1].strip()
            if not cleaned:
                return None
            num = float(cleaned) * mult
        else:
            num = float(val)
        return num if math.isfinite(num) and num > 0.0 else None
    except (TypeError, ValueError):
        return None


def _number_appears_in_text(val: float, text: str) -> bool:
    for match in _PLAIN_NUM_RE.finditer(text or ""):
        parsed = _to_pos_float(match.group(1))
        if parsed is not None and abs(parsed - val) <= max(1e-9, 1e-6 * max(abs(val), abs(parsed))):
            return True
    return False


def extract_explicit_levels(text: str) -> dict[str, float | None]:
    """Deterministically parse explicit EP/SL/TP labels (case-insensitive, commas and k/K suffixes)."""
    entry_low: float | None = None
    entry_high: float | None = None
    for er_m in _ENTRY_RANGE_RE.finditer(text):
        a = _to_pos_float(er_m.group(1))
        b = _to_pos_float(er_m.group(2))
        if a is not None and b is not None:
            entry_low, entry_high = min(a, b), max(a, b)
            break
    if entry_low is None:
        for es_m in _ENTRY_SINGLE_RE.finditer(text):
            v = _to_pos_float(es_m.group(1))
            if v is not None:
                entry_low = entry_high = v
                break

    sl_val: float | None = None
    for sl_m in _SL_RE.finditer(text):
        sl_val = _to_pos_float(sl_m.group(1))
        if sl_val is not None:
            break

    tp_val: float | None = None
    for tp_m in _TP_RE.finditer(text):
        tp_val = _to_pos_float(tp_m.group(1))
        if tp_val is not None:
            break

    return {
        "entry_low": entry_low,
        "entry_high": entry_high,
        "stop_loss": sl_val,
        "take_profit": tp_val,
    }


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
    direction: Direction = "LONG" if raw_dir.startswith(("LONG", "BUY")) else "SHORT"
    raw_ticker = next((g for g in tick_m.groups() if g), "")
    symbol = normalize_symbol(raw_ticker)
    if not symbol:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    levels = extract_explicit_levels(text)
    entry_low = levels["entry_low"]
    entry_high = levels["entry_high"]
    sl_val = levels["stop_loss"]
    tp_val = levels["take_profit"]
    lev_m = _LEV_RE.search(text)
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
    prefer_deterministic: bool = False,
) -> ParsedSignal:
    """Extract and validate a structured trade signal from raw Telegram/CLI text."""
    if not passes_signal_prefilter(text):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    anchor_text = text.split("\nExcerpt: ", 1)[1] if "\nExcerpt: " in text else text
    explicit = extract_explicit_levels(anchor_text)
    has_explicit_levels = any(v is not None for v in explicit.values())

    # Short-circuit explicit /grade or prefer_deterministic commands before calling LLM
    should_short_circuit = prefer_deterministic or text.lstrip().lower().startswith("/grade")
    if (
        should_short_circuit
        and allow_deterministic_fallback
        and not reraise_quota_error
        and explicit["entry_low"] is not None
        and explicit["stop_loss"] is not None
    ):
        det = parse_signal_deterministic_fallback(anchor_text)
        if det.is_trade_signal and det.symbol and det.direction:
            return det

    if llm_client is not None:
        try:
            raw = llm_client.extract_json(_SIGNAL_SYSTEM_PROMPT, text, max_chars=2000)
            parsed = validate_signal_payload(raw)
            if parsed.is_trade_signal and has_explicit_levels:
                # Anchor explicit labeled prices deterministically; keep LLM entry only if present in anchor_text
                if explicit["entry_low"] is not None:
                    e_lo, e_hi = explicit["entry_low"], explicit["entry_high"]
                else:
                    e_lo = (
                        parsed.entry_low
                        if (parsed.entry_low is not None and _number_appears_in_text(parsed.entry_low, anchor_text))
                        else None
                    )
                    e_hi = (
                        parsed.entry_high
                        if (parsed.entry_high is not None and _number_appears_in_text(parsed.entry_high, anchor_text))
                        else None
                    )
                return ParsedSignal(
                    is_trade_signal=parsed.is_trade_signal,
                    raw_ticker=parsed.raw_ticker,
                    symbol=parsed.symbol,
                    direction=parsed.direction,
                    entry_low=e_lo,
                    entry_high=e_hi,
                    stop_loss=explicit["stop_loss"] if explicit["stop_loss"] is not None else parsed.stop_loss,
                    take_profit=explicit["take_profit"] if explicit["take_profit"] is not None else parsed.take_profit,
                    leverage=parsed.leverage,
                    confidence=parsed.confidence,
                    notes=parsed.notes,
                )
            return parsed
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
