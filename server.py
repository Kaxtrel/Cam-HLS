#!/usr/bin/env python3
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BASE_DIR = Path("/root/work/cam-hls")
HLS_DIR = Path("/run/cam-hls")
WWW_DIR = BASE_DIR / "www"
ICON_FILE = WWW_DIR / "cavy.ico"
CONTROL = BASE_DIR / "ffmpeg-control"
CHAT_DIR = BASE_DIR / "chat"
CHAT_FILE = CHAT_DIR / "messages.jsonl"

HOST = "0.0.0.0"
PORT = 8080

IDLE_SECONDS = 90
PLAYLIST_WAIT_SECONDS = 30
PLAYLIST_MIN_SEGMENTS = 3
VIEWER_TTL_SECONDS = 45
CHAT_MAX_BYTES = 16 * 1024
CHAT_MAX_MESSAGE_CHARS = 500
CHAT_READ_LIMIT = 50

PLAYLIST = HLS_DIR / "cam.m3u8"
LAST_ACCESS = HLS_DIR / ".last_access"
PID_FILE = HLS_DIR / "ffmpeg.pid"
SEGMENT_RE = re.compile(r"^/cam\d+\.(ts|m4s)$")
CONTROL_LOCK = threading.Lock()
VIEWERS_LOCK = threading.Lock()
VIEWERS = {}
CHAT_LOCK = threading.Lock()


def run_control(action):
    try:
        result = subprocess.run(
            [str(CONTROL), action],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)

    if result.returncode == 0:
        return True, ""

    message = (result.stderr or result.stdout).strip()
    return False, message or f"{CONTROL} {action} exited with {result.returncode}"


def mark_active():
    HLS_DIR.mkdir(parents=True, exist_ok=True)
    LAST_ACCESS.write_text(f"{time.time():.3f}\n")


def prune_viewers(now=None):
    now = now or time.time()
    for client, last_seen in list(VIEWERS.items()):
        if now - last_seen > VIEWER_TTL_SECONDS:
            VIEWERS.pop(client, None)


def mark_viewer(client):
    now = time.time()
    with VIEWERS_LOCK:
        prune_viewers(now)
        VIEWERS[client] = now


def viewer_count():
    with VIEWERS_LOCK:
        prune_viewers()
        return len(VIEWERS)


def normalize_chat_text(value):
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"<[^>]*>", "", text)
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)[:CHAT_MAX_MESSAGE_CHARS].strip()


def read_chat_messages(limit=CHAT_READ_LIMIT):
    try:
        raw = CHAT_FILE.read_text(encoding="utf-8")
    except OSError:
        return []

    messages = []
    for line in raw.splitlines()[-max(limit * 2, limit):]:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if {"ts", "ip"} <= message.keys():
            text = message.get("text")
            if text is None:
                text = re.sub(r"<[^>]+>", "", str(message.get("html", "")))
            message["text"] = normalize_chat_text(text)
            if message["text"]:
                messages.append(message)

    return sorted(messages, key=lambda item: item["ts"], reverse=True)[:limit]


def append_chat_message(message):
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    with CHAT_LOCK:
        with CHAT_FILE.open("a", encoding="utf-8") as file:
            file.write(f"{line}\n")


def ffmpeg_process_exists(pid):
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_text(errors="ignore")
    except OSError:
        return False

    return "ffmpeg" in cmdline


def current_ffmpeg_pid():
    try:
        pid = int(PID_FILE.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None

    if ffmpeg_process_exists(pid):
        return pid

    PID_FILE.unlink(missing_ok=True)
    return None


def ensure_stream_running():
    with CONTROL_LOCK:
        if current_ffmpeg_pid() is not None:
            return True, ""

        return run_control("start")


def stop_stream_if_idle():
    with CONTROL_LOCK:
        if current_ffmpeg_pid() is None:
            cleanup_hls_files()
            return

        last = LAST_ACCESS.stat().st_mtime if LAST_ACCESS.exists() else 0
        if time.time() - last <= IDLE_SECONDS:
            return

        ok, _message = run_control("stop")
        if ok or current_ffmpeg_pid() is None:
            cleanup_hls_files()
            return


def cleanup_hls_files():
    for pattern in ("cam*.ts", "cam*.m4s"):
        for path in HLS_DIR.glob(pattern):
            path.unlink(missing_ok=True)
    PLAYLIST.unlink(missing_ok=True)
    (HLS_DIR / "init.mp4").unlink(missing_ok=True)


def playlist_has_enough_segments():
    try:
        if PLAYLIST.stat().st_size == 0:
            return False
        content = PLAYLIST.read_text(errors="ignore")
    except OSError:
        return False

    return content.count("#EXTINF:") >= PLAYLIST_MIN_SEGMENTS


def wait_for_playlist():
    deadline = time.time() + PLAYLIST_WAIT_SECONDS
    while time.time() < deadline:
        if playlist_has_enough_segments():
            return True
        if current_ffmpeg_pid() is None:
            return False
        time.sleep(0.25)

    try:
        return PLAYLIST.stat().st_size > 0
    except OSError:
        return False


def cleanup_loop():
    while True:
        time.sleep(5)
        stop_stream_if_idle()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CamHLS/1.0"
    sys_version = ""

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def request_path(self):
        return urlsplit(self.path).path

    def query(self):
        return parse_qs(urlsplit(self.path).query)

    def client_id(self):
        forwarded = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()

        return self.client_address[0]

    def send_file(self, path, content_type, head_only=False):
        try:
            source = path.open("rb")
        except OSError:
            self.send_text(404, "not found\n", head_only=head_only)
            return

        with source:
            size = os.fstat(source.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            if head_only:
                return

            try:
                shutil.copyfileobj(source, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_text(self, status, body, head_only=False):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if head_only:
            return

        self.wfile.write(payload)

    def send_json(self, status, data, head_only=False):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if head_only:
            return

        self.wfile.write(payload)

    def do_HEAD(self):
        self.route_request(head_only=True)

    def do_GET(self):
        self.route_request(head_only=False)

    def do_POST(self):
        self.route_request(head_only=False)

    def route_request(self, head_only=False):
        path = self.request_path()

        if path in ("/", "/index.html"):
            self.send_file(WWW_DIR / "index.html", "text/html; charset=utf-8", head_only)
            return

        if path in ("/favicon.ico", "/cavy.ico"):
            self.send_file(ICON_FILE, "image/x-icon", head_only=head_only)
            return

        if path == "/viewers":
            self.send_json(200, {"viewers": viewer_count()}, head_only=head_only)
            return

        if path == "/chat/messages":
            if self.command == "POST":
                self.handle_chat_post()
                return

            limit = self.query().get("limit", [str(CHAT_READ_LIMIT)])[0]
            try:
                limit = min(max(int(limit), 1), 100)
            except ValueError:
                limit = CHAT_READ_LIMIT
            self.send_json(200, {"messages": read_chat_messages(limit)}, head_only=head_only)
            return

        if path == "/cam.m3u8":
            if head_only:
                self.send_file(PLAYLIST, "application/vnd.apple.mpegurl", head_only=True)
                return

            self.serve_playlist(head_only)
            return

        if path == "/init.mp4":
            self.send_file(HLS_DIR / "init.mp4", "video/mp4", head_only)
            return

        if SEGMENT_RE.match(path):
            if head_only:
                self.send_segment_file(path, head_only=True)
                return

            self.serve_segment(path, head_only)
            return

        self.send_text(404, "not found\n", head_only=head_only)

    def serve_playlist(self, head_only=False):
        mark_active()
        mark_viewer(self.client_id())
        ok, message = ensure_stream_running()
        if not ok:
            self.send_text(503, f"stream start failed: {message}\n", head_only=head_only)
            return

        if not wait_for_playlist():
            self.send_text(503, "playlist is not ready\n", head_only=head_only)
            return

        self.send_file(PLAYLIST, "application/vnd.apple.mpegurl", head_only)

    def serve_segment(self, path, head_only=False):
        mark_active()
        mark_viewer(self.client_id())
        ok, message = ensure_stream_running()
        if not ok:
            self.send_text(503, f"stream start failed: {message}\n", head_only=head_only)
            return

        self.send_segment_file(path, head_only)

    def send_segment_file(self, path, head_only=False):
        content_type = "video/iso.segment" if path.endswith(".m4s") else "video/mp2t"
        self.send_file(HLS_DIR / path.lstrip("/"), content_type, head_only)

    def handle_chat_post(self):
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError:
            length = 0

        if length <= 0 or length > CHAT_MAX_BYTES:
            self.send_text(400, "invalid message\n")
            return

        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_text(400, "invalid json\n")
            return

        text = normalize_chat_text(payload.get("text", ""))
        if not text:
            self.send_text(400, "empty message\n")
            return

        message = {
            "ts": time.time(),
            "ip": self.client_id(),
            "text": text,
        }
        append_chat_message(message)
        self.send_json(201, {"message": message})


class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True


def main():
    HLS_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=cleanup_loop, daemon=True).start()

    with ReusableThreadingTCPServer((HOST, PORT), Handler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
