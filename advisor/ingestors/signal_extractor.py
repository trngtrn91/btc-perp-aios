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
    r"(?i)\b(long(?:ing)?|short(?:ing)?|buy(?:ing)?|sell(?:ing)?|ep|entry|entries|entry_price|sl|stop_loss|stoploss|stops?|tp|target|take_profit|lev|leverage|cross|isolated|cmp)\b"
)

MAX_IMAGE_BYTES = 5 * 1024 * 1024

_SIGNAL_SYSTEM_PROMPT = (
    "You are a strict financial signal parser. Return ONLY a JSON object with keys: "
    "is_trade_signal (bool), ticker (string|null), direction ('LONG'|'SHORT'|null), "
    "entry_low (number|null), entry_high (number|null), stop_loss (number|null), "
    "take_profit (number|null), leverage (number|null), confidence (number 0..1), notes (string). "
    "If the text is not a concrete crypto perpetual trade setup, set is_trade_signal=false and confidence=0.0."
)

_MULTIMODAL_SIGNAL_SYSTEM_PROMPT = (
    "You are a strict financial signal parser reading BOTH message caption text and an attached trading screenshot "
    "(e.g. a Binance Futures position card showing Symbol, Long/Short, Entry Price, Mark Price, Isolated/Cross Xx, "
    "Est. Liq. Price, OR a TradingView chart with price axis labels). "
    "Return ONLY a JSON object with keys: "
    "is_trade_signal (bool), ticker (string|null), direction ('LONG'|'SHORT'|null), "
    "entry_price (number|null), entry_low (number|null), entry_high (number|null), "
    "dca_levels (array of numbers), stop_loss (number|null), take_profit (number|null), "
    "leverage (number|null), has_legible_price_axis (bool), confidence (number 0..1), notes (string). "
    "Rules: "
    "1) If the caption says '@ CMP' or omits the primary entry while listing DCA levels like '2nd EP - 45600', "
    "read the primary entry_price from the screenshot's 'Entry Price' field (or legible chart label) and put 2nd/3rd/DCA entries in dca_levels — NEVER overwrite entry_price with a DCA level. "
    "2) ANTI-HALLUCINATION RULE: Extract entry_price, entry_low, entry_high, stop_loss, and take_profit ONLY if exact numeric prices are explicitly written in the text or clearly legible on the screenshot's price fields, chart price axis, or position tool labels. "
    "If the screenshot only shows unlabeled lines, zones, or arrows without readable price numbers, set has_legible_price_axis=false and set all unreadable levels to null — NEVER guess or interpolate prices visually from candlesticks."
)

_NUM_TOKEN = r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?k?)(?![A-Za-z0-9_%])"
_DIR_RE = re.compile(r"(?i)\b(long(?:ing)?|short(?:ing)?|buy(?:ing)?|sell(?:ing)?)\b")
_TICKER_TOKEN_RE = re.compile(
    r"(?i)(?:\$([A-Z0-9]{2,12})\b|\b([A-Z0-9]{2,12})(?:/USDT|USDT\.P|USDT|-PERP)\b|\b(BTC|ETH|SOL|BNB|XRP|LINK|DOGE|PEPE|1000PEPE|ZEC|AVAX|ADA|SUI)\b)"
)
_DCA_LEVEL_RE = re.compile(
    rf"(?i)\b(?:2nd|3rd|4th|5th|dca|secondary|add(?:itional)?)\s*(?:ep|entry(?:\s*price)?|buy|sell|add)?\s*[:=\-@\s]+\$?{_NUM_TOKEN}"
)
_ENTRY_RANGE_RE = re.compile(
    rf"(?i)(?:\b(?:ep|entry_price|entry(?:\s+points?)?(?:\s+at)?|enter|zone)\b|(?<![A-Za-z0-9_])@)\s*[:=\s]?\s*\$?{_NUM_TOKEN}\s*(?:-|to)\s*\$?{_NUM_TOKEN}"
)
_ENTRY_SINGLE_RE = re.compile(
    rf"(?i)(?:\b(?:ep|entry_price|entry(?:\s+points?)?(?:\s+at)?|enter)\b|(?<![A-Za-z0-9_])@)\s*[:=\s]?\s*\$?{_NUM_TOKEN}"
)
_SL_RE = re.compile(rf"(?i)\b(?:sl|stop_loss|stoploss|stop\s+loss|stops?)\b\s*[:=\s]?\s*\$?{_NUM_TOKEN}")
_TP_RE = re.compile(rf"(?i)\b(?:tp1?|take_profit|take\s+profit|target)\b\s*[:=\s]?\s*\$?{_NUM_TOKEN}")
_PLAIN_NUM_RE = re.compile(rf"(?i)(?<![A-Za-z0-9_.])\$?{_NUM_TOKEN}")
_LEV_RE = re.compile(r"(?i)(?:lev(?:erage)?\s*[:=]?\s*)?([0-9]{1,3})\s*x\b")
_PENDING_SL_CLAUSE = rf"(?:sl|stop_loss|stoploss|stop\s+loss|stops?)\s*[:=\s]?\s*\$?{_NUM_TOKEN}"
_PENDING_TP_CLAUSE = rf"(?:tp1?|take_profit|take\s+profit|target)\s*[:=\s]?\s*\$?{_NUM_TOKEN}"
_PENDING_SEP = r"(?:\s*[,;|]\s*|\s+)"
_PENDING_SL_ONLY_RE = re.compile(
    rf"(?i)^(?:{_PENDING_SL_CLAUSE}(?:{_PENDING_SEP}{_PENDING_TP_CLAUSE})?|{_PENDING_TP_CLAUSE}{_PENDING_SEP}{_PENDING_SL_CLAUSE})[.!]?$"
)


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


def detect_image_mime(data: bytes, content_type: str = "") -> str | None:
    """Strictly detect allowed raster image MIME type via magic bytes."""
    _ = content_type
    if not isinstance(data, (bytes, bytearray)):
        return None
    raw = bytes(data)
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None


def build_image_parts_for_llm(images: list[tuple[bytes, str]]) -> list[Any]:
    """Wrap image bytes as google.genai.types.Part.from_bytes when installed, else (bytes, mime) tuples."""
    try:
        from google.genai import types as genai_types  # type: ignore[import-not-found]

        return [
            genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime)
            for raw_bytes, mime in images
        ]
    except Exception:
        return list(images)


def extract_dca_levels(text: str) -> tuple[float, ...]:
    """Extract ordinal/DCA entry levels (e.g. '2nd EP - 45600', '3rd EP - 44500')."""
    levels: list[float] = []
    seen: set[float] = set()
    for match in _DCA_LEVEL_RE.finditer(text or ""):
        val = _to_pos_float(match.group(1))
        if val is not None and val not in seen:
            seen.add(val)
            levels.append(val)
    return tuple(levels)


def _mask_dca_spans(text: str) -> str:
    return _DCA_LEVEL_RE.sub(lambda m: " " * len(m.group(0)), text or "")


def extract_explicit_levels(text: str) -> dict[str, float | None]:
    """Deterministically parse explicit EP/SL/TP labels (case-insensitive, commas and k/K suffixes)."""
    entry_scan_text = _mask_dca_spans(text)
    entry_low: float | None = None
    entry_high: float | None = None
    for er_m in _ENTRY_RANGE_RE.finditer(entry_scan_text):
        a = _to_pos_float(er_m.group(1))
        b = _to_pos_float(er_m.group(2))
        if a is not None and b is not None:
            entry_low, entry_high = min(a, b), max(a, b)
            break
    if entry_low is None:
        for es_m in _ENTRY_SINGLE_RE.finditer(entry_scan_text):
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


def _parse_dca_list(raw_dca: Any) -> tuple[float, ...]:
    if not isinstance(raw_dca, (list, tuple)):
        return ()
    out: list[float] = []
    seen: set[float] = set()
    for item in raw_dca:
        val = _to_pos_float(item)
        if val is not None and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def _merge_dca_levels(a: tuple[float, ...], b: tuple[float, ...]) -> tuple[float, ...]:
    out: list[float] = []
    seen: set[float] = set()
    for val in (*a, *b):
        if val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def validate_signal_payload(
    raw: dict[str, Any],
    *,
    from_image: bool = False,
    source_text: str = "",
) -> ParsedSignal:
    """Fail-closed schema validator for LLM JSON signal payloads."""
    if not isinstance(raw, dict):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    has_legible_axis = raw.get("has_legible_price_axis")
    raw_ticker = str(raw.get("ticker") or "").strip()
    norm_sym = normalize_symbol(raw_ticker) if raw_ticker else None

    if from_image and has_legible_axis is not True:
        # Strict anti-hallucination: discard any guessed levels not explicitly present in caption text.
        txt_levels = extract_explicit_levels(source_text)
        has_text_price = any(v is not None for v in txt_levels.values())
        if not has_text_price:
            return ParsedSignal(
                is_trade_signal=False,
                raw_ticker=raw_ticker or None,
                symbol=norm_sym,
                direction=None,
                entry_low=None,
                entry_high=None,
                stop_loss=None,
                take_profit=None,
                leverage=None,
                confidence=0.0,
                notes=str(raw.get("notes") or "unlabeled_chart")[:240],
                dca_levels=extract_dca_levels(source_text),
                image_unpriced=True,
            )

    is_sig = raw.get("is_trade_signal")
    if not isinstance(is_sig, bool) or not is_sig:
        return ParsedSignal(is_trade_signal=False, confidence=0.0)

    raw_dir = str(raw.get("direction") or "").strip().upper()
    if raw_dir not in ("LONG", "SHORT"):
        return ParsedSignal(is_trade_signal=False, confidence=0.0)
    direction: Direction = "LONG" if raw_dir == "LONG" else "SHORT"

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
    entry_single = _to_pos_float(raw.get("entry_price"))
    if entry_low is None and entry_high is None and entry_single is not None:
        entry_low = entry_high = entry_single
    elif entry_low is not None and entry_high is None:
        entry_high = entry_low
    elif entry_high is not None and entry_low is None:
        entry_low = entry_high
    if entry_low is not None and entry_high is not None and entry_low > entry_high:
        entry_low, entry_high = entry_high, entry_low

    stop_loss = _to_pos_float(raw.get("stop_loss"))
    take_profit = _to_pos_float(raw.get("take_profit"))
    dca_vals = _parse_dca_list(raw.get("dca_levels"))
    if from_image and has_legible_axis is not True:
        # Caption has explicit levels, so clear levels absent from caption text (masking DCA for primary entry)
        primary_source = _mask_dca_spans(source_text)
        if entry_low is not None and not _number_appears_in_text(entry_low, primary_source):
            entry_low = None
        if entry_high is not None and not _number_appears_in_text(entry_high, primary_source):
            entry_high = None
        if stop_loss is not None and not _number_appears_in_text(stop_loss, source_text):
            stop_loss = None
        if take_profit is not None and not _number_appears_in_text(take_profit, source_text):
            take_profit = None
        dca_vals = tuple(v for v in dca_vals if _number_appears_in_text(v, source_text))

    return ParsedSignal(
        is_trade_signal=True,
        raw_ticker=raw_ticker,
        symbol=norm_sym,
        direction=direction,
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=stop_loss,
        take_profit=take_profit,
        leverage=_to_pos_float(raw.get("leverage")),
        confidence=conf,
        notes=str(raw.get("notes") or "")[:240],
        dca_levels=dca_vals,
        image_unpriced=False,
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
    dca_levels = extract_dca_levels(text)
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
        dca_levels=dca_levels,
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
        and has_explicit_levels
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
                    primary_anchor = _mask_dca_spans(anchor_text)
                    e_lo = (
                        parsed.entry_low
                        if (parsed.entry_low is not None and _number_appears_in_text(parsed.entry_low, primary_anchor))
                        else None
                    )
                    e_hi = (
                        parsed.entry_high
                        if (parsed.entry_high is not None and _number_appears_in_text(parsed.entry_high, primary_anchor))
                        else None
                    )
                anchored_sl = explicit["stop_loss"]
                if (
                    anchored_sl is None
                    and parsed.stop_loss is not None
                    and _number_appears_in_text(parsed.stop_loss, anchor_text)
                    and parsed.stop_loss != explicit["take_profit"]
                    and parsed.stop_loss != explicit["entry_low"]
                    and parsed.stop_loss != explicit["entry_high"]
                ):
                    anchored_sl = parsed.stop_loss
                return ParsedSignal(
                    is_trade_signal=parsed.is_trade_signal,
                    raw_ticker=parsed.raw_ticker,
                    symbol=parsed.symbol,
                    direction=parsed.direction,
                    entry_low=e_lo,
                    entry_high=e_hi,
                    stop_loss=anchored_sl,
                    take_profit=explicit["take_profit"] if explicit["take_profit"] is not None else parsed.take_profit,
                    leverage=parsed.leverage,
                    confidence=parsed.confidence,
                    notes=parsed.notes,
                    dca_levels=_merge_dca_levels(parsed.dca_levels, extract_dca_levels(anchor_text)),
                )
            text_dca = extract_dca_levels(anchor_text)
            if parsed.is_trade_signal and text_dca and not parsed.dca_levels:
                return ParsedSignal(
                    is_trade_signal=parsed.is_trade_signal,
                    raw_ticker=parsed.raw_ticker,
                    symbol=parsed.symbol,
                    direction=parsed.direction,
                    entry_low=parsed.entry_low,
                    entry_high=parsed.entry_high,
                    stop_loss=parsed.stop_loss,
                    take_profit=parsed.take_profit,
                    leverage=parsed.leverage,
                    confidence=parsed.confidence,
                    notes=parsed.notes,
                    dca_levels=text_dca,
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


def extract_signal_from_text_and_image(
    text: str,
    image_bytes: bytes | None = None,
    mime_type: str | None = None,
    *,
    llm_client: LLMClient | None = None,
    allow_deterministic_fallback: bool = True,
    reraise_quota_error: bool = False,
    prefer_deterministic: bool = False,
) -> ParsedSignal:
    """Extract a trade signal jointly from caption text and an optional attached screenshot."""
    caption = str(text or "").strip()
    is_grade_cmd = caption.lower().startswith("/grade")

    # Preserve strict deterministic short-circuit when image is absent or /grade explicitly has levels
    if image_bytes is None or prefer_deterministic or is_grade_cmd:
        return extract_trade_signal(
            caption,
            llm_client=llm_client,
            allow_deterministic_fallback=allow_deterministic_fallback,
            reraise_quota_error=reraise_quota_error,
            prefer_deterministic=prefer_deterministic,
        )

    detected_mime: str | None = None
    if isinstance(image_bytes, (bytes, bytearray)) and 0 < len(image_bytes) <= MAX_IMAGE_BYTES:
        detected_mime = detect_image_mime(bytes(image_bytes), str(mime_type or ""))

    if not detected_mime or llm_client is None or not hasattr(llm_client, "extract_json_with_images"):
        return extract_trade_signal(
            caption,
            llm_client=llm_client,
            allow_deterministic_fallback=allow_deterministic_fallback,
            reraise_quota_error=reraise_quota_error,
            prefer_deterministic=prefer_deterministic,
        )

    anchor_text = caption.split("\nExcerpt: ", 1)[1] if "\nExcerpt: " in caption else caption
    explicit = extract_explicit_levels(anchor_text)
    text_dca = extract_dca_levels(anchor_text)
    user_prompt = f"Caption text:\n{caption or '(no caption provided)'}"
    image_parts = build_image_parts_for_llm([(bytes(image_bytes), detected_mime)])

    try:
        raw = llm_client.extract_json_with_images(  # type: ignore[attr-defined]
            _MULTIMODAL_SIGNAL_SYSTEM_PROMPT,
            user_prompt,
            image_parts,
            max_chars=8000,
        )
        parsed = validate_signal_payload(raw, from_image=True, source_text=anchor_text)
        if parsed.image_unpriced:
            return parsed
        if parsed.is_trade_signal:
            e_lo = explicit["entry_low"] if explicit["entry_low"] is not None else parsed.entry_low
            e_hi = explicit["entry_high"] if explicit["entry_high"] is not None else parsed.entry_high
            sl_val = explicit["stop_loss"] if explicit["stop_loss"] is not None else parsed.stop_loss
            tp_val = explicit["take_profit"] if explicit["take_profit"] is not None else parsed.take_profit
            return ParsedSignal(
                is_trade_signal=True,
                raw_ticker=parsed.raw_ticker,
                symbol=parsed.symbol,
                direction=parsed.direction,
                entry_low=e_lo,
                entry_high=e_hi,
                stop_loss=sl_val,
                take_profit=tp_val,
                leverage=parsed.leverage,
                confidence=parsed.confidence,
                notes=parsed.notes,
                dca_levels=_merge_dca_levels(parsed.dca_levels, text_dca),
                image_unpriced=False,
            )
        return parsed
    except LLMQuotaExceededError:
        if reraise_quota_error:
            raise
        return (
            parse_signal_deterministic_fallback(caption)
            if allow_deterministic_fallback
            else ParsedSignal(is_trade_signal=False, confidence=0.0)
        )
    except Exception as exc:
        print(f"[advisor.extractor] multimodal extraction degraded: {exc}", flush=True)
        return (
            parse_signal_deterministic_fallback(caption)
            if allow_deterministic_fallback
            else ParsedSignal(is_trade_signal=False, confidence=0.0)
        )


def parse_pending_sl_reply(text: str) -> tuple[float, float | None] | None:
    """Parse a strict `SL: <price>` (optional `TP: <price>`) reply to a pending NEEDS_SL setup."""
    clean = str(text or "").strip()
    if not clean or not _PENDING_SL_ONLY_RE.fullmatch(clean):
        return None
    levels = extract_explicit_levels(clean)
    sl_val = levels["stop_loss"]
    if sl_val is None:
        return None
    return sl_val, levels["take_profit"]
