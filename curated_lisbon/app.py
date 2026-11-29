import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from secrets import token_hex
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from PIL import Image

from .dialogue import ATTRIBUTES, FIELDS, LIMITS, TRANSLATIONS, extract, price_cents
from .images import edit_photo, prepare_photo, product_photo
from .store import Store
from .telegram import Telegram, TelegramError
from .transcription import MAX_VOICE_BYTES, transcribe_voice

ZONES = ("Estrela", "Alvalade", "Alcântara", "Campo de Ourique", "Lisboa", "Cascais",
         "Oeiras", "Sintra", "Amadora", "Loures", "Odivelas", "Almada", "Seixal", "Príncipe Real")
STATUSES = {
    "draft": ("Draft", "Черновик"), "changes": ("Changes requested", "Требуются правки"),
    "pending": ("Under review", "На модерации"), "published": ("Approved", "Одобрено"),
    "rejected": ("Rejected", "Отклонено"),
}
MARKET_MENU = (
    ("browse", "🛍 Catalog", "🛍 Каталог"),
    ("sell", "➕ Sell an item", "➕ Продать вещь"),
    ("mine", "📋 My listings", "📋 Мои объявления"),
    ("saved", "♡ Favourites", "♡ Избранное"),
)
CATALOG_PAGE_SIZE = 4


class Marketplace:
    def __init__(self, store, market, admin, staff):
        self.store = store
        self.market = market
        self.admin = admin
        self.staff = staff

    @staticmethod
    def card(row, lang=None):
        price = row["price"]
        amount = f"€{price // 100}.{price % 100:02d}" if price is not None else "—"
        title = (row[f"title_{lang}"] if lang in ("ru", "en") else None) or row["title"]
        description = (row[f"description_{lang}"] if lang in ("ru", "en") else None) or row["description"]
        attributes = " · ".join(row[name] for name in ("brand", "size", "condition", "material") if row[name])
        heading = "\n".join(part for part in (f'#{row["id"]} · {title or "—"}',
                                                attributes, f'{amount} · {row["zone"]}') if part)
        return f"{heading}\n\n{description or '—'}"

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
            if not action:
                action = next((target for target, en, ru in MARKET_MENU if text in (en, ru)), "")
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
            page = re.fullmatch(r"browse:([0-9]{1,19})", action)
            if action == "browse" or text == "/catalog" or page:
                db.commit()
                return self.catalog(db, user_id, local, user["lang"], page[1] if page else None)
            if action == "saved" or text == "/favourites":
                rows = db.execute("""SELECT l.id, l.title FROM favourites f JOIN listings l ON l.id=f.listing
                                     WHERE f.buyer=? AND l.status='published' AND l.expires>?
                                     ORDER BY l.id DESC""", (user_id, self.store.now())).fetchall()
                for i in range(0, max(len(rows), 1), 20):
                    send("Favourites" if rows else "No active favourites.",
                         "Избранное" if rows else "Нет активных объявлений в избранном.",
                         [(row["title"][:60], f'item:{row["id"]}') for row in rows[i:i + 20]])
                return
            buyer_action = re.fullmatch(
                r"(item|album|editedalbum|contact|today|location|similar|reserve|release|save|unsave|report):([0-9]{1,19})", action
            )
            if buyer_action:
                verb, listing_id = buyer_action.groups()
                return self.buyer_update(db, user, local, verb, listing_id)
            confirm = re.fullmatch(r"(apply|discard):([a-f0-9]{16})", action)
            if confirm:
                verb, token = confirm.groups()
                value = "preview_file" if verb == "apply" else "processed"
                saved = db.execute(f"""UPDATE photos SET processed={value}, preview_token=NULL, preview_file=NULL
                                       WHERE preview_token=? AND listing IN (
                                           SELECT id FROM listings WHERE seller=? AND status IN ('draft','changes')
                                       ) RETURNING listing""", (token, user_id)).fetchone()
                if not saved:
                    return send("This preview is no longer available.", "Этот предпросмотр уже недоступен.")
                feedback = ("Edit applied.", "Правка применена.") if verb == "apply" else (
                    "Preview discarded.", "Предпросмотр отменён.")
                return send(*feedback, [(local("Back to photos", "К фотографиям"), f'photos:{saved["listing"]}')])
            photo_action = re.fullmatch(r"(cover|replace|original|photoedit|light|crop|rotate):([0-9]{1,19}):([0-9]{1,19})", action)
            if photo_action:
                verb, listing, photo_message = photo_action.groups()
                selected = db.execute("""SELECT p.file, p.processed FROM photos p JOIN listings l ON l.id=p.listing
                                         WHERE p.listing=? AND p.message=? AND l.seller=?
                                         AND l.status IN ('draft','changes')""",
                                      (listing, photo_message, user_id)).fetchone()
                if not selected:
                    return send("Photo is no longer editable.", "Фото уже недоступно для изменения.")
                if verb == "photoedit":
                    return send("Choose an adjustment. You’ll see a preview before saving.",
                                "Выберите правку. Перед сохранением появится предпросмотр.", [
                                    (local("Brighten", "Осветлить"), f"light:{listing}:{photo_message}"),
                                    (local("Crop to 4:5", "Обрезать до 4:5"), f"crop:{listing}:{photo_message}"),
                                    (local("Rotate right", "Повернуть вправо"), f"rotate:{listing}:{photo_message}"),
                                    (local("Back to photos", "К фотографиям"), f"photos:{listing}"),
                                ])
                if verb in ("light", "crop", "rotate"):
                    db.commit()
                    return self.preview_photo_edit(db, user_id, local, listing, photo_message, verb, selected)
                if verb == "replace":
                    db.execute("""UPDATE users SET edit_field=CASE WHEN editing=? THEN edit_field END,
                                  editing=?, replace_photo=? WHERE id=?""",
                               (listing, listing, photo_message, user_id))
                    return send("Send a new photo to replace this one.",
                                "Отправьте новое фото взамен этого.",
                                [(local("Back to photos", "К фотографиям"), f"photos:{listing}")])
                if verb == "cover":
                    db.execute("UPDATE photos SET cover=(message=?) WHERE listing=?", (photo_message, listing))
                    return send("Cover updated.", "Обложка обновлена.",
                                [(local("Back to draft", "К черновику"), f"edit:{listing}")])
                db.execute("UPDATE photos SET processed=NULL, preview_token=NULL, preview_file=NULL WHERE listing=? AND message=?", (listing, photo_message))
                return send("The original will be used for this photo.", "Для этого фото будет использован оригинал.",
                            [(local("Back to photos", "К фотографиям"), f"photos:{listing}")])
            match = re.fullmatch(r"(own|edit|revise|submit|clear|photos|title|price|description):([0-9]{1,19})", action)
            if match:
                verb, listing_id = match.groups()
                row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
                if row is None or row["seller"] != user_id:
                    return send("Listing unavailable.", "Объявление недоступно.")
                if verb == "own":
                    db.commit()
                    reserved = row["status"] == "published" and row["expires"] and db.execute(
                        "SELECT 1 FROM reservations WHERE listing=? AND expires>?",
                        (listing_id, self.store.now()),
                    ).fetchone() and row["expires"] > self.store.now()
                    status = local("Reserved", "Забронировано") if reserved else local(*STATUSES[row["status"]])
                    return self.market.send(user_id, self.card(row) + "\n\n" + status)
                if verb == "revise" and row["status"] == "rejected":
                    db.execute("UPDATE listings SET status='changes' WHERE id=? AND status='rejected'", (listing_id,))
                    row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
                    verb = "edit"
                if row["status"] not in ("draft", "changes"):
                    return send("This listing is no longer editable.", "Это объявление уже нельзя редактировать.")
                field = user["edit_field"] if user["editing"] == row["id"] else None
                if verb == "edit" or verb in FIELDS:
                    field = verb if verb in FIELDS else field
                    db.execute("UPDATE users SET editing=?, edit_field=?, replace_photo=NULL WHERE id=?",
                               (listing_id, field, user_id))
                if verb == "clear":
                    db.execute("DELETE FROM photos WHERE listing=?", (listing_id,))
                count = db.execute("SELECT COUNT(*) FROM photos WHERE listing=?", (listing_id,)).fetchone()[0]
                if verb == "submit":
                    if field or not all((count, row["title"], row["description"], row["price"], user["username"])):
                        db.execute("UPDATE users SET editing=?, edit_field=?, replace_photo=NULL WHERE id=?",
                                   (listing_id, field, user_id))
                        db.commit()
                        return self.draft_view(user_id, local, row, count, user["username"], field)
                    db.execute("UPDATE listings SET status='pending', reason=NULL, submission=submission+1 WHERE id=?", (listing_id,))
                    db.execute("UPDATE photos SET preview_token=NULL, preview_file=NULL WHERE listing=?", (listing_id,))
                    db.execute("UPDATE users SET editing=NULL, edit_field=NULL, replace_photo=NULL WHERE id=? AND editing=?", (user_id, listing_id))
                    return send("Sent for curator review.", "Отправлено на модерацию.")
                if verb in ("photos", "clear"):
                    db.execute("UPDATE users SET replace_photo=NULL WHERE id=? AND editing=?", (user_id, listing_id))
                db.commit()
                if verb == "photos":
                    return self.manage_photos(db, user_id, local, listing_id)
                cover = db.execute("SELECT file, processed FROM photos WHERE listing=? ORDER BY cover DESC, message LIMIT 1",
                                   (listing_id,)).fetchone()
                return self.draft_view(user_id, local, row, count, user["username"], field,
                                       cover=(cover["processed"] or cover["file"]) if cover else None)
            voice = message.get("voice")
            if voice and not user["editing"]:
                return send("Open a listing draft first, then send your voice note.",
                            "Сначала откройте черновик, затем отправьте голосовое сообщение.",
                            [(local("Sell an item", "Продать вещь"), "sell")])
            if text.startswith("/") or not user["editing"]:
                if user["editing"] and text in ("/start", "/cancel"):
                    db.execute("UPDATE users SET editing=NULL, edit_field=NULL, replace_photo=NULL WHERE id=?", (user_id,))
                labels = [local(en, ru) for _, en, ru in MARKET_MENU]
                db.commit()
                return self.market.send(user_id, local("What would you like to do?", "Что хотите сделать?"),
                                        keyboard=[labels[:1], labels[1:]])
            row = db.execute("SELECT * FROM listings WHERE id=? AND seller=? AND status IN ('draft','changes')",
                             (user["editing"], user_id)).fetchone()
            if row is None:
                return send("Open a draft with /sell.", "Откройте черновик через /sell.")
            listing_id = row["id"]
            field = user["edit_field"]
            expected = field or next((name for name in FIELDS if not row[name]), None)
            notice = ""
            photo_id = None
            photo = None
            if voice:
                key = os.environ.get("OPENAI_API_KEY")
                if not key:
                    return send("Voice transcription is unavailable. You can type your listing details.",
                                "Распознавание голоса недоступно. Напишите данные объявления текстом.")
                if voice.get("file_size", 0) > MAX_VOICE_BYTES:
                    return send("This voice note is too large. Send a shorter recording.",
                                "Голосовое сообщение слишком большое. Отправьте более короткую запись.")
                db.commit()
                try:
                    audio = self.market.download(voice["file_id"], max_bytes=MAX_VOICE_BYTES)
                    text = transcribe_voice(key, audio) if audio else ""
                except (OSError, ValueError, KeyError, TelegramError) as error:
                    logging.warning("Listing voice transcription failed (%s)", type(error).__name__)
                    text = ""
                if not text:
                    return send("I couldn't transcribe that voice note. Try again or type the details.",
                                "Не удалось распознать голосовое сообщение. Попробуйте ещё раз или напишите текстом.")
                notice = local("Voice note transcribed.", "Голосовое сообщение распознано.")
            if message.get("photo"):
                upload = message["photo"][-1]["file_id"]
                message_id = message["message_id"]
                replacement = user["replace_photo"]
                if replacement:
                    inserted = db.execute("""UPDATE OR IGNORE photos SET message=?, file=?, processed=NULL,
                                             preview_token=NULL, preview_file=NULL,
                                             cover=(message=(SELECT message FROM photos WHERE listing=?
                                                            ORDER BY cover DESC, message LIMIT 1))
                                             WHERE listing=? AND message=? AND NOT EXISTS (
                                                 SELECT 1 FROM photos WHERE listing=? AND message=?
                                             )""", (message_id, upload, listing_id, listing_id, replacement,
                                                     listing_id, message_id)).rowcount
                    db.execute("UPDATE users SET replace_photo=NULL WHERE id=?", (user_id,))
                else:
                    inserted = db.execute("""INSERT OR IGNORE INTO photos(listing, message, file)
                                          SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM photos WHERE listing=?) < 10""",
                                          (listing_id, message_id, upload, listing_id)).rowcount
                if inserted:
                    db.commit()
                    self.process_upload(db, user_id, local, listing_id, message_id, upload)
                count = db.execute("SELECT COUNT(*) FROM photos WHERE listing=?", (listing_id,)).fetchone()[0]
                notice = (local(f"Photo saved · {count}/10", f"Фото сохранено · {count}/10") if inserted
                          else local(f"Photos · {count}/10", f"Фото · {count}/10"))
                text = message.get("caption", "")
                if inserted and (count == 1 or text):
                    photo_id = message["photo"][-1]["file_id"]
            text = text.strip()
            if text or (photo_id and os.environ.get("OPENAI_API_KEY")):
                if len(text) > 3500:
                    return send("Please shorten your message to 3,500 characters.",
                                "Сократите сообщение до 3500 символов.")
                if text and not photo_id and not row["category"] and os.environ.get("OPENAI_API_KEY"):
                    cover = db.execute("SELECT file, processed FROM photos WHERE listing=? ORDER BY cover DESC, message LIMIT 1",
                                       (listing_id,)).fetchone()
                    photo_id = cover["file"] if cover else None
                db.commit()
                if photo_id and os.environ.get("OPENAI_API_KEY"):
                    try:
                        photo = prepare_photo(self.market.download(photo_id))
                    except (OSError, ValueError, Image.DecompressionBombError, TelegramError):
                        logging.warning("Unable to prepare listing photo for recognition")
                changes = extract(text, expected, row, user["lang"], photo)
                updates = {}
                for name, limit in (LIMITS | ATTRIBUTES).items():
                    if name in ("condition", "material") and not text:
                        continue
                    value = changes.get(name)
                    if isinstance(value, str) and value.strip():
                        if len(value.strip()) <= limit:
                            updates[name] = value.strip()
                        elif name in FIELDS:
                            field = name
                            notice = local(f"Please use up to {limit} characters.",
                                           f"Введите не больше {limit} символов.")
                if text and "price" in changes:
                    price = price_cents(changes["price"])
                    if price:
                        updates["price"] = price
                    else:
                        field = "price"
                        notice = local("Enter a positive price in euros, for example €200 or 200.50.",
                                       "Введите положительную цену, например 200 евро или 200,50.")
                if field in updates:
                    field = None
                zone = changes.get("zone")
                if isinstance(zone, str):
                    for known_zone in ZONES:
                        if (known_zone.casefold() == zone.strip().casefold()
                                and re.search(rf"(?<!\w){re.escape(known_zone)}(?!\w)", text, re.IGNORECASE)):
                            updates["zone"] = known_zone
                            break
                for name, limit in TRANSLATIONS.items():
                    if name.rsplit("_", 1)[0] in updates:
                        value = changes.get(name)
                        updates[name] = value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else None
                if updates:
                    assignments = ", ".join(f"{name}=?" for name in updates)
                    db.execute(f"UPDATE listings SET {assignments} WHERE id=?", (*updates.values(), listing_id))
                db.execute("UPDATE users SET edit_field=? WHERE id=?", (field, user_id))
                reply = changes.get("reply")
                if isinstance(reply, str) and (not notice or voice):
                    notice = "\n".join(part for part in (notice, reply.strip()[:350]) if part)
                if not notice and not updates:
                    notice = local("Tell me what you want to add or change, or choose a field below.",
                                   "Напишите, что хотите добавить или изменить, или выберите поле ниже.")
            count = db.execute("SELECT COUNT(*) FROM photos WHERE listing=?", (listing_id,)).fetchone()[0]
            row = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
            db.commit()
            cover = db.execute("SELECT file, processed FROM photos WHERE listing=? ORDER BY cover DESC, message LIMIT 1",
                               (listing_id,)).fetchone()
            self.draft_view(user_id, local, row, count, user["username"], field, notice,
                            cover=(cover["processed"] or cover["file"]) if cover else None,
                            prepared=photo if cover and not cover["processed"] and cover["file"] == photo_id else None)

    def draft_view(self, user_id, local, row, count, username, field=None, notice="", cover=None, prepared=None):
        listing_id = row["id"]
        missing = next((name for name in FIELDS if not row[name]), None)
        prompts = {
            "title": local("What are you selling? You can also include the price and description.",
                           "Что продаёте? Можно сразу указать цену и описание."),
            "price": local("How much does it cost in euros?", "Сколько стоит вещь в евро?"),
            "description": local("Describe the condition and any defects.",
                                 "Опишите состояние вещи и заметные дефекты."),
        }
        buttons = []
        messages = [notice, row["reason"] or ""]
        if not missing:
            messages.append(self.card(row))
        if field or missing:
            messages.append(prompts[field or missing])
            if not field and missing == "title" and os.environ.get("OPENAI_API_KEY"):
                messages.append(local("You can also send a voice note.", "Можно отправить голосовое сообщение."))
        elif not count:
            messages.append(local("Add at least one photo. You can send up to 10.",
                                  "Добавьте хотя бы одно фото. Можно отправить до десяти."))
        elif not username:
            messages.append(local("Set a public username in Telegram Settings, then open the draft again.",
                                  "Задайте публичное имя в настройках Telegram и снова откройте черновик."))
        else:
            buttons.append((local("Submit for review", "На модерацию"), f"submit:{listing_id}"))
        for name, label in zip(FIELDS, (local("Edit title", "Изменить название"),
                                       local("Edit price", "Изменить цену"),
                                       local("Edit description", "Изменить описание"))):
            if row[name]:
                buttons.append((label, f"{name}:{listing_id}"))
        if count:
            buttons.extend([
                (local(f"Manage photos · {count}/10", f"Управлять фото · {count}/10"), f"photos:{listing_id}"),
                (local("Remove all photos", "Удалить все фото"), f"clear:{listing_id}"),
            ])
        text = "\n\n".join(message for message in messages if message)
        if cover and not field and not missing and username:
            markup = [{"text": label, "callback_data": action} for label, action in buttons]
            if len(text.encode("utf-16-le")) // 2 <= 1024:
                return self.send_buyer_card(user_id, text, markup, cover, prepared=prepared)
            self.send_buyer_card(user_id, self.card(row).split("\n\n", 1)[0], [], cover, prepared=prepared)
        self.market.send(user_id, text, buttons)

    def buyer_update(self, db, user, local, verb, listing):
        buyer = user["id"]
        now = self.store.now()
        row = db.execute("""SELECT l.*, u.username AS seller_username
                            FROM listings l JOIN users u ON u.id=l.seller
                            WHERE l.id=? AND l.status='published' AND l.expires>?""", (listing, now)).fetchone()

        def send(en, ru, buttons=()):
            db.commit()
            return self.market.send(buyer, local(en, ru), buttons)

        if not row:
            return send("Listing unavailable.", "Объявление недоступно.", [(local("Catalog", "Каталог"), "browse")])
        back = [(local("Back to item", "К объявлению"), f"item:{listing}")]
        owner = buyer == row["seller"]
        if verb == "reserve":
            if owner:
                return send("You cannot reserve your own listing.", "Своё объявление нельзя забронировать.", back)
            expires = min(row["expires"], (datetime.fromisoformat(now) + timedelta(hours=48)).isoformat())
            result = db.execute("""INSERT INTO reservations (listing, buyer, expires)
                                   SELECT id, ?, ? FROM listings WHERE id=? AND status='published' AND expires>?
                                   ON CONFLICT(listing) DO UPDATE SET buyer=excluded.buyer, expires=excluded.expires
                                   WHERE reservations.expires<=?""", (buyer, expires, listing, now, now))
            return send("Reserved for you." if result.rowcount else "This item already has an active reservation.",
                        "Вещь забронирована за вами." if result.rowcount else "У вещи уже есть активная бронь.", back)
        if verb == "release":
            result = db.execute("DELETE FROM reservations WHERE listing=? AND buyer=? AND expires>?",
                                (listing, buyer, now))
            return send("Reservation cancelled." if result.rowcount else "You have no active reservation.",
                        "Бронь отменена." if result.rowcount else "У вас нет активной брони.", back)
        if verb == "save":
            db.execute("INSERT OR IGNORE INTO favourites VALUES (?, ?)", (buyer, listing))
            return send("Added to favourites.", "Добавлено в избранное.", back)
        if verb == "unsave":
            db.execute("DELETE FROM favourites WHERE buyer=? AND listing=?", (buyer, listing))
            return send("Removed from favourites.", "Удалено из избранного.", back)
        if verb == "report":
            if owner:
                return send("You cannot report your own listing.", "Нельзя пожаловаться на своё объявление.", back)
            result = db.execute("INSERT OR IGNORE INTO reports VALUES (?, ?, ?)", (listing, buyer, now))
            return send("Report added to the moderation queue." if result.rowcount else "You already reported this item.",
                        "Жалоба добавлена в очередь модерации." if result.rowcount else "Вы уже отправили жалобу.", back)
        db.commit()
        reservation = db.execute("SELECT buyer, expires FROM reservations WHERE listing=? AND expires>?",
                                 (listing, now)).fetchone()
        username = row["seller_username"]
        if verb in ("contact", "today"):
            if not username:
                return send("Seller contact is unavailable.", "Контакт продавца недоступен.", back)
            if verb == "today" and reservation and reservation["buyer"] != buyer:
                return send("This item is currently reserved.", "Вещь сейчас забронирована.", back)
            url = f"https://t.me/{username}"
            if verb == "today":
                title = row[f'title_{user["lang"]}'] or row["title"]
                url += "?" + urlencode({"text": local(f"Hi! Is {title} available for pickup today?",
                                                        f"Здравствуйте! Можно сегодня забрать «{title}»?")})
            return self.send_buyer_card(buyer, local("Open the seller’s Telegram chat.", "Откройте чат с продавцом."),
                                        [{"text": local("Open chat", "Открыть чат"), "url": url}], None)
        if verb == "location":
            query = urlencode({"api": 1, "query": f'{row["zone"]}, Portugal'})
            return self.send_buyer_card(buyer, local(f'Approximate area · {row["zone"]}',
                                                    f'Примерный район · {row["zone"]}'),
                                        [{"text": local("Open map", "Карта"),
                                          "url": "https://www.google.com/maps/search/?" + query}], None)
        if verb == "similar":
            rows = db.execute("""SELECT id, title FROM listings WHERE id!=? AND status='published' AND expires>?
                                 AND (category=? COLLATE NOCASE OR brand=? COLLATE NOCASE OR zone=?)
                                 ORDER BY (category IS ? COLLATE NOCASE AND category IS NOT NULL) DESC,
                                          (brand IS ? COLLATE NOCASE AND brand IS NOT NULL) DESC,
                                          abs(price - ?), id DESC LIMIT 5""",
                              (listing, now, row["category"], row["brand"], row["zone"],
                               row["category"], row["brand"], row["price"])).fetchall()
            return send("Similar items" if rows else "No similar active listings.",
                        "Похожие вещи" if rows else "Похожих активных объявлений пока нет.",
                        [(item["title"][:60], f'item:{item["id"]}') for item in rows] + back)

        assets = db.execute("""SELECT file, processed FROM photos WHERE listing=?
                               ORDER BY cover DESC, message LIMIT 10""", (listing,)).fetchall()
        photos = [asset["file"] if verb == "album" else asset["processed"] or asset["file"] for asset in assets]
        if verb in ("album", "editedalbum"):
            if len(photos) > 1:
                return self.market.call("sendMediaGroup", chat_id=buyer, media=[
                    {"type": "photo", "media": photo} for photo in photos
                ])
            return self.send_buyer_card(buyer, local("Listing photo", "Фото объявления") if photos else
                                        local("No photos available.", "Нет доступных фото."), [], photos[0] if photos else None)

        saved = db.execute("SELECT 1 FROM favourites WHERE buyer=? AND listing=?", (buyer, listing)).fetchone()
        buttons = []

        def button(en, ru, action):
            buttons.append({"text": local(en, ru), "callback_data": f"{action}:{listing}"})

        if username:
            button("Contact seller", "Связаться с продавцом", "contact")
        availability = local("Available", "Доступно")
        if reservation:
            zone = ZoneInfo("Europe/Lisbon")
            end = datetime.fromisoformat(reservation["expires"]).astimezone(zone).strftime("%d %b %H:%M")
            if reservation["buyer"] == buyer:
                availability = local(f"Reserved for you until {end} (Lisbon)", f"Ваша бронь до {end} (Лиссабон)")
                button("Cancel reservation", "Отменить бронь", "release")
            else:
                availability = local("Reserved", "Забронировано")
        elif not owner:
            button("Reserve for up to 48 hours", "Забронировать до 48 часов", "reserve")
        if username and not owner and (not reservation or reservation["buyer"] == buyer):
            button("Available today?", "Можно забрать сегодня?", "today")
        if saved:
            button("Remove from favourites", "Убрать из избранного", "unsave")
        else:
            button("Add to favourites", "В избранное", "save")
        button("Show location", "Показать район", "location")
        if len(photos) > 1:
            button("View gallery", "Галерея", "editedalbum")
        if photos:
            button("View original photos", "Исходные фото", "album")
        button("Find similar items", "Похожие вещи", "similar")
        if not owner:
            button("Report listing", "Пожаловаться", "report")
        buttons.append({"text": local("Catalog", "Каталог"), "callback_data": "browse"})
        details = self.card(row, user["lang"])
        if row["category"]:
            details = f'{row["category"]}\n{details}'
        details += "\n\n" + availability + " · " + local("Curator approved", "Одобрено куратором")
        if row["published"]:
            date = datetime.fromisoformat(row["published"]).astimezone(ZoneInfo("Europe/Lisbon")).date()
            details += f" · {date.isoformat()}"
        if photos and len(details.encode("utf-16-le")) // 2 > 1024:
            self.send_buyer_card(buyer, details.split("\n\n", 1)[0], [], photos[0])
            photos = []
        return self.send_buyer_card(buyer, details, buttons, photos[0] if photos else None)

    def catalog(self, db, user_id, local, lang, before):
        rows = db.execute("""
            SELECT listings.*,
                (SELECT COALESCE(processed, file) FROM photos WHERE listing = listings.id
                 ORDER BY cover DESC, message LIMIT 1) AS cover
            FROM listings
            WHERE status = 'published' AND expires > ? AND (? IS NULL OR id < ?)
            ORDER BY id DESC LIMIT ?
        """, (self.store.now(), before, before, CATALOG_PAGE_SIZE + 1)).fetchall()
        if not rows:
            return self.market.send(user_id, local(
                "No more listings." if before else "No published items yet.",
                "Больше объявлений нет." if before else "Пока нет опубликованных объявлений.",
            ))
        for index, row in enumerate(rows[:CATALOG_PAGE_SIZE]):
            buttons = [{"text": local("View item", "Открыть объявление"),
                        "callback_data": f'item:{row["id"]}'}]
            if index == CATALOG_PAGE_SIZE - 1 and len(rows) > CATALOG_PAGE_SIZE:
                buttons.append({"text": local("Show more", "Показать ещё"),
                                "callback_data": f'browse:{row["id"]}'})
            translated = row["title_ru" if lang == "ru" else "title_en"]
            title = " ".join((translated or row["title"] or local("Untitled item", "Без названия")).split())[:150]
            price = row["price"]
            amount = f"€{price // 100}.{price % 100:02d}" if price is not None else "—"
            self.send_buyer_card(user_id, f'{title}\n{amount} · {row["zone"]}', buttons, row["cover"])

    def send_buyer_card(self, user_id, text, buttons, photo, *, prepared=None):
        fields = {"chat_id": user_id}
        if buttons:
            fields["reply_markup"] = {"inline_keyboard": [[button] for button in buttons]}
        if photo:
            try:
                if prepared:
                    return self.market.call("sendPhoto", photo_bytes=prepared, caption=text, **fields)
                return self.market.call("sendPhoto", photo=photo, caption=text, **fields)
            except TelegramError as error:
                if error.code != 400:
                    raise
                logging.warning("Unable to show listing cover; sending text card")
        return self.market.call("sendMessage", text=text, **fields)

    def process_upload(self, db, user_id, local, listing, message, original):
        try:
            processed = product_photo(self.market.download(original))
            if not processed:
                return
            preview = self.market.call("sendPhoto", chat_id=user_id, photo_bytes=processed,
                                       caption=local("Processed preview", "Фото после обработки"))
        except (OSError, ValueError, Image.DecompressionBombError, TelegramError):
            logging.warning("Unable to process listing photo")
            return
        if isinstance(preview, dict) and preview.get("photo"):
            db.execute("UPDATE photos SET processed=? WHERE listing=? AND message=?",
                       (preview["photo"][-1]["file_id"], listing, message))
            db.commit()

    def preview_photo_edit(self, db, user, local, listing, message, operation, asset):
        token = token_hex(8)
        try:
            data = self.market.download(asset["processed"] or asset["file"])
            image = edit_photo(data, operation)
            result = self.market.call(
                "sendPhoto", chat_id=user, photo_bytes=image,
                caption=local("Preview · Apply to use this version.", "Предпросмотр · Нажмите «Применить», чтобы сохранить."),
                reply_markup={"inline_keyboard": [[
                    {"text": local("Apply", "Применить"), "callback_data": f"apply:{token}"},
                    {"text": local("Discard", "Отменить"), "callback_data": f"discard:{token}"},
                ]]},
            )
            db.execute("UPDATE photos SET preview_token=?, preview_file=? WHERE listing=? AND message=?",
                       (token, result["photo"][-1]["file_id"], listing, message))
            db.commit()
        except (OSError, ValueError, Image.DecompressionBombError, TelegramError, KeyError, IndexError, TypeError):
            logging.warning("Unable to preview listing photo edit")
            return self.market.send(user, local("Could not preview the edit. The photo is unchanged.",
                                                "Не удалось показать правку. Фото не изменилось."),
                                    [(local("Back to photos", "К фотографиям"), f"photos:{listing}")])

    def manage_photos(self, db, user_id, local, listing):
        assets = db.execute("SELECT * FROM photos WHERE listing=? ORDER BY cover DESC, message", (listing,)).fetchall()
        for index, asset in enumerate(assets):
            ref = f'{listing}:{asset["message"]}'
            buttons = [
                {"text": local("Edit photo", "Редактировать фото"), "callback_data": f"photoedit:{ref}"},
                {"text": local("Replace photo", "Заменить фото"), "callback_data": f"replace:{ref}"},
            ]
            if index:
                buttons.append({"text": local("Set as cover", "Сделать обложкой"), "callback_data": f"cover:{ref}"})
            if asset["processed"]:
                buttons.append({"text": local("Use original", "Использовать оригинал"),
                                "callback_data": f"original:{ref}"})
            caption = local("Cover", "Обложка") if not index else local(f"Photo {index + 1}", f"Фото {index + 1}")
            self.send_buyer_card(user_id, caption, buttons, asset["processed"] or asset["file"])
        return self.market.send(user_id, local("Back to your draft", "Возврат к черновику"),
                                [(local("Back to draft", "К черновику"), f"edit:{listing}")])

    def show_photos(self, db, listing, chat, bot, *, edited=False):
        for photo in db.execute("SELECT file, processed FROM photos WHERE listing=? ORDER BY cover DESC, message", (listing,)):
            file_id = (photo["processed"] or photo["file"]) if edited else photo["file"]
            if bot is self.market:
                bot.call("sendPhoto", chat_id=chat, photo=file_id)
            else:
                bot.call("sendPhoto", chat_id=chat, photo_bytes=self.market.download(file_id))

    def admin_update(self, actor, message, action):
        user_id = actor["id"]
        if user_id not in self.staff:
            return self.admin.send(user_id, "Access restricted.")
        text = message.get("text", "").strip()
        queue_button = [("Back to dashboard", "queue")]
        with self.store.connect() as db:
            if action == "reports":
                rows = db.execute("""SELECT l.id, l.title, COUNT(*) AS reports
                                     FROM reports r JOIN listings l ON l.id=r.listing
                                     WHERE l.status='published' AND l.expires>?
                                     GROUP BY l.id ORDER BY MAX(r.created) DESC LIMIT 20""",
                                  (self.store.now(),)).fetchall()
                lines = [f'#{row["id"]} · {row["title"][:100]} · {row["reports"]}' for row in rows]
                return self.admin.send(user_id, "\n".join(["Reported active listings", *lines])
                                       if lines else "No reported active listings.", queue_button)
            page = re.fullmatch(r"next:([0-9]{1,19})", action)
            if text in ("/start", "/queue", "/cancel") or action == "queue" or page:
                db.execute("DELETE FROM curator_input WHERE curator=?", (user_id,))
                db.commit()
                if not page:
                    counts = dict(db.execute("SELECT status, COUNT(*) FROM listings GROUP BY status"))
                    self.admin.send(user_id, "Moderation dashboard\n\n"
                                    f'Pending · {counts.get("pending", 0)}\n'
                                    f'Approved · {counts.get("published", 0)}\n'
                                    f'Rejected · {counts.get("rejected", 0)}',
                                    [("Refresh dashboard", "queue"), ("Reported listings", "reports")])
                return self.next_review(db, user_id, page[1] if page else "0")

            match = re.fullmatch(r"(review|approve|photos|processed|edit|changes|reject|title|description|price|zone|brand|size|condition|category|material):([0-9]{1,19}):([0-9]{1,19})", action)
            if match:
                verb, listing, submission = match.groups()
                row = db.execute("""SELECT * FROM listings
                                   WHERE id=? AND status='pending' AND submission=?""",
                                 (listing, submission)).fetchone()
                if row is None:
                    return self.admin.send(user_id, "This card is out of date. Open the dashboard.", queue_button)
                card_button = [("Back to listing", f"review:{listing}:{submission}")]
                if verb in ("approve", "review", "edit"):
                    db.execute("DELETE FROM curator_input WHERE curator=?", (user_id,))
                if verb == "approve":
                    outcome = self.store.review(db, listing, user_id, "published", None, submission)
                    db.commit()
                    return self.admin.send(user_id, "Published." if outcome else "Already reviewed.", queue_button)
                db.commit()
                if verb in ("photos", "processed"):
                    self.show_photos(db, listing, user_id, self.admin, edited=verb == "processed")
                    return self.admin.send(user_id, "Listing gallery" if verb == "processed" else
                                           "Seller-uploaded photos", card_button)
                if verb == "review":
                    return self.review_card(db, user_id, row)
                if verb == "edit":
                    return self.admin.send(user_id, "Choose a field to edit.", [
                        (name.title(), f"{name}:{listing}:{submission}")
                        for name in (*FIELDS, *ATTRIBUTES, "zone")
                    ] + card_button)
                db.execute("""INSERT INTO curator_input VALUES (?, ?, ?, ?)
                              ON CONFLICT(curator) DO UPDATE SET listing=excluded.listing,
                              submission=excluded.submission, action=excluded.action""",
                           (user_id, listing, submission, verb))
                db.commit()
                prompt = {
                    "changes": "What should the seller change? Send a reason in one message.",
                    "reject": "Why are you rejecting this listing? Send a reason in one message.",
                    "price": "Send the new price in euros.",
                    "zone": "Send the new area. Available areas: " + ", ".join(ZONES),
                }
                return self.admin.send(user_id, prompt.get(verb, f"Send the new {verb}."), card_button)

            legacy = re.fullmatch(r"/(reject|changes) ([0-9]{1,18}) ([0-9]{1,18}) (.{1,500})", text, re.DOTALL)
            pending = db.execute("SELECT * FROM curator_input WHERE curator=?", (user_id,)).fetchone()
            if legacy:
                verb, listing, submission, text = legacy.groups()
                text = text.strip()
            elif pending and text and not text.startswith("/"):
                listing, submission, verb = pending["listing"], pending["submission"], pending["action"]
            else:
                return self.admin.send(user_id, "Open the dashboard to review listings.", queue_button)

            if verb in ("reject", "changes"):
                if not 1 <= len(text) <= 500:
                    return self.admin.send(user_id, "Send a reason between 1 and 500 characters.")
                decision = "rejected" if verb == "reject" else "changes"
                updated = self.store.review(db, listing, user_id, decision, text, submission)
            else:
                limit = (LIMITS | ATTRIBUTES).get(verb)
                value = text if limit and len(text) <= limit else None
                if verb == "price":
                    value = price_cents(text)
                if verb == "zone":
                    value = next((zone for zone in ZONES if zone.casefold() == text.casefold()), None)
                if value is None:
                    return self.admin.send(user_id, "Invalid value. Try again or tap Back to listing.",
                                           [("Back to listing", f"review:{listing}:{submission}")])
                # The field name comes from the validated set above, never from message text.
                translations = f", {verb}_en=NULL, {verb}_ru=NULL" if verb in ("title", "description") else ""
                updated = db.execute(f"""UPDATE listings SET {verb}=?, submission=submission+1{translations}
                                        WHERE id=? AND status='pending' AND submission=? RETURNING *""",
                                     (value, listing, submission)).fetchone()
            db.execute("DELETE FROM curator_input WHERE curator=?", (user_id,))
            db.commit()
            if not updated:
                return self.admin.send(user_id, "This card is out of date. Open the dashboard.", queue_button)
            if verb in ("reject", "changes"):
                return self.admin.send(user_id, "Decision saved. The seller will receive your reason.", queue_button)
            return self.review_card(db, user_id, updated)

    def next_review(self, db, curator, after):
        row = db.execute("""SELECT * FROM listings WHERE status='pending' AND id>?
                            ORDER BY id LIMIT 1""", (after,)).fetchone()
        if row:
            return self.review_card(db, curator, row)
        return self.admin.send(curator, "No more pending listings." if after != "0" else "No pending listings.",
                               [("Back to dashboard", "queue")] if after != "0" else [])

    def review_card(self, db, curator, row):
        listing = row["id"]
        version = f'{listing}:{row["submission"]}'
        seller = db.execute("SELECT username FROM users WHERE id=?", (row["seller"],)).fetchone()[0]
        seller_label = f"@{seller}" if seller else f'#{row["seller"]}'
        text = self.card(row) + f"\n\nPending review · Seller {seller_label}"
        buttons = [
            ("✓ Approve", f"approve:{version}"),
            ("✎ Edit listing", f"edit:{version}"),
            ("View originals", f"photos:{version}"),
            ("Request changes", f"changes:{version}"),
            ("Reject", f"reject:{version}"),
        ]
        if db.execute("SELECT 1 FROM photos WHERE listing=? AND processed IS NOT NULL LIMIT 1", (listing,)).fetchone():
            buttons.append(("View processed photos", f"processed:{version}"))
        if db.execute("SELECT 1 FROM listings WHERE status='pending' AND id>? LIMIT 1", (listing,)).fetchone():
            buttons.append(("Next pending listing", f"next:{listing}"))
        buttons.append(("Back to dashboard", "queue"))
        cover = db.execute("SELECT file, processed FROM photos WHERE listing=? ORDER BY cover DESC, message LIMIT 1",
                           (listing,)).fetchone()
        if cover:
            try:
                photo = self.market.download(cover["processed"] or cover["file"])
                if len(text.encode("utf-16-le")) // 2 <= 1024:
                    return self.admin.call("sendPhoto", chat_id=curator, caption=text, photo_bytes=photo,
                                           reply_markup={"inline_keyboard": [
                                               [{"text": label, "callback_data": action}]
                                               for label, action in buttons
                                           ]})
                self.admin.call("sendPhoto", chat_id=curator, photo_bytes=photo)
            except (OSError, TelegramError):
                logging.warning("Unable to display moderation cover")
        return self.admin.send(curator, text, buttons)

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
