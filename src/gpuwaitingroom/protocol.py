"""NDJSON framing over the Unix socket, plus client helpers.

One request per line: {"op": ..., ...}. Responses are single NDJSON lines
{"ok": true, ...} | {"ok": false, "error": ...}. Long-running ops (`logs`
follow, `wait`) stream or block per the op contract in docs/protocol.md.
"""

from __future__ import annotations

import asyncio
import json
import socket

import gpuwaitingroom  # noqa: F401  (__version__)


class RPCError(Exception):
    """Server returned {"ok": false, "error": ...}."""


def encode(obj: dict) -> bytes:
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode()


def decode(line: bytes) -> dict:
    return json.loads(line)


def check(resp: dict) -> dict:
    if not resp.get("ok"):
        raise RPCError(resp.get("error", "unknown error"))
    return resp


class Client:
    """Blocking client for the CLI (one request per connection)."""

    def __init__(self, socket_path):
        self.socket_path = str(socket_path)

    def _connect(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.socket_path)
        s.settimeout(None)
        return s

    def request(self, op: str, **kw) -> dict:
        with self._connect() as s:
            s.sendall(encode({"op": op, **kw}))
            line = s.makefile("rb").readline()
            if not line:
                return check({"ok": False, "error": "connection closed"})
            return check(json.loads(line))

    def stream(self, op: str, **kw) -> list[dict]:
        """Read all NDJSON response lines until the op's terminal ack."""
        out: list[dict] = []
        with self._connect() as s:
            s.sendall(encode({"op": op, **kw}))
            f = s.makefile("rb")
            while True:
                line = f.readline()
                if not line:
                    break
                msg = json.loads(line)
                out.append(msg)
                if msg.get("done"):
                    break
        check(out[-1] if out else {"ok": False, "error": "connection closed"})
        return out


class AsyncClient:
    """asyncio client used by tests and in-process drivers."""

    def __init__(self, socket_path):
        self.socket_path = str(socket_path)

    async def _connect(self):
        r, w = await asyncio.open_unix_connection(self.socket_path)
        return r, w

    async def request(self, op: str, **kw) -> dict:
        r, w = await self._connect()
        try:
            w.write(encode({"op": op, **kw}))
            await w.drain()
            return check(json.loads((await r.readline()).decode()))
        finally:
            w.close()
            await w.wait_closed()

    async def stream(self, op: str, **kw) -> list[dict]:
        r, w = await self._connect()
        out: list[dict] = []
        try:
            w.write(encode({"op": op, **kw}))
            await w.drain()
            while True:
                line = await r.readline()
                if not line:
                    break
                msg = json.loads(line)
                out.append(msg)
                if msg.get("done"):
                    break
        finally:
            w.close()
            await w.wait_closed()
        check(out[-1] if out else {"ok": False, "error": "connection closed"})
        return out
