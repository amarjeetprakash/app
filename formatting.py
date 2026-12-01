import copy
import random
import re
from typing import Any, List, Optional, Tuple


def _utf16_len(text: str) -> int:
    """Returns the length of a string in UTF-16 code units (used by Telegram entities)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def parse_spintax(text: str) -> str:
    """Parses Spintax pattern like '{Hello|Hi|Hey} {friend|there}!' recursively."""
    if not text:
        return text
    pattern = re.compile(r'\{([^{}]+)\}')
    while True:
        match = pattern.search(text)
        if not match:
            break
        options = match.group(1).split('|')
        choice = random.choice(options)
        text = text[:match.start()] + choice + text[match.end():]
    return text


def parse_spintax_with_entities(text: str, entities: Optional[List[Any]]) -> Tuple[str, Optional[List[Any]]]:
    """
    Resolves '{opt1|opt2}' spintax patterns (requiring at least one '|' inside braces)
    while shifting Telegram formatting_entities offsets in UTF-16 code units.
    """
    cloned_entities = copy.deepcopy(entities) if entities else []
    if not text or "|" not in text or "{" not in text:
        return text, cloned_entities or None

    pattern = re.compile(r'\{([^{}|]+\|[^{}]+)\}')
    while True:
        match = pattern.search(text)
        if not match:
            break
        options = match.group(1).split('|')
        choice = random.choice(options)

        start_u16 = _utf16_len(text[:match.start()])
        old_u16 = _utf16_len(match.group(0))
        end_u16 = start_u16 + old_u16
        new_u16 = _utf16_len(choice)
        delta_u16 = new_u16 - old_u16

        updated = []
        for ent in cloned_entities:
            e_start = ent.offset
            e_end = ent.offset + ent.length
            if e_end <= start_u16:
                updated.append(ent)
            elif e_start >= end_u16:
                ent.offset += delta_u16
                updated.append(ent)
            elif e_start <= start_u16 and e_end >= end_u16:
                ent.length = max(0, ent.length + delta_u16)
                if ent.length > 0:
                    updated.append(ent)
            elif e_start < start_u16 < e_end:
                ent.length = start_u16 - e_start
                if ent.length > 0:
                    updated.append(ent)
        cloned_entities = updated
        text = text[:match.start()] + choice + text[match.end():]

    return text, cloned_entities or None


def generate_random_same_number_id(exclude_id: Optional[str] = None) -> str:
    """
    Generates a random sequence ID consisting of a repeated same digit (1-9),
    ranging from 1 to 4 digits in length (e.g. '1', '11', '777', '9999').
    Avoids repeating exclude_id back-to-back when provided.
    """
    candidate = "1"
    for _ in range(10):
        digit = str(random.randint(1, 9))
        length = random.randint(1, 4)
        candidate = digit * length
        if candidate != exclude_id:
            return candidate
    return candidate


SMALL_CAPS_MAP = {
    'a': 'ᴀ', 'b': 'ʙ', 'c': 'ᴄ', 'd': 'ᴅ', 'e': 'ᴇ', 'f': 'ғ', 'g': 'ɢ',
    'h': 'ʜ', 'i': 'ɪ', 'j': 'ᴊ', 'k': 'ᴋ', 'l': 'ʟ', 'm': 'ᴍ', 'n': 'ɴ',
    'o': 'ᴏ', 'p': 'ᴘ', 'q': 'ǫ', 'r': 'ʀ', 's': 'ꜱ', 't': 'ᴛ', 'u': 'ᴜ',
    'v': 'ᴠ', 'w': 'ᴡ', 'x': 'x', 'y': 'ʏ', 'z': 'ᴢ'
}

_PROTECTED_TOKEN_RE = re.compile(
    r'(?:https?://|t\.me/|telegram\.me/|www\.)[^\s<>\[\]"\'\(\)]+'
    r'|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
    r'|@[A-Za-z0-9_]{2,}'
    r'|#[A-Za-z0-9_]+'
    r'|(?:^|(?<=\s))[./][A-Za-z0-9_]+'
)
_WORD_WITH_APOSTROPHE_RE = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


def transform_word_to_small_caps(word: str) -> str:
    """Converts an ASCII word (including contractions like don't) to Small Caps with first letter uppercase."""
    if not word:
        return word
    if word.startswith(('http://', 'https://', 't.me/', 'telegram.me/', 'www.', '@', '#')) or word.isdigit():
        return word

    first_alpha_seen = False
    out = []
    for ch in word:
        if 'a' <= ch <= 'z' or 'A' <= ch <= 'Z':
            if not first_alpha_seen:
                out.append(ch.upper())
                first_alpha_seen = True
            else:
                out.append(SMALL_CAPS_MAP.get(ch.lower(), ch))
        else:
            out.append(ch)
    return ''.join(out)


def convert_to_small_caps_styled(text: str, protected_utf16_ranges: Optional[List[Tuple[int, int]]] = None) -> str:
    """
    Transforms text into Small Caps style with first letter capitalized,
    preserving URLs, emails, usernames, hashtags, emojis, contractions, and newlines.
    Every ASCII letter maps 1-to-1 to a BMP character so UTF-16 entity offsets stay identical.
    """
    if not text:
        return text

    n = len(text)
    protected = [False] * n

    if protected_utf16_ranges:
        sorted_ranges = sorted(protected_utf16_ranges)
        u16_pos = 0
        for idx, ch in enumerate(text):
            ch_u16 = 2 if ord(ch) > 0xFFFF else 1
            for r_start, r_end in sorted_ranges:
                if r_start <= u16_pos < r_end:
                    protected[idx] = True
                    break
            u16_pos += ch_u16

    for m in _PROTECTED_TOKEN_RE.finditer(text):
        for idx in range(m.start(), m.end()):
            protected[idx] = True

    out_parts = []
    idx = 0
    while idx < n:
        if protected[idx]:
            end = idx + 1
            while end < n and protected[end]:
                end += 1
            out_parts.append(text[idx:end])
            idx = end
        else:
            end = idx + 1
            while end < n and not protected[end]:
                end += 1
            segment = text[idx:end]
            out_parts.append(_WORD_WITH_APOSTROPHE_RE.sub(lambda m: transform_word_to_small_caps(m.group(0)), segment))
            idx = end

    return ''.join(out_parts)


def _clamp_entities_to_utf16(entities: Optional[List[Any]], max_u16_len: int) -> Optional[List[Any]]:
    """Clamps entities to [0, max_u16_len] and drops empty/invalid ones."""
    if not entities or max_u16_len <= 0:
        return None
    clamped = []
    for ent in entities:
        start = ent.offset
        end = ent.offset + ent.length
        if end <= 0 or start >= max_u16_len:
            continue
        new_start = max(0, start)
        new_end = min(max_u16_len, end)
        new_len = new_end - new_start
        if new_len > 0:
            ent.offset = new_start
            ent.length = new_len
            clamped.append(ent)
    return clamped or None


def build_copy_message_payload(
    raw_text: str,
    raw_entities: Optional[List[Any]],
    seq_id: str,
    max_len: int = 4096
) -> Tuple[str, Optional[List[Any]]]:
    """
    Builds a cleanly styled Small Caps + Spintax ad caption with UTF-16-aligned
    formatting entities and appends the sequence ID footer within Telegram limits.
    """
    from telethon.tl.types import (
        MessageEntityUrl, MessageEntityMention, MessageEntityHashtag,
        MessageEntityEmail, MessageEntityBotCommand, MessageEntityCashtag
    )

    footer = f"➤ Iᴅ - {seq_id}"
    raw_text = raw_text or ""
    if not raw_text.strip():
        return footer, None

    lstripped = raw_text.lstrip()
    lead_chars = len(raw_text) - len(lstripped)
    lead_u16 = _utf16_len(raw_text[:lead_chars]) if lead_chars else 0

    entities = copy.deepcopy(raw_entities) if raw_entities else []
    if lead_u16 and entities:
        shifted = []
        for ent in entities:
            ent.offset -= lead_u16
            if ent.offset + ent.length > 0:
                if ent.offset < 0:
                    ent.length += ent.offset
                    ent.offset = 0
                if ent.length > 0:
                    shifted.append(ent)
        entities = shifted

    body = lstripped.rstrip()
    body = re.sub(r'\n*(?:➤\s*)?(?:I[ᴅd]|ID)\s*[-–—:]\s*\d{1,6}\s*$', '', body).rstrip()
    if not body:
        return footer, None

    entities = _clamp_entities_to_utf16(entities, _utf16_len(body)) or []

    body, entities = parse_spintax_with_entities(body, entities)
    entities = entities or []

    protected_types = (
        MessageEntityUrl, MessageEntityMention, MessageEntityHashtag,
        MessageEntityEmail, MessageEntityBotCommand, MessageEntityCashtag
    )
    protected_ranges = [
        (ent.offset, ent.offset + ent.length)
        for ent in entities
        if isinstance(ent, protected_types)
    ]

    styled_body = convert_to_small_caps_styled(body, protected_utf16_ranges=protected_ranges)

    separator = "\n\n"
    max_body_chars = max(1, max_len - len(separator) - len(footer))
    if len(styled_body) > max_body_chars:
        cutoff = max(1, max_body_chars - 1)
        styled_body = styled_body[:cutoff].rstrip() + "…"

    final_entities = _clamp_entities_to_utf16(entities, _utf16_len(styled_body))
    caption = f"{styled_body}{separator}{footer}"
    return caption, final_entities
