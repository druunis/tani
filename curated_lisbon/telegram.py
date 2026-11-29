import json
import uuid
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class TelegramError(Exception):
    def __init__(self, code, retry_after=None):
        super().__init__(f"Telegram API error {code}")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token):
        self.token = token

    def call(self, method, *, photo_bytes=None, **fields):
        headers = {"Content-Type": "application/json"}
        data = json.dumps(fields).encode()
        if photo_bytes is not None:
            boundary = uuid.uuid4().hex
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            parts = [
                (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                f'{json.dumps(value) if isinstance(value, (dict, list)) else value}\r\n').encode()
                for name, value in fields.items()
            ]
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="image.jpg"\r\n'
                'Content-Type: image/jpeg\r\n\r\n'.encode()
                + photo_bytes + f"\r\n--{boundary}--\r\n".encode()
            )
            data = b"".join(parts)
        request = Request(f"https://api.telegram.org/bot{self.token}/{method}", data, headers)
        try:
            with urlopen(request, timeout=35) as response:
                result = json.load(response)
        except HTTPError as error:
            try:
                result = json.load(error)
            except ValueError:
                raise TelegramError(error.code) from None
        if not result["ok"]:
            raise TelegramError(result["error_code"], result.get("parameters", {}).get("retry_after"))
        return result["result"]

    def download(self, file_id, *, max_bytes=None):
        path = self.call("getFile", file_id=file_id)["file_path"]
        with urlopen(f"https://api.telegram.org/file/bot{self.token}/{path}", timeout=20) as response:
            if max_bytes is None:
                return response.read()
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError("Telegram file exceeds size limit")
            return data

    def send(self, chat, text, buttons=(), *, keyboard=()):
        fields = {"chat_id": chat, "text": text}
        if keyboard:
            fields["reply_markup"] = {
                "keyboard": [[{"text": label} for label in row] for row in keyboard],
                "resize_keyboard": True,
                "is_persistent": True,
            }
        elif buttons:
            fields["reply_markup"] = {"inline_keyboard": [
                [{"text": label, "callback_data": value}] for label, value in buttons
            ]}
        self.call("sendMessage", **fields)
