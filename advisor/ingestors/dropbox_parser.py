from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

MAX_HTTP_BYTES = 512 * 1024

from advisor.config import (
    X_INTEL_MAX_TTL_HOURS,
    X_INTEL_TTL_HOURS,
    YT_INTEL_MAX_TTL_HOURS,
    YT_INTEL_TTL_HOURS,
)
from advisor.grader import normalize_symbol
from advisor.ingestors.signal_extractor import extract_explicit_levels
from advisor.llm_client import LLMClient, LLMQuotaExceededError
from advisor.models import Direction, IntelBias, IntelItem, IntelSourceType

ALLOWED_X_HOSTS = frozenset({"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"})
ALLOWED_YT_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
ALLOWED_FETCH_HOSTS = ALLOWED_X_HOSTS | ALLOWED_YT_HOSTS | frozenset({"publish.x.com", "r.jina.ai"})
ALLOWED_IMAGE_HOSTS = frozenset({"pbs.twimg.com", "ton.twimg.com"})
MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_FETCH_TIMEOUT_SEC = 10

_URL_RE = re.compile(r"https?://[^\s<>'\"]+")
_TWIMG_URL_RE = re.compile(r"https://(?:pbs|ton)\.twimg\.com/[^\s<>'\"\)\]]+")
_MEDIA_HINT_RE = re.compile(r"(?i)https?://(?:pic\.twitter\.com|pic\.x\.com|t\.co)/")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_INTEL_SYSTEM_PROMPT = (
    "You are a concise crypto market research distiller. Return ONLY a JSON object with keys: "
    "ticker (string, e.g. BTCUSDT or MACRO), bias ('BULLISH'|'BEARISH'|'NEUTRAL'|'MIXED'), "
    "key_levels (array of short price/level strings), timeframe (string like '4H' or '1D'), "
    "summary (string <= 220 chars), ttl_hours (integer 1..72)."
)

_INTEL_VISION_SYSTEM_PROMPT = (
    "You are a concise crypto chart & market research distiller. Return ONLY a JSON object with keys: "
    "ticker (string, e.g. BTCUSDT or MACRO), bias ('BULLISH'|'BEARISH'|'NEUTRAL'|'MIXED'), "
    "key_levels (array of short price/level strings), timeframe (string like '4H' or '1D'), "
    "summary (string <= 220 chars), ttl_hours (integer 1..72), "
    "has_legible_price_axis (bool), direction ('LONG'|'SHORT'|null), "
    "entry_price (number|null), stop_loss (number|null), take_profit (number|null). "
    "MANDATORY ANTI-HALLUCINATION RULE: "
    "Extract `entry_price`, `stop_loss`, and `take_profit` ONLY if exact numeric prices are explicitly "
    "written in the post text or clearly legible on the chart's price axis or position tool labels. "
    "If the chart only shows unlabeled lines, zones, or arrows without readable price numbers, set "
    "missing levels to `null`—NEVER estimate or interpolate prices visually from candlesticks."
)


def extract_urls(text: str) -> list[str]:
    return [m.group(0).rstrip(".,);]") for m in _URL_RE.finditer(text or "")]


def _assert_safe_fetch_url(
    url: str, *, allow_hosts: frozenset[str], resolve_dns: bool = True
) -> tuple[str, str]:
    """Validate https:// scheme, no credentials, port 443, host allowlist, and global DNS IPs."""
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Only https:// URLs are permitted (got {parsed.scheme!r})")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are forbidden")
    if parsed.port not in (None, 443):
        raise ValueError(f"Non-443 port forbidden: {parsed.port}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("URL missing hostname")
    try:
        ipaddress.ip_address(host)
        raise ValueError(f"Direct IP hosts are forbidden: {host}")
    except ValueError as exc:
        if "Direct IP hosts are forbidden" in str(exc):
            raise
    if host not in allow_hosts:
        raise ValueError(f"Host {host!r} is outside Drop-Box SSRF allowlist")
    if resolve_dns:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not infos:
            raise ValueError(f"DNS resolution returned no addresses for {host}")
        for info in infos:
            addr_raw = str(info[4][0]).split("%", 1)[0]
            ip = ipaddress.ip_address(addr_raw)
            if not ip.is_global:
                raise ValueError(f"Blocked non-global resolved IP {ip} for host {host}")
    return parsed.scheme.lower(), host


def validate_allowed_url(url: str) -> IntelSourceType:
    """SSRF allowlist: accepts ONLY https:// URLs on X/Twitter or YouTube public hosts."""
    _, host = _assert_safe_fetch_url(
        url, allow_hosts=ALLOWED_X_HOSTS | ALLOWED_YT_HOSTS, resolve_dns=False
    )
    if host in ALLOWED_X_HOSTS:
        return "X"
    return "YOUTUBE"


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _assert_safe_fetch_url(resolved_url, allow_hosts=ALLOWED_FETCH_HOSTS, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, resolved_url)


class _SafeImageRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _assert_safe_fetch_url(resolved_url, allow_hosts=ALLOWED_IMAGE_HOSTS, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, resolved_url)


def default_http_get_text(url: str, *, timeout: int = 15) -> str:
    _assert_safe_fetch_url(url, allow_hosts=ALLOWED_FETCH_HOSTS, resolve_dns=True)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "btc-perp-advisor/0.1"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(MAX_HTTP_BYTES).decode("utf-8", errors="replace")


def extract_x_image_urls(raw_text: str) -> list[str]:
    """Extract allowlisted X/Twitter media image URLs from oEmbed JSON/HTML or Jina Reader text."""
    unescaped = html.unescape(raw_text or "").replace("\\/", "/")
    seen: list[str] = []
    for match in _TWIMG_URL_RE.finditer(unescaped):
        candidate = match.group(0).rstrip(".,);\"'\\")
        low = candidate.lower()
        if "/profile_images/" in low or "/emoji/" in low:
            continue
        if candidate not in seen:
            seen.append(candidate)
        if len(seen) >= 4:
            break
    return seen


def _detect_image_mime(data: bytes, content_type: str = "") -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ctype in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        return ctype
    return None


def default_http_get_image_bytes(
    url: str,
    *,
    timeout: int = IMAGE_FETCH_TIMEOUT_SEC,
    max_bytes: int = MAX_IMAGE_BYTES,
) -> tuple[bytes, str]:
    """Fetch an image from allowlisted Twitter/X media CDN hosts with SSRF, timeout, and <=5MB guards."""
    _assert_safe_fetch_url(url, allow_hosts=ALLOWED_IMAGE_HOSTS, resolve_dns=True)
    opener = urllib.request.build_opener(_SafeImageRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "btc-perp-advisor/0.1"})
    with opener.open(req, timeout=timeout) as resp:
        payload = resp.read(max_bytes + 1)
        ctype = str(getattr(resp, "headers", {}).get("Content-Type", "") or "")
    if not payload:
        raise ValueError("Empty image payload")
    if len(payload) > max_bytes:
        raise ValueError(f"Image payload exceeds {max_bytes} bytes limit")
    mime = _detect_image_mime(payload, ctype)
    if mime is None:
        raise ValueError("Payload is not a supported image format (png/jpeg/webp/gif)")
    return payload, mime


def extract_youtube_video_id(url: str) -> str | None:
    parsed = urllib.parse.urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        vid = parsed.path.lstrip("/").split("/", 1)[0]
        return vid or None
    if host in ALLOWED_YT_HOSTS:
        qs = urllib.parse.parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
            return parts[1]
    return None


def default_youtube_transcript_fetcher(video_id: str) -> str:
    from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore[import-not-found]

    api = YouTubeTranscriptApi()
    if hasattr(api, "fetch"):
        entries = api.fetch(video_id)
        return " ".join(getattr(e, "text", str(e)) for e in entries)
    entries = YouTubeTranscriptApi.get_transcript(video_id)  # type: ignore[attr-defined]
    return " ".join(str(e.get("text", "")) for e in entries)


def _strip_html(raw_html: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_HTML_TAG_RE.sub(" ", raw_html))).strip()


def _validate_intel_json(
    raw: dict[str, Any],
    *,
    source_type: IntelSourceType,
) -> tuple[str, IntelBias, tuple[str, ...], str, str, int]:
    ticker_raw = str(raw.get("ticker") or "MACRO").strip().upper()
    ticker = "MACRO" if ticker_raw in ("MACRO", "MARKET", "CRYPTO", "TOTAL") else (normalize_symbol(ticker_raw) or ticker_raw)
    bias_raw = str(raw.get("bias") or "NEUTRAL").strip().upper()
    bias: IntelBias = bias_raw if bias_raw in ("BULLISH", "BEARISH", "NEUTRAL", "MIXED") else "NEUTRAL"  # type: ignore[assignment]
    levels_raw = raw.get("key_levels") or []
    key_levels = tuple(str(x).strip()[:40] for x in levels_raw if str(x).strip())[:6]
    timeframe = str(raw.get("timeframe") or "4H").strip().upper()[:16] or "4H"
    summary = str(raw.get("summary") or "").strip()[:240] or "No summary extracted."

    default_ttl = X_INTEL_TTL_HOURS if source_type == "X" else YT_INTEL_TTL_HOURS
    max_ttl = X_INTEL_MAX_TTL_HOURS if source_type == "X" else YT_INTEL_MAX_TTL_HOURS
    try:
        ttl = int(raw.get("ttl_hours") or default_ttl)
    except (TypeError, ValueError):
        ttl = default_ttl
    ttl = max(1, min(max_ttl, ttl))
    return ticker, bias, key_levels, timeframe, summary, ttl


def _to_pos_level(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, str):
            cleaned = val.strip().lstrip("$").replace(",", "")
            mult = 1.0
            if cleaned.lower().endswith("k"):
                mult = 1000.0
                cleaned = cleaned[:-1].strip()
            if not cleaned:
                return None
            num = float(cleaned) * mult
        else:
            num = float(val)
        return num if num > 0.0 and num == num else None
    except (TypeError, ValueError):
        return None


def _build_image_parts_for_llm(images: list[tuple[bytes, str]]) -> list[Any]:
    """Wrap image bytes as google.genai.types.Part.from_bytes when installed, else (bytes, mime) tuples."""
    try:
        from google.genai import types as genai_types  # type: ignore[import-not-found]

        return [
            genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime)
            for raw_bytes, mime in images
        ]
    except Exception:
        return list(images)


def ingest_dropbox_url(
    url: str,
    *,
    llm_client: LLMClient | None = None,
    http_get_text: Callable[[str], str] = default_http_get_text,
    http_get_bytes: Callable[[str], tuple[bytes, str]] = default_http_get_image_bytes,
    transcript_fetcher: Callable[[str], str] = default_youtube_transcript_fetcher,
    now_utc: datetime | None = None,
) -> IntelItem:
    """Ingest an allowlisted X/Twitter or YouTube URL into an expiring IntelItem."""
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    clean_url = url.strip()
    source_type = validate_allowed_url(clean_url)
    parser_backend = ""
    raw_excerpt = ""
    distilled: dict[str, Any] | None = None
    image_urls: list[str] = []
    chart_status = "NONE"
    extracted_direction: Direction | None = None
    extracted_entry: float | None = None
    extracted_stop_loss: float | None = None
    extracted_take_profit: float | None = None

    if source_type == "X":
        oembed_url = f"https://publish.x.com/oembed?url={urllib.parse.quote(clean_url, safe='')}&omit_script=1&dnt=true"
        oembed_raw = ""
        try:
            oembed_raw = http_get_text(oembed_url)
            oembed_obj = json.loads(oembed_raw)
            raw_html = str(oembed_obj.get("html") or "")
            text = _strip_html(raw_html)
            image_urls = extract_x_image_urls(f"{oembed_raw}\n{raw_html}")
            if len(text) >= 40:
                raw_excerpt = text[:8000]
                parser_backend = "x_oembed"
        except Exception:
            raw_excerpt = ""

        if not raw_excerpt or (not image_urls and _MEDIA_HINT_RE.search(oembed_raw)):
            try:
                jina_url = f"https://r.jina.ai/{clean_url}"
                jina_text = http_get_text(jina_url)[:8000]
                if not image_urls:
                    image_urls = extract_x_image_urls(jina_text)
                if not raw_excerpt and jina_text:
                    raw_excerpt = jina_text
                    parser_backend = "x_jina_reader"
            except Exception:
                if not raw_excerpt:
                    raise

        fetched_images: list[tuple[bytes, str]] = []
        for img_url in image_urls:
            try:
                img_bytes, img_mime = http_get_bytes(img_url)
                if img_bytes:
                    fetched_images.append((img_bytes, img_mime))
            except Exception:
                continue

        vision_used = False
        if llm_client is not None:
            if fetched_images and hasattr(llm_client, "extract_json_with_images"):
                try:
                    llm_parts = _build_image_parts_for_llm(fetched_images)
                    distilled = llm_client.extract_json_with_images(  # type: ignore[attr-defined]
                        _INTEL_VISION_SYSTEM_PROMPT,
                        raw_excerpt,
                        llm_parts,
                        max_chars=8000,
                    )
                    vision_used = True
                except LLMQuotaExceededError:
                    distilled = None
                except Exception:
                    distilled = None

            if distilled is None:
                try:
                    distilled = llm_client.extract_json(_INTEL_SYSTEM_PROMPT, raw_excerpt, max_chars=8000)
                except LLMQuotaExceededError:
                    distilled = None

        if distilled is None:
            distilled = {
                "ticker": "MACRO",
                "bias": "NEUTRAL",
                "key_levels": [],
                "timeframe": "4H",
                "summary": raw_excerpt[:220],
                "ttl_hours": X_INTEL_TTL_HOURS,
            }

        # Three-way merge between explicit post text levels and chart vision output
        text_levels = extract_explicit_levels(raw_excerpt)
        text_ep = text_levels["entry_low"]
        text_sl = text_levels["stop_loss"]
        text_tp = text_levels["take_profit"]

        vis_ep = _to_pos_level(distilled.get("entry_price"))
        vis_sl = _to_pos_level(distilled.get("stop_loss"))
        vis_tp = _to_pos_level(distilled.get("take_profit"))

        extracted_entry = text_ep if text_ep is not None else vis_ep
        extracted_stop_loss = text_sl if text_sl is not None else vis_sl
        extracted_take_profit = text_tp if text_tp is not None else vis_tp

        raw_dir = str(distilled.get("direction") or "").strip().upper()
        if raw_dir in ("LONG", "SHORT"):
            extracted_direction = "LONG" if raw_dir == "LONG" else "SHORT"

        has_any_price = any(
            v is not None for v in (extracted_entry, extracted_stop_loss, extracted_take_profit)
        )
        if fetched_images and vision_used:
            chart_status = "PRICED_CHART" if has_any_price else "UNPRICED_CHART"
        else:
            chart_status = "NONE"

    else:  # YOUTUBE
        video_id = extract_youtube_video_id(url)
        if video_id:
            try:
                transcript = transcript_fetcher(video_id)
                if transcript and len(transcript.strip()) >= 20:
                    raw_excerpt = transcript.strip()[:8000]
                    parser_backend = "youtube_transcript"
            except Exception:
                raw_excerpt = ""

        if raw_excerpt:
            if llm_client is not None:
                distilled = llm_client.extract_json(_INTEL_SYSTEM_PROMPT, raw_excerpt, max_chars=8000)
            else:
                distilled = {
                    "ticker": "MACRO",
                    "bias": "NEUTRAL",
                    "key_levels": [],
                    "timeframe": "1D",
                    "summary": raw_excerpt[:220],
                    "ttl_hours": YT_INTEL_TTL_HOURS,
                }
        else:
            if llm_client is None:
                raise RuntimeError(
                    "YouTube transcript unavailable and GEMINI_API_KEY is not configured for multimodal fallback"
                )
            parser_backend = "gemini_multimodal_url"
            distilled = llm_client.extract_json_from_youtube_url(url, _INTEL_SYSTEM_PROMPT)
            raw_excerpt = f"YouTube URL: {url}"

    ticker, bias, key_levels, timeframe, summary, ttl_hours = _validate_intel_json(
        distilled or {}, source_type=source_type
    )
    return IntelItem(
        source_type=source_type,
        source_url=url.strip(),
        ticker=ticker,
        bias=bias,
        key_levels=key_levels,
        timeframe=timeframe,
        summary=summary,
        parser_backend=parser_backend,
        raw_excerpt=raw_excerpt,
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=ttl_hours),
        chart_image_urls=tuple(image_urls),
        chart_status=chart_status,  # type: ignore[arg-type]
        extracted_direction=extracted_direction,
        extracted_entry=extracted_entry,
        extracted_stop_loss=extracted_stop_loss,
        extracted_take_profit=extracted_take_profit,
    )


def build_intel_signal_text(item: IntelItem) -> str:
    """Build candidate text from distilled IntelItem fields + raw excerpt for signal extraction."""
    parts = [
        f"Ticker: {item.ticker} | Bias: {item.bias} | Timeframe: {item.timeframe}",
        f"Key Levels: {', '.join(item.key_levels) if item.key_levels else 'none'}",
        f"Summary: {item.summary}",
    ]
    excerpt = item.raw_excerpt.strip()
    chart_tokens: list[str] = []
    if item.extracted_direction:
        chart_tokens.append(item.extracted_direction)
    if item.extracted_entry is not None:
        chart_tokens.append(f"EP: {item.extracted_entry}")
    if item.extracted_stop_loss is not None:
        chart_tokens.append(f"SL: {item.extracted_stop_loss}")
    if item.extracted_take_profit is not None:
        chart_tokens.append(f"TP: {item.extracted_take_profit}")
    if excerpt and not excerpt.startswith("YouTube URL:"):
        if chart_tokens:
            parts.append(f"Excerpt: {excerpt[:1500]}\nChart Levels: {' '.join(chart_tokens)}")
        else:
            parts.append(f"Excerpt: {excerpt[:1500]}")
    elif chart_tokens:
        parts.append(f"Excerpt: {item.ticker} {' '.join(chart_tokens)}")
    return "\n".join(parts)
