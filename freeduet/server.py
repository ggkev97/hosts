#!/usr/bin/env python3
"""FreeDuet: use any tablet/phone browser as an extra display.

Capture a region of the desktop with ffmpeg, stream it as MJPEG over HTTP,
and forward touch/mouse events back to the host (Linux: xdotool).

    python3 server.py --region 1920x1080+1920+0 --fps 60 --quality 4

Pair with a real extended-desktop region (Linux: `xrandr --setmonitor`, or a
dummy HDMI plug; Windows: a virtual display driver; macOS: BetterDisplay).
"""
import argparse
import json
import platform
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).parent / "web"


class Capture(threading.Thread):
    """Runs ffmpeg and keeps the most recent JPEG frame for all clients."""

    def __init__(self, w, h, x, y, fps, quality, display):
        super().__init__(daemon=True)
        self.w, self.h, self.x, self.y = w, h, x, y
        self.fps, self.quality, self.display = fps, quality, display
        self.cond = threading.Condition()
        self.frame = None
        self.seq = 0

    def source_args(self):
        sysname = platform.system()
        if sysname == "Linux":
            src = ["-f", "x11grab", "-framerate", str(self.fps),
                   "-video_size", f"{self.w}x{self.h}",
                   "-i", f"{self.display}+{self.x},{self.y}"]
        elif sysname == "Windows":
            src = ["-f", "gdigrab", "-framerate", str(self.fps),
                   "-offset_x", str(self.x), "-offset_y", str(self.y),
                   "-video_size", f"{self.w}x{self.h}", "-i", "desktop"]
        elif sysname == "Darwin":
            src = ["-f", "avfoundation", "-framerate", str(self.fps),
                   "-capture_cursor", "1", "-i", "1:none",
                   "-vf", f"crop={self.w}:{self.h}:{self.x}:{self.y}"]
        else:
            sys.exit(f"unsupported platform {sysname}")
        return ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer"] + src

    def cmd(self):
        return self.source_args() + ["-q:v", str(self.quality), "-f", "image2pipe",
                                     "-vcodec", "mjpeg", "pipe:1"]

    def run(self):
        proc = subprocess.Popen(self.cmd(), stdout=subprocess.PIPE)
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                sys.exit("ffmpeg exited (is the display/region valid?)")
            buf += chunk
            while True:
                s = buf.find(b"\xff\xd8")
                e = buf.find(b"\xff\xd9", s + 2) if s >= 0 else -1
                if s < 0 or e < 0:
                    break
                with self.cond:
                    self.frame = buf[s:e + 2]
                    self.seq += 1
                    self.cond.notify_all()
                buf = buf[e + 2:]


class H264Capture(Capture):
    """H.264 in fragmented MP4 (for Media Source Extensions in the browser).

    Keeps the init segment (ftyp+moov) for late joiners; each moof+mdat pair is
    one keyframe-aligned fragment.
    """

    def __init__(self, *a, encoder="libx264", bitrate="8M"):
        super().__init__(*a)
        self.encoder, self.bitrate = encoder, bitrate
        self.init = None
        self.codec = None

    def cmd(self):
        enc = (["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency"]
               if self.encoder == "libx264" else ["-c:v", self.encoder])
        return self.source_args() + ["-pix_fmt", "yuv420p"] + enc + [
            "-b:v", self.bitrate, "-g", str(max(1, self.fps // 2)),
            "-bf", "0", "-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]

    def run(self):
        proc = subprocess.Popen(self.cmd(), stdout=subprocess.PIPE)
        buf, boxes = b"", []
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                sys.exit("ffmpeg exited (is the display/region valid?)")
            buf += chunk
            while len(buf) >= 8:
                size = int.from_bytes(buf[:4], "big")
                if size < 8 or len(buf) < size:
                    break
                kind, box, buf = buf[4:8], buf[:size], buf[size:]
                if self.init is None:
                    boxes.append(box)
                    if kind == b"moov":
                        self.init = b"".join(boxes)
                        i = self.init.find(b"avcC")
                        self.codec = "avc1." + self.init[i + 5:i + 8].hex() if i >= 0 else "avc1.42E01F"
                        boxes = []
                    continue
                boxes.append(box)
                if kind == b"mdat":  # moof+mdat complete = one fragment
                    with self.cond:
                        self.frame = b"".join(boxes)
                        self.seq += 1
                        self.cond.notify_all()
                    boxes = []


def inject(cap, ev, token_ok=True):
    """Translate normalized (0..1) client events to host input."""
    if platform.system() != "Linux" or not shutil.which("xdotool"):
        return
    px = cap.x + round(max(0, min(1, float(ev["x"]))) * (cap.w - 1))
    py = cap.y + round(max(0, min(1, float(ev["y"]))) * (cap.h - 1))
    t = ev.get("type")
    run = lambda *a: subprocess.run(["xdotool", *a], check=False)
    if t == "move":
        run("mousemove", str(px), str(py))
    elif t == "down":
        run("mousemove", str(px), str(py), "mousedown", "1")
    elif t == "up":
        run("mouseup", "1")
    elif t == "scroll":
        run("click", "4" if float(ev.get("dy", 0)) < 0 else "5")


def make_handler(cap, token):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def authed(self):
            return not token or self.headers.get("X-Token") == token or \
                f"t={token}" in self.path

        def do_GET(self):
            if not self.authed():
                self.send_error(401)
                return
            path = self.path.split("?")[0]
            if path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type",
                                 "multipart/x-mixed-replace; boundary=f")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                last = -1
                try:
                    while True:
                        with cap.cond:
                            cap.cond.wait_for(lambda: cap.seq != last, 5)
                            frame, last = cap.frame, cap.seq
                        if frame is None:
                            continue
                        self.wfile.write(
                            b"--f\r\nContent-Type: image/jpeg\r\nContent-Length: "
                            + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    return
            if path == "/h264" and isinstance(cap, H264Capture):
                with cap.cond:
                    cap.cond.wait_for(lambda: cap.init is not None, 10)
                if cap.init is None:
                    self.send_error(503)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("X-Codec", cap.codec)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                last = cap.seq  # join at the next keyframe fragment
                try:
                    self.wfile.write(cap.init)
                    while True:
                        with cap.cond:
                            cap.cond.wait_for(lambda: cap.seq != last, 5)
                            frag, last = cap.frame, cap.seq
                        self.wfile.write(frag)
                except (BrokenPipeError, ConnectionResetError):
                    return
            if path == "/mode":
                body = b"h264" if isinstance(cap, H264Capture) else b"mjpeg"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            f = WEB / ("index.html" if path == "/" else path.lstrip("/"))
            if f.is_file() and WEB in f.resolve().parents:
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html" if f.suffix == ".html"
                                 else "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.authed():
                self.send_error(401)
                return
            n = int(self.headers.get("Content-Length", 0))
            try:
                for ev in json.loads(self.rfile.read(n)):
                    inject(cap, ev)
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            self.send_response(204)
            self.end_headers()

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--region", default="1280x720+0+0",
                    help="WxH+X+Y of desktop area to share")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--quality", type=int, default=5, help="JPEG q:v, 2=best 31=worst")
    ap.add_argument("--codec", choices=["mjpeg", "h264"], default="mjpeg",
                    help="h264 uses far less bandwidth (needs a browser with H.264 MSE)")
    ap.add_argument("--encoder", default="libx264",
                    help="h264 encoder: libx264, h264_nvenc, h264_vaapi, ...")
    ap.add_argument("--bitrate", default="8M", help="h264 bitrate")
    ap.add_argument("--display", default=":0.0", help="X11 display (Linux)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--token", default="", help="optional shared secret")
    ap.add_argument("--bind", default="0.0.0.0")
    a = ap.parse_args()

    m = re.fullmatch(r"(\d+)x(\d+)\+(\d+)\+(\d+)", a.region)
    if not m:
        sys.exit("--region must look like 1920x1080+0+0")
    w, h, x, y = map(int, m.groups())
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found on PATH")

    args = (w, h, x, y, a.fps, a.quality, a.display)
    cap = (H264Capture(*args, encoder=a.encoder, bitrate=a.bitrate)
           if a.codec == "h264" else Capture(*args))
    cap.start()
    srv = ThreadingHTTPServer((a.bind, a.port), make_handler(cap, a.token))
    suffix = f"/?t={a.token}" if a.token else "/"
    print(f"Open http://<this-computer-ip>:{a.port}{suffix} on your tablet")
    srv.serve_forever()


if __name__ == "__main__":
    main()
