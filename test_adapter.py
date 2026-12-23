"""Mock-based unit tests for the Misskey Hermes platform adapter (stdlib unittest).

Run with Hermes's venv Python (so `gateway.*` and aiohttp are importable):
  <hermes-venv>/bin/python test_adapter.py
Set HERMES_AGENT_ROOT if the Hermes source tree is not at ~/.hermes/hermes-agent.
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

HERMES_ROOT = Path(os.environ.get("HERMES_AGENT_ROOT") or (Path.home() / ".hermes" / "hermes-agent"))
PLUGIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HERMES_ROOT))

import importlib.util

_spec = importlib.util.spec_from_file_location("misskey_adapter", PLUGIN_DIR / "adapter.py")
adapter = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["misskey_adapter"] = adapter
_spec.loader.exec_module(adapter)


def _config(extra: Dict[str, Any] | None = None):
    return SimpleNamespace(extra=extra or {
        "token": "test-token-not-real",
        "instance_url": "https://example.social",
        "allowed_users": ["alice@example.social"],
        "listen_mentions": False,
    })


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class MisskeyAdapterTests(unittest.TestCase):
    def setUp(self):
        self._aio_patch = patch.object(adapter, "AIOHTTP_AVAILABLE", True)
        self._aio_patch.start()
        self.mk = adapter.MisskeyAdapter(_config())
        self.mk._session = MagicMock()
        self.mk._me_id = "botid001"
        self.mk._me_acct = "bot@example.social"
        self.mk._instance_host = "example.social"
        self.mk._chat_available = True
        self.mk._running = True
        self.mk.handle_message = AsyncMock()
        self.mk.build_source = MagicMock(
            side_effect=lambda **kw: SimpleNamespace(**kw, platform="misskey")
        )

    def tearDown(self):
        self._aio_patch.stop()

    def test_processing_reactions_chat(self):
        from gateway.platforms.event import ProcessingOutcome
        mk = self.mk
        mk._reaction_delay = 0  # immediate reactions (old behaviour)
        mk._api = AsyncMock(return_value=None)
        _run(mk._handle_chat_message({
            "id": "c1", "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None}, "text": "hi",
        }))
        ev = SimpleNamespace(message_id="c1")
        _run(mk.on_processing_start(ev))
        _run(mk.on_processing_complete(ev, ProcessingOutcome.SUCCESS))
        calls = [(c.args[0], c.args[1]["reaction"]) for c in mk._api.await_args_list]
        self.assertEqual(calls, [
            ("chat/messages/react", "\U0001f440"),
            ("chat/messages/unreact", "\U0001f440"),
            ("chat/messages/react", "\u2705"),
        ])

    def test_delayed_reactions_skipped_for_fast_turn(self):
        from gateway.platforms.event import ProcessingOutcome
        mk = self.mk
        mk._reaction_delay = 0.05
        mk._api = AsyncMock(return_value=None)
        _run(mk._handle_chat_message({
            "id": "c2", "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None}, "text": "hi",
        }))
        ev = SimpleNamespace(message_id="c2")

        async def fast():
            await mk.on_processing_start(ev)
            await mk.on_processing_complete(ev, ProcessingOutcome.SUCCESS)
            await asyncio.sleep(0.1)  # let the armed timer wake up and bail out

        _run(fast())
        mk._api.assert_not_called()
        self.assertNotIn("c2", mk._react_state)

    def test_delayed_reactions_added_for_slow_turn(self):
        from gateway.platforms.event import ProcessingOutcome
        mk = self.mk
        mk._reaction_delay = 0.02
        mk._api = AsyncMock(return_value=None)
        _run(mk._handle_chat_message({
            "id": "c3", "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None}, "text": "hi",
        }))
        ev = SimpleNamespace(message_id="c3")

        async def slow():
            await mk.on_processing_start(ev)
            await asyncio.sleep(0.06)
            await mk.on_processing_complete(ev, ProcessingOutcome.SUCCESS)

        _run(slow())
        calls = [(c.args[0], c.args[1]["reaction"]) for c in mk._api.await_args_list]
        self.assertEqual(calls, [
            ("chat/messages/react", "\U0001f440"),
            ("chat/messages/unreact", "\U0001f440"),
            ("chat/messages/react", "\u2705"),
        ])
        self.assertNotIn("c3", mk._react_state)

    def test_reactions_can_be_disabled(self):
        mk = self.mk
        mk._reactions_enabled = False
        mk._api = AsyncMock()
        _run(mk.on_processing_start(SimpleNamespace(message_id="x")))
        mk._api.assert_not_called()

    def test_split_text_respects_limit(self):
        parts = adapter._split_text("a" * 50 + "\n\n" + "b" * 50, 60)
        self.assertTrue(all(len(p) <= 60 for p in parts))

    def test_acct_of_local_and_remote(self):
        self.assertEqual(
            adapter._acct_of({"username": "alice", "host": None}, "example.social"),
            "alice@example.social",
        )
        self.assertEqual(
            adapter._acct_of({"username": "bob", "host": "misskey.io"}, "example.social"),
            "bob@misskey.io",
        )

    def test_not_configured_without_token(self):
        cfg = SimpleNamespace(extra={})
        with patch.object(adapter, "_get_scoped_secret", return_value=""):
            with patch.object(adapter, "_extra_or_secret", return_value=""):
                self.assertFalse(adapter.validate_config(cfg))
                self.assertFalse(adapter.is_connected(cfg))

    def test_ignore_own_note(self):
        note = {
            "id": "n1",
            "userId": "botid001",
            "user": {"id": "botid001", "username": "bot", "host": None},
            "visibility": "specified",
            "text": "hello",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="mention"))
        self.mk.handle_message.assert_not_called()

    def test_ignore_public_mention_by_default(self):
        note = {
            "id": "n2",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "public",
            "text": "@bot hi",
            "visibleUserIds": [],
        }
        _run(self.mk._handle_note_event(note, event="mention"))
        self.mk.handle_message.assert_not_called()

    def test_receive_specified_dm_and_reply(self):
        note = {
            "id": "n3",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None, "name": "Alice"},
            "visibility": "specified",
            "text": "ping the agent",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="mention"))
        self.mk.handle_message.assert_awaited_once()
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.text, "ping the agent")
        self.assertEqual(ev.source.user_id, "alice@example.social")
        self.assertEqual(ev.source.chat_id, "user:userid002")
        self.assertEqual(self.mk._reply_ctx["user:userid002"]["visibility"], "specified")

        calls: List[Dict[str, Any]] = []

        async def fake_api(endpoint, body=None):
            calls.append({"endpoint": endpoint, "body": dict(body or {})})
            return {"createdNote": {"id": "reply1"}}

        self.mk._api = fake_api
        result = _run(self.mk.send("user:userid002", "pong from agent"))
        self.assertTrue(result.success)
        self.assertEqual(calls[0]["endpoint"], "notes/create")
        body = calls[0]["body"]
        self.assertEqual(body["visibility"], "specified")
        self.assertEqual(body["replyId"], "n3")
        self.assertIn("userid002", body["visibleUserIds"])
        self.assertEqual(body["text"], "pong from agent")

    def test_receive_chat_and_reply(self):
        msg = {
            "id": "c1",
            "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None},
            "toUserId": "botid001",
            "toRoomId": None,
            "text": "chat hi",
        }
        _run(self.mk._handle_chat_message(msg))
        self.mk.handle_message.assert_awaited_once()
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.source.chat_id, "chat:userid002")

        calls = []

        async def fake_api(endpoint, body=None):
            calls.append({"endpoint": endpoint, "body": dict(body or {})})
            return {"id": "c2"}

        self.mk._api = fake_api
        result = _run(self.mk.send("chat:userid002", "chat reply"))
        self.assertTrue(result.success)
        self.assertEqual(calls[0]["endpoint"], "chat/messages/create-to-user")
        self.assertEqual(calls[0]["body"]["toUserId"], "userid002")
        self.assertEqual(calls[0]["body"]["text"], "chat reply")

    def test_chat_attachment_text_is_inlined(self):
        msg = {
            "id": "c10",
            "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None},
            "toUserId": "botid001",
            "toRoomId": None,
            "text": "p",
            "fileId": "f1",
            "file": {"id": "f1", "name": "notes.txt", "type": "text/plain", "size": 11,
                     "url": "https://example.social/files/notes.txt"},
        }
        cached = SimpleNamespace(path="/tmp/cache/doc_x_notes.txt", media_type="text/plain",
                                 kind="document", display_name="notes.txt")
        with patch.object(self.mk, "_fetch_attachment_bytes", AsyncMock(return_value=b"hello world")), \
             patch.object(adapter, "cache_media_bytes_async", AsyncMock(return_value=cached)):
            _run(self.mk._handle_chat_message(msg))
        self.mk.handle_message.assert_awaited_once()
        ev = self.mk.handle_message.await_args.args[0]
        self.assertIn("[Content of notes.txt]:\nhello world", ev.text)
        self.assertEqual(ev.media_urls, ["/tmp/cache/doc_x_notes.txt"])
        self.assertEqual(ev.media_types, ["text/plain"])
        self.assertEqual(ev.media_filenames, ["notes.txt"])
        self.assertEqual(ev.media_text_inlined, [True])
        self.assertEqual(ev.message_type, adapter.MessageType.TEXT)
        self.assertIn("[Attachment URLs]\n- notes.txt: https://example.social/files/notes.txt", ev.text)

    def test_chat_attachment_only_image_is_photo(self):
        msg = {
            "id": "c11",
            "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None},
            "toUserId": "botid001",
            "toRoomId": None,
            "text": "",
            "fileId": "f2",
            "file": {"id": "f2", "name": "photo.png", "type": "image/png", "size": 123,
                     "url": "https://example.social/files/photo.png"},
        }
        cached = SimpleNamespace(path="/tmp/cache/img_x.jpg", media_type="image/jpeg",
                                 kind="image", display_name="photo.png")
        with patch.object(self.mk, "_fetch_attachment_bytes", AsyncMock(return_value=b"\x89PNG")), \
             patch.object(adapter, "cache_media_bytes_async", AsyncMock(return_value=cached)):
            _run(self.mk._handle_chat_message(msg))
        self.mk.handle_message.assert_awaited_once()
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.message_type, adapter.MessageType.PHOTO)
        self.assertEqual(ev.media_urls, ["/tmp/cache/img_x.jpg"])
        self.assertEqual(ev.media_types, ["image/jpeg"])
        self.assertEqual(ev.media_text_inlined, [False])
        self.assertNotIn("[Content of", ev.text)

    def test_note_reply_chain_is_included(self):
        parents = {
            "n1": {"id": "n1", "userId": "userid003",
                   "user": {"id": "userid003", "username": "bob", "host": None}, "text": "最初の投稿"},
            "n2": {"id": "n2", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "text": "それに返信", "replyId": "n1"},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n3",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "最新のリプライ",
            "replyId": "n2",
            "visibleUserIds": ["botid001", "userid002"],
        }
        existing = {"public": {}, "keys": {"agent:main:misskey:dm:user:userid002:n1"}}
        with patch.object(adapter, "_sessions_index", return_value=existing):
            _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertIn("[Misskey reply chain — ancestor note ids, oldest first: n1 → n2]", ev.text)
        self.assertNotIn("最初の投稿", ev.text)
        self.assertNotIn("それに返信", ev.text)
        self.assertIn("最新のリプライ", ev.text)
        self.assertEqual(ev.reply_to_message_id, "n2")

    def test_note_reply_chain_inlines_ancestor_text_on_new_session(self):
        parents = {
            "n1": {"id": "n1", "userId": "userid003",
                   "user": {"id": "userid003", "username": "bob", "host": None}, "text": "最初の投稿"},
            "n2": {"id": "n2", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "text": "それに返信", "replyId": "n1"},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n3",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "最新のリプライ",
            "replyId": "n2",
            "visibleUserIds": ["botid001", "userid002"],
        }
        with patch.object(adapter, "_sessions_index", return_value={"public": {}, "keys": set()}):
            _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertIn("[Misskey reply chain — ancestor notes, oldest first]", ev.text)
        self.assertIn("- n1 @bob@example.social: 最初の投稿", ev.text)
        self.assertIn("- n2 @alice@example.social: それに返信", ev.text)
        self.assertLess(ev.text.index("- n1 "), ev.text.index("- n2 "))
        self.assertIn("最新のリプライ", ev.text)

    def test_public_session_does_not_inline_non_public_ancestor(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social",
                          "allowed_users": ["alice@example.social"], "listen_mentions": True})
        mk._me_id = "botid001"
        mk._instance_host = "example.social"
        parents = {
            "p1": {"id": "p1", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "visibility": "specified", "text": "内緒の話"},
            "p2": {"id": "p2", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "visibility": "public", "text": "公開の親", "replyId": "p1"},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        mk._api = fake_api
        note = {
            "id": "p3",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "public",
            "text": "@bot これは何？",
            "replyId": "p2",
        }
        with patch.object(adapter, "_sessions_index", return_value={"public": {}, "keys": set()}):
            _run(mk._handle_note_event(note, event="reply"))
        ev = mk.handle_message.await_args.args[0]
        self.assertIn("公開の親", ev.text)
        self.assertNotIn("内緒の話", ev.text)

    def test_note_reply_chain_long_ancestor_text_is_truncated(self):
        parents = {
            "n1": {"id": "n1", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "text": "あ" * (adapter._REPLY_CONTEXT_MAX_TEXT + 100)},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n2",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "返信",
            "replyId": "n1",
            "visibleUserIds": ["botid001", "userid002"],
        }
        with patch.object(adapter, "_sessions_index", return_value={"public": {}, "keys": set()}):
            _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertIn("あ" * adapter._REPLY_CONTEXT_MAX_TEXT + "…", ev.text)
        self.assertNotIn("あ" * (adapter._REPLY_CONTEXT_MAX_TEXT + 1), ev.text)

    def test_note_without_parent_starts_new_thread(self):
        note = {
            "id": "n9",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "新しい話題",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="specified"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.source.thread_id, "n9")

    def test_note_reply_without_bot_ancestor_starts_new_thread(self):
        parents = {
            "n1": {"id": "n1", "userId": "userid003",
                   "user": {"id": "userid003", "username": "bob", "host": None}, "text": "最初の投稿"},
            "n2": {"id": "n2", "userId": "userid002",
                   "user": {"id": "userid002", "username": "alice", "host": None},
                   "text": "それに返信", "replyId": "n1"},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n3",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "最新のリプライ",
            "replyId": "n2",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.source.thread_id, "n1")

    def test_note_reply_in_bot_thread_uses_thread_root(self):
        parents = {
            "b1": {"id": "b1", "userId": "botid001",
                   "user": {"id": "botid001", "username": "bot", "host": None}, "text": "ボットの返信"},
        }

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return parents.get(body["noteId"])
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n4",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "ボットへの返信",
            "replyId": "b1",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.source.thread_id, "b1")

    def test_note_quote_includes_quoted_text_and_attachment(self):
        quoted = {
            "id": "q1",
            "userId": "userid003",
            "user": {"id": "userid003", "username": "bob", "host": None},
            "text": "引用元の本文",
            "files": [{"name": "quoted.txt", "type": "text/plain", "size": 5,
                       "url": "https://example.social/files/quoted.txt"}],
        }
        note = {
            "id": "n4",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "これ引用",
            "renote": quoted,
            "renoteId": "q1",
            "visibleUserIds": ["botid001", "userid002"],
        }
        cached = SimpleNamespace(path="/tmp/cache/doc_q.txt", media_type="text/plain",
                                 kind="document", display_name="quoted.txt")
        with patch.object(self.mk, "_fetch_attachment_bytes", AsyncMock(return_value=b"hello")), \
             patch.object(adapter, "cache_media_bytes_async", AsyncMock(return_value=cached)):
            _run(self.mk._handle_note_event(note, event="mention"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.reply_to_text, "引用元の本文")
        self.assertIn("[Content of quoted.txt]:\nhello", ev.text)
        self.assertEqual(ev.media_urls, ["/tmp/cache/doc_q.txt"])
        self.assertEqual(ev.media_text_inlined, [True])
        self.assertEqual(ev.reply_to_message_id, "q1")
        self.assertIn("[Attachment URLs]\n- quoted.txt: https://example.social/files/quoted.txt", ev.text)

    def test_note_leading_self_mention_is_stripped(self):
        self.mk._me = {"id": "botid001", "username": "bot", "host": None}
        note = {
            "id": "n5",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "@bot /approve",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.text, "/approve")
        self.assertEqual(ev.get_command(), "approve")

    def test_note_reply_command_has_no_chain_prefix(self):
        self.mk._me = {"id": "botid001", "username": "bot", "host": None}

        async def fake_api(endpoint, body=None):
            if endpoint == "notes/show":
                return {"id": "n0", "userId": "botid001",
                        "user": {"id": "botid001", "username": "bot", "host": None},
                        "text": "approve this?"}
            return {}

        self.mk._api = fake_api
        note = {
            "id": "n7",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "@bot /approve",
            "replyId": "n0",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.text, "/approve")
        self.assertEqual(ev.get_command(), "approve")
        self.assertNotIn("reply chain", ev.text)

    def test_note_other_user_mention_is_kept(self):
        self.mk._me = {"id": "botid001", "username": "bot", "host": None}
        note = {
            "id": "n6",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "specified",
            "text": "@nya@misskey.vip hello",
            "visibleUserIds": ["botid001", "userid002"],
        }
        _run(self.mk._handle_note_event(note, event="reply"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertEqual(ev.text, "@nya@misskey.vip hello")

    def test_long_note_is_split(self):
        self.mk._reply_ctx["user:userid002"] = {
            "kind": "note",
            "reply_id": "n9",
            "visibility": "specified",
            "visible_user_ids": ["userid002", "botid001"],
            "user_id": "userid002",
        }
        self.mk._note_limit = 100
        texts = []

        async def fake_api(endpoint, body=None):
            texts.append(body.get("text"))
            return {"createdNote": {"id": f"r{len(texts)}"}}

        self.mk._api = fake_api
        long = ("hello world " * 20).strip()
        result = _run(self.mk.send("user:userid002", long))
        self.assertTrue(result.success)
        self.assertGreaterEqual(len(texts), 2)
        self.assertTrue(all(len(t) <= 100 for t in texts))

    def test_listen_mentions_flag(self):
        self.mk._listen_mentions = True
        note = {
            "id": "n4",
            "userId": "userid002",
            "user": {"id": "userid002", "username": "alice", "host": None},
            "visibility": "home",
            "text": "@bot public-ish mention",
            "visibleUserIds": [],
        }
        _run(self.mk._handle_note_event(note, event="mention"))
        self.mk.handle_message.assert_awaited_once()

    def test_env_enablement_without_token(self):
        with patch.object(adapter, "_get_scoped_secret", return_value=""):
            self.assertIsNone(adapter._env_enablement())

    def test_env_enablement_with_token(self):
        def fake_secret(name, default=""):
            return {
                "MISSKEY_TOKEN": "tok",
                "MISSKEY_INSTANCE_URL": "https://example.social",
                "MISSKEY_ALLOWED_USERS": "alice@example.social",
            }.get(name, default)

        with patch.object(adapter, "_get_scoped_secret", side_effect=fake_secret):
            with patch.object(
                adapter,
                "_seed_extra_from_env",
                return_value={
                    "instance_url": "https://example.social",
                    "allowed_users": ["alice@example.social"],
                },
            ):
                seed = adapter._env_enablement()
                self.assertIsNotNone(seed)
                self.assertEqual(seed["token"], "tok")

    # ── Fail-closed allowlist / required config ──────────────────────────

    def _dm(self, user_id="userid002", username="alice", host=None):
        return {
            "id": f"n-{user_id}",
            "userId": user_id,
            "user": {"id": user_id, "username": username, "host": host},
            "visibility": "specified",
            "text": "hello",
            "visibleUserIds": ["botid001", user_id],
        }

    def _fresh(self, extra):
        with patch.object(adapter, "_get_scoped_secret", return_value=""):
            mk = adapter.MisskeyAdapter(_config(extra))
        mk._me_id = "botid001"
        mk._chat_available = True
        mk.handle_message = AsyncMock()
        mk.build_source = MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw, platform="misskey"))
        return mk

    def test_empty_allowlist_accepts_nobody(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social", "allowed_users": []})
        _run(mk._handle_note_event(self._dm(), event="mention"))
        _run(mk._handle_chat_message({
            "id": "c9", "fromUserId": "userid002",
            "fromUser": {"id": "userid002", "username": "alice", "host": None}, "text": "hi",
        }))
        mk.handle_message.assert_not_called()

    def test_non_allowlisted_user_rejected(self):
        _run(self.mk._handle_note_event(self._dm("userid003", "mallory"), event="mention"))
        self.mk.handle_message.assert_not_called()

    def test_remote_allowlisted_user_accepted(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social",
                          "allowed_users": "bob@remote.example"})
        _run(mk._handle_note_event(self._dm("userid004", "Bob", "remote.example"), event="mention"))
        mk.handle_message.assert_awaited_once()

    def test_empty_allowlist_warns_on_connect(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social", "allowed_users": []})
        mk._acquire_platform_lock = MagicMock(return_value=False)
        with self.assertLogs(adapter.logger, level="WARNING") as cm:
            _run(mk.connect())
        self.assertTrue(any("MISSKEY_ALLOWED_USERS is empty" in m for m in cm.output))

    def test_missing_instance_url_fails(self):
        # Hermetic: importing Hermes may load ~/.hermes/.env into os.environ.
        with patch.dict(os.environ, {"MISSKEY_INSTANCE_URL": "", "MISSKEY_TOKEN": ""}):
            mk = self._fresh({"token": "t", "allowed_users": ["alice@example.social"]})
            self.assertEqual(mk._instance_url, "")
            mk._fail = MagicMock(return_value=False)
            with self.assertLogs(adapter.logger, level="WARNING") as cm:
                self.assertFalse(_run(mk.connect()))
            self.assertTrue(any("MISSKEY_INSTANCE_URL is required" in m for m in cm.output))
            mk._fail.assert_called_once()
            self.assertEqual(mk._fail.call_args.args[0], "not_configured")
            with patch.object(adapter, "_get_scoped_secret", return_value=""):
                self.assertFalse(adapter.validate_config(SimpleNamespace(extra={"token": "t"})))
                self.assertFalse(adapter.is_connected(SimpleNamespace(extra={"token": "t"})))

    def test_env_enablement_requires_instance_url(self):
        def fake_secret(name, default=""):
            return {"MISSKEY_TOKEN": "tok"}.get(name, default)
        with patch.object(adapter, "_get_scoped_secret", side_effect=fake_secret):
            self.assertIsNone(adapter._env_enablement())

    def test_no_personal_defaults(self):
        self.assertFalse(hasattr(adapter, "DEFAULT_ALLOWED_USER"))
        self.assertFalse(hasattr(adapter, "DEFAULT_INSTANCE_URL"))
        self.assertEqual(adapter._normalize_base_url(""), "")

    # ── Public replies ───────────────────────────────────────────────────

    def _public_mention(self, note_id="n5", user_id="userid002", username="alice", visibility="public"):
        return {
            "id": note_id,
            "userId": user_id,
            "user": {"id": user_id, "username": username, "host": None, "name": "Alice"},
            "visibility": visibility,
            "text": "@bot what model are you?",
            "visibleUserIds": [],
        }

    def test_public_mention_isolated_session_and_policy(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social",
                          "allowed_users": ["alice@example.social"], "listen_mentions": True})
        _run(mk._handle_note_event(self._public_mention(), event="mention"))
        mk.handle_message.assert_awaited_once()
        ev = mk.handle_message.await_args.args[0]
        self.assertEqual(ev.source.chat_id, "pub:userid002")
        self.assertEqual(ev.source.chat_type, "channel")
        self.assertEqual(ev.channel_prompt, adapter.PUBLIC_REPLY_POLICY)
        ctx = mk._reply_ctx["pub:userid002"]
        self.assertEqual(ctx["visibility"], "public")
        self.assertTrue(ctx["public"])

    def test_public_mention_not_gated_by_adapter_allowlist(self):
        # Public mentions are authorized by the gateway (MISSKEY_GROUP_ALLOWED_CHATS), not here.
        mk = self._fresh({"token": "t", "instance_url": "https://example.social",
                          "allowed_users": ["alice@example.social"], "listen_mentions": True})
        _run(mk._handle_note_event(self._public_mention(user_id="userid003", username="mallory"),
                                   event="mention"))
        mk.handle_message.assert_awaited_once()

    def test_public_mention_replies_publicly(self):
        mk = self._fresh({"token": "t", "instance_url": "https://example.social",
                          "allowed_users": ["alice@example.social"], "listen_mentions": True})
        _run(mk._handle_note_event(self._public_mention(note_id="n6"), event="mention"))
        calls = []

        async def fake_api(endpoint, body=None):
            calls.append({"endpoint": endpoint, "body": dict(body or {})})
            return {"createdNote": {"id": "reply-pub"}}

        mk._api = fake_api
        mk._session = MagicMock()
        result = _run(mk.send("pub:userid002", "public reply"))
        self.assertTrue(result.success)
        body = calls[0]["body"]
        self.assertEqual(body["visibility"], "public")
        self.assertEqual(body["replyId"], "n6")
        self.assertNotIn("visibleUserIds", body)

    def test_dm_note_has_no_public_policy(self):
        _run(self.mk._handle_note_event(self._dm(), event="mention"))
        ev = self.mk.handle_message.await_args.args[0]
        self.assertIsNone(ev.channel_prompt)
        self.assertFalse(self.mk._reply_ctx["user:userid002"]["public"])

    def test_toolsets_for_source_public_vs_private(self):
        mk = self.mk
        pub = SimpleNamespace(chat_id="pub:userid002", chat_type="channel")
        dm = SimpleNamespace(chat_id="chat:userid002", chat_type="dm")
        self.assertEqual(mk.toolsets_for_source(pub), adapter.PUBLIC_REPLY_TOOLSETS)
        self.assertIsNone(mk.toolsets_for_source(dm))
        self.assertIsNone(mk.toolsets_for_source(SimpleNamespace(chat_id="user:userid002", chat_type="dm")))
        self.assertEqual(mk.toolsets_for_source(SimpleNamespace(chat_id="x", chat_type="channel")),
                         adapter.PUBLIC_REPLY_TOOLSETS)

    def test_pre_tool_call_blocks_non_public_tools_in_public_sessions(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "sessions").mkdir()
            index = {
                "agent:main:misskey:channel:pub:userid002": {"session_id": "sid-public"},
                "agent:main:misskey:dm:chat:userid002": {"session_id": "sid-dm"},
                "agent:main:discord:thread:1": {"session_id": "sid-discord"},
            }
            (Path(td) / "sessions" / "sessions.json").write_text(json.dumps(index), encoding="utf-8")
            with patch.dict(os.environ, {"HERMES_HOME": td}):
                adapter._SESSION_INDEX_CACHE.update({"sig": None, "public": {}})
                hook = adapter._pre_tool_call_hook
                blocked = hook(tool_name="terminal", session_id="sid-public")
                self.assertEqual(blocked["action"], "block")
                self.assertIn("terminal", blocked["message"])
                # Allowed public-safe tools.
                for name in ("web_search", "web_extract", "todo_list", "skills_list", "misskey_note_show"):
                    self.assertIsNone(hook(tool_name=name, session_id="sid-public"))
                self.assertIsNone(hook(tool_name="vision_analyze", session_id="sid-public",
                                       args={"image_url": "https://example.com/a.png"}))
                self.assertIsNone(hook(tool_name="skill_view", session_id="sid-public",
                                       args={"name": "misskey-mfm"}))
                # Blocked: local image paths, private skills, skill edits, MCP, memory.
                self.assertEqual(hook(tool_name="vision_analyze", session_id="sid-public",
                                      args={"image_url": "/home/user/shot.png"})["action"], "block")
                self.assertEqual(hook(tool_name="skill_view", session_id="sid-public",
                                      args={"name": "some-private-skill"})["action"], "block")
                self.assertEqual(hook(tool_name="skill_manage", session_id="sid-public",
                                      args={"action": "patch", "name": "misskey-mfm"})["action"], "block")
                self.assertEqual(hook(tool_name="mcp__misskey__call_api_write_notes", session_id="sid-public")["action"],
                                 "block")
                self.assertEqual(hook(tool_name="memory", session_id="sid-public")["action"], "block")
                # Private sessions untouched.
                self.assertIsNone(hook(tool_name="terminal", session_id="sid-dm"))
                self.assertIsNone(hook(tool_name="terminal", session_id="sid-discord"))
                self.assertIsNone(hook(tool_name="terminal", session_id="sid-unknown"))
        adapter._SESSION_INDEX_CACHE.update({"sig": None, "public": {}})

    # ── Read-only note reader (public API, no token) ─────────────────────

    def test_public_toolsets_include_note_show(self):
        self.assertIn(adapter.NOTE_SHOW_TOOLSET, adapter.PUBLIC_REPLY_TOOLSETS)
        self.assertIn(adapter.NOTE_SHOW_TOOL, adapter.PUBLIC_REPLY_TOOLS)

    def test_note_show_payload_is_compact(self):
        note = {
            "id": "n1",
            "createdAt": "2026-12-23T09:58:31.787Z",
            "user": {"id": "u1", "username": "alice", "host": None},
            "text": "hello",
            "cw": None,
            "visibility": "public",
            "replyId": "n0",
            "renoteId": None,
            "files": [{"name": "a.png", "type": "image/png", "url": "https://example.social/files/a.png", "id": "f1"}],
            "renote": {"id": "n2", "text": "quoted", "user": {"id": "u2", "username": "bob", "host": "remote.example"}},
        }
        out = adapter._note_show_payload(note, "https://example.social")
        self.assertEqual(out["id"], "n1")
        self.assertEqual(out["user"], "alice@example.social")
        self.assertEqual(out["text"], "hello")
        self.assertEqual(out["replyId"], "n0")
        self.assertEqual(out["files"][0]["url"], "https://example.social/files/a.png")
        self.assertEqual(out["renote"]["user"], "bob@remote.example")
        self.assertNotIn("textTruncated", out)
        long_note = {**note, "text": "x" * (adapter.NOTE_SHOW_MAX_TEXT + 5)}
        out2 = adapter._note_show_payload(long_note, "https://example.social")
        self.assertTrue(out2["textTruncated"])
        self.assertEqual(len(out2["text"]), adapter.NOTE_SHOW_MAX_TEXT)

    def test_note_show_handler_rejects_bad_note_id(self):
        import json
        out = json.loads(_run(adapter._misskey_note_show_handler({"note_id": "../api/i"})))
        self.assertIn("error", out)

    def test_note_show_handler_posts_without_token(self):
        import json

        class _Resp:
            status = 200
            body = json.dumps({
                "id": "av3il1oh5l",
                "user": {"id": "u1", "username": "alice", "host": None},
                "text": "parent text",
                "visibility": "public",
            })

            async def text(self):
                return self.body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        calls = []

        class _Session:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def post(self, url, json=None):
                calls.append({"url": url, "json": dict(json or {})})
                return _Resp()

        def fake_secret(name, default=""):
            return {"MISSKEY_INSTANCE_URL": "https://example.social"}.get(name, default)

        with patch.object(adapter, "AIOHTTP_AVAILABLE", True), \
                patch.object(adapter, "_get_scoped_secret", side_effect=fake_secret), \
                patch.object(adapter.aiohttp, "ClientSession", _Session):
            out = json.loads(_run(adapter._misskey_note_show_handler({"note_id": "av3il1oh5l"})))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://example.social/api/notes/show")
        self.assertEqual(calls[0]["json"], {"noteId": "av3il1oh5l"})
        self.assertNotIn("i", calls[0]["json"])
        self.assertEqual(out["text"], "parent text")
        self.assertEqual(out["user"], "alice@example.social")


if __name__ == "__main__":
    # Python 3.14: asyncio.get_event_loop() may need an explicit loop policy.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    unittest.main(verbosity=2)
