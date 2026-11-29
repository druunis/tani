import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from curated_lisbon.app import Marketplace
from curated_lisbon.images import edit_photo, product_photo
from curated_lisbon.store import Store


def sample(flat_background=True):
    image = Image.new("RGB", (320, 400), (187, 173, 155))
    draw = ImageDraw.Draw(image)
    draw.rectangle((75, 75, 245, 325), fill=(100, 58, 41))
    draw.line((100, 120, 160, 180), fill=(55, 24, 19), width=7)
    if not flat_background:
        draw.rectangle((0, 0, 100, 50), fill=(48, 89, 161))
    data = BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


class PhotoWorkflowTest(unittest.TestCase):
    def test_processing_preserves_framing_and_visible_mark(self):
        output = product_photo(sample())
        self.assertIsNotNone(output)
        with Image.open(BytesIO(output)) as image:
            self.assertEqual(image.size, (320, 400))
            self.assertEqual(image.getpixel((20, 20)), (240, 240, 240))
            self.assertLess(image.getpixel((130, 150))[0], image.getpixel((150, 280))[0] - 25)
        self.assertIsNone(product_photo(sample(flat_background=False)))

    def test_manual_adjustments_work_on_busy_backgrounds(self):
        source = sample(flat_background=False)
        with Image.open(BytesIO(edit_photo(source, "light"))) as image:
            self.assertEqual(image.size, (320, 400))
            self.assertGreater(image.getpixel((150, 280))[0], 100)
            self.assertLess(image.getpixel((130, 150))[0], image.getpixel((150, 280))[0] - 25)
        with Image.open(BytesIO(edit_photo(source, "rotate"))) as image:
            self.assertEqual(image.size, (400, 320))
        rotated = edit_photo(source, "rotate")
        with Image.open(BytesIO(edit_photo(rotated, "crop"))) as image:
            self.assertEqual(image.size, (256, 320))

    @patch.dict("os.environ", {"OPENAI_API_KEY": ""})
    def test_cover_replacement_curator_and_buyer_views(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "test.db")
        with store.connect() as db:
            db.executemany("INSERT INTO users(id,lang,accepted,zone,username) VALUES(?,'en',1,'Estrela',?)",
                           [(1, "seller"), (2, "buyer")])
            db.execute("""INSERT INTO listings(id,seller,zone,title,description,price)
                          VALUES(1,1,'Estrela','Bag','A bag with a mark',12000)""")
        market = Mock()
        market.download.return_value = sample()
        admin = Mock()
        app = Marketplace(store, market, admin, {3})
        seller = {"id": 1, "username": "seller"}
        buyer = {"id": 2, "username": "buyer"}
        app.market_update(seller, {}, "edit:1")
        for message in (10, 11):
            market.call.return_value = {"photo": [{"file_id": f"edited-{message}"}]}
            app.market_update(seller, {"message_id": message, "photo": [{"file_id": f"original-{message}"}]}, "")
        app.market_update(seller, {}, "cover:1:11")
        app.market_update(seller, {}, "replace:1:11")
        market.call.return_value = {"photo": [{"file_id": "edited-12"}]}
        app.market_update(seller, {"message_id": 12, "photo": [{"file_id": "original-12"}]}, "")
        with store.connect() as db:
            photos = db.execute("SELECT file,processed,cover FROM photos ORDER BY cover DESC,message").fetchall()
            self.assertEqual([tuple(photo) for photo in photos],
                             [("original-12", "edited-12", 1), ("original-10", "edited-10", 0)])
        market.call.return_value = {"photo": [{"file_id": "manual-edit"}]}
        app.market_update(seller, {}, "light:1:12")
        apply, discard = [b["callback_data"] for b in market.call.call_args.kwargs["reply_markup"]["inline_keyboard"][0]]
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT processed FROM photos WHERE message=12").fetchone()[0], "edited-12")
        app.market_update(buyer, {}, apply)
        self.assertIn("no longer available", str(market.send.call_args))
        app.market_update(seller, {}, discard)
        app.market_update(seller, {}, apply)
        self.assertIn("no longer available", str(market.send.call_args))
        app.market_update(seller, {}, "light:1:12")
        apply = market.call.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        app.market_update(seller, {}, apply)
        with store.connect() as db:
            self.assertEqual(tuple(db.execute("SELECT file,processed FROM photos WHERE message=12").fetchone()),
                             ("original-12", "manual-edit"))
        app.market_update(seller, {}, "submit:1")
        app.market_update(seller, {}, "original:1:12")
        self.assertIn("no longer editable", str(market.send.call_args))
        app.admin_update({"id": 3}, {}, "photos:1:1")
        self.assertIn("original-12", str(market.download.call_args_list[-2]))
        app.admin_update({"id": 3}, {}, "processed:1:1")
        self.assertIn("manual-edit", str(market.download.call_args_list[-2]))
        app.admin_update({"id": 3}, {}, "approve:1:1")
        app.market_update(buyer, {}, "item:1")
        self.assertEqual(market.call.call_args.kwargs["photo"], "manual-edit")
        app.market_update(buyer, {}, "album:1")
        self.assertEqual([photo["media"] for photo in market.call.call_args.kwargs["media"]],
                         ["original-12", "original-10"])


if __name__ == "__main__":
    unittest.main()
