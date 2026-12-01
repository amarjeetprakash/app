import asyncio
import random
import re
import time as time_mod
from datetime import datetime, time as dt_time, timedelta
from typing import Tuple

try:
    from zoneinfo import ZoneInfo  # Python 3.9+
except Exception:
    ZoneInfo = None

import db

DEFAULT_AUTONIGHT = {
    "enabled": True,
    "start": "00:00",
    "end": "06:00",
    "tz": "Asia/Kolkata"
}

_AUTONIGHT_CACHE_TTL = 30.0
_autonight_last_loaded = 0.0
AUTONIGHT_CFG = db.get_autonight_settings()
_autonight_last_loaded = time_mod.monotonic()


def _load_autonight() -> dict:
    return db.get_autonight_settings()


def _save_autonight(cfg: dict) -> None:
    global AUTONIGHT_CFG, _autonight_last_loaded
    AUTONIGHT_CFG = cfg.copy()
    _autonight_last_loaded = time_mod.monotonic()
    db.save_autonight_settings(AUTONIGHT_CFG)


def get_autonight_cfg(force: bool = False) -> dict:
    """Returns cached Auto-Night config, refreshing from DB only when TTL expires."""
    global AUTONIGHT_CFG, _autonight_last_loaded
    now_m = time_mod.monotonic()
    if force or (now_m - _autonight_last_loaded >= _AUTONIGHT_CACHE_TTL):
        AUTONIGHT_CFG = _load_autonight()
        _autonight_last_loaded = now_m
    return AUTONIGHT_CFG


def reload_autonight_cfg() -> dict:
    return get_autonight_cfg(force=False)


async def async_refresh_autonight_cfg() -> dict:
    """Refreshes cached Auto-Night config asynchronously without blocking the event loop."""
    global AUTONIGHT_CFG, _autonight_last_loaded
    cfg = await asyncio.to_thread(_load_autonight)
    AUTONIGHT_CFG = cfg
    _autonight_last_loaded = time_mod.monotonic()
    return AUTONIGHT_CFG


def _parse_hhmm(s: str) -> dt_time:
    s = s.strip()
    if re.fullmatch(r"\d{1,2}", s):
        h = int(s)
        if not (0 <= h <= 23):
            raise ValueError("Hour must be 0..23")
        return dt_time(h, 0)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        raise ValueError("Time must be HH or HH:MM (24h)")
    h, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mm <= 59):
        raise ValueError("Invalid time")
    return dt_time(h, mm)


def _get_now_tz(tz_name: str) -> datetime:
    if not tz_name:
        tz_name = "Asia/Kolkata"
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    try:
        from datetime import timezone
        if tz_name == "Asia/Kolkata":
            return datetime.now(timezone(timedelta(hours=5, minutes=30)))
    except Exception:
        pass
    return datetime.now()


def _get_cycle_seconds_with_jitter(cycle_min: float) -> int:
    if cycle_min in (7, 20):
        return random.randint(360, 480)
    seconds = int(cycle_min * 60)
    jitter = int(seconds * 0.15)
    return random.randint(seconds - jitter, seconds + jitter)


def _in_window(now_t: dt_time, start_t: dt_time, end_t: dt_time) -> bool:
    """True if now is within [start, end) with midnight wrap support."""
    if start_t <= end_t:
        return start_t <= now_t < end_t
    return (now_t >= start_t) or (now_t < end_t)


def _seconds_until_quiet_end(cfg: dict = None) -> int:
    """Return seconds until the end of quiet window (>= 1), assuming we are currently in quiet."""
    if cfg is None or cfg is AUTONIGHT_CFG:
        cfg = get_autonight_cfg()
    tz = cfg.get("tz") or DEFAULT_AUTONIGHT["tz"]
    now = _get_now_tz(tz)
    start_t = _parse_hhmm(cfg.get("start", DEFAULT_AUTONIGHT["start"]))
    end_t = _parse_hhmm(cfg.get("end", DEFAULT_AUTONIGHT["end"]))
    today = now.date()

    if start_t <= end_t:
        end_dt = datetime.combine(today, end_t, tzinfo=now.tzinfo)
        if now.time() >= end_t:
            end_dt = end_dt + timedelta(days=1)
    else:
        if now.time() < end_t:
            end_dt = datetime.combine(today, end_t, tzinfo=now.tzinfo)
        else:
            end_dt = datetime.combine(today + timedelta(days=1), end_t, tzinfo=now.tzinfo)

    seconds = int((end_dt - now).total_seconds())
    return max(1, seconds)


def _seconds_until_quiet_start(cfg: dict = None) -> int:
    if cfg is None or cfg is AUTONIGHT_CFG:
        cfg = get_autonight_cfg()
    tz = cfg.get("tz") or DEFAULT_AUTONIGHT["tz"]
    now = _get_now_tz(tz)
    start_t = _parse_hhmm(cfg.get("start", DEFAULT_AUTONIGHT["start"]))
    today = now.date()
    start_dt = datetime.combine(today, start_t, tzinfo=now.tzinfo)
    if now.time() >= start_t:
        start_dt = start_dt + timedelta(days=1)
    return int((start_dt - now).total_seconds())


def autonight_is_slow_mode(cfg: dict = None) -> bool:
    if cfg is None or cfg is AUTONIGHT_CFG:
        cfg = get_autonight_cfg()
    if not cfg.get("enabled", True):
        return False
    try:
        now = _get_now_tz(cfg.get("tz", DEFAULT_AUTONIGHT["tz"]))
        start_t = _parse_hhmm(cfg.get("start", DEFAULT_AUTONIGHT["start"]))
        end_t = _parse_hhmm(cfg.get("end", DEFAULT_AUTONIGHT["end"]))
        return _in_window(now.time(), start_t, end_t)
    except Exception:
        return False


def autonight_is_quiet(cfg: dict = None) -> bool:
    return autonight_is_slow_mode(cfg)


def autonight_status_text(cfg: dict = None) -> str:
    if cfg is None or cfg is AUTONIGHT_CFG:
        cfg = get_autonight_cfg()
    state = "ENABLED 🌙 (Slow Speed Mode)" if cfg.get("enabled", True) else "DISABLED ❌"
    start_str = cfg.get('start', DEFAULT_AUTONIGHT['start'])
    end_str = cfg.get('end', DEFAULT_AUTONIGHT['end'])
    tz_str = cfg.get('tz', DEFAULT_AUTONIGHT['tz'])
    return (
        f"🌙 Auto-Night Mode: **{state}**\n"
        f"Slow Window: **{start_str} → {end_str}**\n"
        f"☀️ Day Speed ({end_str} → {start_str}): **Safe Normal Speed (35s+ spacing, 6–8m cycle)**\n"
        f"🌙 Night Speed ({start_str} → {end_str}): **Ultra-Safe Slow Speed (60s+ spacing, 15–20m cycle)**\n"
        f"TZ: **{tz_str}**"
    )


def autonight_parse_command(arg: str, cfg: dict) -> Tuple[str, dict]:
    """
    Returns (message_text, updated_cfg or same).
    Supported: .night, .night on|off, .night 23:00 to 07:00, .night 23-7
    """
    arg = (arg or "").strip()
    if not arg:
        return (autonight_status_text(cfg), cfg)

    low = arg.lower()
    if low in {"on", "enable", "enabled"}:
        cfg = cfg.copy()
        cfg["enabled"] = True
        _save_autonight(cfg)
        return ("✅ Auto-Night **enabled**.\n" + autonight_status_text(cfg), cfg)

    if low in {"off", "disable", "disabled"}:
        cfg = cfg.copy()
        cfg["enabled"] = False
        _save_autonight(cfg)
        return ("🚫 Auto-Night **disabled**.\n" + autonight_status_text(cfg), cfg)

    m = re.fullmatch(
        r"\s*(\d{1,2}(?::\d{2})?)\s*(?:to|–|—|-)\s*(\d{1,2}(?::\d{2})?)\s*",
        arg
    )
    if not m:
        return (
            "❗ Format: `.night 23:00 to 07:00`\n"
            "Also works with a dash: `.night 23:00-07:00` (24-hour times).",
            cfg
        )

    start_raw, end_raw = m.group(1), m.group(2)
    try:
        start_t = _parse_hhmm(start_raw)
        end_t = _parse_hhmm(end_raw)
    except ValueError as e:
        return (f"❗ {e}", cfg)

    cfg = cfg.copy()
    cfg["start"] = f"{start_t.hour:02d}:{start_t.minute:02d}"
    cfg["end"] = f"{end_t.hour:02d}:{end_t.minute:02d}"
    _save_autonight(cfg)
    return (
        f"🕒 Auto-Night window updated:\n**{cfg['start']} → {cfg['end']}** ({cfg.get('tz','Asia/Kolkata')})\n"
        + autonight_status_text(cfg),
        cfg
    )
