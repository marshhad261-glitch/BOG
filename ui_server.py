"""Craftland Ultra Pro — Crash-Free High-Performance VPS & Termux Server.

Zero-dependency Python 3 server wrapping app.py, protocol.py, and constants.py.
Optimized for 1,000+ accounts with O(1) log status matching and revision-based polling.
"""

import argparse
import asyncio
from collections import deque
import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app as bulk_app
import constants

try:
    import uvloop  # type: ignore
    HAS_UVLOOP = True
except Exception:
    HAS_UVLOOP = False

AUTH_USER = os.environ.get("CRAFTLAND_USER", "admin")
AUTH_PASS = os.environ.get("CRAFTLAND_PASS", "craftland123")
ACTIVE_TOKENS: set[str] = set()
UID_TOKEN_RE = re.compile(r"\b(\d{6,14})\b|\[([A-Za-z0-9]{4,12})(?:#|\])")


def detect_environment() -> str:
    if os.environ.get("TERMUX_VERSION") or os.path.exists("/data/data/com.termux"):
        return "Termux"
    if sys.platform.startswith("win"):
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY") or not os.environ.get("DISPLAY"):
        return "Linux VPS"
    return "Linux Desktop"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LogCapture(io.TextIOBase):
    def __init__(self, orig_stream, controller):
        self.orig = orig_stream
        self.controller = controller
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        if self.orig:
            try:
                self.orig.write(s)
            except Exception:
                pass
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.rstrip("\r")
                if line.strip():
                    self.controller.push_log(line)
        return len(s)

    def flush(self):
        if self.orig:
            try:
                self.orig.flush()
            except Exception:
                pass


class LauncherController:
    def __init__(self):
        self.lock = threading.Lock()
        self.logs = deque(maxlen=1500)
        self.log_seq = 0
        self.accounts_rev = 1
        self.running = False
        self.started_at = None
        self.map_code = "Q07D64"
        self.rejoin_delay = 3.0
        self.max_matches = 600
        self.lifetime = float(constants.MATCH_LIFETIME)
        self.accounts = []
        self.uid_index = {}
        self.tail_index = {}
        self.accounts_path = os.path.join(BASE_DIR, "accounts.json")
        self.state = None
        self.loop = None
        self.task = None
        self.thread = None
        self.last_error = None
        self.env_name = detect_environment()
        self._load_default_accounts()

    def _rebuild_indices(self):
        self.uid_index = {}
        self.tail_index = {}
        for acc in self.accounts:
            uid = acc["uid"]
            self.uid_index[uid] = acc
            if len(uid) >= 4:
                self.tail_index[uid[-4:]] = acc
        self.accounts_rev += 1

    def _load_default_accounts(self):
        if os.path.exists(self.accounts_path):
            try:
                loaded = bulk_app.load_accounts(self.accounts_path)
                self.accounts = [
                    {
                        "uid": a["uid"],
                        "password": a["password"],
                        "status": "available",
                        "joined": 0,
                    }
                    for a in loaded
                ]
                self._rebuild_indices()
            except Exception:
                self.accounts = []

    def push_log(self, raw_line: str):
        level = "info"
        if "[+]" in raw_line:
            level = "ok"
        elif "[!]" in raw_line:
            level = "warn"
        elif "[-]" in raw_line:
            level = "err"
        elif raw_line.startswith("====") or "PHASE" in raw_line:
            level = "hdr"

        lower = raw_line.lower()
        with self.lock:
            self.log_seq += 1
            self.logs.append({
                "id": self.log_seq,
                "ts": time.strftime("%H:%M:%S"),
                "level": level,
                "text": raw_line,
            })
            # O(1) account lookup via regex match
            matched_acc = None
            for m in UID_TOKEN_RE.finditer(raw_line):
                tok = m.group(1) or m.group(2)
                if tok in self.uid_index:
                    matched_acc = self.uid_index[tok]
                    break
                if len(tok) >= 4 and tok[-4:] in self.tail_index:
                    matched_acc = self.tail_index[tok[-4:]]
                    break

            if matched_acc is not None:
                prev_status = matched_acc["status"]
                if any(k in lower for k in ("ban", "banned", "suspend", "blocked", "403")):
                    matched_acc["status"] = "banned"
                elif "joined" in lower or "udp" in lower or "ping" in lower:
                    matched_acc["status"] = "in_match"
                    if "joined" in lower:
                        matched_acc["joined"] += 1
                elif any(k in lower for k in ("disconnect", "stopped", "timeout", "failed", "error")):
                    if matched_acc["status"] != "banned":
                        matched_acc["status"] = "off"
                if matched_acc["status"] != prev_status:
                    self.accounts_rev += 1

    def get_logs(self, since: int = 0):
        with self.lock:
            items = [x for x in self.logs if x["id"] > since]
            if len(items) > 150:
                items = items[-150:]
            return {"logs": items, "next": self.log_seq}

    def set_accounts(self, entries: list[dict]):
        cleaned = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            uid = str(
                entry.get("uid")
                or entry.get("user")
                or entry.get("login_uid")
                or entry.get("game_uid")
                or ""
            ).strip()
            pwd = str(entry.get("password") or entry.get("pass") or "").strip()
            if uid and pwd:
                cleaned.append({"uid": uid, "password": pwd})

        with open(self.accounts_path, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2)
        with self.lock:
            self.accounts = [
                {
                    "uid": a["uid"],
                    "password": a["password"],
                    "status": "available",
                    "joined": 0,
                }
                for a in cleaned
            ]
            self._rebuild_indices()
        return len(cleaned)

    def get_accounts_safe(self):
        with self.lock:
            return {
                "rev": self.accounts_rev,
                "accounts": [
                    {
                        "uid": a["uid"],
                        "status": a["status"],
                        "joined": a["joined"],
                    }
                    for a in self.accounts
                ],
            }

    def get_status(self):
        with self.lock:
            joined = self.state.joined if self.state else 0
            pending = self.state.pending if self.state else 0
            attempts = self.state.attempts if self.state else 0
            max_m = self.state.max if self.state else self.max_matches
            elapsed = (time.time() - self.started_at) if (self.running and self.started_at) else 0.0
            counts = {"available": 0, "in_match": 0, "off": 0, "banned": 0}
            for a in self.accounts:
                st = a.get("status", "available")
                counts[st] = counts.get(st, 0) + 1
            return {
                "running": self.running,
                "env": self.env_name,
                "uvloop": HAS_UVLOOP,
                "accounts_rev": self.accounts_rev,
                "joined": joined,
                "pending": pending,
                "attempts": attempts,
                "max_matches": max_m,
                "rejoin_delay": self.rejoin_delay,
                "lifetime": self.lifetime,
                "map_code": self.map_code,
                "elapsed": round(elapsed, 1),
                "account_count": len(self.accounts),
                "id_counts": counts,
                "last_error": self.last_error,
            }

    def start(self, cfg: dict):
        with self.lock:
            if self.running:
                return False, "Launcher is already running."
            map_code = str(cfg.get("map_code", "") or "").strip()
            if map_code.startswith("#"):
                map_code = map_code[1:].strip()
            rejoin_delay = float(cfg.get("rejoin_delay", 3.0) or 3.0)
            max_matches = int(cfg.get("max_matches", 600) or 600)
            lifetime = float(cfg.get("lifetime", constants.MATCH_LIFETIME) or constants.MATCH_LIFETIME)
            selected_uids = set(cfg.get("selected_uids") or [])

            if not self.accounts:
                return False, "No accounts loaded. Upload accounts.json first."

            if selected_uids:
                accounts_copy = [dict(a) for a in self.accounts if a["uid"] in selected_uids and a["status"] != "banned"]
            else:
                accounts_copy = [dict(a) for a in self.accounts if a["status"] != "banned"]

            if not accounts_copy:
                return False, "No eligible/selected IDs available."

            active_uids = {x["uid"] for x in accounts_copy}
            for a in self.accounts:
                if a["uid"] in active_uids:
                    a["status"] = "in_match"
                elif a["status"] == "available":
                    a["status"] = "off"
            self.accounts_rev += 1

            self.map_code = map_code or "Q07D64"
            self.rejoin_delay = max(0.5, rejoin_delay)
            self.max_matches = max(1, max_matches)
            self.lifetime = max(10.0, lifetime)
            self.last_error = None
            self.running = True
            self.started_at = time.time()
            self.state = bulk_app.GlobalState(self.max_matches)

        def runner():
            loop = uvloop.new_event_loop() if HAS_UVLOOP else asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self.lock:
                self.loop = loop

            async def run_wrapped():
                try:
                    raw = bulk_app.phase1_build_match_start(self.map_code)
                    tasks = [
                        asyncio.create_task(
                            bulk_app.run_account(
                                idx=i,
                                total=len(accounts_copy),
                                uid=acc["uid"],
                                pwd=acc["password"],
                                raw_match_start=raw,
                                rejoin_delay=self.rejoin_delay,
                                state=self.state,
                            )
                        )
                        for i, acc in enumerate(accounts_copy, 1)
                    ]
                    with self.lock:
                        self.task = asyncio.gather(*tasks, return_exceptions=True)
                    await self.task
                except asyncio.CancelledError:
                    self.push_log("[i] Launcher stopped by user.")
                except Exception as exc:
                    with self.lock:
                        self.last_error = str(exc)
                    self.push_log(f"[-] Launcher error: {exc}")
                finally:
                    with self.lock:
                        self.running = False
                        self.task = None
                        self.loop = None
                        for a in self.accounts:
                            if a["status"] == "in_match":
                                a["status"] = "available"
                        self.accounts_rev += 1

            try:
                loop.run_until_complete(run_wrapped())
            finally:
                loop.close()

        self.thread = threading.Thread(target=runner, daemon=True)
        self.thread.start()
        return True, f"Started {len(accounts_copy)} ID(s)"

    def stop(self):
        with self.lock:
            if not self.running:
                return False, "Launcher is not running."
            loop = self.loop
            task = self.task
            state = self.state

        if state is not None and loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(state.stop.set)
            except Exception:
                pass
        if task is not None and loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except Exception:
                pass
        self.push_log("[!] Stop signal sent to all active tasks.")
        return True, "Stopping"


CONTROLLER = LauncherController()


class UIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _is_authed(self) -> bool:
        token = self.headers.get("X-Auth-Token", "")
        return token in ACTIVE_TOKENS

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            index_path = os.path.join(BASE_DIR, "index.html")
            if not os.path.exists(index_path):
                self.send_error(404, "index.html not found")
                return
            with open(index_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if not self._is_authed():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return

        if parsed.path == "/api/status":
            self._send_json(200, CONTROLLER.get_status())
        elif parsed.path == "/api/accounts":
            self._send_json(200, CONTROLLER.get_accounts_safe())
        elif parsed.path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            since = int((qs.get("since") or ["0"])[0])
            self._send_json(200, CONTROLLER.get_logs(since))
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json()
        except Exception as e:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
            return

        if parsed.path == "/api/login":
            u = str(body.get("username", "")).strip()
            p = str(body.get("password", "")).strip()
            if u == AUTH_USER and p == AUTH_PASS:
                tok = secrets.token_hex(24)
                ACTIVE_TOKENS.add(tok)
                self._send_json(200, {"ok": True, "token": tok, "username": u})
            else:
                self._send_json(401, {"ok": False, "error": "Invalid username or password"})
            return

        if parsed.path == "/api/logout":
            tok = self.headers.get("X-Auth-Token", "")
            ACTIVE_TOKENS.discard(tok)
            self._send_json(200, {"ok": True})
            return

        if not self._is_authed():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return

        if parsed.path == "/api/accounts":
            entries = body.get("accounts", body) if isinstance(body, dict) else body
            if not isinstance(entries, list):
                self._send_json(400, {"ok": False, "error": "Expected a list of accounts"})
                return
            count = CONTROLLER.set_accounts(entries)
            res = CONTROLLER.get_accounts_safe()
            res["ok"] = True
            res["count"] = count
            self._send_json(200, res)
        elif parsed.path == "/api/start":
            ok_flag, msg = CONTROLLER.start(body)
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        elif parsed.path == "/api/stop":
            ok_flag, msg = CONTROLLER.stop()
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        else:
            self._send_json(404, {"ok": False, "error": "Unknown endpoint"})


def main():
    env = detect_environment()
    default_host = "0.0.0.0" if env in ("Linux VPS", "Termux") else "127.0.0.1"
    parser = argparse.ArgumentParser(description="Craftland Ultra Pro Web UI")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    sys.stdout = LogCapture(sys.stdout, CONTROLLER)
    sys.stderr = LogCapture(sys.stderr, CONTROLLER)

    server = ReusableThreadingHTTPServer((args.host, args.port), UIHandler)
    local_ip = get_local_ip()
    print(f"[+] Environment: {env} | uvloop: {'ON' if HAS_UVLOOP else 'OFF'}")
    print(f"[+] Login: {AUTH_USER} / {AUTH_PASS}")
    print(f"[+] Local URL:   http://127.0.0.1:{args.port}")
    if args.host == "0.0.0.0":
        print(f"[+] Network URL: http://{local_ip}:{args.port}")

    if not args.no_browser and env in ("Windows", "macOS", "Linux Desktop"):
        threading.Timer(0.6, lambda: webbrowser.open(f"http://127.0.0.1:{args.port}")).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[i] Shutting down UI server...")
        CONTROLLER.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
