import asyncio
import logging
import random
import re
import tempfile
import os
import time as t_mod
from datetime import timedelta
from typing import Any, Callable, Dict, List

from telethon import events
from telethon.errors import FloodWaitError

import db
from autonight import (
    DEFAULT_AUTONIGHT,
    _get_cycle_seconds_with_jitter,
    _get_now_tz,
    _seconds_until_quiet_end,
    _seconds_until_quiet_start,
    autonight_is_quiet,
    autonight_parse_command,
    autonight_status_text,
    get_autonight_cfg,
)
from formatting import (
    build_copy_message_payload,
    generate_random_same_number_id,
    parse_spintax,
)
from tg_helpers import (
    check_write_permission,
    extract_and_normalize_links,
    extract_topic_id,
    format_seconds,
    get_active_ad_messages,
    get_entity_display_name,
    parse_number_ranges,
    resolve_group_entity,
    strip_topic_id,
)

logger = logging.getLogger(__name__)


def _get_config_groups(config: dict) -> List[str]:
    groups = config.get("groups", [])
    if not isinstance(groups, list):
        groups = db._normalize_groups(groups)
        config["groups"] = groups
    return groups


def _safe_uptime_delta(now, start_t):
    try:
        return now - start_t
    except TypeError:
        return now.replace(tzinfo=None) - start_t.replace(tzinfo=None)


def register_command_handler(
    client: Any,
    phone: str,
    config: Dict[str, Any],
    user_state: Dict[str, Any],
    log_event: Callable,
    delayed_delete: Callable,
    perform_restart: Callable,
):
    """Registers the Telethon command handler on `client` for owner & admin commands."""

    def command_wrapper(func):
        async def wrapper(event):
            try:
                await func(event)
            except Exception as e:
                import traceback
                tb_str = traceback.format_exc()
                logger.error(f"Error in command handler: {e}", exc_info=True)
                log_event(f"Command Error: {type(e).__name__} - {e}", details=tb_str)
        return wrapper

    @client.on(events.NewMessage)
    @command_wrapper
    async def command_handler(event):
        admin_id = await asyncio.to_thread(db.get_admin_id)
        is_owner = event.out
        is_admin = (admin_id is not None) and (event.sender_id == admin_id)
        if not (is_owner or is_admin):
            return

        text = (event.raw_text or "").strip()
        if not text:
            return

        if text.lower().startswith(("/start", "/help")):
            text = ".help"

        if not text.startswith("."):
            return

        parts = text.split(maxsplit=1)
        raw_cmd = parts[0]
        cmd = raw_cmd.lower()
        cmd_arg = parts[1].strip() if len(parts) > 1 else ""

        known_cmd_prefixes = (
            ".unquarantine", ".unblacklist", ".quarantine", ".blacklist",
            ".analytics", ".showads", ".delgroup", ".addgroup", ".autodel",
            ".spintax", ".restart", ".preview", ".addnum", ".select", ".delall",
            ".groups", ".status", ".errors", ".resume", ".rotate", ".import",
            ".export", ".delay", ".fetch", ".night", ".check", ".smart",
            ".error", ".pause", ".clean", ".delad", ".time", ".info",
            ".mode", ".join", ".ping", ".show", ".help", ".stats", ".add",
            ".ads", ".del",
        )
        matched_prefix = None
        for p in known_cmd_prefixes:
            if cmd == p or cmd.startswith(p + "@"):
                matched_prefix = p
                break
            if len(cmd) > len(p) and cmd.startswith(p) and not cmd[len(p)].isalpha():
                matched_prefix = p
                break

        if not matched_prefix:
            return

        if not cmd_arg and len(raw_cmd) > len(matched_prefix) and not cmd.startswith(matched_prefix + "@"):
            cmd_arg = raw_cmd[len(matched_prefix):].strip()
        cmd = matched_prefix

        orig_respond = event.respond

        async def auto_delete_respond(*args, **kwargs):
            resp = await orig_respond(*args, **kwargs)
            if resp:
                rid = getattr(resp, 'id', None)
                if rid is not None:
                    user_state["bot_msg_ids"].append(rid)
                    asyncio.create_task(delayed_delete(event.chat_id, [event.id, rid]))
            return resp

        event.respond = auto_delete_respond
        asyncio.create_task(delayed_delete(event.chat_id, [event.id]))

        if cmd == ".time":
            m_num = re.search(r'(\d+(?:\.\d+)?)', cmd_arg)
            if not m_num:
                await event.respond("❗ Usage: `.time 7m` or `.time 1h`")
                return
            num_val = float(m_num.group(1))
            if 'h' in cmd_arg.lower():
                num_val = num_val * 60
            value = int(round(num_val))
            if value <= 0:
                await event.respond("❗ Usage: `.time 7m` or `.time 1h`")
                return

            if value < 5:
                await event.respond("⚠️ Minimum cycle interval is **5 minutes**. Setting to 5m.")
                value = 5

            user_state["cycle"] = value
            config["cycle_delay_min"] = value
            await asyncio.to_thread(db.update_user_config, phone, cycle_delay_min=value)

            tz = get_autonight_cfg().get("tz", DEFAULT_AUTONIGHT["tz"])
            sleep_seconds = _get_cycle_seconds_with_jitter(value)
            user_state["next_msg_at"] = _get_now_tz(tz) + timedelta(seconds=sleep_seconds)
            await event.respond(f"✅ Cycle delay set to **{value} minutes**")

        elif cmd == ".delay":
            value = int(''.join(filter(str.isdigit, cmd_arg)) or "0")
            if value <= 0:
                await event.respond("❗ Usage: `.delay 25` (seconds)")
                return

            if value < 20:
                await event.respond("🛡️ Minimum safe message delay is **20 seconds** to prevent Telegram bans. Setting to 20s.")
                value = 20

            user_state["delay"] = value
            config["msg_delay_sec"] = value
            await asyncio.to_thread(db.update_user_config, phone, msg_delay_sec=value)

            tz = get_autonight_cfg().get("tz", DEFAULT_AUTONIGHT["tz"])
            user_state["next_msg_at"] = _get_now_tz(tz) + timedelta(seconds=value)
            await event.respond(f"🛡️ Safe message delay set to **{value} seconds** (Organic Human Jitter ±20%)")

        elif cmd == ".status":
            cfg_night = get_autonight_cfg()
            quiet_countdown = ""
            if cfg_night.get("enabled", True):
                if autonight_is_quiet(cfg_night):
                    rem = _seconds_until_quiet_end(cfg_night)
                    quiet_countdown = f"\n🌙 **Quiet Hours Active** (Ends in `{format_seconds(rem)}`)"
                else:
                    rem = _seconds_until_quiet_start(cfg_night)
                    quiet_countdown = f"\n🌙 **Next Quiet Period**: In `{format_seconds(rem)}`"

            next_msg_str = "N/A"
            if user_state["next_msg_at"]:
                next_msg_str = user_state["next_msg_at"].strftime("%H:%M:%S")

            rot_str = "ON 🔁 (1 ad/cycle)" if user_state.get("rotate_mode") else "OFF (All ads)"
            autodel_str = "ON 🧹" if user_state.get("autodel_old") else "OFF"
            smart_str = "ON 🎯" if user_state.get("smart_ad_mode") else "OFF"

            reply = (
                f"⚙️ **System Status Panel**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"🔄 **Current State:** `{user_state['status']}`\n"
                f"📍 **Target Groups:** `{len(_get_config_groups(config))}`\n"
                f"🕒 **Next Action at:** `{next_msg_str}`\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⏱ **Cycle Interval:** `{user_state['cycle']} min` (±15% jitter)\n"
                f"Spacing: `{user_state['delay']} sec` (between groups)\n"
                f"Mode: `{'Copy' if user_state['use_copy'] else 'Forward'}` | Rotation: `{rot_str}`\n"
                f"Replace Old Ad: `{autodel_str}` | Smart Match: `{smart_str}`\n"
                f"━━━━━━━━━━━━━━━━━━"
                + quiet_countdown
            )
            await event.respond(reply)

        elif cmd == ".stats":
            cfg_night = get_autonight_cfg()
            tz = cfg_night.get("tz", DEFAULT_AUTONIGHT["tz"])
            now = _get_now_tz(tz)
            delta = _safe_uptime_delta(now, user_state["start_time"])
            uptime = str(delta).split('.')[0]

            elapsed_seconds = max(0.0, delta.total_seconds())
            total_sends = user_state["success_total"] + user_state["fail_total"]
            sends_per_hour = (total_sends / (elapsed_seconds / 3600)) if elapsed_seconds > 0 else 0.0

            next_msg_str = "N/A"
            if user_state["next_msg_at"]:
                next_msg_str = user_state["next_msg_at"].strftime("%H:%M:%S")

            next_label = "🕒 Next Delivery"
            if "Idle" in user_state["status"] or "Waiting" in user_state["status"]:
                next_label = "🕒 Next Cycle"
            elif "Msg" in user_state["status"]:
                next_label = "🕒 Next Group"

            quiet_countdown = ""
            if cfg_night.get("enabled", True):
                if autonight_is_quiet(cfg_night):
                    rem = _seconds_until_quiet_end(cfg_night)
                    quiet_countdown = f"🌙 **Quiet Mode**: Ends in `{format_seconds(rem)}`"
                else:
                    rem = _seconds_until_quiet_start(cfg_night)
                    quiet_countdown = f"🌙 **Next Quiet**: In `{format_seconds(rem)}`"

            log_text = "\n".join(user_state["logs"][-5:]) if user_state["logs"] else "No logs yet."

            reply = (
                f"📊 **System Statistics**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"👤 **Account:** {config.get('name')} ({phone})\n"
                f"⏱ **Uptime:** `{uptime}`\n"
                f"🔄 **Status:** {user_state['status']}\n"
                f"📍 **Groups:** {len(_get_config_groups(config))}\n"
                f"⚡ **Average Speed:** `{sends_per_hour:.1f} posts/hour`\n"
                f"{quiet_countdown}\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"✅ **Total Success:** `{user_state['success_total']}`\n"
                f"❌ **Total Failed:** `{user_state['fail_total']}`\n"
                f"{next_label}: `{next_msg_str}`\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📜 **Recent Logs:**\n`{log_text}`"
            )
            await event.respond(reply)

        elif cmd == ".info":
            reply = (
                f"❀ User Info:\n"
                f"❀ Name: {config.get('name')}\n"
                f"❀ Cycle Delay: {user_state['cycle']} min\n"
                f"❀ Message Delay: {user_state['delay']} sec\n"
                f"❀ Rotation Mode: {'ON' if user_state.get('rotate_mode') else 'OFF'}\n"
                f"❀ Replace Old Ad: {'ON' if user_state.get('autodel_old') else 'OFF'}\n"
                f"❀ Groups: {len(_get_config_groups(config))}\n"
                f"❀ Plan Access: Lifetime\n\n"
                + autonight_status_text(get_autonight_cfg())
            )
            await event.respond(reply)

        elif cmd == ".fetch":
            progress_msg = await event.respond("⏳ **Fetching unadded joined groups from your account...**")
            try:
                from telethon.tl.types import Channel, Chat
                dialogs = await client.get_dialogs()
                groups_list = _get_config_groups(config)
                gmap = config.get("group_map", {})
                if not isinstance(gmap, dict):
                    gmap = {}

                already_added = set()
                for g_item in groups_list:
                    clean_g = strip_topic_id(g_item).lower()
                    already_added.add(clean_g)
                    if clean_g in gmap:
                        already_added.add(str(gmap[clean_g]))

                fetched = []
                for d in dialogs:
                    ent = d.entity
                    is_group = False
                    if isinstance(ent, Chat):
                        is_group = True
                    elif isinstance(ent, Channel):
                        if getattr(ent, 'megagroup', False) or getattr(ent, 'gigagroup', False) or not getattr(ent, 'broadcast', False):
                            is_group = True

                    if is_group:
                        username = getattr(ent, 'username', None)
                        ent_id = getattr(ent, 'id', None)
                        cid_str = str(ent_id) if ent_id else None

                        if username:
                            link = f"https://t.me/{username}"
                        elif ent_id:
                            cid = str(ent_id)
                            if cid.startswith("-100"):
                                cid = cid[4:]
                            elif cid.startswith("-"):
                                cid = cid[1:]
                            link = f"https://t.me/c/{cid}"
                        else:
                            continue

                        clean_link = link.strip().rstrip('/').lower()
                        if clean_link in already_added or (username and f"https://t.me/{username}".lower() in already_added) or (cid_str and cid_str in already_added):
                            continue

                        name = get_entity_display_name(ent, "Group")
                        fetched.append({
                            "title": name,
                            "link": link,
                            "username": username,
                            "entity": ent,
                            "id": ent_id
                        })

                if not fetched:
                    await progress_msg.edit("📋 All joined groups are already added to your target list!")
                    return

                user_state["fetched_groups"] = fetched

                lines = [
                    f"📋 **Joined Target Groups ({len(fetched)})**",
                    "━━━━━━━━━━━━━━━━━━"
                ]
                for idx, item in enumerate(fetched, 1):
                    tag_str = f" (@{item['username']})" if item['username'] else f" ({item['link']})"
                    id_str = f" `[ID: {item['id']}]`" if item.get('id') else ""
                    lines.append(f"{idx}. 👥 **{item['title']}**{tag_str}{id_str}")

                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append("💡 **Option 1**: `.addnum 1,3,5` or `.addnum 1-5` or `.addnum all` (Add via sequence numbers)")
                lines.append("💡 **Option 2**: `.add <url>` or `.addgroup <url1>, <url2>` (Add via manual link)")

                try:
                    await progress_msg.delete()
                except Exception:
                    pass

                current_chunk = []
                current_len = 0
                for line in lines:
                    if current_len + len(line) + 1 > 4000:
                        await event.respond("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += len(line) + 1
                if current_chunk:
                    await event.respond("\n".join(current_chunk))

            except Exception as e:
                logger.error(f"Fetch error: {e}", exc_info=True)
                await progress_msg.edit(f"❌ Failed to fetch groups: {type(e).__name__} - {e}")

        elif cmd in (".addnum", ".select"):
            fetched = user_state.get("fetched_groups", [])
            if not fetched:
                await event.respond("⚠️ No fetched groups available.\n💡 Please run `.fetch` first to view your joined groups list!")
                return

            if not cmd_arg:
                await event.respond("⚠️ Usage: `.addnum 1,3,5` or `.addnum 1-5` or `.addnum all`\n(Run `.fetch` first to view list)")
                return

            selected_indices = parse_number_ranges(cmd_arg, len(fetched))
            if not selected_indices:
                await event.respond(f"⚠️ Invalid selection. Range: 1 to {len(fetched)}")
                return

            groups_list = _get_config_groups(config)
            gmap = config.get("group_map", {})
            if not isinstance(gmap, dict):
                gmap = {}
            added_names, skipped_names = [], []

            for idx in selected_indices:
                item = fetched[idx - 1]
                link = item["link"]
                ent = item.get("entity")
                if ent and hasattr(ent, 'id'):
                    gmap[link.strip().rstrip('/')] = ent.id
                if link not in groups_list:
                    groups_list.append(link)
                    added_names.append(f"{idx}. {item['title']}")
                else:
                    skipped_names.append(f"{idx}. {item['title']}")

            config["groups"] = groups_list
            config["group_map"] = gmap
            await asyncio.to_thread(db.update_user_config, phone, groups=groups_list, group_map=gmap)

            reply = [
                "📊 **Sequence Group Selection Results**",
                "━━━━━━━━━━━━━━━━━━"
            ]
            if added_names:
                reply.append(f"✅ **Added ({len(added_names)}):**")
                reply.extend(added_names[:25])
                if len(added_names) > 25:
                    reply.append(f"...and {len(added_names) - 25} more.")
            if skipped_names:
                reply.append(f"\n⚠️ **Skipped Duplicates ({len(skipped_names)}):**")
                reply.extend(skipped_names[:10])

            reply.append("\n━━━━━━━━━━━━━━━━━━")
            reply.append(f"📍 **Total Active Target Groups:** `{len(groups_list)}`")
            await event.respond("\n".join(reply))

        elif cmd in (".addgroup", ".add"):
            links = extract_and_normalize_links(cmd_arg)
            if not links:
                await event.respond("⚠️ No valid group links or usernames found.\nFormat: `.add @group1` or `.add https://t.me/c/123456/42` (forum topic link)")
                return
            added, skipped = [], []
            groups_list = _get_config_groups(config)
            gmap = config.get("group_map", {})
            if not isinstance(gmap, dict):
                gmap = {}
            for link in links:
                if link not in groups_list:
                    groups_list.append(link)
                    added.append(link)
                else:
                    skipped.append(link)
                clean_lk = strip_topic_id(link)
                try:
                    target_ent = await resolve_group_entity(client, link, config=config, phone=phone)
                    if hasattr(target_ent, 'id'):
                        gmap[clean_lk] = target_ent.id
                except Exception:
                    pass
            config["groups"] = groups_list
            config["group_map"] = gmap
            await asyncio.to_thread(db.update_user_config, phone, groups=groups_list, group_map=gmap)
            msg = []
            if added:
                msg.append(f"✅ Added **{len(added)}** new group(s).")
            if skipped:
                msg.append(f"⚠️ Skipped **{len(skipped)}** duplicate(s).")
            await event.respond("\n".join(msg) or "No changes.")

        elif cmd == ".delall":
            config["groups"] = []
            await asyncio.to_thread(db.update_user_config, phone, groups=[])
            await event.respond("🗑️ Target groups list cleared completely.")
            return

        elif cmd == ".delgroup":
            arg = cmd_arg.lower()
            if arg in ("all", "al"):
                config["groups"] = []
                await asyncio.to_thread(db.update_user_config, phone, groups=[])
                await event.respond("🗑️ Target groups list cleared completely.")
                return

            links = extract_and_normalize_links(cmd_arg)
            if not links:
                await event.respond("⚠️ Usage: `.delgroup <link1> ...` or `.delgroup all` to clear list.")
                return
            removed, skipped = [], []
            groups_list = _get_config_groups(config)
            for link in links:
                normalized_link = link.rstrip('/')
                found = None
                for g in groups_list:
                    if g.rstrip('/') == normalized_link:
                        found = g
                        break
                if found:
                    groups_list.remove(found)
                    removed.append(link)
                else:
                    skipped.append(link)
            config["groups"] = groups_list
            await asyncio.to_thread(db.update_user_config, phone, groups=groups_list)
            msg = []
            if removed:
                msg.append(f"✅ Removed **{len(removed)}** group(s).")
            if skipped:
                msg.append(f"⚠️ Skipped **{len(skipped)}** group(s) (not in list).")
            await event.respond("\n".join(msg) or "No changes.")

        elif cmd == ".groups":
            groups_list = _get_config_groups(config)
            gmap = config.get("group_map", {})
            if not isinstance(gmap, dict):
                gmap = {}
            if not groups_list:
                await event.respond("📋 No groups configured.")
            else:
                lines = [f"❀ Target Groups ({len(groups_list)}):", "━━━━━━━━━━━━━━━━━━"]
                for idx, g in enumerate(groups_list, 1):
                    clean_g = strip_topic_id(g)
                    cid = gmap.get(clean_g) or gmap.get(g.strip().rstrip('/'))
                    topic_id = extract_topic_id(g)
                    id_tag = f" `[ID: {cid}]`" if cid else ""
                    topic_tag = f" `[Topic: {topic_id}]`" if topic_id else ""
                    lines.append(f"{idx}. **{g}**{id_tag}{topic_tag}")

                current_chunk = []
                current_len = 0
                for line in lines:
                    if current_len + len(line) + 1 > 4000:
                        await event.respond("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += len(line) + 1
                if current_chunk:
                    await event.respond("\n".join(current_chunk))

        elif cmd == ".night":
            cfg_night = get_autonight_cfg()
            msg, _ = await asyncio.to_thread(autonight_parse_command, cmd_arg, cfg_night)
            await event.respond(msg)

        elif cmd == ".mode":
            if "forward" in cmd_arg.lower():
                user_state["use_copy"] = False
                await event.respond("✅ Mode set to **Forward** (will show 'Forwarded from...')")
            else:
                user_state["use_copy"] = True
                await event.respond("✅ Mode set to **Copy** (looks like a fresh message)")

        elif cmd == ".rotate":
            low = cmd_arg.lower()
            if low in ("on", "enable", "enabled"):
                new_rot = True
            elif low in ("off", "disable", "disabled"):
                new_rot = False
            else:
                new_rot = not user_state.get("rotate_mode", False)
            user_state["rotate_mode"] = new_rot
            config["rotate_mode"] = new_rot
            await asyncio.to_thread(db.update_user_config, phone, rotate_mode=new_rot)
            status_text = (
                "ENABLED 🔁 (Sends 1 rotated ad per cycle for maximum anti-ban safety)"
                if new_rot
                else "DISABLED (Sends all Saved Messages ads each cycle)"
            )
            await event.respond(f"🔁 Ad Rotation Mode is now **{status_text}**")

        elif cmd == ".autodel":
            low = cmd_arg.lower()
            if low in ("on", "enable", "enabled"):
                new_ad = True
            elif low in ("off", "disable", "disabled"):
                new_ad = False
            else:
                new_ad = not user_state.get("autodel_old", False)
            user_state["autodel_old"] = new_ad
            config["autodel_old"] = new_ad
            await asyncio.to_thread(db.update_user_config, phone, autodel_old=new_ad)
            status_text = (
                "ENABLED 🧹 (Deletes previous ad in each GC before posting the new one)"
                if new_ad
                else "DISABLED (Keeps previous ads in GCs)"
            )
            await event.respond(f"🧹 Replace-Old-Ad Mode is now **{status_text}**")

        elif cmd == ".join":
            links = extract_and_normalize_links(cmd_arg)
            if not links:
                await event.respond("⚠️ Usage: `.join <link1> <link2> ...` (supports usernames and invite links)")
                return

            progress_msg = await event.respond(f"🔄 Preparing to join {len(links)} groups...")
            success, fail = 0, 0
            for idx, link in enumerate(links, 1):
                try:
                    await progress_msg.edit(f"⏳ **[{idx}/{len(links)}] Joining:** {link}\n*(Anti-Flood delay active)*")
                    clean_link = strip_topic_id(link)
                    if "t.me/+" in clean_link:
                        hash_val = clean_link.split('+')[-1]
                        from telethon.tl.functions.messages import ImportChatInviteRequest
                        await client(ImportChatInviteRequest(hash_val))
                    elif "t.me/joinchat/" in clean_link:
                        hash_val = clean_link.split('joinchat/')[-1]
                        from telethon.tl.functions.messages import ImportChatInviteRequest
                        await client(ImportChatInviteRequest(hash_val))
                    else:
                        username = clean_link.split('/')[-1]
                        from telethon.tl.functions.channels import JoinChannelRequest
                        await client(JoinChannelRequest(username))
                    success += 1
                except Exception as e:
                    logger.error(f"Join error {link}: {e}")
                    fail += 1

                if idx < len(links):
                    await asyncio.sleep(random.randint(10, 20))
            await progress_msg.edit(f"📊 **Join Session Complete!**\n━━━━━━━━━━━━━━━━━━\n✅ Successfully Joined: **{success}**\n❌ Failed / Already Joined: **{fail}**")

        elif cmd == ".check":
            groups_list = _get_config_groups(config)
            if not groups_list:
                await event.respond("📋 No groups configured to check.")
                return

            progress_msg = await event.respond(f"🔍 Auditing permissions on {len(groups_list)} groups...")
            results = [
                f"📊 **Group Health Report ({len(groups_list)})**",
                "━━━━━━━━━━━━━━━━━━"
            ]
            for idx, group in enumerate(list(groups_list), 1):
                group_str = str(group or "").strip()
                try:
                    target_entity = await resolve_group_entity(client, group_str, config=config, phone=phone)
                    display_name = get_entity_display_name(target_entity, group_str)

                    if target_entity == "__TRANSIENT__":
                        results.append(f"{idx}. ⚠️ **{group_str}** | Temporary Network Error")
                        continue
                    if isinstance(target_entity, str):
                        results.append(f"{idx}. ❌ **{display_name}** | Access Denied")
                        continue

                    status = await check_write_permission(client, target_entity)
                    topic_id = extract_topic_id(group_str)
                    topic_note = f" [Topic {topic_id}]" if topic_id else ""
                    if status == "Healthy":
                        results.append(f"{idx}. ✅ **{display_name}**{topic_note} | Healthy")
                    else:
                        results.append(f"{idx}. ⚠️ **{display_name}**{topic_note} | {status}")
                except Exception as e:
                    logger.error(f"Check error on {group_str}: {e}", exc_info=True)
                    results.append(f"{idx}. ❌ **{group_str}** | Error: {type(e).__name__}")

            try:
                await progress_msg.delete()
            except Exception:
                pass

            current_chunk = []
            current_len = 0
            for line in results:
                if current_len + len(line) + 1 > 4000:
                    await event.respond("\n".join(current_chunk))
                    current_chunk = [line]
                    current_len = len(line)
                else:
                    current_chunk.append(line)
                    current_len += len(line) + 1
            if current_chunk:
                await event.respond("\n".join(current_chunk))

        elif cmd == ".smart":
            curr = user_state.get("smart_ad_mode", False)
            user_state["smart_ad_mode"] = not curr
            status_text = "ENABLED 🎯 (Prioritizes group topic tag matches)" if user_state["smart_ad_mode"] else "DISABLED 🔄 (Standard sequential flow)"
            await event.respond(f"🧠 Smart Ad Sender is now **{status_text}**")

        elif cmd in (".error", ".errors"):
            arg = cmd_arg
            if arg.lower() == "clear":
                user_state["errors"] = []
                await asyncio.to_thread(db.clear_errors, phone)
                await event.respond("🗑️ Error logs cleared successfully.")
                return

            if arg.isdigit():
                idx = int(arg) - 1
                errs = user_state.get("errors", [])
                if idx < 0 or idx >= len(errs):
                    await event.respond(f"⚠️ Invalid error index. Range: 1-{len(errs)}")
                else:
                    err = errs[idx]
                    details = str(err.get("details") or "No further traceback details available.")
                    safe_msg = str(err.get("message") or "").replace("`", "'")
                    if len(details) > 3400:
                        details = "...(truncated)...\n" + details[-3400:]
                    reply = (
                        f"❌ **Error Detail #{idx + 1}**\n"
                        f"🕒 **Time:** `{err['timestamp']}`\n"
                        f"📝 **Message:** `{safe_msg}`\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"🔍 **Traceback / Context:**\n"
                        f"```python\n{details}\n```"
                    )
                    await event.respond(reply)
                return

            err_list = user_state.get("errors", [])
            if not err_list:
                await event.respond("📋 No errors recorded.")
            else:
                lines = [
                    "❌ **Recent Error Console**",
                    f"👤 **Account:** {config.get('name')} ({phone})",
                    "━━━━━━━━━━━━━━━━━━"
                ]
                for i, err in enumerate(err_list, 1):
                    safe_msg = str(err.get("message") or "").replace("`", "'")
                    lines.append(f"{i}. `[{err['timestamp']}]` {safe_msg}")
                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append("💡 Type `.error <num>` to see detailed tracebacks.")
                lines.append("💡 Type `.error clear` to reset the log.")
                current_chunk = []
                current_len = 0
                for line in lines:
                    if current_len + len(line) + 1 > 4000:
                        await event.respond("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += len(line) + 1
                if current_chunk:
                    await event.respond("\n".join(current_chunk))

        elif cmd == ".pause":
            user_state["is_paused"] = True
            config["is_paused"] = True
            await asyncio.to_thread(db.update_user_config, phone, is_paused=True)
            log_event("⏸️ Engine paused by user command.")
            await event.respond("⏸️ **Engine Paused.** Message forwarding sequence paused until `.resume` is typed.")

        elif cmd == ".resume":
            user_state["is_paused"] = False
            config["is_paused"] = False
            await asyncio.to_thread(db.update_user_config, phone, is_paused=False)
            user_state["wake_event"].set()
            log_event("▶️ Engine resumed by user command.")
            await event.respond("▶️ **Engine Resumed.** Message forwarding sequence active!")

        elif cmd == ".ping":
            start_ping = t_mod.time()
            me = await client.get_me()
            latency = int((t_mod.time() - start_ping) * 1000)

            tz = get_autonight_cfg().get("tz", DEFAULT_AUTONIGHT["tz"])
            now = _get_now_tz(tz)
            delta = _safe_uptime_delta(now, user_state["start_time"])
            uptime = str(delta).split('.')[0]
            p_status = "Paused ⏸️" if user_state.get("is_paused") else "Active ▶️"

            await event.respond(
                f"🏓 **Pong!**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"⚡ **Telegram Latency:** `{latency} ms`\n"
                f"⏱ **Uptime:** `{uptime}`\n"
                f"⚙️ **Engine Status:** `{p_status}`\n"
                f"👤 **Account:** `{get_entity_display_name(me, 'Me')}` (`{phone}`)"
            )

        elif cmd == ".spintax":
            sample = cmd_arg or "{Hello|Hi|Hey} {friend|buddy|mate}! Check out our {amazing|best|top} offer!"
            result = parse_spintax(sample)
            await event.respond(
                f"🎲 **Spintax Live Generator**\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"📝 **Template:** `{sample}`\n"
                f"✨ **Output:** `{result}`"
            )

        elif cmd == ".analytics":
            stats = await asyncio.to_thread(db.get_group_analytics, phone)
            if not stats:
                await event.respond("📊 No group analytics data recorded yet.")
            else:
                lines = [
                    "📊 **Target Group Performance Analytics**",
                    f"👤 **Account:** {config.get('name')} ({phone})",
                    "━━━━━━━━━━━━━━━━━━"
                ]
                total_posts = 0
                for idx, s in enumerate(stats[:20], 1):
                    tot = s["success_count"] + s["fail_count"]
                    total_posts += tot
                    rate = (s["success_count"] / tot * 100) if tot > 0 else 0
                    lines.append(f"{idx}. **{s['group_url']}**\n   ✅ {s['success_count']} | ❌ {s['fail_count']} | `{rate:.1f}% success` | Status: `{s['last_status']}`")

                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append(f"📍 **Tracked Groups:** `{len(stats)}` | **Total Post Attempts:** `{total_posts}`")

                current_chunk = []
                current_len = 0
                for line in lines:
                    if current_len + len(line) + 1 > 4000:
                        await event.respond("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += len(line) + 1
                if current_chunk:
                    await event.respond("\n".join(current_chunk))

        elif cmd in (".blacklist", ".quarantine"):
            links = extract_and_normalize_links(cmd_arg)
            blk_list = list(user_state.get("blacklist") or config.get("blacklist") or [])
            if not links:
                if not blk_list:
                    await event.respond("🛡️ **Group Blacklist / Quarantine is empty.**\nUsage: `.blacklist <link1> <link2>`")
                else:
                    lines = [f"🛡️ **Group Blacklist ({len(blk_list)}):**", "━━━━━━━━━━━━━━━━━━"]
                    for idx, b in enumerate(blk_list, 1):
                        lines.append(f"{idx}. `{b}`")
                    await event.respond("\n".join(lines))
            else:
                groups_list = _get_config_groups(config)
                added = []
                for lk in links:
                    norm = lk.rstrip('/')
                    if norm not in blk_list:
                        blk_list.append(norm)
                        added.append(norm)
                    if norm in groups_list:
                        groups_list.remove(norm)
                user_state["blacklist"] = blk_list
                config["blacklist"] = blk_list
                config["groups"] = groups_list
                await asyncio.to_thread(db.update_user_config, phone, blacklist=blk_list, groups=groups_list)
                await event.respond(f"🛡️ **Quarantined {len(added)} group(s)** to Blacklist and removed from target active list.")

        elif cmd in (".unblacklist", ".unquarantine"):
            links = extract_and_normalize_links(cmd_arg)
            if not links:
                await event.respond("⚠️ Usage: `.unblacklist <link1> <link2>`")
            else:
                blk_list = list(user_state.get("blacklist") or config.get("blacklist") or [])
                removed = []
                for lk in links:
                    norm = lk.rstrip('/')
                    if norm in blk_list:
                        blk_list.remove(norm)
                        removed.append(norm)
                user_state["blacklist"] = blk_list
                config["blacklist"] = blk_list
                await asyncio.to_thread(db.update_user_config, phone, blacklist=blk_list)
                await event.respond(f"✅ Removed **{len(removed)} group(s)** from Blacklist.")

        elif cmd == ".export":
            groups_list = _get_config_groups(config)
            if not groups_list:
                await event.respond("📋 No groups to export.")
            else:
                file_content = "\n".join(groups_list)
                with tempfile.NamedTemporaryFile(mode="w+", delete=False, suffix=".txt", prefix="groups_export_") as tmp:
                    tmp.write(file_content)
                    tmp_path = tmp.name

                try:
                    sent_exp = await client.send_file(
                        event.chat_id,
                        tmp_path,
                        caption=f"📁 **Target Groups Exported ({len(groups_list)} groups)**"
                    )
                    if sent_exp:
                        user_state["bot_msg_ids"].append(sent_exp.id)
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)

        elif cmd == ".import":
            imported_text = ""
            if event.is_reply:
                reply_msg = await event.get_reply_message()
                if reply_msg and reply_msg.media and getattr(reply_msg.media, 'document', None):
                    file_bytes = await client.download_media(reply_msg, file=bytes)
                    if file_bytes:
                        imported_text = file_bytes.decode('utf-8', errors='ignore')
                elif reply_msg and reply_msg.text:
                    imported_text = reply_msg.text

            if not imported_text:
                imported_text = cmd_arg

            links = extract_and_normalize_links(imported_text)
            if not links:
                await event.respond("⚠️ Usage: `.import <urls>` or reply `.import` to an attached `.txt` file containing group links.")
            else:
                groups_list = _get_config_groups(config)
                added, skipped = [], []
                for lk in links:
                    norm = lk.rstrip('/')
                    if norm not in groups_list:
                        groups_list.append(norm)
                        added.append(norm)
                    else:
                        skipped.append(norm)
                config["groups"] = groups_list
                await asyncio.to_thread(db.update_user_config, phone, groups=groups_list)
                await event.respond(f"📥 **Import Session Complete!**\n✅ Added **{len(added)}** new groups.\n⚠️ Skipped **{len(skipped)}** duplicate groups.")

        elif cmd == ".clean":
            progress_msg = await event.respond("🧹 **Auditing and cleaning unreachable groups...**")
            groups_list = _get_config_groups(config)
            cleaned, kept = [], []
            for g in list(groups_list):
                try:
                    ent = await resolve_group_entity(client, g, config=config, phone=phone)
                    if ent == "__TRANSIENT__":
                        kept.append(g)
                        continue
                    if isinstance(ent, str):
                        cleaned.append(g)
                        continue
                    status = await check_write_permission(client, ent)
                    if status in ("Banned", "Muted", "Not Joined", "Read-Only Channel", "Group Deactivated", "Forbidden Group"):
                        cleaned.append(g)
                    else:
                        kept.append(g)
                except FloodWaitError as fe:
                    await asyncio.sleep(min(fe.seconds + 1, 30))
                    kept.append(g)
                except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
                    kept.append(g)
                except Exception:
                    cleaned.append(g)

            for c_group in cleaned:
                if c_group in groups_list:
                    groups_list.remove(c_group)

            config["groups"] = groups_list
            await asyncio.to_thread(db.update_user_config, phone, groups=groups_list)
            try:
                await progress_msg.delete()
            except Exception:
                pass
            await event.respond(f"🧹 **Target Groups Cleaned!**\n━━━━━━━━━━━━━━━━━━\n🗑️ Purged Unusable Groups: **{len(cleaned)}**\n✅ Remaining Active Groups: **{len(kept)}**")

        elif cmd == ".restart":
            await event.respond("🔄 **Restarting bot engine process...**")
            await asyncio.sleep(1)
            asyncio.create_task(perform_restart())

        elif cmd in (".show", ".ads", ".showads"):
            progress_msg = await event.respond("🔍 **Fetching active ad messages from Saved Messages...**")
            try:
                valid_ads = await get_active_ad_messages(client, bot_msg_ids=user_state["bot_msg_ids"])
                if not valid_ads:
                    await progress_msg.edit("📋 **No active ad messages found in Saved Messages.**\n💡 Send an ad message to your **Saved Messages** to set it as an ad!")
                    return

                lines = [
                    f"📢 **Active Ad Messages in Saved Messages ({len(valid_ads)})**",
                    "━━━━━━━━━━━━━━━━━━"
                ]
                for idx, m in enumerate(valid_ads, 1):
                    m_id = m.id
                    raw_t = (getattr(m, 'raw_text', None) or getattr(m, 'message', None) or m.text or "").strip()
                    preview = (raw_t[:60] + "...") if len(raw_t) > 60 else (raw_t or "[Media Content]")
                    preview_clean = preview.replace("\n", " ")

                    from telethon.tl.types import MessageMediaWebPage
                    media_type = ""
                    if m.media and not isinstance(m.media, MessageMediaWebPage):
                        if getattr(m, 'photo', None):
                            media_type = " 📷 [Photo]"
                        elif getattr(m, 'video', None):
                            media_type = " 🎥 [Video]"
                        elif getattr(m, 'document', None):
                            media_type = " 📁 [Document]"
                        else:
                            media_type = " 📎 [Media]"

                    lines.append(f"{idx}. 🆔 `[ID: {m_id}]`{media_type}\n   📝 {preview_clean}")

                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append("💡 **Preview an ad:** `.preview <num|ID>`")
                lines.append("💡 **To delete an ad:** Type `.del <ID>` (e.g. `.del 12345`) or `.del <num>` (e.g. `.del 1`)")

                try:
                    await progress_msg.delete()
                except Exception:
                    pass

                current_chunk = []
                current_len = 0
                for line in lines:
                    if current_len + len(line) + 1 > 4000:
                        await event.respond("\n".join(current_chunk))
                        current_chunk = [line]
                        current_len = len(line)
                    else:
                        current_chunk.append(line)
                        current_len += len(line) + 1
                if current_chunk:
                    await event.respond("\n".join(current_chunk))

            except Exception as e:
                logger.error(f"Error in show ads command: {e}", exc_info=True)
                await progress_msg.edit(f"❌ Failed to fetch ads: {type(e).__name__} - {e}")

        elif cmd == ".preview":
            valid_ads = await get_active_ad_messages(client, bot_msg_ids=user_state["bot_msg_ids"])
            if not valid_ads:
                await event.respond("📋 No active ad messages found in Saved Messages.")
                return
            arg = cmd_arg
            target_ad = valid_ads[0]
            if arg:
                if arg.isdigit():
                    num_val = int(arg)
                    if 1 <= num_val <= len(valid_ads):
                        target_ad = valid_ads[num_val - 1]
                    else:
                        found = next((m for m in valid_ads if str(m.id) == arg), None)
                        if not found:
                            await event.respond(f"⚠️ Ad message with ID or Sequence `{arg}` not found.")
                            return
                        target_ad = found
                else:
                    await event.respond("⚠️ Usage: `.preview` or `.preview <num|ID>`")
                    return

            from telethon.tl.types import MessageMediaWebPage
            has_media = target_ad.media and not isinstance(target_ad.media, MessageMediaWebPage)
            raw_body = getattr(target_ad, 'raw_text', None) or getattr(target_ad, 'message', None) or target_ad.text or ""
            seq_id = generate_random_same_number_id(exclude_id=user_state.get("last_seq_id"))
            max_cap = 1024 if has_media else 4096
            caption, entities = build_copy_message_payload(raw_body, target_ad.entities, seq_id, max_len=max_cap)
            header_msg = await event.respond(f"🔍 **Ad Preview `[ID: {target_ad.id}]`** (How it posts in GCs):")
            if has_media:
                sent_prev = await client.send_file(event.chat_id, target_ad.media, caption=caption, formatting_entities=entities)
            else:
                sent_prev = await client.send_message(
                    event.chat_id,
                    caption,
                    formatting_entities=entities,
                    link_preview=isinstance(target_ad.media, MessageMediaWebPage)
                )
            if sent_prev:
                user_state["bot_msg_ids"].append(sent_prev.id)
                del_ids = [sent_prev.id] + ([header_msg.id] if header_msg else [])
                asyncio.create_task(delayed_delete(event.chat_id, del_ids, delay=60))

        elif cmd in (".del", ".delad"):
            arg = cmd_arg
            if not arg:
                await event.respond("⚠️ Usage: `.del <message_id>` or `.del <num>`\n💡 Run `.show` or `.ads` first to view ad IDs.")
                return

            valid_ads = await get_active_ad_messages(client, bot_msg_ids=user_state["bot_msg_ids"])
            if not valid_ads:
                await event.respond("📋 No active ad messages found in Saved Messages.")
                return

            target_msg_id = None
            if arg.isdigit():
                num_val = int(arg)
                if 1 <= num_val <= len(valid_ads):
                    target_msg_id = valid_ads[num_val - 1].id
                else:
                    match_id = next((m.id for m in valid_ads if str(m.id) == arg), None)
                    if match_id:
                        target_msg_id = match_id
            else:
                match_id = next((m.id for m in valid_ads if str(m.id) == arg), None)
                if match_id:
                    target_msg_id = match_id

            if not target_msg_id:
                await event.respond(f"⚠️ Ad message with ID or Sequence `{arg}` not found.\n💡 Run `.show` or `.ads` to check active ad IDs.")
                return

            try:
                await client.delete_messages("me", [target_msg_id])
                user_state["active_ad_ids"].discard(target_msg_id)
                user_state["ads_updated"] = True
                user_state["wake_event"].set()
                await event.respond(f"🗑️ **Ad Message `[ID: {target_msg_id}]` deleted successfully from Saved Messages!**")
            except Exception as e:
                logger.error(f"Error deleting ad message {target_msg_id}: {e}", exc_info=True)
                await event.respond(f"❌ Failed to delete message `[ID: {target_msg_id}]`: {type(e).__name__} - {e}")

        elif cmd == ".help":
            await event.respond(
                "🎁 **TELETHON V5 ELITE ADVANCED MODULE**\n\n"
                "🛠 **Timing & Mode Configuration:**\n"
                "• `.time <m|h>` — Set cycle interval\n"
                "• `.delay <sec>` — Set message spacing\n"
                "• `.mode <copy|forward>` — Switch sending style\n"
                "• `.rotate [on|off]` — Rotate 1 ad per cycle (anti-spam)\n"
                "• `.autodel [on|off]` — Delete old ad in GC before new post\n"
                "• `.smart` — Toggle Smart Ad topic matching\n"
                "• `.pause` | `.resume` — Pause or resume ad automation\n"
                "• `.restart` — Restart process engine\n"
                "\n📢 **Ad Messages Management:**\n"
                "• `.show` | `.ads` — View all active ad messages with IDs\n"
                "• `.preview [num|id]` — Preview styled GC message output\n"
                "• `.del <id|num>` — Delete ad message by ID or sequence number\n"
                "\n🛰 **Target Groups Management:**\n"
                "• `.add <url>` — Add group or forum topic (`t.me/c/<id>/<topic>`)\n"
                "• `.fetch` — List joined groups with sequence numbers\n"
                "• `.addnum <1-5|all>` — Add groups by sequence number\n"
                "• `.delgroup <url>` | `.delall` — Clear target groups\n"
                "• `.groups` — Show all target groups\n"
                "• `.join <url>` — Join new groups in bulk\n"
                "• `.check` — Audit permissions on all groups\n"
                "• `.clean` — Purge all banned/forbidden groups automatically\n"
                "• `.export` | `.import` — Export or import groups via text file\n"
                "• `.blacklist` | `.unblacklist` — Quarantine management\n"
                "\n📊 **Analytics & System Monitoring:**\n"
                "• `.ping` — Check latency and engine health\n"
                "• `.stats` — Display live runtime metrics & speed\n"
                "• `.analytics` — View top group delivery success rates\n"
                "• `.status` — Display sleek system configuration panel\n"
                "• `.spintax <text>` — Test dynamic spintax template\n"
                "• `.info` | `.night` — Account details and Auto-Night window\n"
                "• `.error` — Display recent error/failure tracebacks"
            )
