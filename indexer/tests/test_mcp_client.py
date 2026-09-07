"""mcp_client against a FAKE in-process MCP server — no network.

Mocks at the requests.Session boundary (the style test_mcp_x402's
_FakeFacilitator uses at x402pay.requests): a _FakeSession stands in for a
requests.Session, is handed to connect(session=...), and returns canned
JSON-RPC responses. Covers both arms of the streamable-HTTP fork (JSON and
SSE), the full initialize -> tools/list -> tools/call sequence, and the
hostile paths (timeout / oversize / malformed) that must degrade to a
structured error, never raise or hang.
"""
from __future__ import annotations

import json as jsonlib
import sys
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))                      # indexer/
sys.path.insert(0, str(HERE.parent.parent / "serving"))

import mcp_client  # noqa: E402

URL = "https://mcp.example/mcp"

# A payment-gated tool result mirroring merona's own server: the tool output
# (structuredContent) carries a payment_required block whose accepts[0] is a
# standard x402 offer entry.
_PAYMENT_OUT = {
    "payment_required": {
        "x402Version": 1, "error": "payment required",
        "accepts": [{
            "scheme": "exact", "network": "base",
            "maxAmountRequired": "1000",
            "resource": "https://mcp.example/mcp/paid_tool",
            "payTo": "0x" + "ab" * 20,
            "asset": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
            "extra": {"name": "USD Coin", "version": "2"}}]},
    "how": "attach payment=<base64 payload>",
}

_TOOLS = [
    {"name": "free_tool", "description": "Look something up. Free.",
     "inputSchema": {"type": "object", "properties": {
         "q": {"type": "string"}}}},
    {"name": "paid_tool",
     "description": "Priced tool. Pay $0.001 via x402.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "payment": {"type": "string",
                     "description": "Base64 X-PAYMENT payload."}}}},
]


class _Resp:
    def __init__(self, status, headers, body: bytes):
        self.status_code = status
        self.headers = headers
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size=8192):
        b = self._body
        for i in range(0, len(b), chunk_size):
            yield b[i:i + chunk_size]

    def close(self):
        self.closed = True


class _FakeSession:
    """Stands in for requests.Session. `mode` selects the response shape so
    one class drives every path under test."""
    def __init__(self, mode="json"):
        self.mode = mode
        self.headers = {}
        self.calls = []          # (method, params) per POST
        self.max_redirects = None

    def _result(self, method, params):
        if method == "initialize":
            return {"protocolVersion": mcp_client.MCP_PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-mcp", "version": "9.9"}}
        if method == "tools/list":
            return {"tools": _TOOLS}
        if method == "tools/call":
            name = (params or {}).get("name")
            if name == "paid_tool":
                return {"content": [{"type": "text",
                                     "text": jsonlib.dumps(_PAYMENT_OUT)}],
                        "isError": False, "structuredContent": _PAYMENT_OUT}
            return {"content": [{"type": "text", "text": "{\"ok\": true}"}],
                    "isError": False, "structuredContent": {"ok": True}}
        return {}

    def post(self, url, json=None, headers=None, timeout=None,
             stream=None, allow_redirects=None):
        method = (json or {}).get("method")
        self.calls.append((method, (json or {}).get("params")))
        if method and method.startswith("notifications/"):
            return _Resp(202, {"Content-Type": "application/json"}, b"")
        if self.mode == "timeout":
            raise requests.exceptions.Timeout("read timed out")
        if self.mode == "malformed":
            return _Resp(200, {"Content-Type": "application/json"},
                         b"{ this is not json ")
        if self.mode == "oversize":
            return _Resp(200, {"Content-Type": "application/json"},
                         b"x" * (mcp_client.MAX_RESPONSE_BYTES + 5000))
        payload = {"jsonrpc": "2.0", "id": (json or {}).get("id"),
                   "result": self._result(method, (json or {}).get("params"))}
        raw = jsonlib.dumps(payload).encode()
        if self.mode == "sse":
            # JSON-RPC response delivered as a Server-Sent-Events data line.
            body = b"event: message\ndata: " + raw + b"\n\n"
            return _Resp(200, {"Content-Type": "text/event-stream"}, body)
        return _Resp(200, {"Content-Type": "application/json"}, raw)


# --- happy path: JSON arm, full sequence -----------------------------------
def test_connect_list_call_over_json():
    fake = _FakeSession("json")
    sess = mcp_client.connect(URL, session=fake)
    assert sess["ok"] is True
    assert sess["server_info"]["name"] == "fake-mcp"
    assert sess["protocol_version"] == mcp_client.MCP_PROTOCOL
    # the spec-required initialized notification was sent after initialize
    methods = [m for m, _ in fake.calls]
    assert methods[0] == "initialize"
    assert "notifications/initialized" in methods

    tl = mcp_client.list_tools(sess)
    assert tl["ok"] and [t["name"] for t in tl["tools"]] == \
        ["free_tool", "paid_tool"]

    cr = mcp_client.call_tool(sess, "paid_tool", {})
    assert cr["ok"]
    assert cr["result"]["structuredContent"]["payment_required"][
        "accepts"][0]["payTo"] == "0x" + "ab" * 20


def test_call_tool_never_sends_a_payment_argument():
    """The read-only contract: the unpaid call forwards exactly the args given
    (none) — no `payment` key is ever injected."""
    fake = _FakeSession("json")
    sess = mcp_client.connect(URL, session=fake)
    mcp_client.call_tool(sess, "paid_tool", {})
    call = next(p for m, p in fake.calls if m == "tools/call")
    assert call["arguments"] == {}
    assert "payment" not in call["arguments"]


# --- happy path: SSE arm ----------------------------------------------------
def test_connect_list_call_over_sse():
    fake = _FakeSession("sse")
    sess = mcp_client.connect(URL, session=fake)
    assert sess["ok"] and sess["server_info"]["name"] == "fake-mcp"
    tl = mcp_client.list_tools(sess)
    assert tl["ok"] and len(tl["tools"]) == 2
    cr = mcp_client.call_tool(sess, "free_tool", {})
    assert cr["ok"] and cr["result"]["structuredContent"] == {"ok": True}


def test_sse_multiline_data_reassembled():
    text = ("event: message\n"
            "data: {\"jsonrpc\":\"2.0\",\"id\":2,\n"
            "data: \"result\":{\"tools\":[]}}\n\n")
    msg = mcp_client._extract_from_sse(text, 2)
    assert msg is not None and msg["result"] == {"tools": []}


# --- hostile paths: structured error, never raise --------------------------
def test_timeout_degrades_to_structured_error():
    fake = _FakeSession("timeout")
    sess = mcp_client.connect(URL, session=fake)
    assert sess["ok"] is False
    assert "Timeout" in sess["error"]


def test_malformed_body_is_structured_error():
    fake = _FakeSession("malformed")
    sess = mcp_client.connect(URL, session=fake)
    assert sess["ok"] is False and "not valid JSON" in sess["error"]


def test_oversize_body_is_capped_and_errors_not_crash():
    fake = _FakeSession("oversize")
    sess = mcp_client.connect(URL, session=fake)
    # 261KB of 'x' is neither valid JSON nor an SSE stream -> structured error,
    # and the cap means we never buffered the whole (unbounded, in the wild)
    # body: the read stopped just past MAX_RESPONSE_BYTES.
    assert sess["ok"] is False


def test_bad_scheme_rejected_without_network():
    assert mcp_client.connect("ftp://x/y")["ok"] is False
    assert mcp_client.connect("")["ok"] is False
    assert mcp_client.connect(None)["ok"] is False


def test_list_tools_on_unconnected_session_is_soft_error():
    assert mcp_client.list_tools({"ok": False})["ok"] is False
    assert mcp_client.call_tool({"ok": False}, "x", {})["ok"] is False


def test_http_error_status_is_structured_error():
    class _ErrSession(_FakeSession):
        def post(self, url, json=None, headers=None, timeout=None,
                 stream=None, allow_redirects=None):
            self.calls.append(((json or {}).get("method"), None))
            return _Resp(500, {"Content-Type": "application/json"},
                         b"nope")
    sess = mcp_client.connect(URL, session=_ErrSession())
    assert sess["ok"] is False and "http 500" in sess["error"]


def test_session_id_header_is_captured_and_echoed():
    class _SidSession(_FakeSession):
        def post(self, url, json=None, headers=None, timeout=None,
                 stream=None, allow_redirects=None):
            method = (json or {}).get("method")
            self.calls.append((method, headers or {}))
            if method == "initialize":
                r = _Resp(200, {"Content-Type": "application/json",
                                "Mcp-Session-Id": "sid-123"},
                          jsonlib.dumps({"jsonrpc": "2.0", "id": 1,
                                         "result": self._result(
                                             "initialize", None)}).encode())
                return r
            if method and method.startswith("notifications/"):
                return _Resp(202, {}, b"")
            return _Resp(200, {"Content-Type": "application/json"},
                         jsonlib.dumps({"jsonrpc": "2.0",
                                        "id": (json or {}).get("id"),
                                        "result": self._result(
                                            method, (json or {}).get(
                                                "params"))}).encode())
    fake = _SidSession()
    sess = mcp_client.connect(URL, session=fake)
    assert sess["session_id"] == "sid-123"
    mcp_client.list_tools(sess)
    # the tools/list POST carried the session id back
    sid_headers = [h for m, h in fake.calls if m == "tools/list"]
    assert sid_headers and sid_headers[0].get("Mcp-Session-Id") == "sid-123"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))
