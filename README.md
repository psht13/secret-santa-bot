# Таємний Санта

Україномовний Telegram-бот для групових голосувань і таємного жеребкування.

1. Адміністратор групи вводить `/santa_start`. Бот публікує голосування з кнопками «Беру участь» і «Не беру участі».
2. Учасники голосують у групі. Якщо бот ще не може писати учаснику, кнопка «Беру участь» відкриє приватний чат. Натискання «Розпочати» автоматично зарахує голос. Бот оновлює кількість та імена підтверджених учасників у повідомленні з голосуванням. До закриття голос можна змінити.
3. Адміністратор вводить `/santa_finish`. Якщо зголосилося щонайменше двоє людей, кожен отримує в приватному чаті тег людини, якій даруватиме подарунок. Кожен має одного отримувача й нікому не випадає власне ім’я.

Якщо Telegram не доставив частину повідомлень, учасник може знову відкрити чат із ботом і надіслати `/start`. Наступна команда `/santa_finish` повторить лише незавершені відправлення з того самого жеребкування. Після завершення розсилки адміністратор може відкрити нове голосування.

## Публікація в Telegram

1. Відкрийте офіційний [@BotFather](https://t.me/BotFather), надішліть `/newbot`, задайте ім’я (наприклад, «Таємний Санта») та вільний username із закінченням `bot`. Скопіюйте виданий токен.
2. На Mac підключіться до наявного сервера CS/Valheim перевіреним ключем.

   ```sh
   ssh -i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
     -o UserKnownHostsFile="$HOME/Documents/cs16-vanilla/.test-cache/keys/production_known_hosts" \
     deploy@188.245.67.10
   ```

3. У віддаленій сесії виконайте команду й вставте токен у приховане поле.

   ```sh
   install -d -m 700 ~/.config/secret-santa-bot
   python3 -c '
   import getpass, os, re
   from pathlib import Path
   token = getpass.getpass("Токен Telegram: ").strip()
   if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
       raise SystemExit("Перевірте формат токена й повторіть команду.")
   os.umask(0o077)
   path = Path.home() / ".config/secret-santa-bot/token"
   temporary = path.with_suffix(".tmp")
   temporary.write_text(token + "\n")
   temporary.chmod(0o600)
   temporary.replace(path)
   '
   systemctl --user restart secret-santa-bot.service
   journalctl --user -u secret-santa-bot.service -n 20 --no-pager
   ```

   Після підключення в журналі з’явиться `Telegram returned a successful update response`. Бот сам реєструє українські описи команд. Telegram приймає латинські літери в назвах команд.

4. Додайте бота до групи. Залиште ввімкненим режим приватності Telegram. Боту достатньо дозволу надсилати повідомлення в групу. Адміністратор запускає `/santa_start`. Якщо в групі кілька ботів, введіть `/santa_start@YourSantaBot`, підставивши username свого бота.
5. Для перевірки зробіть тестове голосування в окремій групі з двома реальними акаунтами. Попросіть учасника, який ще не користувався ботом, натиснути «Беру участь», а потім «Розпочати» у відкритому приватному чаті. Після `/santa_finish` перевірте, що кожен отримав тег у своєму приватному чаті.

[Документація Telegram про створення ботів](https://core.telegram.org/bots#how-do-i-create-a-bot)

## Запуск і обслуговування

Потрібен Python 3.9+ зі стандартною бібліотекою. Токен читається з файлу `~/.config/secret-santa-bot/token` або зі шляху в `SANTA_TOKEN_FILE`. Стан жеребкування зберігається в SQLite під `~/.local/state/secret-santa-bot`. Шлях можна задати через `SANTA_DATA_DIR`. Для одного токена запускайте один екземпляр бота.

```sh
python3 -m unittest -v
python3 bot.py
```

На наявному хості процес працює як окремий користувацький сервіс systemd із вихідними HTTPS-запитами до Telegram. Код розміщується в `~/.local/share/secret-santa-bot/bot.py`, юніт у `~/.config/systemd/user/secret-santa-bot.service`. Для повторного встановлення виконайте на хості з каталогу проєкту наступні команди.

```sh
install -D -m 644 bot.py ~/.local/share/secret-santa-bot/bot.py
install -D -m 644 deploy/secret-santa-bot.service ~/.config/systemd/user/secret-santa-bot.service
loginctl enable-linger
systemctl --user daemon-reload
systemctl --user enable secret-santa-bot.service
systemctl --user restart secret-santa-bot.service
```
