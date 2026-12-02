import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from bot import SecretSanta, TelegramError, draw, open_database, poll_text


class SecretSantaTest(unittest.TestCase):
    group = {"id": -50, "title": "Друзі & <сім’я>", "type": "supergroup"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "state.sqlite3"
        self.db = open_database(self.path)
        self.addCleanup(lambda: self.db.close())
        self.api = Mock()
        self.deliveries = []
        self.poll_edits = []
        self.blocked = set()
        self.message_id = 60
        self.api.call.side_effect = self.telegram
        self.bot = SecretSanta(self.api, self.db, "TestSantaBot")

    def telegram(self, method, **data):
        if method == "getChatAdministrators":
            return [{"user": {"id": 1}}]
        if method == "sendMessage":
            if data["chat_id"] in self.blocked:
                raise TelegramError(method, 403)
            if data.get("parse_mode") == "HTML":
                self.deliveries.append((data["chat_id"], data["text"]))
            self.message_id += 1
            return {"message_id": self.message_id}
        if method == "editMessageText":
            self.poll_edits.append(data)
        return True

    def command(self, command, user_id=1, chat=None):
        self.bot.handle({"message": {
            "chat": chat or self.group, "from": {"id": user_id, "first_name": "Гість"}, "text": command,
        }})

    def vote(self, user_id, choice, message_id=61, username=None):
        self.bot.handle({"callback_query": {
            "id": "callback",
            "data": choice,
            "from": {
                "id": user_id, "first_name": "Ім'я <&>", "is_bot": False,
                "username": username,
            },
            "message": {"message_id": message_id, "chat": self.group},
        }})

    def test_draw_assigns_every_participant_once(self):
        for size in (2, 3, 10, 30):
            users = list(range(size))
            for _ in range(20):
                pairs = dict(draw(users))
                self.assertEqual(set(pairs), set(users))
                self.assertEqual(set(pairs.values()), set(users))
                self.assertTrue(all(giver != receiver for giver, receiver in pairs.items()))

    def test_group_commands_require_an_admin_and_ignore_other_bots(self):
        self.command("/santa_start@OtherBot")
        self.api.call.assert_not_called()
        self.command("/santa_start", user_id=9)
        self.assertIsNone(self.bot.round(self.group["id"]))
        self.command("/santa_start@TestSantaBot")
        self.command("/santa_finish", user_id=9)
        self.assertEqual(self.bot.round(self.group["id"])["status"], "open")

    def private_start(self, user_id, payload):
        self.command(f"/start {payload}", user_id=user_id, chat={"id": user_id, "type": "private"})

    def pending_payload(self, user_id):
        self.blocked.add(user_id)
        self.vote(user_id, "yes")
        method, = self.api.call.call_args.args
        self.assertEqual(method, "answerCallbackQuery")
        url = self.api.call.call_args.kwargs["url"]
        self.assertRegex(url, r"^https://t\.me/TestSantaBot\?start=vote_[A-Za-z0-9_-]+$")
        return url.split("=", 1)[1]

    def test_first_yes_opens_private_chat_and_start_confirms_vote(self):
        self.command("/santa_start")
        payload = self.pending_payload(2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 0)
        self.assertFalse(self.poll_edits)
        self.private_start(4, payload)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 0)
        self.blocked.remove(2)
        self.private_start(2, payload)
        self.assertEqual(tuple(self.db.execute("SELECT user_id, participating FROM votes").fetchone()), (2, 1))
        self.assertTrue(any(
            call.args == ("sendMessage",) and call.kwargs["chat_id"] == 2
            and "Ви берете участь" in call.kwargs["text"]
            for call in self.api.call.call_args_list
        ))
        self.assertIn("Учасники: 1\n• Гість", self.poll_edits[-1]["text"])
        self.vote(2, "no")
        self.private_start(2, payload)
        self.vote(3, "yes")
        self.command("/santa_finish")
        self.assertEqual(self.bot.round(self.group["id"])["status"], "open")
        self.assertFalse(self.deliveries)

    def test_existing_poll_shows_confirmed_names_and_preserves_buttons_until_closed(self):
        self.command("/santa_start")
        original = self.api.call.call_args.kwargs
        self.assertIn("Учасники: 0", original["text"])
        self.vote(2, "yes")
        self.vote(3, "yes")
        self.vote(2, "no")
        self.assertIn("Учасники: 1\n• Ім'я <&>", self.poll_edits[-1]["text"])
        self.assertEqual(self.poll_edits[-1]["message_id"], 61)
        self.assertEqual(self.poll_edits[-1]["reply_markup"], original["reply_markup"])
        self.vote(4, "yes")
        self.command("/santa_finish")
        self.assertIn("Учасники: 2", self.poll_edits[-1]["text"])
        self.assertIn("завершено", self.poll_edits[-1]["text"])
        self.assertEqual(self.poll_edits[-1]["reply_markup"], {"inline_keyboard": []})

    def test_large_roster_keeps_the_total_within_telegram_message_length(self):
        text = poll_text(["🎅" * 128] * 100, voting_open=True)
        self.assertIn("Учасники: 100", text)
        self.assertIn("Ще учасників", text)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)

    def test_declining_or_closing_the_round_invalidates_pending_vote(self):
        self.command("/santa_start")
        declined = self.pending_payload(2)
        self.assertEqual(self.pending_payload(2), declined)
        self.vote(2, "no")
        closed = self.pending_payload(3)
        self.vote(4, "yes")
        self.vote(5, "yes")
        self.command("/santa_finish")
        self.command("/santa_start")
        self.blocked.clear()
        self.private_start(2, declined)
        self.private_start(3, closed)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM pending_votes").fetchone()[0], 0)
        self.assertEqual({chat for chat, _ in self.deliveries}, {4, 5})

    def test_finish_resumes_the_same_draw_after_restart(self):
        self.command("/santa_start")
        self.vote(2, "yes")
        self.vote(3, "yes", username="another_user")
        self.vote(4, "no")
        self.blocked.add(3)
        with self.assertLogs("secret-santa", level="WARNING"):
            self.command("/santa_finish")
        self.assertEqual([chat for chat, _ in self.deliveries], [2])
        self.assertIn('<a href="tg://user?id=3">@another_user</a>', self.deliveries[0][1])
        self.assertIn("Друзі &amp; &lt;сім’я&gt;", self.deliveries[0][1])
        self.assertEqual(self.bot.round(self.group["id"])["status"], "sending")

        self.db.close()
        self.db = open_database(self.path)
        self.bot = SecretSanta(self.api, self.db, "TestSantaBot")
        self.blocked.clear()
        self.vote(2, "no")
        self.command("/santa_start")
        self.command("/santa_finish")
        self.command("/santa_finish")
        self.assertEqual([chat for chat, _ in self.deliveries], [2, 3])
        self.assertIn("tg://user?id=2", self.deliveries[1][1])
        self.assertIn("Ім&#x27;я &lt;&amp;&gt;", self.deliveries[1][1])
        self.assertEqual(self.bot.round(self.group["id"])["status"], "done")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 0)
        self.command("/santa_start")
        self.vote(2, "yes", message_id=61)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM votes").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
