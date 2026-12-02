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
from advisor.llm_client import LLMClient
from advisor.models import IntelBias, IntelItem, IntelSourceType

ALLOWED_X_HOSTS = frozenset({"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"})
ALLOWED_YT_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
ALLOWED_FETCH_HOSTS = ALLOWED_X_HOSTS | ALLOWED_YT_HOSTS | frozenset({"publish.x.com", "r.jina.ai"})

_URL_RE = re.compile(r"https?://[^\s<>'\"]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_INTEL_SYSTEM_PROMPT = (
    "You are a concise crypto market research distiller. Return ONLY a JSON object with keys: "
    "ticker (string, e.g. BTCUSDT or MACRO), bias ('BULLISH'|'BEARISH'|'NEUTRAL'|'MIXED'), "
    "key_levels (array of short price/level strings), timeframe (string like '4H' or '1D'), "
    "summary (string <= 220 chars), ttl_hours (integer 1..72)."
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


def default_http_get_text(url: str, *, timeout: int = 15) -> str:
    _assert_safe_fetch_url(url, allow_hosts=ALLOWED_FETCH_HOSTS, resolve_dns=True)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "btc-perp-advisor/0.1"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(MAX_HTTP_BYTES).decode("utf-8", errors="replace")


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


def ingest_dropbox_url(
    url: str,
    *,
    llm_client: LLMClient | None = None,
    http_get_text: Callable[[str], str] = default_http_get_text,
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

    if source_type == "X":
        oembed_url = f"https://publish.x.com/oembed?url={urllib.parse.quote(clean_url, safe='')}&omit_script=1&dnt=true"
        try:
            oembed_raw = http_get_text(oembed_url)
            oembed_obj = json.loads(oembed_raw)
            text = _strip_html(str(oembed_obj.get("html") or ""))
            if len(text) >= 40:
                raw_excerpt = text[:8000]
                parser_backend = "x_oembed"
        except Exception:
            raw_excerpt = ""

        if not raw_excerpt:
            jina_url = f"https://r.jina.ai/{clean_url}"
            raw_excerpt = http_get_text(jina_url)[:8000]
            parser_backend = "x_jina_reader"

        if llm_client is not None:
            distilled = llm_client.extract_json(_INTEL_SYSTEM_PROMPT, raw_excerpt, max_chars=8000)
        else:
            distilled = {
                "ticker": "MACRO",
                "bias": "NEUTRAL",
                "key_levels": [],
                "timeframe": "4H",
                "summary": raw_excerpt[:220],
                "ttl_hours": X_INTEL_TTL_HOURS,
            }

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
    )


def build_intel_signal_text(item: IntelItem) -> str:
    """Build candidate text from distilled IntelItem fields + raw excerpt for signal extraction."""
    parts = [
        f"Ticker: {item.ticker} | Bias: {item.bias} | Timeframe: {item.timeframe}",
        f"Key Levels: {', '.join(item.key_levels) if item.key_levels else 'none'}",
        f"Summary: {item.summary}",
    ]
    excerpt = item.raw_excerpt.strip()
    if excerpt and not excerpt.startswith("YouTube URL:"):
        parts.append(f"Excerpt: {excerpt[:1500]}")
    return "\n".join(parts)
