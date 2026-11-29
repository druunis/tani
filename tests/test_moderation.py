import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from curated_lisbon.app import Marketplace
from curated_lisbon.store import Store


class ModerationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "test.db")
        with self.store.connect() as db:
            db.execute("INSERT INTO users(id,username) VALUES(1,'seller')")
            db.executemany("""INSERT INTO listings(id,seller,title,price,description,zone,status,submission)
                              VALUES(?,1,'Vintage bag',14500,'A leather bag','Estrela',?,1)""",
                           [(1, "pending"), (2, "pending"), (3, "published"), (4, "rejected")])
            db.execute("INSERT INTO photos(listing,message,file) VALUES(1,1,'original')")
        self.admin = Mock()
        self.market = Mock()
        self.market.download.return_value = b"original"
        self.app = Marketplace(self.store, self.market, self.admin, {10, 11})

    def update(self, text="", action="", curator=10):
        self.app.admin_update({"id": curator}, {"text": text}, action)

    def test_dashboard_originals_and_edit_invalidate_previous_card(self):
        self.update("/start")
        for count in ("Pending · 2", "Approved · 1", "Rejected · 1"):
            self.assertIn(count, self.admin.send.call_args.args[1])
        photo = self.admin.call.call_args.kwargs
        self.assertIn("€145.00 · Estrela", photo["caption"])
        self.assertEqual(
            [row[0]["callback_data"] for row in photo["reply_markup"]["inline_keyboard"]][:5],
            ["approve:1:1", "edit:1:1", "photos:1:1", "changes:1:1", "reject:1:1"],
        )
        self.update(action="photos:1:1")
        self.assertEqual(self.admin.call.call_args.kwargs["photo_bytes"], b"original")
        self.update(action="edit:1:1")
        self.assertIn(("Price", "price:1:1"), self.admin.send.call_args.args[2])
        self.update(action="price:1:1")
        self.update("0")
        self.assertIn("Invalid value", self.admin.send.call_args.args[1])
        self.update("130 euros")
        self.assertIn("Invalid value", self.admin.send.call_args.args[1])
        self.update("€130")
        self.update(action="approve:1:1", curator=11)
        self.assertIn("out of date", self.admin.send.call_args.args[1])
        self.update(action="approve:1:2", curator=11)
        with self.store.connect() as db:
            row = db.execute("SELECT price,status,curator FROM listings WHERE id=1").fetchone()
            self.assertEqual(tuple(row), (13000, "published", 11))

    def test_reasons_are_saved_and_stale_reply_cannot_reject(self):
        self.update(action="changes:1:1")
        self.update("Please photograph the clasp.")
        self.update(action="reject:2:1")
        self.update(action="approve:2:1", curator=11)
        self.update("Reject this")
        self.assertIn("out of date", self.admin.send.call_args.args[1])
        self.update(action="reject:1:1", curator=99)
        self.assertEqual(self.admin.send.call_args.args[1], "Access restricted.")
        with self.store.connect() as db:
            rows = db.execute("SELECT listing,decision,reason FROM notifications ORDER BY id").fetchall()
            self.assertEqual([tuple(r) for r in rows],
                             [(1, "changes", "Please photograph the clasp."), (2, "published", None)])


if __name__ == "__main__":
    unittest.main()
