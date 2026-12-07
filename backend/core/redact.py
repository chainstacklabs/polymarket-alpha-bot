"""Keep the RPC endpoint's access key out of logs and API responses.

Errors from web3 / requests quote the RPC URL ("401 Client Error:
Unauthorized for url: https://<host>/<key>"), and node providers put the
access key in the URL path, query or user:password. Those errors end up in
log lines and in the error fields the dashboard shows. `redact` swaps the
secret parts of CHAINSTACK_NODE for "<redacted>" and keeps the host so the
endpoint is still recognizable. Same rules as polyclaw's lib/redact.py.
"""

import logging
import os
import sys
from urllib.parse import urlsplit

SECRET_URL_VARS = ("CHAINSTACK_NODE",)
MASK = "<redacted>"


def _replacements() -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for var in SECRET_URL_VARS:
        url = os.environ.get(var, "").strip().rstrip("/")
        if not url:
            continue
        parts = urlsplit(url)
        if not parts.netloc:
            pairs.append((url, MASK))
            continue
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        secret = url.split(parts.netloc, 1)[1]  # path, query and fragment
        pairs.append((url, f"{parts.scheme}://{host}" + (f"/{MASK}" if secret else "")))
        if len(secret) >= 8:  # the key, quoted on its own or in a normalized URL
            pairs.append((secret, f"/{MASK}"))
        if parts.username or parts.password:
            pairs.append((parts.netloc, host))
    return pairs


def redact(text: str) -> str:
    """`text` with the configured RPC URL's secret parts masked."""
    for secret, masked in _replacements():
        text = text.replace(secret, masked)
    return text


class RedactingStream:
    """A text stream wrapper that redacts everything written to it."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        return self._stream.write(redact(text) if isinstance(text, str) else text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install_log_redaction() -> None:
    """Redact stdout, stderr, loguru and stdlib log handlers from now on."""
    from loguru import logger

    if not isinstance(sys.stdout, RedactingStream):
        sys.stdout = RedactingStream(sys.stdout)
    if not isinstance(sys.stderr, RedactingStream):
        sys.stderr = RedactingStream(sys.stderr)
    # loguru's default handler holds the original stderr: re-add it on the wrapper
    logger.remove()
    logger.add(sys.stderr, colorize=sys.stderr.isatty())
    # uvicorn's handlers were configured before the app was imported
    for name in [None, *logging.root.manager.loggerDict]:
        for handler in getattr(logging.getLogger(name), "handlers", []):
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler.stream, RedactingStream
            ):
                handler.setStream(RedactingStream(handler.stream))


class RedactJSONResponses:
    """ASGI middleware: redact JSON response bodies (error fields included)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _replacements():
            await self.app(scope, receive, send)
            return

        start: dict | None = None
        chunks: list[bytes] = []

        async def send_redacted(message):
            nonlocal start
            if message["type"] == "http.response.start":
                headers = {k.lower(): v for k, v in message.get("headers", [])}
                if b"json" in headers.get(b"content-type", b""):
                    start = message  # held until the whole body is in
                    return
            elif message["type"] == "http.response.body" and start is not None:
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = redact(b"".join(chunks).decode("utf-8")).encode("utf-8")
                headers = [
                    (k, v)
                    for k, v in start["headers"]
                    if k.lower() != b"content-length"
                ]
                headers.append((b"content-length", str(len(body)).encode()))
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, send_redacted)
