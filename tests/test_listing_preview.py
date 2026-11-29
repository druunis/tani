import json
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from curated_lisbon.app import Marketplace
from curated_lisbon.store import SCHEMA, Store
from curated_lisbon.telegram import Telegram

CAPTION = "Хочу продать юбку Marni. Размер 38, почти новая. 120 евро. Estrela."
SUGGESTION = {
    "title": "Юбка миди Marni",
    "title_ru": "Юбка миди Marni",
    "title_en": "Floral Midi Skirt",
    "description": "Почти новая юбка с цветочным принтом.",
    "description_ru": "Почти новая юбка с цветочным принтом.",
    "description_en": "Nearly new skirt with a floral pattern.",
    "brand": "Marni", "size": "38", "condition": "Почти новая", "category": "Skirt",
    "price": "120 EUR", "zone": "Estrela",
}


class ListingPreviewTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "existing.sqlite3"
        with sqlite3.connect(path) as connection:
            connection.executescript(SCHEMA)
            connection.execute("INSERT INTO users (id,lang,accepted,zone,username) VALUES (1,'ru',1,'Lisboa','seller')")
            connection.execute("INSERT INTO users (id,lang,accepted,zone,username) VALUES (2,'en',1,'Lisboa','buyer')")
        self.store = Store(path)
        self.market = Telegram("fake")
        self.market.call = Mock()
        image = BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (1800, 900), "navy").save(image, "JPEG", exif=exif)
        self.market.download = Mock(return_value=image.getvalue())
        self.app = Marketplace(self.store, self.market, Mock(), {3})
        self.seller = {"id": 1, "username": "seller"}
        self.app.market_update(self.seller, {"text": "/sell"}, "")

    def post(self, caption):
        self.app.market_update(self.seller, {
            "message_id": 10, "photo": [{"file_id": "seller-photo"}], "caption": caption,
        }, "")

    def test_multimodal_draft_review_and_translated_catalog(self):
        body = json.dumps({"choices": [{"message": {"content": json.dumps(SUGGESTION)}}]}).encode()
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), patch(
            "curated_lisbon.dialogue.urlopen", return_value=BytesIO(body)
        ) as openai:
            self.post(CAPTION)
        request = json.loads(openai.call_args.args[0].data)
        content = request["messages"][-1]["content"]
        self.assertIn(CAPTION, content[0]["text"])
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        preview = self.market.call.call_args
        self.assertEqual(preview.args[0], "sendPhoto")
        with Image.open(BytesIO(preview.kwargs["photo_bytes"])) as photo:
            self.assertEqual(photo.size, (800, 1600))
        self.assertIn("Marni · 38", preview.kwargs["caption"])
        self.assertIn("€120.00 · Estrela", preview.kwargs["caption"])
        self.assertIn([{"text": "На модерацию", "callback_data": "submit:1"}],
                      preview.kwargs["reply_markup"]["inline_keyboard"])
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM listings").fetchone()
            self.assertEqual((row["status"], row["price"], row["category"]), ("draft", 12000, "Skirt"))
            self.assertEqual(db.execute("SELECT file FROM photos").fetchone()[0], "seller-photo")
        self.app.market_update(self.seller, {}, "submit:1")
        self.app.admin_update({"id": 3}, {}, "approve:1:1")
        self.app.market_update({"id": 2, "username": "buyer"}, {"text": "/catalog"}, "")
        self.assertIn("Floral Midi Skirt", self.market.call.call_args.kwargs["caption"])
        self.app.market_update({"id": 2, "username": "buyer"}, {}, "item:1")
        self.assertIn(SUGGESTION["description_en"], self.market.call.call_args.kwargs["caption"])

    def test_invalid_price_and_unknown_zone_on_photo_only(self):
        result = dict(SUGGESTION, price="500 EUR", zone="Unknown")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), patch(
            "curated_lisbon.dialogue.interpret", return_value=result
        ):
            self.post("")
        with self.store.connect() as db:
            row = db.execute("SELECT price, zone, status FROM listings").fetchone()
            self.assertEqual(tuple(row), (None, "Lisboa", "draft"))
        self.assertNotIn("submit:1", str(self.market.call.call_args))
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            self.app.market_update(self.seller, {"text": "120 евро"}, "")
        self.assertIn("submit:1", str(self.market.call.call_args))


if __name__ == "__main__":
    unittest.main()
