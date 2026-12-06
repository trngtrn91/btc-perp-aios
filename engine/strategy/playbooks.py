from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PLAYBOOKS_REL = Path("config") / "playbooks.yaml"
ACCOUNT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")
VALID_STRATEGY_MODULES = frozenset({"cta_h1_profile", "cta_s2"})
VALID_COLOR_TOKENS = frozenset({"cyan", "violet", "amber", "emerald", "obsidian"})


@dataclass(frozen=True)
class PlaybookConfig:
    """Validated immutable configuration entry from `config/playbooks.yaml`."""

    account_key: str
    label: str
    initial_equity: float
    enabled: bool
    is_primary: bool
    shared_advisor_pool: bool
    strategy_module: str
    profile_name: str | None
    color_token: str
    universe: tuple[str, ...]
    risk_pct: float
    max_same_dir_heat_pct: float
    pyramid_weights: tuple[float, ...]
    leg2_trigger_r: float | None
    max_leverage: int
    liq_buffer_mult: float | None
    daily_dd_limit_pct: float
    max_consecutive_losses: int
    enforce_exchange_filters: bool
    soak_kill_mtm_dd_pct: float | None
    soak_kill_liq_max: int | None
    fee_rt: float = 0.0010
    slip_one_way: float = 0.00015


def default_primary_playbook() -> PlaybookConfig:
    """Fallback single-playbook config preserving legacy v3.5-cta-core-h1 behavior."""
    return PlaybookConfig(
        account_key="v3.5-cta-core-h1",
        label="Core H1 · $10k",
        initial_equity=10000.0,
        enabled=True,
        is_primary=True,
        shared_advisor_pool=True,
        strategy_module="cta_h1_profile",
        profile_name="v3.5-cta-core-h1",
        color_token="cyan",
        universe=("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"),
        risk_pct=5.0,
        max_same_dir_heat_pct=10.0,
        pyramid_weights=(0.50, 0.30, 0.20),
        leg2_trigger_r=None,
        max_leverage=20,
        liq_buffer_mult=None,
        daily_dd_limit_pct=-7.5,
        max_consecutive_losses=3,
        enforce_exchange_filters=False,
        soak_kill_mtm_dd_pct=None,
        soak_kill_liq_max=None,
        fee_rt=0.0010,
        slip_one_way=0.00015,
    )


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _split_inline_items(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            cur.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
        elif ch == "," and not in_single and not in_double:
            token = "".join(cur).strip()
            if token:
                items.append(token)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val or val in {"null", "Null", "NULL", "~"}:
        return None
    if val in {"true", "True", "TRUE"}:
        return True
    if val in {"false", "False", "FALSE"}:
        return False
    if (len(val) >= 2 and val[0] == '"' and val[-1] == '"') or (
        len(val) >= 2 and val[0] == "'" and val[-1] == "'"
    ):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_inline_items(inner)]
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+|\d+(?:[eE][+-]?\d+)|\d+\.\d+[eE][+-]?\d+)", val):
        parsed = float(val)
        if not math.isfinite(parsed):
            raise ValueError(f"Non-finite numeric scalar: {raw!r}")
        return parsed
    return val


def _parse_kv(text: str, line_no: int) -> tuple[str, str]:
    if ":" not in text:
        raise ValueError(f"Line {line_no}: expected 'key: value', got {text!r}")
    key, raw_val = text.split(":", 1)
    clean_key = key.strip()
    if not clean_key:
        raise ValueError(f"Line {line_no}: empty YAML key")
    return clean_key, raw_val.strip()


def _parse_raw_yaml_subset(content: str) -> list[dict[str, Any]]:
    raw_lines = content.splitlines()
    tokens: list[tuple[int, int, str]] = []
    for line_no, raw_line in enumerate(raw_lines, start=1):
        if "\t" in raw_line:
            raise ValueError(f"Line {line_no}: tab indentation is disallowed in playbooks.yaml")
        clean = _strip_comment(raw_line).rstrip()
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        tokens.append((line_no, indent, clean.strip()))

    if not tokens:
        raise ValueError("playbooks.yaml is empty")
    top_no, top_indent, top_txt = tokens[0]
    if top_indent != 0 or not top_txt.startswith("playbooks:"):
        raise ValueError(f"Line {top_no}: expected top-level 'playbooks:' key")

    items: list[dict[str, Any]] = []
    cur_item: dict[str, Any] | None = None
    cur_nested_key: str | None = None
    cur_nested_indent: int | None = None
    item_indent: int | None = None

    for line_no, indent, txt in tokens[1:]:
        if txt.startswith("- "):
            if item_indent is None or indent <= item_indent:
                item_indent = indent
                cur_item = {}
                items.append(cur_item)
                cur_nested_key = None
                cur_nested_indent = None
                k, rv = _parse_kv(txt[2:].strip(), line_no)
                cur_item[k] = _parse_scalar(rv)
                continue
            if cur_item is not None and cur_nested_key is not None and indent > (cur_nested_indent or 0):
                lst = cur_item.get(cur_nested_key)
                if not isinstance(lst, list):
                    raise ValueError(f"Line {line_no}: unexpected list item under '{cur_nested_key}'")
                lst.append(_parse_scalar(txt[2:].strip()))
                continue

        if cur_item is None or item_indent is None or indent <= item_indent:
            raise ValueError(f"Line {line_no}: invalid indentation or unexpected block {txt!r}")

        if cur_nested_key is not None and cur_nested_indent is not None and indent > cur_nested_indent:
            target = cur_item.get(cur_nested_key)
            if not isinstance(target, dict):
                raise ValueError(f"Line {line_no}: unexpected nested mapping under '{cur_nested_key}'")
            nk, nrv = _parse_kv(txt, line_no)
            target[nk] = _parse_scalar(nrv)
            continue

        cur_nested_key = None
        cur_nested_indent = None
        k, rv = _parse_kv(txt, line_no)
        if rv == "":
            # Peek whether block sequence or nested dict follows
            cur_item[k] = []
            cur_nested_key = k
            cur_nested_indent = indent
        else:
            cur_item[k] = _parse_scalar(rv)

    return items


def _require_float(raw: dict[str, Any], key: str) -> float:
    val = raw.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Playbook field '{key}' must be a number, got {val!r}")
    out = float(val)
    if not math.isfinite(out):
        raise ValueError(f"Playbook field '{key}' must be finite")
    return out


def _require_bool(raw: dict[str, Any], key: str, default: bool | None = None) -> bool:
    if key not in raw and default is not None:
        return default
    val = raw.get(key)
    if not isinstance(val, bool):
        raise ValueError(f"Playbook field '{key}' must be boolean, got {val!r}")
    return val


def parse_playbooks_yaml(content: str) -> tuple[PlaybookConfig, ...]:
    """Parse and strictly validate `config/playbooks.yaml` contents."""
    raw_items = _parse_raw_yaml_subset(content)
    if not raw_items:
        raise ValueError("playbooks.yaml must declare at least one playbook")

    seen_keys: set[str] = set()
    primary_count = 0
    out: list[PlaybookConfig] = []

    for raw in raw_items:
        account_key = str(raw.get("account_key") or "").strip()
        if not ACCOUNT_KEY_RE.fullmatch(account_key):
            raise ValueError(f"Invalid account_key: {account_key!r}")
        if account_key in seen_keys:
            raise ValueError(f"Duplicate account_key in playbooks.yaml: {account_key!r}")
        seen_keys.add(account_key)

        label = str(raw.get("label") or "").strip()
        if not label:
            raise ValueError(f"{account_key}: label must be non-empty")

        initial_equity = _require_float(raw, "initial_equity")
        if initial_equity <= 0.0:
            raise ValueError(f"{account_key}: initial_equity must be > 0")

        enabled = _require_bool(raw, "enabled")
        is_primary = _require_bool(raw, "is_primary")
        if enabled and is_primary:
            primary_count += 1
        shared_advisor_pool = _require_bool(raw, "shared_advisor_pool")

        strategy_module = str(raw.get("strategy_module") or "").strip()
        if strategy_module not in VALID_STRATEGY_MODULES:
            raise ValueError(f"{account_key}: unknown strategy_module {strategy_module!r}")

        profile_raw = raw.get("profile_name")
        profile_name = str(profile_raw).strip() if profile_raw is not None else None
        if strategy_module == "cta_h1_profile" and not profile_name:
            raise ValueError(f"{account_key}: cta_h1_profile requires profile_name")

        color_token = str(raw.get("color_token") or "cyan").strip().lower()
        if color_token not in VALID_COLOR_TOKENS:
            raise ValueError(f"{account_key}: invalid color_token {color_token!r}")

        univ_raw = raw.get("universe")
        if not isinstance(univ_raw, list) or not univ_raw:
            raise ValueError(f"{account_key}: universe must be a non-empty list")
        universe = tuple(str(sym).strip().upper() for sym in univ_raw if str(sym).strip())
        if len(universe) != len(univ_raw):
            raise ValueError(f"{account_key}: empty symbol in universe")

        risk_pct = _require_float(raw, "risk_pct")
        if not (0.0 < risk_pct <= 10.0):
            raise ValueError(f"{account_key}: risk_pct must be in (0, 10]")

        max_heat = _require_float(raw, "max_same_dir_heat_pct")
        if not (0.0 < max_heat <= 25.0):
            raise ValueError(f"{account_key}: max_same_dir_heat_pct must be in (0, 25]")

        weights_raw = raw.get("pyramid_weights")
        if not isinstance(weights_raw, list) or not weights_raw:
            raise ValueError(f"{account_key}: pyramid_weights must be a non-empty list")
        weights = tuple(float(w) for w in weights_raw)
        if any(w <= 0.0 for w in weights) or abs(sum(weights) - 1.0) > 1e-6:
            raise ValueError(f"{account_key}: pyramid_weights must be positive and sum to 1.0")

        leg2_r_raw = raw.get("leg2_trigger_r")
        leg2_trigger_r = float(leg2_r_raw) if leg2_r_raw is not None else None
        if leg2_trigger_r is not None and leg2_trigger_r <= 0.0:
            raise ValueError(f"{account_key}: leg2_trigger_r must be > 0")

        max_lev_raw = raw.get("max_leverage")
        if isinstance(max_lev_raw, bool) or not isinstance(max_lev_raw, int) or not (1 <= max_lev_raw <= 20):
            raise ValueError(f"{account_key}: max_leverage must be int in [1, 20]")

        liq_mult_raw = raw.get("liq_buffer_mult")
        liq_buffer_mult = float(liq_mult_raw) if liq_mult_raw is not None else None
        if liq_buffer_mult is not None and liq_buffer_mult < 1.2:
            raise ValueError(f"{account_key}: liq_buffer_mult must be >= 1.2")

        daily_dd_limit_pct = _require_float(raw, "daily_dd_limit_pct")
        if daily_dd_limit_pct >= 0.0:
            raise ValueError(f"{account_key}: daily_dd_limit_pct must be negative (e.g. -3.0)")

        max_losses_raw = raw.get("max_consecutive_losses")
        if isinstance(max_losses_raw, bool) or not isinstance(max_losses_raw, int) or max_losses_raw < 1:
            raise ValueError(f"{account_key}: max_consecutive_losses must be int >= 1")

        enforce_filters = _require_bool(raw, "enforce_exchange_filters", default=True)

        kill_dd_raw = raw.get("soak_kill_mtm_dd_pct")
        soak_kill_mtm_dd_pct = float(kill_dd_raw) if kill_dd_raw is not None else None
        if soak_kill_mtm_dd_pct is not None and soak_kill_mtm_dd_pct <= 0.0:
            raise ValueError(f"{account_key}: soak_kill_mtm_dd_pct must be > 0")

        kill_liq_raw = raw.get("soak_kill_liq_max")
        if kill_liq_raw is not None and (isinstance(kill_liq_raw, bool) or not isinstance(kill_liq_raw, int) or kill_liq_raw < 0):
            raise ValueError(f"{account_key}: soak_kill_liq_max must be int >= 0")

        fee_rt = float(raw.get("fee_rt", 0.0010))
        slip_one_way = float(raw.get("slip_one_way", 0.00015))
        if not (0.0 <= fee_rt <= 0.01) or not (0.0 <= slip_one_way <= 0.01):
            raise ValueError(f"{account_key}: fee_rt / slip_one_way out of bounds")

        out.append(
            PlaybookConfig(
                account_key=account_key,
                label=label,
                initial_equity=initial_equity,
                enabled=enabled,
                is_primary=is_primary,
                shared_advisor_pool=shared_advisor_pool,
                strategy_module=strategy_module,
                profile_name=profile_name,
                color_token=color_token,
                universe=universe,
                risk_pct=risk_pct,
                max_same_dir_heat_pct=max_heat,
                pyramid_weights=weights,
                leg2_trigger_r=leg2_trigger_r,
                max_leverage=max_lev_raw,
                liq_buffer_mult=liq_buffer_mult,
                daily_dd_limit_pct=daily_dd_limit_pct,
                max_consecutive_losses=max_losses_raw,
                enforce_exchange_filters=enforce_filters,
                soak_kill_mtm_dd_pct=soak_kill_mtm_dd_pct,
                soak_kill_liq_max=kill_liq_raw,
                fee_rt=fee_rt,
                slip_one_way=slip_one_way,
            )
        )

    if primary_count > 1:
        raise ValueError("At most one enabled playbook may set is_primary: true")

    return tuple(out)


def load_playbooks(repo_root: Path | None = None, *, config_path: Path | None = None) -> tuple[PlaybookConfig, ...]:
    """Load all playbooks from `config/playbooks.yaml` (or fallback primary H1 if absent)."""
    target = config_path or ((repo_root or ROOT) / DEFAULT_PLAYBOOKS_REL)
    if not target.is_file():
        return (default_primary_playbook(),)
    return parse_playbooks_yaml(target.read_text(encoding="utf-8"))


def load_enabled_playbooks(
    repo_root: Path | None = None, *, config_path: Path | None = None
) -> tuple[PlaybookConfig, ...]:
    """Load enabled playbooks in configured display order (falling back to `[v3.5-cta-core-h1]`)."""
    all_pbs = load_playbooks(repo_root, config_path=config_path)
    enabled = tuple(pb for pb in all_pbs if pb.enabled)
    return enabled if enabled else (default_primary_playbook(),)


def match_playbook_filter(
    playbooks: tuple[PlaybookConfig, ...] | list[PlaybookConfig],
    filter_token: str | None,
) -> tuple[PlaybookConfig, ...]:
    """
    Match enabled playbooks by optional case-insensitive report filter (`h1`, `500`, `s2`, `account_key`, or `label`).
    Returns all playbooks if `filter_token` is empty/None.
    """
    tok = (filter_token or "").strip().lower()
    if not tok or tok == "all":
        return tuple(playbooks)
    matched: list[PlaybookConfig] = []
    for pb in playbooks:
        haystack = f"{pb.account_key} {pb.label} {pb.strategy_module}".lower()
        if tok in haystack:
            matched.append(pb)
    return tuple(matched)
