import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from curated_lisbon.app import Marketplace
from curated_lisbon.store import Store
from curated_lisbon.transcription import MAX_VOICE_BYTES


class VoiceNoteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "test.db")
        with self.store.connect() as db:
            db.execute("INSERT INTO users(id,lang,accepted,zone,username) VALUES(1,'en',1,'Estrela','seller')")
        self.seller = {"id": 1, "username": "seller"}
        self.market = Mock()
        self.market.download.return_value = b"OggS test audio"
        self.app = Marketplace(self.store, self.market, Mock(), set())
        self.voice = {"voice": {"file_id": "voice-note", "file_size": 14}}

    def test_transcript_fills_draft_without_changing_pickup_area(self):
        self.app.market_update(self.seller, {"text": "/sell"}, "")
        transcript = "A Marni skirt for 200 euros. I bought it in Paris."
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), patch(
            "curated_lisbon.transcription.urlopen", return_value=BytesIO(json.dumps({"text": transcript}).encode())
        ) as api, patch("curated_lisbon.dialogue.interpret", return_value={
            "title": "Marni skirt", "brand": "Marni", "price": "200 EUR",
            "description": "Bought in Paris.", "zone": "Paris",
        }) as interpret:
            self.app.market_update(self.seller, self.voice, "")
        self.market.download.assert_called_once_with("voice-note", max_bytes=MAX_VOICE_BYTES)
        request = api.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.openai.com/v1/audio/transcriptions")
        self.assertIn(b'filename="voice.ogg"', request.data)
        self.assertIn(b"OggS test audio", request.data)
        self.assertEqual(interpret.call_args.args[1], transcript)
        with self.store.connect() as db:
            draft = db.execute("SELECT title,brand,price,description,zone,status FROM listings").fetchone()
        self.assertEqual(tuple(draft), ("Marni skirt", "Marni", 20000, "Bought in Paris.", "Estrela", "draft"))
        _, preview, buttons = self.market.send.call_args.args
        self.assertIn("Voice note transcribed", preview)
        self.assertIn("Marni skirt", preview)
        self.assertIn("€200.00", preview)
        self.assertLess(preview.index("Bought in Paris."), preview.index("Add at least one photo."))
        self.assertIn(("Edit description", "description:1"), buttons)
        self.assertNotIn(("Submit for review", "submit:1"), buttons)

    def test_without_draft_or_with_failed_transcription(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), patch(
            "curated_lisbon.transcription.urlopen", side_effect=TimeoutError
        ):
            self.app.market_update(self.seller, self.voice, "")
            self.market.download.assert_not_called()
            self.assertIn("Open a listing draft first", str(self.market.send.call_args))
            self.app.market_update(self.seller, {"text": "/sell"}, "")
            self.app.market_update(self.seller, self.voice, "")
        self.assertIn("couldn't transcribe", str(self.market.send.call_args))
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT title FROM listings").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
