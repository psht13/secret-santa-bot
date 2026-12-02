"""Ukrainian Secret Santa bot using the Telegram Bot API and SQLite."""

import html
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


LOG = logging.getLogger("secret-santa")
COMMANDS = [
    {"command": "santa_start", "description": "Відкрити голосування"},
    {"command": "santa_finish", "description": "Закрити голосування й розіслати результати"},
]
GROUP_TYPES = {"group", "supergroup"}
VOTING_KEYBOARD = {"inline_keyboard": [[
    {"text": "🎁 Беру участь", "callback_data": "yes"},
    {"text": "Не беру участі", "callback_data": "no"},
]]}
OPEN_POLL_TEXT = (
    "🎄 Граємо в «Таємного Санту»? Оберіть, чи берете участь. "
    "Якщо Telegram відкриє приватний чат із ботом, натисніть «Розпочати», "
    "щоб підтвердити участь. Голос можна змінити до закриття."
)


class TelegramError(Exception):
    def __init__(self, method, code, parameters=None, description=""):
        super().__init__(f"{method}: {code}")
        self.code = code
        self.parameters = parameters or {}
        self.description = description


class Telegram:
    def __init__(self, token):
        self.url = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **data):
        request = Request(
            self.url + method,
            data=json.dumps(data).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=data.get("timeout", 0) + 8) as response:
                body = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    body = json.load(error)
                except (ValueError, OSError):
                    raise TelegramError(method, error.code) from None
        except (URLError, OSError, ValueError):
            raise TelegramError(method, "network") from None

        if not body.get("ok"):
            raise TelegramError(method, body.get("error_code"), body.get("parameters"), body.get("description", ""))
        return body["result"]


def open_database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA secure_delete = ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS rounds (
            chat_id INTEGER PRIMARY KEY,
            message_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'sending', 'done'))
        );
        CREATE TABLE IF NOT EXISTS votes (
            chat_id INTEGER NOT NULL REFERENCES rounds(chat_id) ON UPDATE CASCADE,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            username TEXT,
            participating INTEGER NOT NULL,
            recipient_id INTEGER,
            delivered INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS polling (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            next_offset INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_votes (
            chat_id INTEGER NOT NULL REFERENCES rounds(chat_id) ON UPDATE CASCADE,
            user_id INTEGER NOT NULL,
            token TEXT NOT NULL UNIQUE,
            PRIMARY KEY (chat_id, user_id)
        );
    """)
    return db


def draw(user_ids):
    """Sample a random permutation conditional on no one drawing themselves."""
    if len(user_ids) < 2:
        raise ValueError("A draw needs at least two participants")
    recipients = list(user_ids)
    rng = random.SystemRandom()
    while True:
        rng.shuffle(recipients)
        if all(giver != recipient for giver, recipient in zip(user_ids, recipients)):
            return zip(user_ids, recipients)


def mention(person):
    label = f'@{person["username"]}' if person["username"] else person["name"]
    return f'<a href="tg://user?id={person["user_id"]}">{html.escape(label)}</a>'


def poll_text(names, voting_open):
    heading = OPEN_POLL_TEXT if voting_open else "🎄 Голосування «Таємного Санти» завершено."
    lines = [f"{heading}\n\n🎁 Учасники: {len(names)}"]
    # Reserve room for the overflow notice and count emoji as UTF-16 pairs.
    remaining = 4096 - len(lines[0].encode("utf-16-le")) // 2 - 40
    for index, name in enumerate(names):
        line = "• " + " ".join(name.split())
        remaining -= 1 + len(line.encode("utf-16-le")) // 2
        if remaining < 0:
            lines.append(f"… Ще учасників: {len(names) - index}")
            break
        lines.append(line)
    return "\n".join(lines)


class SecretSanta:
    def __init__(self, api, db, username):
        self.api = api
        self.db = db
        self.username = username
        self.private_url = f"https://t.me/{username}?start="

    def send(self, chat_id, text, **options):
        return self.api.call("sendMessage", chat_id=chat_id, text=text, **options)

    def round(self, chat_id):
        return self.db.execute("SELECT * FROM rounds WHERE chat_id = ?", (chat_id,)).fetchone()

    def handle(self, update):
        if callback := update.get("callback_query"):
            self.vote(callback)
            return

        message = update.get("message", {})
        chat = message.get("chat", {})
        chat_id = chat.get("id")
        if new_id := message.get("migrate_to_chat_id"):
            with self.db:
                self.db.execute("UPDATE rounds SET chat_id = ? WHERE chat_id = ?", (new_id, chat_id))
            return

        text = message.get("text", "")
        if not text.startswith("/"):
            return
        parts = text.split(maxsplit=1)
        command, _, target = parts[0].lower().partition("@")
        if target and target != self.username.lower():
            return

        if chat.get("type") == "private" and command == "/start":
            payload = parts[1].strip() if len(parts) == 2 else ""
            self.private_start(message["from"], payload)
            return

        if command not in {"/santa_start", "/santa_finish"}:
            return
        if chat.get("type") not in GROUP_TYPES:
            self.send(chat_id, "Ця команда працює в групі.")
            return

        if message.get("sender_chat", {}).get("id") != chat_id:
            admins = self.api.call("getChatAdministrators", chat_id=chat_id)
            if not any(admin["user"]["id"] == message["from"]["id"] for admin in admins):
                self.send(chat_id, "Цю команду може виконати лише адміністратор групи.")
                return

        if command == "/santa_start":
            self.start(chat)
        else:
            self.finish(chat_id)

    def start(self, chat):
        chat_id = chat["id"]
        current = self.round(chat_id)
        if current and current["status"] == "open":
            self.refresh_poll(chat_id)
            self.send(chat_id, "Голосування вже відкрите.")
            return
        if current and current["status"] == "sending":
            self.send(chat_id, "Спершу завершіть розсилку командою /santa_finish.")
            return

        poll = self.send(chat_id, poll_text([], voting_open=True), reply_markup=VOTING_KEYBOARD)
        with self.db:
            self.db.execute(
                """INSERT INTO rounds VALUES (?, ?, ?, 'open')
                ON CONFLICT(chat_id) DO UPDATE SET message_id = excluded.message_id,
                title = excluded.title, status = 'open'""",
                (chat_id, poll["message_id"], chat["title"]),
            )

    def edit_poll(self, chat_id, current):
        names = [
            row["name"] for row in self.db.execute(
                "SELECT name FROM votes WHERE chat_id = ? AND participating = 1 ORDER BY name, user_id",
                (chat_id,),
            )
        ]
        voting_open = current["status"] == "open"
        try:
            return self.api.call(
                "editMessageText", chat_id=chat_id, message_id=current["message_id"],
                text=poll_text(names, voting_open),
                reply_markup=VOTING_KEYBOARD if voting_open else {"inline_keyboard": []},
                link_preview_options={"is_disabled": True},
            )
        except TelegramError as error:
            if error.code == 400 and "message is not modified" in error.description:
                return None
            raise

    def refresh_poll(self, chat_id):
        try:
            self.edit_poll(chat_id, self.round(chat_id))
        except TelegramError as error:
            LOG.warning("%s", error)

    def vote(self, callback):
        message = callback.get("message", {})
        user = callback["from"]
        choice = callback.get("data")
        chat_id = message.get("chat", {}).get("id")
        current = self.round(chat_id)
        if choice not in {"yes", "no"} or user["is_bot"]:
            return
        if not current or current["status"] != "open" or current["message_id"] != message.get("message_id"):
            self.answer(callback, "Це голосування вже закрите.")
            return

        participating = choice == "yes"
        previous = self.db.execute(
            "SELECT participating FROM votes WHERE chat_id = ? AND user_id = ?",
            (chat_id, user["id"]),
        ).fetchone()
        was_participating = bool(previous and previous["participating"])
        if participating and not was_participating:
            try:
                self.send(user["id"], self.confirmation(current["title"]))
            except TelegramError as error:
                if error.code not in (400, 403):
                    LOG.warning("%s", error)
                    self.answer(callback, "Не вдалося підтвердити голос. Спробуйте ще раз.")
                    return
                self.prompt_to_join(callback, chat_id, user["id"])
                return

        self.record_vote(chat_id, user, participating)
        answer = "Ви берете участь 🎁" if participating else "Ви не берете участі."
        try:
            self.answer(callback, answer)
        finally:
            if participating != was_participating:
                self.refresh_poll(chat_id)

    def prompt_to_join(self, callback, chat_id, user_id):
        with self.db:
            self.db.execute(
                "INSERT INTO pending_votes VALUES (?, ?, ?) ON CONFLICT(chat_id, user_id) DO NOTHING",
                (chat_id, user_id, secrets.token_urlsafe(18)),
            )
            token = self.db.execute(
                "SELECT token FROM pending_votes WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            ).fetchone()["token"]
        self.answer(callback, url=f"{self.private_url}vote_{token}")

    def private_start(self, user, payload):
        if not payload.startswith("vote_"):
            self.send(
                user["id"],
                "🎅 Це бот «Таємний Санта». Голосувати можна в групі. "
                "Після жеребкування я повідомлю, кому ви даруватимете подарунок.",
            )
            return

        pending = self.db.execute(
            """SELECT pending_votes.chat_id, rounds.title FROM pending_votes
            JOIN rounds USING (chat_id)
            WHERE token = ? AND user_id = ? AND rounds.status = 'open'""",
            (payload.removeprefix("vote_"), user["id"]),
        ).fetchone()
        if not pending:
            self.send(user["id"], "Це посилання вже не діє. Якщо голосування ще відкрите, "
                      "натисніть «Беру участь» у групі.")
            return

        chat_id = pending["chat_id"]
        self.record_vote(chat_id, user, True)
        try:
            self.send(user["id"], self.confirmation(pending["title"]))
        finally:
            self.refresh_poll(chat_id)

    @staticmethod
    def confirmation(title):
        return f"🎁 Ви берете участь у грі в групі «{title}»."

    def record_vote(self, chat_id, user, participating):
        name = " ".join(filter(None, (user["first_name"], user.get("last_name"))))
        with self.db:
            self.db.execute(
                """INSERT INTO votes (chat_id, user_id, name, username, participating)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id, user_id)
                DO UPDATE SET name = excluded.name, username = excluded.username,
                participating = excluded.participating""",
                (chat_id, user["id"], name, user.get("username"), int(participating)),
            )
            self.db.execute(
                "DELETE FROM pending_votes WHERE chat_id = ? AND user_id = ?",
                (chat_id, user["id"]),
            )

    def answer(self, callback, text=None, **options):
        if text:
            options["text"] = text
        self.api.call("answerCallbackQuery", callback_query_id=callback["id"], **options)

    def finish(self, chat_id):
        current = self.round(chat_id)
        if not current:
            self.send(chat_id, "Спочатку відкрийте голосування командою /santa_start.")
            return
        if current["status"] == "done":
            self.send(chat_id, "Голосування завершено. Результати вже надіслано.")
            return

        if current["status"] == "open":
            users = self.db.execute(
                "SELECT user_id FROM votes WHERE chat_id = ? AND participating = 1", (chat_id,),
            ).fetchall()
            if len(users) < 2:
                self.send(chat_id, "Для жеребкування потрібно щонайменше двоє учасників. "
                          "Голосування ще відкрите.")
                return

            with self.db:
                self.db.executemany(
                    "UPDATE votes SET recipient_id = ? WHERE chat_id = ? AND user_id = ?",
                    ((recipient, chat_id, giver) for giver, recipient in draw([row[0] for row in users])),
                )
                self.db.execute("UPDATE rounds SET status = 'sending' WHERE chat_id = ?", (chat_id,))
                self.db.execute("DELETE FROM pending_votes WHERE chat_id = ?", (chat_id,))
            try:
                self.edit_poll(chat_id, self.round(chat_id))
            except TelegramError as error:
                LOG.warning("%s", error)
                try:
                    self.api.call(
                        "editMessageReplyMarkup", chat_id=chat_id, message_id=current["message_id"],
                        reply_markup={"inline_keyboard": []},
                    )
                except TelegramError as markup_error:
                    LOG.warning("%s", markup_error)

        self.deliver(chat_id, current["title"])

    def deliver(self, chat_id, title):
        pending = self.db.execute(
            """SELECT giver.user_id AS giver_id, recipient.user_id, recipient.name, recipient.username
            FROM votes AS giver JOIN votes AS recipient
            ON recipient.chat_id = giver.chat_id AND recipient.user_id = giver.recipient_id
            WHERE giver.chat_id = ? AND giver.delivered = 0""",
            (chat_id,),
        ).fetchall()

        for row in pending:
            giver_id = row["giver_id"]
            try:
                self.send(
                    giver_id,
                    f"🎅 Таємний Санта в групі «{html.escape(title)}»\n\n"
                    f"Ваш подарунок отримає {mention(row)}. Збережіть це в таємниці! 🎁",
                    parse_mode="HTML", protect_content=True,
                )
            except TelegramError as error:
                LOG.warning("%s", error)
                if error.code not in (400, 403):
                    break
                continue

            with self.db:
                self.db.execute(
                    "UPDATE votes SET delivered = 1 WHERE chat_id = ? AND user_id = ?",
                    (chat_id, giver_id),
                )

        remaining = self.db.execute(
            """SELECT COUNT(*) FROM votes
            WHERE chat_id = ? AND recipient_id IS NOT NULL AND delivered = 0""",
            (chat_id,),
        ).fetchone()[0]
        if remaining:
            self.send(
                chat_id,
                f"Голосування закрите. Ще не вдалося надіслати повідомлень: {remaining}. "
                "Якщо ви чекаєте на результат, відкрийте чат із ботом і надішліть /start. "
                "Адміністратор може повторити розсилку командою /santa_finish.",
                reply_markup={"inline_keyboard": [[
                    {"text": "Відкрити приватний чат", "url": f"{self.private_url}santa"},
                ]]},
            )
            return

        with self.db:
            self.db.execute("DELETE FROM votes WHERE chat_id = ?", (chat_id,))
            self.db.execute("UPDATE rounds SET status = 'done' WHERE chat_id = ?", (chat_id,))
        self.send(chat_id, "🎁 Голосування завершено. Кожен учасник отримав свій результат у приватному чаті.")


def run(api, db):
    bot = SecretSanta(api, db, api.call("getMe")["username"])
    if api.call("getWebhookInfo")["url"]:
        LOG.error("Telegram webhook is configured. Long polling requires it to be removed.")
        return 1
    api.call("setMyCommands", scope={"type": "all_chat_administrators"}, commands=COMMANDS)
    api.call(
        "setMyCommands", scope={"type": "all_private_chats"},
        commands=[{"command": "start", "description": "Підключити приватний чат"}],
    )
    poll_started = False
    LOG.info("Telegram polling started")
    while True:
        # Telegram may reset update IDs after a week without new updates.
        row = db.execute(
            "SELECT next_offset FROM polling WHERE id = 1 AND updated_at > ?",
            (int(time.time()) - 86400,),
        ).fetchone()
        try:
            updates = api.call(
                "getUpdates", offset=row[0] if row else 0, timeout=25,
                allowed_updates=["message", "callback_query"],
            )
        except TelegramError as error:
            LOG.warning("%s", error)
            time.sleep(error.parameters.get("retry_after", 5))
            continue

        if not poll_started:
            LOG.info("Telegram returned a successful update response")
            poll_started = True
        for update in updates:
            try:
                bot.handle(update)
            except TelegramError as error:
                LOG.warning("%s", error)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO polling VALUES (1, ?, ?)",
                    (update["update_id"] + 1, int(time.time())),
                )


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    token_path = Path(os.environ.get("SANTA_TOKEN_FILE", "~/.config/secret-santa-bot/token")).expanduser()
    data = Path(os.environ.get("SANTA_DATA_DIR", "~/.local/state/secret-santa-bot")).expanduser()
    try:
        token = token_path.read_text().strip()
    except OSError:
        LOG.error("The Telegram token file is missing or unreadable")
        return 1
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        LOG.error("Invalid Telegram token format")
        return 1
    data.mkdir(parents=True, exist_ok=True)
    with closing(open_database(data / "state.sqlite3")) as db:
        try:
            return run(Telegram(token), db)
        except TelegramError as error:
            LOG.error("%s", error)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
