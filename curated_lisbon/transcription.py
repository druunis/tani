import json
import os
from urllib.request import Request, urlopen
from uuid import uuid4


# The hosted Telegram Bot API can download files up to 20 MB.
MAX_VOICE_BYTES = 20_000_000


def transcribe_voice(key, audio):
    boundary = uuid4().hex
    model = os.environ.get("OPENAI_TRANSCRIPTION_MODEL", "gpt-4o-mini-transcribe")
    data = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.ogg"\r\n'
        'Content-Type: audio/ogg\r\n\r\n'
    ).encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    request = Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data,
        {"Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urlopen(request, timeout=30) as response:
        result = json.load(response)
    text = result.get("text") if isinstance(result, dict) else None
    return text.strip() if isinstance(text, str) else ""
