"""Read-only Kiwi flight search over Streamable HTTP MCP. No account required."""

import json
import threading
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import polite


_ENDPOINT = "https://mcp.kiwi.com"
_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
_TIMEOUT = 30
# Eight requests at once got this address refused for a while in December 2026.
_GATE = polite.Gate("kiwi", spacing=0.3, parallel=3, cooldown=600)


def _messages(response):
    """Stop reading SSE once the caller finds its reply, even on a live stream."""
    media_type = response.headers.get_content_type()
    if media_type == "application/json":
        yield json.load(response)
        return
    if media_type != "text/event-stream":
        raise RuntimeError(f"Kiwi returned unexpected content type: {media_type}")

    deadline = monotonic() + _TIMEOUT
    data = []
    for line in response:
        if monotonic() > deadline:
            raise RuntimeError("Kiwi event stream timed out")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].lstrip(b" "))
        elif not line and data:
            yield json.loads(b"\n".join(data))
            data.clear()
    if data:
        yield json.loads(b"\n".join(data))


def _post(headers, method, params, request_id=None):
    packet = {"jsonrpc": "2.0", "method": method, "params": params}
    if request_id is not None:
        packet["id"] = request_id
    try:
        body = json.dumps(packet, allow_nan=False).encode("utf-8")
        request = Request(_ENDPOINT, data=body, headers=headers)
        with _GATE, urlopen(request, timeout=_TIMEOUT) as response:
            if request_id is None:
                return
            session = response.headers.get("Mcp-Session-Id")
            if session:
                headers["Mcp-Session-Id"] = session
            for message in _messages(response):
                if not isinstance(message, dict) or message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise RuntimeError(f"Kiwi {method}: {str(message['error'])[:500]}")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError(f"Kiwi {method}: malformed MCP result")
                return result
    except HTTPError as exc:
        if exc.code in (403, 429):
            _GATE.refused()
        raise RuntimeError(f"Kiwi {method}: HTTP {exc.code} {exc.reason}") from exc
    except (OSError, HTTPException, ValueError, TypeError) as exc:
        raise RuntimeError(f"Kiwi {method}: {exc}") from exc
    raise RuntimeError(f"Kiwi {method}: response ended without a matching reply")


def _itineraries(result):
    # Kiwi can report a rejected date or airport inside a successful RPC reply.
    payload = result.get("structuredContent")
    if result.get("isError") or payload is None:
        content = result.get("content") or []
        text = next((block["text"] for block in content
                     if isinstance(block, dict) and isinstance(block.get("text"), str)), "")
        if result.get("isError"):
            raise RuntimeError(f"Kiwi search failed: {text[:500] or 'unspecified tool error'}")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise RuntimeError("Kiwi search returned no structured flight data") from exc

    if not isinstance(payload, dict):
        raise RuntimeError("Kiwi returned an invalid search result")
    if payload.get("error"):
        raise RuntimeError(f"Kiwi search: {str(payload['error'])[:500]}")
    offers = payload.get("itineraries")
    if not isinstance(offers, list) or not all(isinstance(item, dict) for item in offers):
        raise RuntimeError("Kiwi returned an invalid itinerary list")
    if not offers and payload.get("resultsCount", 0) != 0:
        raise RuntimeError("Kiwi returned an inconsistent result count")
    return offers


def open_session() -> dict:
    """Headers of an initialized session."""
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "TravelinEU/0.2",
    }
    init = _post(headers, "initialize", {
        "protocolVersion": _VERSIONS[0],
        "capabilities": {},
        "clientInfo": {"name": "TravelinEU", "version": "0.2"},
    }, request_id=1)
    if init.get("protocolVersion") not in _VERSIONS:
        raise RuntimeError(f"Unsupported Kiwi MCP protocol: {init.get('protocolVersion')}")
    headers["MCP-Protocol-Version"] = init["protocolVersion"]
    _post(headers, "notifications/initialized", {})
    return headers


class Session:
    """One lazily opened session for a whole scan; a failed opening is not repeated."""

    def __init__(self):
        self._lock, self._headers, self._error = threading.Lock(), None, None

    def headers(self):
        with self._lock:
            if self._error:
                raise self._error
            if self._headers is None:
                try:
                    self._headers = open_session()
                except RuntimeError as exc:
                    self._error = exc
                    raise
            return self._headers


def search_flights(arguments: dict, session: Session | None = None) -> list[dict]:
    """Return original search-flight itineraries. Only a successful empty search yields []."""
    headers = dict(session.headers() if session else open_session())
    response = _post(headers, "tools/call", {
        "name": "search-flight", "arguments": arguments,
    }, request_id=2)
    return _itineraries(response)
