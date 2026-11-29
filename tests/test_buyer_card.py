import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from curated_lisbon.app import Marketplace
from curated_lisbon.store import Store


class BuyerCardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "market.sqlite")
        with self.store.connect() as db:
            db.executemany("INSERT INTO users(id,lang,accepted,zone,username) VALUES(?,'en',1,'Estrela',?)",
                           [(1, "seller"), (2, "buyer"), (3, "other")])
            db.executemany("""INSERT INTO listings(id,seller,zone,status,expires,price,title,category,material,published)
                               VALUES(?,1,'Estrela',?, '2099-01-01',14500,?,'Bags','Leather','2026-01-01T00:00:00+00:00')""",
                           [(1, "published", "Vintage bag"), (2, "published", "Similar bag"), (3, "pending", "Hidden")])
            db.execute("INSERT INTO photos(listing,message,file) VALUES(1,1,'original')")
        self.market = Mock()
        self.admin = Mock()
        self.app = Marketplace(self.store, self.market, self.admin, {4})

    def act(self, action, buyer=2):
        self.app.market_update({"id": buyer, "username": {1: "seller", 2: "buyer", 3: "other"}[buyer]}, {}, action)

    def test_card_and_buyer_actions(self):
        self.act("item:1")
        card = self.market.call.call_args.kwargs
        self.assertIn("Leather", card["caption"])
        self.assertIn("Curator approved", card["caption"])
        buttons = card["reply_markup"]["inline_keyboard"]
        self.assertIn([{"text": "Reserve for up to 48 hours", "callback_data": "reserve:1"}], buttons)
        self.act("today:1")
        self.assertIn("https://t.me/seller?text=", str(self.market.call.call_args))
        self.act("location:1")
        self.assertIn("query=Estrela", str(self.market.call.call_args))
        self.act("album:1")
        self.assertEqual(self.market.call.call_args.kwargs["photo"], "original")
        self.act("similar:1")
        self.assertIn(("Similar bag", "item:2"), self.market.send.call_args.args[2])
        self.assertNotIn("Hidden", str(self.market.send.call_args))
        self.act("save:1")
        self.act("saved")
        self.assertIn(("Vintage bag", "item:1"), self.market.send.call_args.args[2])
        self.act("unsave:1")
        self.act("saved")
        self.assertIn("No active favourites", str(self.market.send.call_args))
        self.act("report:1")
        self.act("report:1")
        self.assertIn("already reported", str(self.market.send.call_args))
        self.app.admin_update({"id": 4}, {}, "reports")
        self.assertIn("#1 · Vintage bag · 1", self.admin.send.call_args.args[1])

    def test_reservation_and_stale_cards(self):
        self.act("reserve:1", buyer=1)
        self.assertIn("your own listing", str(self.market.send.call_args))
        self.act("reserve:1")
        self.act("reserve:1", buyer=3)
        self.assertIn("active reservation", str(self.market.send.call_args))
        self.act("today:1", buyer=3)
        self.assertIn("currently reserved", str(self.market.send.call_args))
        self.act("release:1", buyer=3)
        self.assertIn("no active reservation", str(self.market.send.call_args))
        self.act("item:1")
        self.assertIn("Reserved for you until", self.market.call.call_args.kwargs["caption"])
        self.act("release:1")
        self.act("reserve:1", buyer=3)
        self.assertIn("Reserved for you", str(self.market.send.call_args))
        with self.store.connect() as db:
            db.execute("UPDATE reservations SET expires='2000-01-01'")
        self.act("reserve:1")
        self.assertIn("Reserved for you", str(self.market.send.call_args))
        with self.store.connect() as db:
            db.execute("UPDATE listings SET expires='2000-01-01' WHERE id=1")
        for verb in ("item", "reserve", "contact", "today", "report", "save", "location", "album", "similar"):
            self.act(f"{verb}:1")
            self.assertIn("Listing unavailable", str(self.market.send.call_args))


if __name__ == "__main__":
    unittest.main()
