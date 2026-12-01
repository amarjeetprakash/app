# Verified Python 3.11 compatible
import os
import sys
import subprocess

# Auto-install dependencies if missing
required_packages = {
    "telethon": "telethon==1.34.0",
    "colorama": "colorama==0.4.6"
}

missing_packages = []
for module_name, package_name in required_packages.items():
    try:
        __import__(module_name)
    except ImportError:
        missing_packages.append(package_name)

if missing_packages:
    print(f"[*] Missing dependencies detected: {missing_packages}")
    print("[*] Installing missing dependencies automatically...")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install"] + missing_packages)
        print("[*] Dependencies installed successfully. Restarting...")
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception as e:
        print(f"[!] Auto-installation failed: {e}")
        print("[!] Please run: pip install -r requirements.txt")
        sys.exit(1)

import asyncio
import logging
import random
import signal
import time as time_mod
from collections import deque
from datetime import timedelta
from typing import Any, List, Optional

try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except AttributeError:
    pass

import telethon.errors as _te
from telethon import TelegramClient, events
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    PeerFloodError,
    RPCError,
    SlowModeWaitError,
    UserBannedInChannelError,
)


class _MissingTelethonError(Exception):
    """Sentinel class for Telethon errors absent in older Telethon releases (e.g. 1.34.0)."""


def _opt_err(name: str):
    return getattr(_te, name, _MissingTelethonError)


ChatSendGifsForbiddenError = _opt_err("ChatSendGifsForbiddenError")
ChatSendMediaForbiddenError = _opt_err("ChatSendMediaForbiddenError")
ChatSendPlainForbiddenError = _opt_err("ChatSendPlainForbiddenError")
ChatSendStickersForbiddenError = _opt_err("ChatSendStickersForbiddenError")
EntitiesTooLongError = _opt_err("EntitiesTooLongError")
EntityBoundsInvalidError = _opt_err("EntityBoundsInvalidError")
FileReferenceExpiredError = _opt_err("FileReferenceExpiredError")
from colorama import Fore, Style, init

init(autoreset=True)
import db

# Modular imports (re-exported for compatibility)
from formatting import (  # noqa: F401
    SMALL_CAPS_MAP,
    _clamp_entities_to_utf16,
    _utf16_len,
    build_copy_message_payload,
    convert_to_small_caps_styled,
    generate_random_same_number_id,
    parse_spintax,
    parse_spintax_with_entities,
    transform_word_to_small_caps,
)
from autonight import (  # noqa: F401
    AUTONIGHT_CFG,
    DEFAULT_AUTONIGHT,
    _get_cycle_seconds_with_jitter,
    _get_now_tz,
    _in_window,
    _load_autonight,
    _parse_hhmm,
    _save_autonight,
    _seconds_until_quiet_end,
    _seconds_until_quiet_start,
    async_refresh_autonight_cfg,
    autonight_is_quiet,
    autonight_is_slow_mode,
    autonight_parse_command,
    autonight_status_text,
    get_autonight_cfg,
    reload_autonight_cfg,
)
from tg_helpers import (  # noqa: F401
    BOT_COMMAND_NAMES,
    STOP_WORDS,
    SYSTEM_MESSAGE_PATTERNS,
    check_write_permission,
    entity_cache,
    extract_and_normalize_links,
    extract_message_keywords,
    extract_topic_id,
    find_smart_matched_message,
    format_seconds,
    get_active_ad_messages,
    get_entity_display_name,
    get_group_search_keywords,
    get_telethon_proxy,
    is_valid_user_ad,
    parse_number_ranges,
    resolve_group_entity,
    strip_topic_id,
)
from commands import _get_config_groups, register_command_handler

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SESSIONS_DIR = os.path.join(APP_DIR, "sessions")
PID_FILE = os.path.join(APP_DIR, "runner.pid")
clients = {}
started_phones = set()
active_bots = {}


def _extract_sent_msg_ids(result: Any) -> List[int]:
    """Extracts Telegram message IDs from send_message/send_file/forward_messages/Updates responses."""
    if result is None:
        return []
    if isinstance(result, list):
        ids = []
        for item in result:
            mid = getattr(item, 'id', None)
            if mid is not None:
                ids.append(int(mid))
        return ids
    mid = getattr(result, 'id', None)
    if mid is not None:
        return [int(mid)]
    updates = getattr(result, 'updates', None)
    if isinstance(updates, list):
        ids = []
        for upd in updates:
            msg_obj = getattr(upd, 'message', None)
            if msg_obj is not None and getattr(msg_obj, 'id', None) is not None:
                ids.append(int(msg_obj.id))
            elif getattr(upd, 'id', None) is not None:
                ids.append(int(upd.id))
        return ids
    return []


async def interruptible_sleep(get_target_time, tz_name: str, wake_event: Optional[Any] = None):
    while True:
        if wake_event and wake_event.is_set():
            break
        target = get_target_time()
        if not target:
            break
        now = _get_now_tz(tz_name)
        if now >= target:
            break
        rem = (target - now).total_seconds()
        if rem <= 0:
            break
        sleep_chunk = min(rem, 0.5)
        if wake_event:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=sleep_chunk)
                break
            except asyncio.TimeoutError:
                pass
        else:
            await asyncio.sleep(sleep_chunk)


async def run_user_bot(config):
    phone = config["phone"]
    if phone in started_phones:
        return

    started_phones.add(phone)

    session_path = os.path.join(SESSIONS_DIR, f"{phone}.session")
    api_id = int(config["api_id"])
    api_hash = config["api_hash"]
    delay = config.get("msg_delay_sec", 20)
    cycle = config.get("cycle_delay_min", 7)

    loaded_errors = await asyncio.to_thread(db.get_errors, phone)

    user_state = {
        "delay": delay,
        "cycle": cycle,
        "use_copy": True,
        "smart_ad_mode": False,
        "rotate_mode": bool(config.get("rotate_mode", False)),
        "rotate_idx": 0,
        "autodel_old": bool(config.get("autodel_old", False)),
        "is_paused": bool(config.get("is_paused", False)),
        "blacklist": list(config.get("blacklist") or []),
        "success_total": 0,
        "fail_total": 0,
        "current_cycle_success": 0,
        "current_cycle_fail": 0,
        "next_msg_at": None,
        "status": "Paused ⏸️" if config.get("is_paused", False) else "Idle 😴",
        "logs": [],
        "errors": loaded_errors,
        "msg_seq": 0,
        "last_seq_id": None,
        "ads_updated": False,
        "active_ad_ids": set(),
        "bot_msg_ids": deque(maxlen=500),
        "wake_event": asyncio.Event(),
        "start_time": _get_now_tz(get_autonight_cfg().get("tz", DEFAULT_AUTONIGHT["tz"]))
    }

    def log_event(msg, details=None):
        tz = get_autonight_cfg().get("tz", DEFAULT_AUTONIGHT["tz"])
        now = _get_now_tz(tz)
        ts = now.strftime("%H:%M:%S")

        color = Fore.WHITE
        icon = "ℹ"

        lower_msg = msg.lower()
        is_err = False
        if "success" in lower_msg:
            color = Fore.GREEN
            icon = "✔"
        elif "failed" in lower_msg or "error" in lower_msg or "floodwait" in lower_msg:
            color = Fore.RED
            icon = "✖"
            is_err = True
        elif "processing" in lower_msg:
            color = Fore.CYAN
            icon = "📡"

        clean_msg = msg.replace("**", "")
        print(f"{Fore.MAGENTA}[{ts}] {color}{icon} {Fore.WHITE}{clean_msg}")

        user_state["logs"].append(f"[{ts}] {msg}")
        if len(user_state["logs"]) > 10:
            user_state["logs"].pop(0)

        if is_err:
            def _async_err_log():
                db.log_error(phone, ts, msg, details)
                user_state["errors"] = db.get_errors(phone)
            asyncio.create_task(asyncio.to_thread(_async_err_log))
        logger.info(f"[{phone}] {msg}")

    async def auto_remove_group(group_url: str, reason: str = "Banned/Not Joined"):
        groups = _get_config_groups(config)
        norm_url = str(group_url or "").strip().rstrip('/')
        removed = False
        for g in list(groups):
            if g.strip().rstrip('/') == norm_url or g == group_url:
                groups.remove(g)
                removed = True
        if removed:
            config["groups"] = groups
            await asyncio.to_thread(db.update_user_config, phone, groups=groups)
            log_event(f"🗑️ Auto-removed unusable group '{group_url}' ({reason}) from target list.")

    active_bots[phone] = {
        "client": None,
        "state": user_state,
        "config": config
    }

    proxy = get_telethon_proxy(config.get("proxy"))
    if proxy:
        logger.info(f"[{phone}] Connecting using proxy: {config['proxy'].get('addr')}:{config['proxy'].get('port')}")

    client = TelegramClient(session_path, api_id, api_hash, proxy=proxy)
    active_bots[phone]["client"] = client
    try:
        await client.connect()
        if not await client.is_user_authorized():
            logger.error(f"[{phone}] Session revoked or unauthorized.")
            active_bots.pop(phone, None)
            started_phones.discard(phone)
            return

        me = await client.get_me()
        me_id = me.id
        log_event(f"Bot connected: {config.get('name','N/A')} (ID: {me_id})")
    except Exception as e:
        logger.error(f"[{phone}] Connection failure: {e}")
        active_bots.pop(phone, None)
        started_phones.discard(phone)
        try:
            await client.disconnect()
        except Exception:
            pass
        return

    async def auto_populate_chat_ids():
        try:
            from telethon.tl.types import Channel, Chat
            dialogs = await client.get_dialogs()
            gmap = config.get("group_map", {})
            if not isinstance(gmap, dict):
                gmap = {}
            updated = False
            for d in dialogs:
                ent = d.entity
                is_group = False
                if isinstance(ent, Chat):
                    is_group = True
                elif isinstance(ent, Channel):
                    if getattr(ent, 'megagroup', False) or getattr(ent, 'gigagroup', False) or not getattr(ent, 'broadcast', False):
                        is_group = True

                if is_group and hasattr(ent, 'id'):
                    cid = ent.id
                    username = getattr(ent, 'username', None)
                    if username:
                        u1 = f"https://t.me/{username}"
                        if gmap.get(u1) != cid:
                            gmap[u1] = cid
                            updated = True
                    u2 = f"https://t.me/c/{cid}"
                    if gmap.get(u2) != cid:
                        gmap[u2] = cid
                        updated = True
                    gmap[str(cid)] = cid
            if updated:
                config["group_map"] = gmap
                await asyncio.to_thread(db.update_user_config, phone, group_map=gmap)
        except Exception as e:
            logger.debug(f"Auto-populate chat IDs background note: {e}")

    asyncio.create_task(auto_populate_chat_ids())

    async def delayed_delete(chat_id, msg_ids, delay=40):
        await asyncio.sleep(delay)
        try:
            await client.delete_messages(chat_id, msg_ids)
        except Exception:
            pass

    async def _is_saved_messages_event(event) -> bool:
        if getattr(event, 'chat_id', None) is not None:
            return event.chat_id == me_id
        try:
            chat = await event.get_chat()
            return bool(getattr(chat, 'is_self', False) or getattr(chat, 'id', None) == me_id)
        except Exception:
            return False

    @client.on(events.NewMessage(outgoing=True))
    async def out_ad_handler(event):
        if not event.message:
            return
        if event.message.id in user_state["bot_msg_ids"]:
            return
        if not await _is_saved_messages_event(event):
            return
        if not is_valid_user_ad(event.message, bot_msg_ids=user_state["bot_msg_ids"]):
            return
        user_state["active_ad_ids"].add(event.message.id)
        log_event("📢 New ad message detected in Saved Messages! Reloading ads real-time...")
        user_state["ads_updated"] = True
        user_state["wake_event"].set()

    @client.on(events.MessageDeleted())
    async def deleted_ad_handler(event):
        chat_id = getattr(event, 'chat_id', None)
        if chat_id is not None and chat_id != me_id:
            return
        deleted_ids = set(getattr(event, 'deleted_ids', None) or [])
        active_ids = user_state.get("active_ad_ids", set())
        matched = deleted_ids.intersection(active_ids)
        if not matched:
            return
        active_ids.difference_update(matched)
        log_event("🗑️ Ad deletion detected in Saved Messages! Reloading ads real-time...")
        user_state["ads_updated"] = True
        user_state["wake_event"].set()

    @client.on(events.MessageEdited(outgoing=True))
    async def edited_ad_handler(event):
        if not event.message:
            return
        if event.message.id in user_state["bot_msg_ids"]:
            return
        if not await _is_saved_messages_event(event):
            return
        if not is_valid_user_ad(event.message, bot_msg_ids=user_state["bot_msg_ids"]):
            return
        user_state["active_ad_ids"].add(event.message.id)
        log_event("✏️ Ad edit detected in Saved Messages! Reloading ads real-time...")
        user_state["ads_updated"] = True
        user_state["wake_event"].set()

    register_command_handler(
        client=client,
        phone=phone,
        config=config,
        user_state=user_state,
        log_event=log_event,
        delayed_delete=delayed_delete,
        perform_restart=perform_restart,
    )

    def _group_ads_into_units(messages: List[Any]) -> List[List[Any]]:
        """Groups consecutive album messages sharing the same grouped_id into one ad unit."""
        units: List[List[Any]] = []
        last_gid = None
        for m in messages:
            gid = getattr(m, 'grouped_id', None)
            if gid is not None and units and last_gid == gid:
                units[-1].append(m)
            else:
                units.append([m])
                last_gid = gid
        return units

    async def _refresh_ad_unit(unit: List[Any]) -> List[Any]:
        """Re-fetches ad messages from Saved Messages to refresh expired file references."""
        ids = [m.id for m in unit]
        refreshed = await client.get_messages("me", ids=ids)
        if not isinstance(refreshed, list):
            refreshed = [refreshed] if refreshed else []
        valid_refreshed = [m for m in refreshed if m and not getattr(m, 'empty', False)]
        return valid_refreshed or unit

    async def _forward_with_topic(target_entity, cur_unit: List[Any], topic_id: Optional[int]):
        msg_ids = [m.id for m in cur_unit]
        if topic_id is None:
            return await client.forward_messages(target_entity, msg_ids, from_peer="me")
        from telethon.tl.functions.messages import ForwardMessagesRequest
        from_peer = await client.get_input_entity("me")
        to_peer = await client.get_input_entity(target_entity)
        rand_ids = [random.randint(1, 2**62 - 1) for _ in msg_ids]
        return await client(ForwardMessagesRequest(
            from_peer=from_peer,
            id=msg_ids,
            to_peer=to_peer,
            random_id=rand_ids,
            top_msg_id=topic_id,
        ))

    async def _send_with_entity_fallback(
        target_entity,
        media_arg,
        caption: Optional[str],
        entities: Optional[List[Any]],
        link_preview: bool = False,
        reply_to: Optional[int] = None,
    ):
        """Sends message/media with automatic fallback if Telegram rejects custom emojis or formatting entities."""
        from telethon.tl.types import MessageEntityCustomEmoji
        attempts = [entities]
        if entities and any(isinstance(e, MessageEntityCustomEmoji) for e in entities):
            no_custom = [e for e in entities if not isinstance(e, MessageEntityCustomEmoji)]
            attempts.append(no_custom or None)
        if entities:
            attempts.append(None)

        last_err = None
        for ent_list in attempts:
            try:
                if media_arg is not None:
                    return await client.send_file(
                        target_entity,
                        media_arg,
                        caption=caption,
                        formatting_entities=ent_list,
                        reply_to=reply_to,
                    )
                return await client.send_message(
                    target_entity,
                    caption,
                    formatting_entities=ent_list,
                    link_preview=link_preview,
                    reply_to=reply_to,
                )
            except (EntityBoundsInvalidError, EntitiesTooLongError) as ee:
                last_err = ee
                continue
            except RPCError as re_err:
                err_l = str(re_err).lower()
                if "entity" in err_l or "custom_emoji" in err_l or "premium" in err_l:
                    last_err = re_err
                    continue
                raise
        if last_err:
            raise last_err
        return None

    async def _deliver_ad_unit(target_entity, unit: List[Any], topic_id: Optional[int] = None) -> List[int]:
        """Delivers a single ad or media album to target_entity (optionally in a forum topic) and returns sent IDs."""
        from telethon.tl.types import (
            MessageMediaContact,
            MessageMediaDice,
            MessageMediaGame,
            MessageMediaGeo,
            MessageMediaGeoLive,
            MessageMediaPoll,
            MessageMediaVenue,
            MessageMediaWebPage,
        )
        forward_only_media = (
            MessageMediaPoll, MessageMediaGeo, MessageMediaGeoLive,
            MessageMediaContact, MessageMediaDice, MessageMediaGame, MessageMediaVenue
        )

        async def _send_once(cur_unit: List[Any]):
            if not user_state["use_copy"]:
                return await _forward_with_topic(target_entity, cur_unit, topic_id)

            has_forward_only = any(isinstance(getattr(m, 'media', None), forward_only_media) for m in cur_unit)
            if has_forward_only:
                return await _forward_with_topic(target_entity, cur_unit, topic_id)

            media_items = [
                m.media for m in cur_unit
                if getattr(m, 'media', None) and not isinstance(m.media, MessageMediaWebPage)
            ]
            has_media = len(media_items) > 0
            is_uncaptioned_type = len(cur_unit) == 1 and bool(
                getattr(cur_unit[0], 'sticker', None)
                or getattr(cur_unit[0], 'voice', None)
                or getattr(cur_unit[0], 'video_note', None)
            )

            text_msg = next(
                (m for m in cur_unit if (getattr(m, 'raw_text', None) or getattr(m, 'message', None) or getattr(m, 'text', None) or "").strip()),
                cur_unit[0]
            )
            raw_body = getattr(text_msg, 'raw_text', None) or getattr(text_msg, 'message', None) or text_msg.text or ""
            raw_entities = getattr(text_msg, 'entities', None)
            has_web_preview = any(isinstance(getattr(m, 'media', None), MessageMediaWebPage) for m in cur_unit)

            user_state["msg_seq"] += 1
            seq_id = generate_random_same_number_id(exclude_id=user_state.get("last_seq_id"))
            user_state["last_seq_id"] = seq_id

            if is_uncaptioned_type:
                return await _send_with_entity_fallback(target_entity, media_items[0], None, None, reply_to=topic_id)

            max_cap = 1024 if has_media else 4096
            caption, entities = build_copy_message_payload(raw_body, raw_entities, seq_id, max_len=max_cap)
            media_arg = (media_items[0] if len(media_items) == 1 else media_items) if has_media else None
            return await _send_with_entity_fallback(
                target_entity,
                media_arg,
                caption,
                entities,
                link_preview=has_web_preview,
                reply_to=topic_id,
            )

        cur_unit = unit
        refreshed_once = False
        for retry_attempt in range(3):
            try:
                res = await _send_once(cur_unit)
                return _extract_sent_msg_ids(res)
            except FileReferenceExpiredError:
                if not refreshed_once:
                    refreshed_once = True
                    cur_unit = await _refresh_ad_unit(cur_unit)
                    continue
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError):
                if retry_attempt < 2:
                    await asyncio.sleep(1.5)
                else:
                    raise
        return []

    async def forward_loop():
        startup_cooldown_pending = True
        while True:
            cfg_night = get_autonight_cfg()
            tz = cfg_night.get("tz", DEFAULT_AUTONIGHT["tz"])
            user_state["ads_updated"] = False
            user_state["wake_event"].clear()
            ad_reload_needed = False
            try:
                if user_state.get("is_paused", False) or config.get("is_paused", False):
                    user_state["status"] = "Paused ⏸️"
                    now = _get_now_tz(tz)
                    user_state["next_msg_at"] = now + timedelta(minutes=user_state["cycle"])
                    await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                    continue

                groups_list = _get_config_groups(config)
                blk_set = {b.rstrip('/') for b in (user_state.get("blacklist") or config.get("blacklist") or [])}
                groups_list = [g for g in groups_list if g.rstrip('/') not in blk_set]

                if not groups_list:
                    log_event("No active target groups configured (or all blacklisted).")
                    user_state["status"] = "Idle (No Groups) 😴"
                    now = _get_now_tz(tz)
                    user_state["next_msg_at"] = now + timedelta(minutes=user_state["cycle"])
                    await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                    continue

                user_state["status"] = "Fetching Msgs 🔍"
                valid_messages = await get_active_ad_messages(client, bot_msg_ids=user_state["bot_msg_ids"])
                user_state["active_ad_ids"] = {m.id for m in valid_messages}

                if not valid_messages:
                    log_event("No valid user ad messages in Saved Messages.")
                    user_state["status"] = "Idle (No Ads) 😴"
                    now = _get_now_tz(tz)
                    user_state["next_msg_at"] = now + timedelta(minutes=user_state["cycle"])
                    await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                    continue

                ad_units = _group_ads_into_units(valid_messages)

                # Rotation Mode: send 1 ad unit per cycle, rotating cleanly
                if user_state.get("rotate_mode", False) and len(ad_units) > 1:
                    r_idx = user_state.get("rotate_idx", 0) % len(ad_units)
                    units_to_send = [ad_units[r_idx]]
                    user_state["rotate_idx"] = (r_idx + 1) % len(ad_units)
                else:
                    units_to_send = ad_units

                last_success_map = await asyncio.to_thread(db.get_last_success_map, phone)
                min_group_cooldown = max(60, int(user_state["cycle"] * 60 * 0.75))

                for msg_idx, unit in enumerate(units_to_send, 1):
                    if user_state.get("ads_updated", False) or ad_reload_needed:
                        log_event("📢 Ad update detected! Aborting queue to reload fresh ads immediately...")
                        user_state["ads_updated"] = False
                        user_state["wake_event"].clear()
                        ad_reload_needed = True
                        break

                    log_event(f"Processing message {msg_idx}/{len(units_to_send)}")
                    user_state["current_cycle_success"] = 0
                    user_state["current_cycle_fail"] = 0

                    groups_list = _get_config_groups(config)
                    blk_set = {b.rstrip('/') for b in (user_state.get("blacklist") or config.get("blacklist") or [])}
                    groups_list = [g for g in groups_list if g.rstrip('/') not in blk_set]
                    seen_targets = set()  # (entity_id, topic_id)

                    for i, group in enumerate(groups_list, 1):
                        if user_state.get("ads_updated", False) or ad_reload_needed:
                            log_event("📢 Ad update detected mid-group loop! Aborting to reload fresh ads immediately...")
                            user_state["ads_updated"] = False
                            user_state["wake_event"].clear()
                            ad_reload_needed = True
                            break

                        if user_state.get("is_paused", False) or config.get("is_paused", False):
                            break

                        if autonight_is_quiet(cfg_night):
                            break

                        # Persistent per-group cooldown check (protects against restart/reload re-spamming)
                        norm_g = str(group).strip().rstrip('/')
                        if msg_idx == 1 and (startup_cooldown_pending or user_state.get("rotate_mode", False)):
                            last_ok = last_success_map.get(norm_g, 0.0)
                            if last_ok > 0:
                                elapsed_since_ok = time_mod.time() - last_ok
                                if elapsed_since_ok < min_group_cooldown:
                                    rem_cd = int(min_group_cooldown - elapsed_since_ok)
                                    log_event(f"⏳ Persistent cooldown active for {group} ({rem_cd}s remaining). Skipping.")
                                    continue

                        user_state["status"] = f"Msg {msg_idx} -> Grp {i}/{len(groups_list)} 📡"
                        send_start = _get_now_tz(tz)
                        custom_sleep_done = False

                        try:
                            target_entity = await resolve_group_entity(client, group, config=config, phone=phone)
                            if target_entity == "__TRANSIENT__":
                                log_event(f"Temporary network issue resolving {group}. Skipping for this cycle.")
                                user_state["fail_total"] += 1
                                user_state["current_cycle_fail"] += 1
                                await asyncio.to_thread(db.log_group_analytics, phone, group, False, "Transient Network Error")
                                continue

                            if isinstance(target_entity, str):
                                log_event(f"Cannot resolve {group}. Auto-removing from target groups.")
                                user_state["fail_total"] += 1
                                user_state["current_cycle_fail"] += 1
                                await asyncio.to_thread(db.log_group_analytics, phone, group, False, "Cannot Resolve")
                                await auto_remove_group(group, "Cannot Resolve / Access Denied")
                                continue

                            topic_id = extract_topic_id(group)
                            ent_id = getattr(target_entity, 'id', None)
                            target_key = (ent_id, topic_id)
                            if ent_id is not None and target_key in seen_targets:
                                log_event(f"Skipping duplicate group entry {group} (already sent in this cycle).")
                                continue

                            perm_status = await check_write_permission(client, target_entity)
                            if perm_status in ("Temporarily Muted", "Locked (Admins Only)"):
                                log_event(f"Group {group} is '{perm_status}'. Skipping for this cycle without removing.")
                                user_state["fail_total"] += 1
                                user_state["current_cycle_fail"] += 1
                                await asyncio.to_thread(db.log_group_analytics, phone, group, False, perm_status)
                                continue
                            if perm_status != "Healthy":
                                log_event(f"Group {group} is '{perm_status}'. Auto-removing from target groups.")
                                user_state["fail_total"] += 1
                                user_state["current_cycle_fail"] += 1
                                await asyncio.to_thread(db.log_group_analytics, phone, group, False, perm_status)
                                await auto_remove_group(group, perm_status)
                                continue

                            fresh_valid = valid_messages
                            if not fresh_valid:
                                log_event("⚠️ No valid ads available in Saved Messages.")
                                ad_reload_needed = True
                                break

                            send_unit = unit
                            if user_state.get("smart_ad_mode", False):
                                matched_msg = find_smart_matched_message(group, target_entity, fresh_valid)
                                if matched_msg:
                                    matched_gid = getattr(matched_msg, 'grouped_id', None)
                                    if matched_gid is not None:
                                        send_unit = [m for m in fresh_valid if getattr(m, 'grouped_id', None) == matched_gid]
                                    else:
                                        send_unit = [matched_msg]
                                    log_event(f"🎯 Smart Ad Tag Match for {group}")

                            # Replace-Old-Ad Mode: delete previous posted ad(s) before posting new one
                            sent_db_key = f"{ent_id}:{topic_id or 0}" if ent_id is not None else norm_g
                            if user_state.get("autodel_old", False):
                                prev_ids = await asyncio.to_thread(db.get_last_sent_msg_ids, phone, sent_db_key)
                                if prev_ids:
                                    try:
                                        await client.delete_messages(target_entity, prev_ids)
                                    except Exception:
                                        pass

                            sent_ids = await _deliver_ad_unit(target_entity, send_unit, topic_id=topic_id)
                            if sent_ids:
                                await asyncio.to_thread(db.save_last_sent_msg_ids, phone, sent_db_key, sent_ids)

                            if ent_id is not None:
                                seen_targets.add(target_key)

                            user_state["success_total"] += 1
                            user_state["current_cycle_success"] += 1
                            last_success_map[norm_g] = time_mod.time()
                            log_event(f"Msg {msg_idx} Success -> {group}")
                            await asyncio.to_thread(db.log_group_analytics, phone, group, True, "OK")

                        except FloodWaitError as e:
                            log_event(f"FloodWait! Sleeping {e.seconds}s. Increasing delay for account safety.")
                            user_state["status"] = f"FloodWait ⏳ ({e.seconds}s)"
                            user_state["delay"] = min(user_state["delay"] + 25, 600)
                            config["msg_delay_sec"] = user_state["delay"]
                            await asyncio.to_thread(db.update_user_config, phone, msg_delay_sec=user_state["delay"])
                            now = _get_now_tz(tz)
                            user_state["next_msg_at"] = now + timedelta(seconds=e.seconds + 10)
                            await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=None)
                            custom_sleep_done = True
                        except PeerFloodError:
                            log_event("⚠️ Telegram PeerFlood limit! Cool-down mode activated. Pausing 20m & increasing delay.")
                            user_state["status"] = "Peer Flood Limit ⏳ (20m)"
                            user_state["delay"] = min(user_state["delay"] + 30, 300)
                            config["msg_delay_sec"] = user_state["delay"]
                            await asyncio.to_thread(db.update_user_config, phone, msg_delay_sec=user_state["delay"])
                            now = _get_now_tz(tz)
                            user_state["next_msg_at"] = now + timedelta(minutes=20)
                            await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=None)
                            custom_sleep_done = True
                        except SlowModeWaitError as e:
                            log_event(f"Slowmode in {group}. Waiting {e.seconds}s")
                            user_state["status"] = f"Slowmode ⏳ ({e.seconds}s)"
                            now = _get_now_tz(tz)
                            user_state["next_msg_at"] = now + timedelta(seconds=e.seconds + 2)
                            await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=None)
                            custom_sleep_done = True
                        except (UserBannedInChannelError, ChatWriteForbiddenError, ChannelPrivateError, ChatAdminRequiredError) as e:
                            err_name = type(e).__name__
                            log_event(f"Forbidden in {group} ({err_name}). Auto-removing group from target list.")
                            await asyncio.to_thread(db.log_group_analytics, phone, group, False, err_name)
                            await auto_remove_group(group, err_name)
                            user_state["fail_total"] += 1
                            user_state["current_cycle_fail"] += 1
                        except (ChatSendPlainForbiddenError, ChatSendMediaForbiddenError, ChatSendStickersForbiddenError, ChatSendGifsForbiddenError) as e:
                            err_name = type(e).__name__
                            log_event(f"Send type restricted in {group} ({err_name}). Skipping group.")
                            await asyncio.to_thread(db.log_group_analytics, phone, group, False, err_name)
                            user_state["fail_total"] += 1
                            user_state["current_cycle_fail"] += 1
                        except RPCError as e:
                            err_str = str(e).lower()
                            err_name = type(e).__name__
                            if "chat_send_" in err_str or "send_plain_forbidden" in err_str or "send_media_forbidden" in err_str or "send_stickers_forbidden" in err_str or "send_gifs_forbidden" in err_str:
                                log_event(f"Send type restricted in {group} ({err_name}). Skipping group.")
                            elif "not participant" in err_str or "usernotparticipant" in err_str or "banned" in err_str or "forbidden" in err_str or "private" in err_str:
                                log_event(f"Group {group} restriction ({err_name}). Auto-removing group from target list.")
                                await auto_remove_group(group, err_name)
                            elif "topic_closed" in err_str:
                                log_event(f"Topic closed in {group} ({err_name}). Skipping group.")
                            else:
                                log_event(f"RPCError for {group}: {e}")
                            await asyncio.to_thread(db.log_group_analytics, phone, group, False, err_name)
                            user_state["fail_total"] += 1
                            user_state["current_cycle_fail"] += 1
                        except Exception as e:
                            import traceback
                            tb_str = traceback.format_exc()
                            log_event(f"Unable to send message to {group} ({type(e).__name__}: {e}). Skipping group.", details=tb_str)
                            await asyncio.to_thread(db.log_group_analytics, phone, group, False, type(e).__name__)
                            user_state["fail_total"] += 1
                            user_state["current_cycle_fail"] += 1

                        if i < len(groups_list) and not custom_sleep_done:
                            if autonight_is_slow_mode(cfg_night):
                                eff_delay = max(user_state["delay"], 60.0)
                            else:
                                eff_delay = max(user_state["delay"], 35.0)

                            wait_time = eff_delay * random.uniform(0.85, 1.25)
                            elapsed = (_get_now_tz(tz) - send_start).total_seconds()
                            remaining_wait = max(0.5, wait_time - elapsed)

                            now = _get_now_tz(tz)
                            user_state["next_msg_at"] = now + timedelta(seconds=remaining_wait)
                            await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                            if user_state.get("ads_updated", False):
                                log_event("📢 Ad update detected during inter-group sleep! Aborting cycle...")
                                user_state["ads_updated"] = False
                                user_state["wake_event"].clear()
                                ad_reload_needed = True
                                break
                        elif i == len(groups_list):
                            user_state["next_msg_at"] = None

                    if ad_reload_needed:
                        break

                    if user_state["current_cycle_fail"] > 0:
                        user_state["delay"] = min(user_state["delay"] + 5, 120)
                        config["msg_delay_sec"] = user_state["delay"]
                        await asyncio.to_thread(db.update_user_config, phone, msg_delay_sec=user_state["delay"])
                        log_event(f"🛡️ Errors detected in cycle. Adaptively increased delay to {user_state['delay']}s for account safety.")
                    elif user_state["current_cycle_success"] > 0 and user_state["delay"] > 25:
                        user_state["delay"] -= 1
                        config["msg_delay_sec"] = user_state["delay"]
                        await asyncio.to_thread(db.update_user_config, phone, msg_delay_sec=user_state["delay"])

                    log_event(f"Msg {msg_idx} cycle complete. Success: {user_state['current_cycle_success']}, Fail: {user_state['current_cycle_fail']}")

                    if msg_idx < len(units_to_send):
                        if autonight_is_slow_mode(cfg_night):
                            user_state["status"] = "Waiting 🌙 (Night Slow Mode)"
                            sleep_seconds = random.randint(120, 240)
                        else:
                            user_state["status"] = f"Next Ad in {user_state['delay']}s ⏳"
                            sleep_seconds = max(user_state["delay"], 20)
                        now = _get_now_tz(tz)
                        user_state["next_msg_at"] = now + timedelta(seconds=sleep_seconds)
                        await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                        if user_state.get("ads_updated", False):
                            log_event("📢 Ad update detected during inter-msg sleep! Reloading ads...")
                            user_state["ads_updated"] = False
                            user_state["wake_event"].clear()
                            ad_reload_needed = True
                            break

                startup_cooldown_pending = False

                if ad_reload_needed or user_state.get("ads_updated", False):
                    user_state["ads_updated"] = False
                    user_state["wake_event"].clear()
                    log_event("🔄 Reloading updated ads real-time without delay...")
                    continue

                if autonight_is_slow_mode(cfg_night):
                    user_state["status"] = "Idle 🌙 (Night Slow Mode)"
                    sleep_seconds = random.randint(900, 1200)
                else:
                    user_state["status"] = "Idle 😴"
                    sleep_seconds = _get_cycle_seconds_with_jitter(user_state["cycle"])
                now = _get_now_tz(tz)
                user_state["next_msg_at"] = now + timedelta(seconds=sleep_seconds)
                await interruptible_sleep(lambda: user_state["next_msg_at"], tz, wake_event=user_state["wake_event"])
                if user_state.get("ads_updated", False):
                    user_state["ads_updated"] = False
                    user_state["wake_event"].clear()
                    log_event("🔄 Reloading updated ads real-time after sleep interrupt...")
                    continue

            except Exception as e:
                import traceback
                tb_str = traceback.format_exc()
                log_event(f"Error in forward loop: {e}", details=tb_str)
                await asyncio.sleep(60)

    asyncio.create_task(forward_loop())
    try:
        await client.run_until_disconnected()
    except Exception as e:
        logger.error(f"[{phone}] Disconnected with error: {e}")
    finally:
        active_bots.pop(phone, None)
        try:
            await client.disconnect()
        except Exception:
            pass
        if phone in started_phones:
            started_phones.remove(phone)
        log_event(f"Bot for {phone} stopped.")


async def perform_restart():
    """
    Gracefully disconnects active client connections, cleans up PID file,
    and restarts the runner process.
    """
    logger.info("Executing graceful process restart...")
    for _, b_info in list(active_bots.items()):
        cl = b_info.get("client")
        if cl:
            try:
                await cl.disconnect()
            except Exception:
                pass
    active_bots.clear()
    started_phones.clear()

    if os.path.exists(PID_FILE):
        try:
            os.remove(PID_FILE)
        except Exception:
            pass

    await asyncio.sleep(0.5)

    exec_path = sys.executable
    script_path = os.path.abspath(sys.argv[0])
    if os.name == 'nt':
        subprocess.Popen([exec_path, script_path] + sys.argv[1:], cwd=APP_DIR)
        os._exit(0)
    else:
        os.execv(exec_path, [exec_path, script_path] + sys.argv[1:])


async def user_loader():
    config_mtimes = {}
    while True:
        try:
            await async_refresh_autonight_cfg()
            configs = await asyncio.to_thread(db.get_all_user_configs)
            for config in configs:
                phone = config.get("phone")
                updated_at = config.get("updated_at", 0.0)
                if not phone:
                    continue

                is_paused = bool(config.get("is_paused", False))

                if phone not in started_phones:
                    asyncio.create_task(run_user_bot(config))
                    config_mtimes[phone] = updated_at
                elif updated_at > config_mtimes.get(phone, 0.0):
                    if phone in active_bots:
                        bot = active_bots[phone]
                        bot["config"].update(config)
                        state = bot["state"]
                        was_paused = state.get("is_paused", False)
                        state["delay"] = config.get("msg_delay_sec", 20)
                        state["cycle"] = config.get("cycle_delay_min", 7)
                        state["is_paused"] = is_paused
                        state["rotate_mode"] = bool(config.get("rotate_mode", False))
                        state["autodel_old"] = bool(config.get("autodel_old", False))
                        state["blacklist"] = list(config.get("blacklist") or [])
                        if was_paused and not is_paused:
                            state["wake_event"].set()
                    config_mtimes[phone] = updated_at
        except Exception as e:
            logger.error(f"Error loading user configs from database: {e}")
        await asyncio.sleep(10)


async def auto_restart_watchdog():
    start_time = time_mod.time()
    max_uptime = 30 * 3600
    while True:
        await asyncio.sleep(60)
        elapsed = time_mod.time() - start_time
        if elapsed >= max_uptime:
            logger.info("30-hour process uptime reached. Auto-restarting runner process...")
            print(Fore.YELLOW + "\n[🔁] 30-hour process uptime reached. Auto-restarting engine...")
            await perform_restart()


async def auto_24h_cleanup_task():
    while True:
        try:
            await asyncio.to_thread(db.purge_old_logs_and_analytics, 24.0)
            logger.info("Executed 24-hour automated database log and analytics cleanup.")
        except Exception as e:
            logger.error(f"Error in 24h cleanup task: {e}")
        await asyncio.sleep(3600)


async def main():
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    asyncio.create_task(auto_restart_watchdog())
    asyncio.create_task(auto_24h_cleanup_task())

    pid_file = PID_FILE
    with open(pid_file, "w") as f:
        f.write(str(os.getpid()))

    print(f"{Fore.CYAN}{Style.BRIGHT}╔════════════════════════════════════════════╗")
    print(f"{Fore.CYAN}║    {Fore.YELLOW}KURUP ADS V5 ELITE - WORKER ENGINE      {Fore.CYAN}║")
    print(f"{Fore.CYAN}║    {Fore.GREEN}Status: Operational                     {Fore.CYAN}║")
    print(f"{Fore.CYAN}╚════════════════════════════════════════════╝{Style.RESET_ALL}")
    print(f"{Fore.WHITE}Logs will appear below in real-time...\n")

    loop = asyncio.get_running_loop()

    def stop_all():
        logger.info("Shutdown signal received. Stopping...")
        for task in asyncio.all_tasks():
            task.cancel()

    if os.name != 'nt':
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_all)

    try:
        await user_loader()
    except asyncio.CancelledError:
        pass
    finally:
        try:
            if os.path.exists(pid_file):
                os.remove(pid_file)
        except Exception:
            pass


if __name__ == "__main__":
    while True:
        try:
            asyncio.run(main())
            break
        except (KeyboardInterrupt, SystemExit):
            logger.info("Shutdown requested. Exiting.")
            try:
                if os.path.exists(PID_FILE):
                    os.remove(PID_FILE)
            except Exception:
                pass
            break
        except Exception as e:
            import traceback
            tb_str = traceback.format_exc()
            logger.error(f"Fatal error in main runner process: {e}", exc_info=True)
            print(Fore.RED + f"\n[!] Engine process crashed: {e}. Auto-restarting in 5 seconds...\n{tb_str}")
            try:
                if os.path.exists(PID_FILE):
                    os.remove(PID_FILE)
            except Exception:
                pass
            time_mod.sleep(5)
