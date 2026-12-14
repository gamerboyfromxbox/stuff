#!/usr/bin/env python3
"""CODEROT: Dead Signal multiplayer + game server.

Based on the room server you supplied (rooms, players, sessions, shared_state are unchanged) with additions:
  * serves the game itself at / (index.html next to this file) so every device uses one address
  * CORS headers, HTTP keep-alive
  * GET  /api/rooms              open-room list (so phones, Xbox and VR can join without typing a code)
  * POST /api/rooms/<code>/tick  per-player state + ordered events in one call (what PvP uses)
  * optional HTTPS (--cert / --key), which Quest/WebXR needs on a LAN

Run:  python3 server.py            then open http://<this-pc-ip>:8000 on every device.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import ssl
import string
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

ROOMS: dict[str, dict[str, Any]] = {}
ROOM_LOCK = threading.RLock()
ROOM_CODE_ALPHABET = string.ascii_uppercase + "23456789"
MAX_PLAYERS = 8
ROOM_TTL_SECONDS = 7200
GAME_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def clean_name(value: object) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "Enter a player name.")
    name = " ".join(value.split())
    if not name or len(name) > 20:
        raise ApiError(400, "Player names must be 1–20 characters.")
    return name


def make_room_code() -> str:
    code = "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(6))
    while code in ROOMS:
        code = "".join(secrets.choice(ROOM_CODE_ALPHABET) for _ in range(6))
    return code


def new_room(code: str, player_id: str, name: str, now: float) -> dict[str, Any]:
    return {
        "code": code, "host_id": player_id,
        "players": {player_id: {"name": name, "last_seen": now}},
        "shared_state": {}, "created": now,
        "states": {}, "events": [], "seq": 0, "phase": "lobby",
    }


def remove_stale_players(room: dict[str, Any]) -> None:
    cutoff = time.time() - 30
    for player_id in [p for p, pl in room["players"].items() if pl["last_seen"] < cutoff]:
        del room["players"][player_id]
        room["states"].pop(player_id, None)
    if room["host_id"] not in room["players"] and room["players"]:
        room["host_id"] = next(iter(room["players"]))


def player_list(room: dict[str, Any], player_id: str) -> list[dict[str, Any]]:
    return [
        {"id": pid, "name": pl["name"], "is_host": pid == room["host_id"], "is_you": pid == player_id}
        for pid, pl in room["players"].items()
    ]


def room_snapshot(room: dict[str, Any], player_id: str) -> dict[str, Any]:
    remove_stale_players(room)
    if player_id not in room["players"]:
        raise ApiError(404, "Your player session has expired. Rejoin the room.")
    return {
        "code": room["code"], "host_id": room["host_id"],
        "is_host": room["host_id"] == player_id,
        "player_count": len(room["players"]), "max_players": MAX_PLAYERS,
        "players": player_list(room, player_id),
        "shared_state": room["shared_state"],
        "phase": room["phase"], "seq": room["seq"],
    }


class MultiplayerHandler(BaseHTTPRequestHandler):
    server_version = "CoderotServer/2.0"
    protocol_version = "HTTP/1.1"
    max_body_size = 128_000

    def cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Player-ID")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                with open(GAME_PATH, "rb") as fh:
                    body = fh.read()
            except OSError:
                self.send_json(404, {"error": "index.html not found next to server.py."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.cors()
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/health":
            self.send_json(200, {"ok": True})
            return
        if path == "/api/rooms":
            with ROOM_LOCK:
                out = []
                for room in ROOMS.values():
                    remove_stale_players(room)
                    if room["players"] and len(room["players"]) < MAX_PLAYERS:
                        out.append({
                            "code": room["code"],
                            "host": room["players"][room["host_id"]]["name"],
                            "players": len(room["players"]), "max": MAX_PLAYERS,
                            "phase": room["phase"],
                        })
            self.send_json(200, {"rooms": out})
            return
        parts = path.strip("/").split("/")
        try:
            if len(parts) == 3 and parts[:2] == ["api", "rooms"]:
                self.get_room(parts[2], self.headers.get("X-Player-ID", ""))
                return
        except ApiError as exc:
            self.send_json(exc.status, {"error": str(exc)})
            return
        self.send_json(404, {"error": "Unknown endpoint."})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self.read_json()
            if path == "/api/rooms":
                self.create_room(payload)
                return
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:2] == ["api", "rooms"]:
                actions = {"join": self.join_room, "leave": self.leave_room,
                           "sync": self.sync_state, "tick": self.tick}
                if parts[3] not in actions:
                    raise ApiError(404, "Unknown endpoint.")
                actions[parts[3]](parts[2], payload)
                return
            raise ApiError(404, "Unknown endpoint.")
        except ApiError as exc:
            self.send_json(exc.status, {"error": str(exc)})
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_json(400, {"error": "Request must contain valid JSON."})

    def read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as exc:
            raise ApiError(400, "Invalid request length.") from exc
        if length < 1 or length > self.max_body_size:
            raise ApiError(413, "Request body is empty or too large.")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ApiError(400, "Request body must be a JSON object.")
        return value

    def send_json(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.cors()
        self.end_headers()
        self.wfile.write(body)

    def get_room(self, code: str, player_id: str) -> None:
        with ROOM_LOCK:
            room = ROOMS.get(code)
            if room is None:
                raise ApiError(404, "Room not found.")
            snapshot = room_snapshot(room, player_id)
            room["players"][player_id]["last_seen"] = time.time()
            self.send_json(200, snapshot)

    def create_room(self, payload: dict[str, Any]) -> None:
        name = clean_name(payload.get("name"))
        with ROOM_LOCK:
            now = time.time()
            for code in [c for c, r in ROOMS.items() if now - r["created"] > ROOM_TTL_SECONDS]:
                del ROOMS[code]
            if len(ROOMS) >= 128:
                raise ApiError(503, "The server is at its room limit.")
            code = make_room_code()
            player_id = secrets.token_urlsafe(24)
            room = new_room(code, player_id, name, now)
            ROOMS[code] = room
            self.send_json(201, {"player_id": player_id, "room": room_snapshot(room, player_id)})

    def join_room(self, code: str, payload: dict[str, Any]) -> None:
        name = clean_name(payload.get("name"))
        code = code.upper()
        with ROOM_LOCK:
            room = ROOMS.get(code)
            if room is None:
                raise ApiError(404, "Room not found.")
            remove_stale_players(room)
            if len(room["players"]) >= MAX_PLAYERS:
                raise ApiError(409, "Room is full.")
            player_id = secrets.token_urlsafe(24)
            room["players"][player_id] = {"name": name, "last_seen": time.time()}
            self.send_json(201, {"player_id": player_id, "room": room_snapshot(room, player_id)})

    def get_player_room(self, code: str, payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
        player_id = payload.get("player_id")
        if not isinstance(player_id, str) or not player_id or len(player_id) > 64:
            raise ApiError(400, "Invalid player session.")
        room = ROOMS.get(code)
        if room is None:
            raise ApiError(404, "Room not found.")
        remove_stale_players(room)
        if player_id not in room["players"]:
            raise ApiError(403, "This player session is not in the room.")
        room["players"][player_id]["last_seen"] = time.time()
        return room, player_id

    def leave_room(self, code: str, payload: dict[str, Any]) -> None:
        with ROOM_LOCK:
            room, player_id = self.get_player_room(code, payload)
            del room["players"][player_id]
            room["states"].pop(player_id, None)
            if not room["players"]:
                del ROOMS[code]
            elif room["host_id"] == player_id:
                room["host_id"] = next(iter(room["players"]))
            self.send_json(200, {"left": True})

    def sync_state(self, code: str, payload: dict[str, Any]) -> None:
        state = payload.get("shared_state")
        if not isinstance(state, dict):
            raise ApiError(400, "shared_state must be an object.")
        if len(json.dumps(state)) > 64_000:
            raise ApiError(413, "Shared state is too large.")
        with ROOM_LOCK:
            room, player_id = self.get_player_room(code, payload)
            room["shared_state"] = state
            self.send_json(200, {"room": room_snapshot(room, player_id)})

    def tick(self, code: str, payload: dict[str, Any]) -> None:
        since = payload.get("since", 0)
        since = since if isinstance(since, int) else 0
        state = payload.get("state")
        events = payload.get("events") or []
        if state is not None and (not isinstance(state, dict) or len(json.dumps(state)) > 2000):
            raise ApiError(400, "Invalid player state.")
        if not isinstance(events, list) or len(events) > 30:
            raise ApiError(400, "Too many events.")
        with ROOM_LOCK:
            room, player_id = self.get_player_room(code, payload)
            if state is not None:
                room["states"][player_id] = state
            for ev in events:
                if not isinstance(ev, dict) or len(json.dumps(ev)) > 600:
                    continue
                kind = ev.get("t")
                if kind in ("start", "end") and player_id != room["host_id"]:
                    continue
                if kind == "start":
                    room["phase"] = "match"
                    room["events"] = []
                elif kind == "end":
                    room["phase"] = "lobby"
                room["seq"] += 1
                ev = dict(ev)
                ev["seq"], ev["from"] = room["seq"], player_id
                room["events"].append(ev)
            room["events"] = room["events"][-400:]
            snap = room_snapshot(room, player_id)
            self.send_json(200, {
                "players": snap["players"], "host_id": snap["host_id"],
                "phase": room["phase"], "seq": room["seq"],
                "states": {k: v for k, v in room["states"].items()
                           if k != player_id and k in room["players"]},
                "events": [e for e in room["events"] if e["seq"] > since],
            })

    def log_message(self, fmt: str, *args: Any) -> None:
        if "/tick" not in (args[0] if args else ""):
            print(f"{self.address_string()} - {fmt % args}")


class MultiplayerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    global GAME_PATH
    parser = argparse.ArgumentParser(description="Run the CODEROT game + multiplayer server.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--game", default=GAME_PATH, help="path to the game html (default: index.html beside this file)")
    parser.add_argument("--cert", help="TLS certificate (enables HTTPS, needed for WebXR on a LAN)")
    parser.add_argument("--key", help="TLS private key")
    args = parser.parse_args()
    GAME_PATH = args.game

    with MultiplayerServer((args.host, args.port), MultiplayerHandler) as server:
        scheme = "http"
        if args.cert and args.key:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(args.cert, args.key)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            scheme = "https"
        print(f"CODEROT server on {scheme}://{args.host}:{args.port}  (open this address on every device)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")


if __name__ == "__main__":
    main()
