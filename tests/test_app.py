import asyncio
import datetime
import os
import tempfile
import time
import unittest
from collections import deque
from types import SimpleNamespace

from telethon.tl.types import (
    Channel,
    ChannelParticipantBanned,
    ChatBannedRights,
    MessageEntityBold,
    MessageEntityCustomEmoji,
    MessageEntityMention,
    MessageEntityTextUrl,
)

import autonight
import commands
import db
import formatting
import runner
import tg_helpers


class TestFormatting(unittest.TestCase):
    def test_small_caps_preserves_links_mentions_hashtags_and_contractions(self):
        src = "Hello don't miss (https://t.me/+AbCdEf) by @MyAdmin #VIP! 🔥"
        out = formatting.convert_to_small_caps_styled(src)
        self.assertIn("Hᴇʟʟᴏ", out)
        self.assertIn("Dᴏɴ'ᴛ", out)
        self.assertIn("https://t.me/+AbCdEf", out)
        self.assertIn("@MyAdmin", out)
        self.assertIn("#VIP", out)
        self.assertEqual(formatting._utf16_len(out), formatting._utf16_len(src))

    def test_spintax_shifts_utf16_entities(self):
        raw_sp = "🔥 {Hello|Greetings} VIP! Check link"
        ents_sp = [
            MessageEntityBold(offset=formatting._utf16_len("🔥 "), length=formatting._utf16_len("{Hello|Greetings}")),
            MessageEntityTextUrl(offset=formatting._utf16_len("🔥 {Hello|Greetings} "), length=3, url="https://t.me/vip"),
        ]
        spun, new_ents = formatting.parse_spintax_with_entities(raw_sp, ents_sp)
        self.assertIn(spun, ("🔥 Hello VIP! Check link", "🔥 Greetings VIP! Check link"))
        u16 = spun.encode("utf-16-le")
        b_ent, l_ent = new_ents[0], new_ents[1]
        self.assertIn(u16[b_ent.offset * 2:(b_ent.offset + b_ent.length) * 2].decode("utf-16-le"), ("Hello", "Greetings"))
        self.assertEqual(u16[l_ent.offset * 2:(l_ent.offset + l_ent.length) * 2].decode("utf-16-le"), "VIP")

        non_sp, _ = formatting.parse_spintax_with_entities("Offer {100%} real", None)
        self.assertEqual(non_sp, "Offer {100%} real")

    def test_build_copy_message_payload_alignment_and_clamping(self):
        raw_ad = "  🔥 Join VIP Channel at @owner_id\n\n➤ Iᴅ - 9999"
        ents = [
            MessageEntityCustomEmoji(offset=formatting._utf16_len("  "), length=formatting._utf16_len("🔥"), document_id=123456),
            MessageEntityBold(offset=formatting._utf16_len("  🔥 "), length=4),
            MessageEntityMention(offset=formatting._utf16_len("  🔥 Join VIP Channel at "), length=9),
        ]
        cap, out_ents = formatting.build_copy_message_payload(raw_ad, ents, "777", max_len=1024)
        self.assertNotIn("➤ Iᴅ - 9999", cap)
        self.assertTrue(cap.endswith("\n\n➤ Iᴅ - 777"))
        self.assertIn("@owner_id", cap)
        self.assertIn("Jᴏɪɴ", cap)
        u16 = cap.encode("utf-16-le")
        self.assertEqual(u16[out_ents[0].offset * 2:(out_ents[0].offset + out_ents[0].length) * 2].decode("utf-16-le"), "🔥")
        self.assertEqual(u16[out_ents[1].offset * 2:(out_ents[1].offset + out_ents[1].length) * 2].decode("utf-16-le"), "Jᴏɪɴ")
        self.assertEqual(u16[out_ents[2].offset * 2:(out_ents[2].offset + out_ents[2].length) * 2].decode("utf-16-le"), "@owner_id")

        long_raw = "Word " * 400
        long_ents = [MessageEntityBold(offset=0, length=len(long_raw))]
        long_cap, long_out = formatting.build_copy_message_payload(long_raw, long_ents, "4444", max_len=1024)
        self.assertLessEqual(len(long_cap), 1024)
        self.assertLessEqual(long_out[0].offset + long_out[0].length, formatting._utf16_len(long_cap.split("\n\n➤")[0]))

    def test_generate_random_same_number_id_excludes_previous(self):
        for _ in range(30):
            self.assertNotEqual(formatting.generate_random_same_number_id(exclude_id="777"), "777")


class TestTgHelpers(unittest.TestCase):
    def test_topic_link_helpers(self):
        self.assertEqual(tg_helpers.extract_topic_id("https://t.me/c/1234567890/42"), 42)
        self.assertEqual(tg_helpers.strip_topic_id("https://t.me/c/1234567890/42"), "https://t.me/c/1234567890")
        self.assertEqual(tg_helpers.extract_topic_id("https://t.me/mygroup/99"), 99)
        self.assertEqual(tg_helpers.strip_topic_id("https://t.me/mygroup/99"), "https://t.me/mygroup")
        self.assertIsNone(tg_helpers.extract_topic_id("https://t.me/+AbCdEf"))
        self.assertEqual(tg_helpers.strip_topic_id("https://t.me/+AbCdEf"), "https://t.me/+AbCdEf")
        self.assertIsNone(tg_helpers.extract_topic_id("-1001234567890"))

        links = tg_helpers.extract_and_normalize_links("@mygroup https://t.me/c/12345/7/ -100999")
        self.assertEqual(links, ["https://t.me/mygroup", "https://t.me/c/12345/7", "-100999"])

    def test_is_valid_user_ad(self):
        self.assertFalse(tg_helpers.is_valid_user_ad(SimpleNamespace(id=1, empty=False, action=None, text=".rotate", raw_text=".rotate", media=None)))
        self.assertFalse(tg_helpers.is_valid_user_ad(SimpleNamespace(id=2, empty=False, action=None, text=".time5m", raw_text=".time5m", media=None)))
        self.assertFalse(tg_helpers.is_valid_user_ad(SimpleNamespace(id=3, empty=False, action=None, text="❀ Target Groups (5):", raw_text="❀ Target Groups (5):", media=None)))
        self.assertFalse(tg_helpers.is_valid_user_ad(SimpleNamespace(id=4, empty=False, action=None, text="25. https://t.me/foo", raw_text="25. https://t.me/foo", media=None), bot_msg_ids={4}))
        self.assertTrue(tg_helpers.is_valid_user_ad(SimpleNamespace(id=5, empty=False, action=None, text="...Check our best deal!", raw_text="...Check our best deal!", media=None)))

    def test_check_write_permission(self):
        class FakePerms:
            def __init__(self, participant, is_admin=False, is_creator=False, is_banned=False):
                self.participant = participant
                self.is_admin = is_admin
                self.is_creator = is_creator
                self.is_banned = is_banned
                self.has_left = False

        class FakeClient:
            def __init__(self, perms):
                self._perms = perms

            async def get_permissions(self, ent, who):
                return self._perms

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        ch = Channel(id=1, title="Test", photo=None, date=now_utc, access_hash=1, megagroup=True)

        async def _run():
            p_sticker = FakePerms(ChannelParticipantBanned(
                peer=None, kicked_by=1, date=now_utc,
                banned_rights=ChatBannedRights(until_date=0, send_stickers=True)
            ), is_banned=True)
            self.assertEqual(await tg_helpers.check_write_permission(FakeClient(p_sticker), ch), "Healthy")

            p_kicked = FakePerms(ChannelParticipantBanned(
                peer=None, kicked_by=1, date=now_utc,
                banned_rights=ChatBannedRights(until_date=0, view_messages=True)
            ), is_banned=True)
            self.assertEqual(await tg_helpers.check_write_permission(FakeClient(p_kicked), ch), "Banned")

            p_temp = FakePerms(ChannelParticipantBanned(
                peer=None, kicked_by=1, date=now_utc,
                banned_rights=ChatBannedRights(until_date=now_utc + datetime.timedelta(hours=1), send_messages=True)
            ), is_banned=True)
            self.assertEqual(await tg_helpers.check_write_permission(FakeClient(p_temp), ch), "Temporarily Muted")

            ch_locked = Channel(
                id=2, title="Locked", photo=None, date=now_utc, access_hash=1, megagroup=True,
                default_banned_rights=ChatBannedRights(until_date=0, send_messages=True)
            )
            p_normal = FakePerms(None, is_admin=False, is_creator=False)
            self.assertEqual(await tg_helpers.check_write_permission(FakeClient(p_normal), ch_locked), "Locked (Admins Only)")

        asyncio.run(_run())


class TestAutonightAndRunnerHelpers(unittest.TestCase):
    def test_in_window_wrap(self):
        self.assertTrue(autonight._in_window(datetime.time(1, 0), datetime.time(23, 0), datetime.time(6, 0)))
        self.assertFalse(autonight._in_window(datetime.time(12, 0), datetime.time(23, 0), datetime.time(6, 0)))

    def test_extract_sent_msg_ids(self):
        self.assertEqual(runner._extract_sent_msg_ids(SimpleNamespace(id=10)), [10])
        self.assertEqual(runner._extract_sent_msg_ids([SimpleNamespace(id=11), SimpleNamespace(id=12)]), [11, 12])
        self.assertEqual(runner._extract_sent_msg_ids(SimpleNamespace(updates=[SimpleNamespace(message=SimpleNamespace(id=99))])), [99])
        self.assertEqual(runner._extract_sent_msg_ids(None), [])


class TestDbIsolated(unittest.TestCase):
    def test_db_roundtrip_and_migrations(self):
        orig_db = db.DB_FILE
        with tempfile.TemporaryDirectory() as tmpdir:
            db.DB_FILE = os.path.join(tmpdir, "test_app.db")
            try:
                db.init_db()
                db.save_user("+10000000001", "TestUser", 12345, "hash123")
                db.update_user_config(
                    "+10000000001",
                    rotate_mode=True,
                    autodel_old=True,
                    groups=["https://t.me/c/123456/42"],
                    unknown_col="ignored",
                )
                cfg = db.get_user_config("+10000000001")
                self.assertTrue(cfg["rotate_mode"])
                self.assertTrue(cfg["autodel_old"])
                self.assertEqual(cfg["groups"], ["https://t.me/c/123456/42"])

                db.log_group_analytics("+10000000001", "https://t.me/c/123456/42", True, "OK")
                db.log_group_analytics("+10000000001", "https://t.me/c/999999", False, "Error")
                ok_map = db.get_last_success_map("+10000000001")
                self.assertIn("https://t.me/c/123456/42", ok_map)
                self.assertGreater(ok_map["https://t.me/c/123456/42"], time.time() - 60)
                self.assertNotIn("https://t.me/c/999999", ok_map)

                db.save_last_sent_msg_ids("+10000000001", "123456:42", [501, 502])
                self.assertEqual(db.get_last_sent_msg_ids("+10000000001", "123456:42"), [501, 502])
            finally:
                db.DB_FILE = orig_db


class TestCommandDispatch(unittest.TestCase):
    def test_commands_reply_for_standard_and_compact_forms(self):
        class FakeClient:
            def __init__(self):
                self.handlers = []

            def on(self, _builder):
                def dec(fn):
                    self.handlers.append(fn)
                    return fn
                return dec

            async def get_me(self):
                return SimpleNamespace(id=111, first_name="Test", last_name="", username="test")

            async def delete_messages(self, chat_id, msg_ids):
                pass

        class FakeEvent:
            def __init__(self, text):
                self.raw_text = text
                self.text = text
                self.out = True
                self.sender_id = 111
                self.chat_id = 111
                self.id = 50
                self.is_reply = False
                self.replies = []

            async def respond(self, msg, **_kwargs):
                self.replies.append(msg)
                return SimpleNamespace(id=100 + len(self.replies))

        orig_db = db.DB_FILE
        with tempfile.TemporaryDirectory() as tmpdir:
            db.DB_FILE = os.path.join(tmpdir, "test_cmds.db")
            try:
                db.init_db()
                db.save_user("+10000000002", "CmdUser", 12345, "hash123")
                cl = FakeClient()
                cfg = {"phone": "+10000000002", "name": "CmdUser", "groups": ["https://t.me/test"], "group_map": {}, "blacklist": []}
                state = {
                    "delay": 30, "cycle": 7, "use_copy": True, "smart_ad_mode": False,
                    "rotate_mode": False, "rotate_idx": 0, "autodel_old": False,
                    "is_paused": False, "blacklist": [], "success_total": 0, "fail_total": 0,
                    "current_cycle_success": 0, "current_cycle_fail": 0, "next_msg_at": None,
                    "status": "Idle", "logs": [], "errors": [], "msg_seq": 0, "last_seq_id": None,
                    "ads_updated": False, "active_ad_ids": set(), "bot_msg_ids": deque(maxlen=500),
                    "wake_event": asyncio.Event(), "start_time": autonight._get_now_tz(autonight.DEFAULT_AUTONIGHT["tz"]),
                }
                async def delayed_delete(_c, _ids, delay=40):
                    pass
                async def perform_restart():
                    pass
                commands.register_command_handler(cl, "+10000000002", cfg, state, lambda *_a, **_kw: None, delayed_delete, perform_restart)
                handler = cl.handlers[0]

                async def _run():
                    for txt in [".help", "/start", "/help", ".status", ".time5m", ".delay25s", ".rotate", ".autodel", ".ping", ".groups"]:
                        ev = FakeEvent(txt)
                        await handler(ev)
                        self.assertGreaterEqual(len(ev.replies), 1, f"No reply for {txt}")
                    ev_ignored = FakeEvent("...not a command")
                    await handler(ev_ignored)
                    self.assertEqual(len(ev_ignored.replies), 0)

                asyncio.run(_run())
            finally:
                db.DB_FILE = orig_db


if __name__ == "__main__":
    unittest.main()
