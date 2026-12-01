import asyncio
import logging
import re
import time as time_mod
from datetime import datetime, timezone
from typing import Any, List, Optional

import telethon.errors as _te
from telethon.errors import ChannelPrivateError, FloodWaitError

import db

logger = logging.getLogger(__name__)


class _MissingTelethonError(Exception):
    """Sentinel class for Telethon errors absent in older Telethon releases (e.g. 1.34.0)."""


def _opt_err(name: str):
    return getattr(_te, name, _MissingTelethonError)


ChannelInvalidError = _opt_err("ChannelInvalidError")
InviteHashExpiredError = _opt_err("InviteHashExpiredError")
InviteHashInvalidError = _opt_err("InviteHashInvalidError")
UsernameInvalidError = _opt_err("UsernameInvalidError")
UsernameNotOccupiedError = _opt_err("UsernameNotOccupiedError")


def get_telethon_proxy(proxy_cfg: Optional[dict]):
    """Constructs Telethon-compatible proxy configuration tuple."""
    if not proxy_cfg or not isinstance(proxy_cfg, dict):
        return None
    ptype = str(proxy_cfg.get("proxy_type", "socks5")).lower()
    addr = proxy_cfg.get("addr") or proxy_cfg.get("host")
    port = proxy_cfg.get("port")
    if not addr or not port:
        return None

    try:
        import socks
        socks_map = {
            "socks5": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "http": socks.HTTP
        }
        stype = socks_map.get(ptype, socks.SOCKS5)
        return (
            stype,
            str(addr),
            int(port),
            True,
            proxy_cfg.get("username") or None,
            proxy_cfg.get("password") or None
        )
    except ImportError:
        logger.warning("PySocks not installed. Proxy ignored.")
        return None


def extract_topic_id(group_url: Any) -> Optional[int]:
    """
    Extracts forum topic ID from Telegram links like:
      https://t.me/c/1234567890/42 -> 42
      https://t.me/groupname/42    -> 42
    Returns None for non-topic links or invite hashes.
    """
    s = str(group_url or "").strip().rstrip('/')
    if not s or "t.me/+" in s or "t.me/joinchat/" in s:
        return None
    m_c = re.match(r'^(?:https?://)?(?:t\.me|telegram\.me)/c/\d+/(\d+)$', s, re.IGNORECASE)
    if m_c:
        return int(m_c.group(1))
    m_u = re.match(r'^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})/(\d+)$', s, re.IGNORECASE)
    if m_u and m_u.group(1).lower() != "c":
        return int(m_u.group(2))
    return None


def strip_topic_id(group_url: Any) -> str:
    """
    Removes trailing '/<topic_id>' from Telegram forum topic links while
    preserving normal links, invite links, and numeric IDs untouched.
    """
    s = str(group_url or "").strip().rstrip('/')
    if not s or "t.me/+" in s or "t.me/joinchat/" in s:
        return s
    m_c = re.match(r'^((?:https?://)?(?:t\.me|telegram\.me)/c/\d+)/\d+$', s, re.IGNORECASE)
    if m_c:
        return m_c.group(1)
    m_u = re.match(r'^((?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,}))/\d+$', s, re.IGNORECASE)
    if m_u and m_u.group(2).lower() != "c":
        return m_u.group(1)
    return s


def extract_and_normalize_links(text: str) -> List[str]:
    """
    Extracts and normalizes Telegram group links (including forum topic links),
    usernames, or numeric Chat IDs from a string.
    """
    tokens = re.split(r'[\s,\n]+', text)
    links = []
    for token in tokens:
        token = token.strip().rstrip('/')
        if not token:
            continue
        if token.startswith('@'):
            links.append(f"https://t.me/{token[1:]}")
        elif token.startswith('t.me/') or token.startswith('telegram.me/'):
            links.append(f"https://{token}")
        elif re.match(r'^https?://(?:t\.me|telegram\.me)/\S+$', token):
            links.append(token)
        elif re.match(r'^-?\d+$', token):
            links.append(token)
    return links


def format_seconds(seconds: int) -> str:
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    parts = []
    if h > 0:
        parts.append(f"{h}h")
    if m > 0 or h > 0:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return " ".join(parts)


def parse_number_ranges(input_str: str, max_count: int) -> List[int]:
    """
    Parses strings like '1, 2, 5', '1-5, 8, 10-12', '1 2 3', or 'all'/'al'.
    Returns a sorted list of valid 1-indexed integers up to max_count.
    """
    s = input_str.strip().lower()
    if s in ("all", "al", "*"):
        return list(range(1, max_count + 1))

    indices = set()
    clean_s = re.sub(r'[,;\n]+', ' ', s)
    tokens = clean_s.split()

    for token in tokens:
        range_match = re.fullmatch(r'(\d+)\s*(?:-|\.\.)\s*(\d+)', token)
        if range_match:
            start_num = int(range_match.group(1))
            end_num = int(range_match.group(2))
            if start_num > end_num:
                start_num, end_num = end_num, start_num
            for n in range(start_num, end_num + 1):
                if 1 <= n <= max_count:
                    indices.add(n)
        elif token.isdigit():
            n = int(token)
            if 1 <= n <= max_count:
                indices.add(n)

    return sorted(list(indices))


def get_entity_display_name(entity: Any, fallback: str) -> str:
    """Safely returns entity title, name, or username without raising AttributeError."""
    if not entity or isinstance(entity, str):
        return fallback
    if getattr(entity, 'title', None):
        return entity.title
    first_name = getattr(entity, 'first_name', None)
    if first_name:
        last_name = getattr(entity, 'last_name', None) or ""
        name = f"{first_name} {last_name}".strip()
        if name:
            return name
    username = getattr(entity, 'username', None)
    if username:
        return f"@{username}"
    return fallback


def _is_future_until_date(until_date: Any, now_dt: datetime) -> bool:
    """Returns True if restriction until_date is permanent or still in the future."""
    if not until_date:
        return True
    if isinstance(until_date, (int, float)):
        return until_date == 0 or until_date > now_dt.timestamp()
    if hasattr(until_date, 'timestamp'):
        return until_date > now_dt
    return True


def _is_permanent_until_date(until_date: Any, now_dt: datetime) -> bool:
    """Returns True if restriction is permanent (no expiry or > 30 days ahead)."""
    if not until_date:
        return True
    if isinstance(until_date, (int, float)):
        return until_date == 0 or until_date >= 2147483647 or (until_date - now_dt.timestamp()) > 30 * 86400
    if hasattr(until_date, 'timestamp'):
        return (until_date.timestamp() - now_dt.timestamp()) > 30 * 86400
    return True


async def check_write_permission(client, entity) -> str:
    try:
        if not entity:
            return "Unknown Entity"
        if isinstance(entity, str):
            return "Access Denied"
        from telethon.tl.types import Channel, Chat, User, ChatForbidden, ChannelForbidden
        if isinstance(entity, User):
            return "User Account (Not a Group)"
        if isinstance(entity, (ChatForbidden, ChannelForbidden)):
            return "Forbidden Group"
        if not isinstance(entity, (Channel, Chat)):
            return f"Non-Group Entity ({type(entity).__name__})"

        if isinstance(entity, Channel):
            if getattr(entity, 'left', False):
                return "Not Joined"
            if getattr(entity, 'broadcast', False) and not getattr(entity, 'admin_rights', None):
                return "Read-Only Channel"
        elif isinstance(entity, Chat):
            if getattr(entity, 'deactivated', False):
                return "Group Deactivated"
            if getattr(entity, 'left', False):
                return "Not Joined"

        is_admin_or_creator = False
        if client:
            try:
                permissions = await client.get_permissions(entity, 'me')
                if permissions:
                    if getattr(permissions, 'has_left', False):
                        return "Not Joined"

                    is_admin_or_creator = bool(getattr(permissions, 'is_admin', False) or getattr(permissions, 'is_creator', False))
                    part = getattr(permissions, 'participant', None)
                    if part:
                        banned_rights = getattr(part, 'banned_rights', None)
                        if banned_rights:
                            now = datetime.now(timezone.utc)
                            until_date = getattr(banned_rights, 'until_date', None)
                            if getattr(banned_rights, 'view_messages', False) and _is_future_until_date(until_date, now):
                                return "Banned"
                            if getattr(banned_rights, 'send_messages', False) and _is_future_until_date(until_date, now):
                                return "Muted" if _is_permanent_until_date(until_date, now) else "Temporarily Muted"
                        elif getattr(permissions, 'is_banned', False):
                            return "Banned"

                    if is_admin_or_creator:
                        return "Healthy"
            except Exception as pe:
                logger.debug(f"Permissions check for 'me' note: {pe}")
                err_str = str(pe).lower()
                if "not participant" in err_str or "usernotparticipant" in err_str:
                    return "Not Joined"

        if not is_admin_or_creator:
            def_rights = getattr(entity, 'default_banned_rights', None)
            if def_rights and getattr(def_rights, 'send_messages', False):
                now = datetime.now(timezone.utc)
                if _is_future_until_date(getattr(def_rights, 'until_date', None), now):
                    return "Locked (Admins Only)"

        return "Healthy"
    except Exception as e:
        logger.warning(f"check_write_permission error: {e}")
        return "Healthy"


BOT_COMMAND_NAMES = (
    ".time", ".delay", ".status", ".stats", ".info", ".fetch", ".addnum", ".select",
    ".addgroup", ".add", ".delall", ".delgroup", ".groups", ".night", ".mode",
    ".rotate", ".autodel", ".join", ".check", ".smart", ".errors", ".error",
    ".pause", ".resume", ".ping", ".spintax", ".analytics", ".blacklist",
    ".quarantine", ".unblacklist", ".unquarantine", ".export", ".import", ".clean",
    ".help", ".restart", ".show", ".ads", ".showads", ".del", ".delad", ".preview",
    "/start", "/help"
)

SYSTEM_MESSAGE_PATTERNS = [
    r"^\s*⚙️\s*System Status Panel",
    r"^\s*📊\s*System Statistics",
    r"^\s*📊\s*Group Health Report",
    r"^\s*📊\s*Sequence Group Selection",
    r"^\s*📊\s*Target Group Performance",
    r"^\s*📊\s*Join Session Complete",
    r"^\s*📊\s*No group analytics",
    r"^\s*❀\s*User Info:",
    r"^\s*❀\s*Target Groups",
    r"^\s*📋\s*Joined Target Groups",
    r"^\s*📋\s*All joined groups",
    r"^\s*📋\s*No groups",
    r"^\s*📋\s*No errors recorded",
    r"^\s*📋\s*Active Ad Messages",
    r"^\s*📋\s*No active ad messages",
    r"^\s*📢\s*Active Ad Messages",
    r"^\s*🎁\s*TELETHON V5 ELITE",
    r"^\s*❌\s*Recent Error Console",
    r"^\s*❌\s*Error Detail",
    r"^\s*❌\s*Failed to",
    r"^\s*🗑️\s*Target groups list",
    r"^\s*🗑️\s*Error logs cleared",
    r"^\s*🗑️\s*Ad Message",
    r"^\s*🧠\s*Smart Ad Sender",
    r"^\s*🔁\s*Ad Rotation Mode",
    r"^\s*🧹\s*Replace-Old-Ad",
    r"^\s*🕒\s*Auto-Night window",
    r"^\s*🌙\s*Auto-Night Mode:",
    r"^\s*🛡️\s*Minimum safe",
    r"^\s*🛡️\s*Safe message delay",
    r"^\s*🛡️\s*Errors detected",
    r"^\s*🛡️\s*Group Blacklist",
    r"^\s*🛡️\s*Quarantined",
    r"^\s*⏳\s*Fetching unadded",
    r"^\s*⏳\s*Preparing to join",
    r"^\s*⏳\s*\[\d+/\d+\]\s*Joining:",
    r"^\s*🔍\s*Auditing permissions",
    r"^\s*🔍\s*Fetching active ad messages",
    r"^\s*🔍\s*Ad Preview",
    r"^\s*✅\s*Cycle delay set",
    r"^\s*✅\s*Safe message delay",
    r"^\s*✅\s*Auto-Night enabled",
    r"^\s*✅\s*Added",
    r"^\s*✅\s*Removed",
    r"^\s*✅\s*Mode set",
    r"^\s*🚫\s*Auto-Night disabled",
    r"^\s*⚠️\s*Minimum",
    r"^\s*⚠️\s*Usage:",
    r"^\s*⚠️\s*Format:",
    r"^\s*⚠️\s*No valid",
    r"^\s*⚠️\s*Invalid",
    r"^\s*⚠️\s*No fetched",
    r"^\s*⚠️\s*Skipped",
    r"^\s*⚠️\s*Ad message with ID",
    r"^\s*❗\s*Usage:",
    r"^\s*❗\s*Format:",
    r"^\s*⏸️\s*Engine Paused",
    r"^\s*▶️\s*Engine Resumed",
    r"^\s*🔄\s*Restarting",
    r"^\s*🔄\s*Preparing to join",
    r"^\s*🏓\s*Pong",
    r"^\s*🎲\s*Spintax Live Generator",
    r"^\s*📁\s*Target Groups Exported",
    r"^\s*📥\s*Import Session Complete",
    r"^\s*🧹\s*Target Groups Cleaned",
    r"^\s*🧹\s*Auditing and cleaning",
]


def is_valid_user_ad(msg: Any, bot_msg_ids: Optional[Any] = None) -> bool:
    """
    Checks if a message from Saved Messages ('me') is a genuine user ad message,
    strictly excluding bot commands, bot responses, service messages, and deleted messages.
    """
    if not msg or getattr(msg, 'empty', False) or getattr(msg, 'action', None) is not None:
        return False

    if bot_msg_ids and getattr(msg, 'id', None) in bot_msg_ids:
        return False

    raw_text = (getattr(msg, 'raw_text', None) or getattr(msg, 'message', None) or getattr(msg, 'text', '') or "").strip()
    text = (getattr(msg, 'text', '') or raw_text).strip()

    from telethon.tl.types import MessageMediaWebPage
    media = getattr(msg, 'media', None)
    has_media = media and not isinstance(media, MessageMediaWebPage)

    if not raw_text and not text and not has_media:
        return False

    for txt in (t for t in (raw_text, text) if t):
        tokens = txt.split()
        first_token = tokens[0].lower() if tokens else ""
        for cmd in BOT_COMMAND_NAMES:
            if (
                first_token == cmd
                or first_token.startswith(cmd + "@")
                or (len(first_token) > len(cmd) and first_token.startswith(cmd) and first_token[len(cmd)].isdigit())
            ):
                return False

        for pattern in SYSTEM_MESSAGE_PATTERNS:
            if re.search(pattern, txt, re.IGNORECASE):
                return False

    return True


async def get_active_ad_messages(client: Any, bot_msg_ids: Optional[Any] = None) -> List[Any]:
    """
    Fetches raw messages from Saved Messages ('me') and filters out deleted,
    empty, bot command, or system response messages.
    """
    try:
        messages = await client.get_messages("me", limit=300)
        valid_ads = [m for m in messages if is_valid_user_ad(m, bot_msg_ids=bot_msg_ids)]
        valid_ads.reverse()
        return valid_ads
    except Exception as e:
        logger.error(f"Error fetching active ad messages: {e}")
        return []


STOP_WORDS = {
    "the", "and", "for", "with", "this", "that", "from", "group", "chat", "official",
    "link", "https", "http", "telegram", "tme", "channel", "join", "admin", "owner",
    "public", "free", "main", "new", "real", "best", "top", "all", "get", "sub"
}


def extract_message_keywords(text: str) -> set:
    if not text:
        return set()
    words = re.findall(r'\b[a-zA-Z0-9_]{3,}\b', text.lower())
    return {w for w in words if w not in STOP_WORDS and not w.isdigit()}


def get_group_search_keywords(group_url: Any, target_entity: Any) -> set:
    keywords = set()
    clean_url = strip_topic_id(group_url).lower()
    url_parts = re.split(r'[/_.-]+', clean_url)
    for p in url_parts:
        if len(p) >= 3 and p not in STOP_WORDS and not p.startswith("http") and not p.isdigit():
            keywords.add(p)

    title = getattr(target_entity, 'title', None)
    if title and isinstance(title, str):
        for p in re.split(r'[\s/_.-]+', title.lower()):
            p_clean = re.sub(r'\W+', '', p)
            if len(p_clean) >= 3 and p_clean not in STOP_WORDS and not p_clean.isdigit():
                keywords.add(p_clean)

    username = getattr(target_entity, 'username', None)
    if username and isinstance(username, str):
        for p in re.split(r'[/_.-]+', username.lower()):
            if len(p) >= 3 and p not in STOP_WORDS and not p.isdigit():
                keywords.add(p)

    return keywords


def find_smart_matched_message(group_url: str, target_entity: Any, valid_messages: List[Any]) -> Optional[Any]:
    group_kw = get_group_search_keywords(group_url, target_entity)
    if not group_kw:
        return None

    best_msg = None
    best_score = 0

    for msg in valid_messages:
        msg_text = getattr(msg, 'raw_text', None) or getattr(msg, 'message', None) or getattr(msg, 'text', '') or ""
        msg_kw = extract_message_keywords(msg_text)
        if not msg_kw:
            continue

        score = len(group_kw.intersection(msg_kw))
        if score == 0:
            for g_word in group_kw:
                for m_word in msg_kw:
                    if len(g_word) >= 4 and len(m_word) >= 4:
                        if g_word in m_word or m_word in g_word:
                            score += 1

        if score > best_score:
            best_score = score
            best_msg = msg

    return best_msg


entity_cache = {}  # (phone, clean_base_link) -> (entity, timestamp)


async def resolve_group_entity(client, group_url: Any, config: dict = None, phone: str = None):
    """
    Resolves a group URL (including forum topic URLs), invite link, or Channel ID
    to a Telethon entity with per-account caching and multi-stage fallback resolution.
    Returns '__TRANSIENT__' on temporary network errors, or group_url string when unresolvable.
    """
    group_str = str(group_url or "").strip()
    clean_link = strip_topic_id(group_str)
    if not clean_link:
        return group_url

    cache_key = (phone or "default", clean_link)
    now_ts = time_mod.time()
    if cache_key in entity_cache:
        ent, cached_at = entity_cache[cache_key]
        if now_ts - cached_at < 300 and not isinstance(ent, str):
            return ent

    ent = None
    saw_transient_error = False

    channel_id = None
    if config:
        gmap = config.get("group_map", {})
        if isinstance(gmap, dict):
            channel_id = gmap.get(clean_link) or gmap.get(group_str.rstrip('/'))

    if not channel_id:
        if clean_link.startswith("-100") and clean_link[4:].isdigit():
            channel_id = int(clean_link[4:])
        elif clean_link.startswith("-") and clean_link[1:].isdigit():
            channel_id = int(clean_link[1:])
        elif clean_link.isdigit():
            channel_id = int(clean_link)
        elif "/c/" in clean_link:
            cid_part = clean_link.split("/c/")[-1].split("/")[0]
            if cid_part.isdigit():
                channel_id = int(cid_part)

    if channel_id:
        cid_clean = int(str(channel_id).replace("-100", "").replace("-", ""))
        try:
            from telethon.tl.types import PeerChannel
            ent = await client.get_entity(PeerChannel(cid_clean))
        except FloodWaitError:
            raise
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
            saw_transient_error = True
        except Exception:
            try:
                ent = await client.get_entity(channel_id)
            except FloodWaitError:
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
                saw_transient_error = True
            except Exception:
                pass

        if not ent:
            try:
                dialogs = await client.get_dialogs()
                match_ids = {channel_id, cid_clean, -cid_clean}
                for d in dialogs:
                    d_ent = d.entity
                    ent_id = getattr(d_ent, 'id', None)
                    dlg_id = getattr(d, 'id', None)
                    if (ent_id in match_ids) or (dlg_id in match_ids) or (ent_id and abs(ent_id) == cid_clean) or (dlg_id and abs(dlg_id) == cid_clean):
                        ent = d_ent
                        break
            except FloodWaitError:
                raise
            except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
                saw_transient_error = True
            except Exception as e:
                logger.debug(f"Dialog check note for channel ID {channel_id}: {e}")

    if not ent and ("t.me/+" in clean_link or "t.me/joinchat/" in clean_link):
        hash_val = clean_link.split('+')[-1] if "t.me/+" in clean_link else clean_link.split('joinchat/')[-1]
        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.tl.types import ChatInviteAlready
        try:
            res = await client(CheckChatInviteRequest(hash_val))
            if isinstance(res, ChatInviteAlready) and getattr(res, 'chat', None):
                ent = res.chat
        except FloodWaitError:
            raise
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
            saw_transient_error = True
        except (InviteHashExpiredError, InviteHashInvalidError, ChannelPrivateError):
            pass
        except Exception as e:
            logger.debug(f"Invite check note for {group_url}: {e}")

    if not ent and not clean_link.startswith("-") and not clean_link.isdigit() and "/c/" not in clean_link and "t.me/+" not in clean_link and "t.me/joinchat/" not in clean_link:
        try:
            ent = await client.get_entity(clean_link)
        except FloodWaitError:
            raise
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
            saw_transient_error = True
        except (UsernameInvalidError, UsernameNotOccupiedError, ChannelPrivateError, ChannelInvalidError, ValueError):
            ent = None
        except Exception as e:
            logger.debug(f"Direct entity resolution for {group_url} failed: {e}")
            ent = None

    if not ent:
        try:
            target_name = clean_link.split('/')[-1].replace('@', '').lower()
            dialogs = await client.get_dialogs()
            for d in dialogs:
                d_ent = d.entity
                u_name = getattr(d_ent, 'username', None)
                if u_name and u_name.lower() == target_name:
                    ent = d_ent
                    break
        except FloodWaitError:
            raise
        except (ConnectionError, TimeoutError, asyncio.TimeoutError, OSError):
            saw_transient_error = True
        except Exception:
            pass

    if ent and hasattr(ent, 'id'):
        entity_cache[cache_key] = (ent, now_ts)
        if config is not None:
            gmap = config.get("group_map", {})
            if not isinstance(gmap, dict):
                gmap = {}
            if gmap.get(clean_link) != ent.id:
                gmap[clean_link] = ent.id
                config["group_map"] = gmap
                if phone:
                    await asyncio.to_thread(db.update_user_config, phone, group_map=gmap)
        return ent

    if saw_transient_error:
        return "__TRANSIENT__"

    return group_url
