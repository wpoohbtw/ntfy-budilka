import asyncio
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from ndabudilka.config import Config
from ndabudilka.delivery import DeliveryWorker
from ndabudilka.notifications import DeliveryError, Notification
from ndabudilka.notifications.pushover import PushoverSender, push_payload
from ndabudilka.rules import muted, priority_for
from ndabudilka.storage import Database
from ndabudilka.ui import BotUI, register_commands
from ndabudilka.watcher import Watcher


class PushTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.db"
        self.db = Database(self.path, 1)
        self.addCleanup(self.db.close)
        self.db.add_source(-100123, 0, "test", False)
        self.db.set_access(2, True)
        self.db.update_user(2, main_message_id=8, provider="pushover", push_key="u" * 30)
        cfg = Config("1:test", 1, 123, "a" * 32, Path("unused"),
                     pushover_app_token="t" * 30, pushover_user_key="a" * 30)
        self.push = PushoverSender(cfg)
        self.push.session = MagicMock()
        self.response = self.push.session.post.return_value.__aenter__.return_value
        self.response.status = 200
        self.response.json.return_value = {"status": 1, "devices": ["phone"], "licenses": []}
        self.bot = AsyncMock()
        self.alerts = MagicMock(notify=AsyncMock())
        self.ntfy = AsyncMock()
        self.worker = DeliveryWorker(self.db, self.ntfy, self.alerts, self.push, self.bot)
        self.watcher = Watcher(MagicMock(), self.db, self.worker)
        self.ui = BotUI(self.bot, self.db, self.watcher, self.ntfy, cfg, self.alerts, self.push)

    def signal(self, mid=1):
        message = SimpleNamespace(id=mid, date=None, message="SHORT")
        return self.watcher.process_message(-100123, message)

    async def command(self, text):
        await self.ui.input_message(SimpleNamespace(from_user=SimpleNamespace(id=2), text=text, message_id=15))

    async def click(self, data):
        await self.ui.callback(SimpleNamespace(from_user=SimpleNamespace(id=2), data=data,
                                               message=SimpleNamespace(message_id=8), answer=AsyncMock()))

    async def test_push_only_no_telegram_or_ntfy(self):
        self.assertEqual(self.signal(), 1)
        await self.worker.deliver(self.db.due()[0])
        self.assertEqual(self.db.counts(2), {"sent": 1})
        self.ntfy.send.assert_not_awaited()
        self.alerts.notify.assert_not_awaited()
        data = self.push.session.post.call_args.kwargs["data"]
        self.assertEqual(data["user"], "u" * 30)
        self.assertEqual(self.push.key(self.db.user(1)), "a" * 30)
        self.assertEqual((data["priority"], data["retry"], data["expire"]), (2, 30, 600))

    async def test_switch_and_priorities(self):
        self.db.update_user(2, destination='{"topic":"test"}')
        await self.click("use_ntfy")
        self.assertEqual(self.db.user(2)["provider"], "ntfy")
        await self.click("use_push")
        self.assertEqual(self.db.user(2)["provider"], "pushover")
        self.assertIn("test", self.db.user(2)["destination"])
        for n in range(1, 6):
            await self.click(f"test:{n}")
            data = self.push.session.post.call_args.kwargs["data"]
            self.assertEqual(data["priority"], n - 3)
            self.assertEqual("retry" in data, n == 5)
        await self.click("retry:60")
        await self.click("expire:30")
        await self.click("test:5")
        data = self.push.session.post.call_args.kwargs["data"]
        self.assertEqual((data["retry"], data["expire"]), (60, 1800))
        await self.click("repeat_toggle")
        data = push_payload(self.db.user(2), Notification("A", "я" * 1500, 5))
        self.assertEqual(data["priority"], 1)
        self.assertNotIn("retry", data)
        self.assertEqual(len(data["message"]), 1024)

    async def test_limit_falls_back_once_and_retains_reason(self):
        self.db.update_user(2, destination='{"topic":"test"}')
        await self.push.validate("u" * 30)
        self.response.status = 429
        self.signal()
        self.signal(2)
        await asyncio.gather(*(self.worker.deliver(item) for item in self.db.due()))
        self.assertEqual(self.ntfy.send.await_count, 2)
        self.assertEqual(self.alerts.notify.await_count, 2)
        self.bot.send_message.assert_awaited_once()
        self.assertIn("лимит", self.db.user(2)["push_error"])
        self.assertEqual(self.db.user(2)["provider"], "ntfy")
        self.assertEqual(self.db.counts(2), {"sent": 2})
        self.response.status = 200
        await self.click("use_push")
        self.assertFalse(self.db.user(2)["push_error"])

    async def test_no_backup_and_no_sensitive_errors(self):
        self.response.status = 400
        self.response.json.return_value = {"status": 0, "user": "invalid", "errors": ["secret"]}
        self.signal()
        await self.worker.deliver(self.db.due()[0])
        self.assertEqual(self.db.counts(2), {"failed": 1})
        self.assertIn("не настроен", self.bot.send_message.call_args.args[1])
        self.assertNotIn("secret", self.db.user(2)["push_error"])
        self.assertFalse(self.signal(2))

    async def test_mute_during_validation_blocks_send(self):
        async def pause(**kwargs):
            await self.command("/mute")
            return {"status": 1, "devices": ["phone"]}
        self.response.json.side_effect = pause
        self.signal()
        await self.worker.deliver(self.db.due()[0])
        self.assertEqual(self.push.session.post.call_count, 1)
        self.assertEqual(self.db.counts(2), {"cancelled": 1})

    async def test_no_device_or_timeout(self):
        self.response.json.return_value = {"status": 1, "devices": []}
        with self.assertRaises(DeliveryError):
            await self.push.validate("x" * 30)
        self.response.json.side_effect = asyncio.TimeoutError()
        await self.click("test:3")
        self.assertIn("Нет подтверждения", self.db.user(2)["push_error"])

    async def test_commands_and_restart(self):
        self.signal()
        await self.command("/tiho 2 30")
        await self.command("/mute 5")
        self.assertFalse(self.signal(2))
        self.alerts.silence.assert_called_with(2)
        self.assertEqual(self.db.counts(2), {"cancelled": 1})
        reopened = Database(self.path, 1)
        self.addCleanup(reopened.close)
        self.assertTrue(muted(reopened.user(2)))
        self.assertEqual(priority_for(reopened.user(2)), 2)
        self.assertFalse(muted(reopened.user(1)))
        await self.command("/mute")
        self.assertEqual(self.db.user(2)["mute_until"], -1)
        await self.command("/unmute")
        self.assertTrue(self.signal(3))
        await self.command("/tiho 6 50")
        self.assertEqual(priority_for(self.db.user(2)), 2)
        await self.command("/tiho")
        self.assertEqual(priority_for(self.db.user(2)), 5)
        self.db.update_user(2, quiet_priority=1, quiet_until=time.time()-1, mute_until=time.time()-1)
        self.assertFalse(muted(self.db.user(2)))
        self.assertEqual(priority_for(self.db.user(2)), 5)

    async def test_slash_menu(self):
        self.bot.get_my_commands.return_value = []
        await register_commands(self.bot)
        self.assertEqual([item.command for item in self.bot.set_my_commands.call_args.args[0]],
                         ["start", "mute", "unmute", "tiho"])
