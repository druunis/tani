import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from .store import Store
from .telegram import Telegram, TelegramError

ZONES = ("Estrela", "Alvalade", "Alcântara", "Campo de Ourique", "Lisboa", "Cascais",
         "Oeiras", "Sintra", "Amadora", "Loures", "Odivelas", "Almada", "Seixal")
STATUSES = {
    "draft": ("Draft", "Черновик"), "changes": ("Changes requested", "Требуются правки"),
    "pending": ("Under review", "На модерации"), "published": ("Approved", "Одобрено"),
    "rejected": ("Rejected", "Отклонено"),
}


class Marketplace:
    def __init__(self, store, market, admin, staff):
        self.store = store
        self.market = market
        self.admin = admin
        self.staff = staff

    @staticmethod
    def card(row):
        price = row["price"]
        amount = f"€{price // 100}.{price % 100:02d}" if price is not None else "—"
        return f'#{row["id"]} · {row["title"] or "—"}\n{amount} · {row["zone"]}\n\n{row["description"] or "—"}'

    def market_update(self, actor, message, action):
        user_id = actor["id"]
        text = message.get("text", "")
        with self.store.connect() as db:
            db.execute("""INSERT INTO users(id, username) VALUES (?, ?)
                          ON CONFLICT(id) DO UPDATE SET username=excluded.username
                          WHERE users.username IS NOT excluded.username""", (user_id, actor.get("username")))
            user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

            def local(en, ru):
                return ru if user["lang"] == "ru" else en

            def send(en, ru, buttons=()):
                db.commit()
                self.market.send(user_id, local(en, ru), buttons)

            if action in ("lang:en", "lang:ru"):
                db.execute("UPDATE users SET lang=? WHERE id=?", (action[-2:], user_id))
                user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
                action = ""
            if text == "/language" or not user["lang"]:
                db.commit()
                return self.market.send(user_id, "Choose your language · Выберите язык",
                                        [("English", "lang:en"), ("Русский", "lang:ru")])
            if action == "accept":
                db.execute("UPDATE users SET accepted=1 WHERE id=?", (user_id,))
                user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
                action = ""
            if not user["accepted"]:
                return send("Sell only legal goods you are entitled to sell. Describe defects. "
                            "Arrange payment and pickup with the seller. A curator reviews every listing.",
                            "Продавайте только разрешённые товары, которыми вправе распоряжаться. "
                            "Указывайте дефекты. Оплату и встречу согласовывайте с продавцом. "
                            "Объявления проверяет куратор.", [(local("Accept", "Принять"), "accept")])
            if action.startswith("zone:"):
                index = action.split(":", 1)[1]
                if index.isdecimal() and int(index) < len(ZONES):
                    db.execute("UPDATE users SET zone=? WHERE id=?", (ZONES[int(index)], user_id))
                    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
                action = ""
            if text == "/location" or not user["zone"]:
                return send("Choose your approximate area.", "Выберите примерный район.",
                            [(zone, f"zone:{i}") for i, zone in enumerate(ZONES)])
            if text.startswith("/start "):
                payload = text.split(maxsplit=1)[1]
                if re.fullmatch(r"item_[0-9]{1,18}", payload):
                    action = "item:" + payload[5:]
            if action in ("sell", "mine") or text in ("/sell", "/listings"):
                if action == "sell" or text == "/sell":
                    db.execute("INSERT OR IGNORE INTO listings(seller, zone) VALUES (?, ?)",
                               (user_id, user["zone"]))
                    listing = db.execute("SELECT id FROM listings WHERE seller=? AND status='draft'",
                                         (user_id,)).fetchone()
                    action = f'edit:{listing["id"]}'
                else:
                    rows = db.execute("SELECT * FROM listings WHERE seller=? ORDER BY id DESC",
                                      (user_id,)).fetchall()
                    buttons = []
                    for row in rows:
                        status = local(*STATUSES[row["status"]])
                        target = {"draft": "edit", "changes": "edit", "rejected": "revise"}.get(
                            row["status"], "own")
                        buttons.append((f'#{row["id"]} {row["title"] or ""} · {status}'[:60],
                                        f'{target}:{row["id"]}'))
                    for start in range(0, max(len(buttons), 1), 20):
                        send("My listings", "Мои объявления", buttons[start:start + 20])
                    return
            if action == "browse" or text == "/catalog":
                rows = db.execute("""SELECT * FROM listings WHERE status='published' AND expires>?
                                     ORDER BY id DESC LIMIT 20""", (self.store.now(),)).fetchall()
                return send("New arrivals" if rows else "No published items yet.",
                            "Новые объявления" if rows else "Пока нет опубликованных объявлений.",
                            [((r["title"] or "")[:60], f'item:{r["id"]}') for r in rows])
            match = re.fullmatch(r"(item|own|edit|revise|submit|clear):([0-9]{1,18})", action)
            if match:
                verb, listing_id = match.groups()
                row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
                if row is None or (verb != "item" and row["seller"] != user_id):
                    return send("Listing unavailable.", "Объявление недоступно.")
                if verb == "item":
                    db.commit()
                    if row["status"] != "published" or row["expires"] <= self.store.now():
                        return send("Listing unavailable.", "Объявление недоступно.")
                    self.show_photos(db, listing_id, user_id, self.market)
                    username = db.execute("SELECT username FROM users WHERE id=?", (row["seller"],)).fetchone()[0]
                    contact = f"\n\nhttps://t.me/{username}" if username else ""
                    return self.market.send(user_id, self.card(row) + contact)
                if verb == "own":
                    db.commit()
                    return self.market.send(user_id, self.card(row) + "\n\n" + local(*STATUSES[row["status"]]))
                if verb == "revise" and row["status"] == "rejected":
                    db.execute("UPDATE listings SET status='changes' WHERE id=? AND status='rejected'", (listing_id,))
                    row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
                    verb = "edit"
                if row["status"] not in ("draft", "changes"):
                    return send("This listing is no longer editable.", "Это объявление уже нельзя редактировать.")
                if verb == "edit":
                    db.execute("UPDATE users SET editing=? WHERE id=?", (listing_id, user_id))
                if verb == "clear":
                    db.execute("DELETE FROM photos WHERE listing=?", (listing_id,))
                count = db.execute("SELECT COUNT(*) FROM photos WHERE listing=?", (listing_id,)).fetchone()[0]
                if verb == "submit":
                    if not all((count, row["title"], row["description"], row["price"], user["username"])):
                        return send("Add a title, description, price, photo and a public Telegram username.",
                                    "Добавьте название, описание, цену, фото и публичное имя Telegram.")
                    db.execute("UPDATE listings SET status='pending', reason=NULL, submission=submission+1 WHERE id=?", (listing_id,))
                    db.execute("UPDATE users SET editing=NULL WHERE id=? AND editing=?", (user_id, listing_id))
                    return send("Sent for curator review.", "Отправлено на модерацию.")
                db.commit()
                if verb != "clear":
                    self.show_photos(db, listing_id, user_id, self.market)
                return self.preview(user_id, local, row, count)
            if text.startswith("/") or not user["editing"]:
                if user["editing"] and text in ("/start", "/cancel"):
                    db.execute("UPDATE users SET editing=NULL WHERE id=?", (user_id,))
                return send("Find something beautiful.", "Найдите что-нибудь красивое.", [
                    (local("New arrivals", "Новые объявления"), "browse"),
                    (local("Sell an item", "Продать вещь"), "sell"),
                    (local("My listings", "Мои объявления"), "mine"),
                ])
            row = db.execute("SELECT * FROM listings WHERE id=? AND seller=? AND status IN ('draft','changes')",
                             (user["editing"], user_id)).fetchone()
            if row is None:
                return send("Open a draft with /sell.", "Откройте черновик через /sell.")
            listing_id = row["id"]
            if message.get("photo"):
                db.execute("""INSERT OR IGNORE INTO photos(listing, message, file)
                              SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM photos WHERE listing=?) < 10""",
                           (listing_id, message["message_id"], message["photo"][-1]["file_id"], listing_id))
                if message.get("media_group_id"):
                    return
            elif text:
                parts = text.split("\n", 2)
                if len(parts) != 3 or not parts[0].strip() or not parts[2].strip() or len(text) > 3000:
                    return send("Send three lines: title, price in EUR, then description with condition and defects.",
                                "Отправьте три строки: название, цена в EUR, затем описание с состоянием и дефектами.")
                amount = parts[1].strip().replace(",", ".")
                if not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,2})?", amount):
                    return send("Use a price such as 120 or 120.50.", "Введите цену, например 120 или 120,50.")
                euros, _, cents = amount.partition(".")
                price = int(euros) * 100 + int(cents.ljust(2, "0"))
                if not price:
                    return send("Price must be greater than zero.", "Цена должна быть больше нуля.")
                db.execute("UPDATE listings SET title=?, description=?, price=? WHERE id=?",
                           (parts[0].strip(), parts[2].strip(), price, listing_id))
            count = db.execute("SELECT COUNT(*) FROM photos WHERE listing=?", (listing_id,)).fetchone()[0]
            row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
            db.commit()
            self.preview(user_id, local, row, count)

    def preview(self, user_id, local, row, count):
        listing_id = row["id"]
        reason = f'\n{row["reason"]}' if row["reason"] else ""
        hint = local("Send title, EUR price and description on separate lines. Add up to 10 photos. "
                     "Reopen the draft to preview an album.",
                     "Отправьте название, цену в EUR и описание отдельными строками. Добавьте до 10 фото. "
                     "Чтобы увидеть альбом, снова откройте черновик.")
        self.market.send(user_id, f"{self.card(row)}{reason}\n\n{count}/10\n{hint}", [
            (local("Submit for review", "На модерацию"), f"submit:{listing_id}"),
            (local("Clear photos", "Удалить фото"), f"clear:{listing_id}"),
        ])

    def show_photos(self, db, listing, chat, bot):
        for photo in db.execute("SELECT file FROM photos WHERE listing=? ORDER BY message", (listing,)):
            if bot is self.market:
                bot.call("sendPhoto", chat_id=chat, photo=photo["file"])
            else:
                bot.call("sendPhoto", chat_id=chat, photo_bytes=self.market.download(photo["file"]))

    def admin_update(self, actor, message, action):
        user_id = actor["id"]
        if user_id not in self.staff:
            return self.admin.send(user_id, "Access restricted.")
        text = message.get("text", "")
        with self.store.connect() as db:
            if text in ("/start", "/queue") or action == "queue":
                rows = db.execute("SELECT id, title, submission FROM listings WHERE status='pending' ORDER BY id LIMIT 25")
                return self.admin.send(user_id, "Moderation queue", [
                    (f'#{r["id"]} {r["title"]}'[:60], f'review:{r["id"]}:{r["submission"]}') for r in rows
                ])
            match = re.fullmatch(r"(review|approve|photos):([0-9]{1,18}):([0-9]{1,18})", action)
            if match:
                verb, listing, submission = match.groups()
                row = db.execute("SELECT * FROM listings WHERE id=? AND status='pending' AND submission=?", (listing, submission)).fetchone()
                if row is None:
                    return self.admin.send(user_id, "This listing has already been reviewed.")
                if verb == "approve":
                    outcome = self.store.review(db, listing, user_id, "published", None, submission)
                    db.commit()
                    return self.admin.send(user_id, "Published." if outcome else "Already reviewed.")
                if verb == "photos":
                    return self.show_photos(db, listing, user_id, self.admin)
                return self.admin.send(user_id, self.card(row) +
                    f'\n\nSeller ID {row["seller"]}\n/reject {listing} {submission} reason\n/changes {listing} {submission} reason', [
                        ("View seller photos", f"photos:{listing}:{submission}"), ("Approve", f"approve:{listing}:{submission}"),
                        ("Back to queue", "queue"),
                    ])
            match = re.fullmatch(r"/(reject|changes) ([0-9]{1,18}) ([0-9]{1,18}) (.{1,500})", text.strip(), re.DOTALL)
            if match:
                verb, listing, submission, reason = match.groups()
                decision = "rejected" if verb == "reject" else "changes"
                outcome = self.store.review(db, listing, user_id, decision, reason.strip(), submission)
                db.commit()
                return self.admin.send(user_id, "Decision saved." if outcome else "Already reviewed or unavailable.")
            return self.admin.send(user_id, "Use /queue to review listings.")

    def handle(self, name, update):
        callback = update.get("callback_query")
        if callback:
            message = callback.get("message", {})
            actor = callback["from"]
            action = callback.get("data", "")
            try:
                getattr(self, name).call("answerCallbackQuery", callback_query_id=callback["id"])
            except TelegramError as error:
                if error.code != 400:
                    raise
            message = {"chat": message.get("chat", {})}
        else:
            message = update.get("message", {})
            actor = message.get("from")
            action = ""
        if actor and message.get("chat", {}).get("type") == "private":
            handler = self.market_update if name == "market" else self.admin_update
            handler(actor, message, action)

    def deliver(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT n.*, u.lang FROM notifications n JOIN users u ON u.id=n.recipient
                                 WHERE sent=0 ORDER BY n.id LIMIT 10""").fetchall()
        for row in rows:
            status = STATUSES[row["decision"]][row["lang"] == "ru"]
            reason = f'\n{row["reason"]}' if row["reason"] else ""
            try:
                self.market.send(row["recipient"], f'#{row["listing"]} · {status}{reason}')
            except TelegramError as error:
                if error.code not in (400, 403):
                    raise
                logging.warning("Could not deliver notification %s: %s", row["id"], error)
            with self.store.connect() as db:
                db.execute("UPDATE notifications SET sent=1 WHERE id=?", (row["id"],))

    def poll(self, name):
        bot = getattr(self, name)
        while True:
            try:
                if name == "market":
                    self.deliver()
                with self.store.connect() as db:
                    row = db.execute("SELECT next_update FROM offsets WHERE bot=?", (name,)).fetchone()
                updates = bot.call("getUpdates", offset=row[0] if row else 0, timeout=15,
                                   allowed_updates=["message", "callback_query"])
                for update in updates:
                    try:
                        self.handle(name, update)
                    except TelegramError as error:
                        if error.code not in (400, 403):
                            raise
                        logging.warning("%s update %s: %s", name, update["update_id"], error)
                    with self.store.connect() as db:
                        db.execute("""INSERT INTO offsets VALUES (?, ?)
                                      ON CONFLICT(bot) DO UPDATE SET next_update=excluded.next_update""",
                                   (name, update["update_id"] + 1))
            except TelegramError as error:
                logging.warning("%s polling: %s", name, error)
                time.sleep(error.retry_after or 3)
            except Exception as error:
                logging.warning("%s polling failed (%s)", name, type(error).__name__)
                time.sleep(3)


def main():
    logging.basicConfig(level=logging.INFO)
    market_token = os.environ.get("MARKET_BOT_TOKEN")
    admin_token = os.environ.get("ADMIN_BOT_TOKEN")
    staff = os.environ.get("CURATOR_IDS", "")
    if not market_token or not admin_token or market_token == admin_token or not staff:
        raise SystemExit("Set distinct MARKET_BOT_TOKEN and ADMIN_BOT_TOKEN values and CURATOR_IDS.")
    try:
        ids = {int(value.strip()) for value in staff.split(",")}
    except ValueError:
        raise SystemExit("CURATOR_IDS must contain comma-separated numeric Telegram user IDs.") from None
    if not all(user_id > 0 for user_id in ids):
        raise SystemExit("CURATOR_IDS must contain positive Telegram user IDs.")
    app = Marketplace(Store(os.environ.get("DATABASE_PATH", "marketplace.sqlite3")),
                      Telegram(market_token), Telegram(admin_token), ids)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for bot in ("market", "admin"):
            pool.submit(app.poll, bot)


if __name__ == "__main__":
    main()
