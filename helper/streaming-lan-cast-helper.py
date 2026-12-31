#!/usr/bin/env python3
"""
streaming-lan-cast-helper.py

Grab a live stream that streamlink supports and play it on a renderer on the
local network (a smart TV, an AV receiver, a media player). Two delivery paths,
picked per device:

DLNA/UPnP push (--proxy): serve the stream as live MPEG-TS from OUR OWN HTTP
server and push it to a UPnP AVTransport renderer (SetAVTransportURI + Play), so
the TV sees a true LIVE, non-seekable stream:
  - no Content-Length, no Range/seek support  -> the TV won't show a recorded-video
    scrub bar that strands you behind live
  - contentFeatures.dlna.org: DLNA.ORG_OP=00   -> advertised live on the HTTP
    response itself (the renderer reads this; the DIDL flags are often ignored)
  - each TV (re)connect launches a FRESH streamlink at the live edge -> pause &
    reconnect resyncs to live automatically

Google Cast (--cast, Chromecast / Android TV): an authenticating HLS reverse-proxy
serves the source to a branded Cast receiver, whose native player handles playback,
driven over the Cast protocol via pychromecast.

The control server (--serve) is what the browser extension talks to: it discovers
both kinds of renderer and launches the matching path per cast.

Usage:
  python streaming-lan-cast-helper.py <stream-url> --proxy            # push to a DLNA renderer
  python streaming-lan-cast-helper.py <stream-url> --proxy --low-latency
  python streaming-lan-cast-helper.py <stream-url> --proxy --quality 720p60
  python streaming-lan-cast-helper.py <stream-url> --cast --tv <ip>   # send to a Google Cast device
  python streaming-lan-cast-helper.py --serve        # control server for the extension
  python streaming-lan-cast-helper.py --stop
"""

# Table of contents (top-level sections, in file order):
#   1. Process spawning and shared helpers
#   2. PID management and proxy liveness
#   3. Cast-state persistence
#   4. Per-install auth token
#   5. DLNA discovery and device description
#   6. Device cache, stream metadata and sanitising
#   7. UPnP AVTransport SOAP and DIDL control
#   8. Live MPEG-TS HTTP server (DLNA push)
#   9. Google Cast (Chromecast / Android TV)
#  10. Control server for the browser extension
#  11. Entry point and argument dispatch (main)

import argparse
import hashlib
import getpass
import gzip
import html
import http.server
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import atexit
import errno as errno_mod
import datetime
import shutil
import urllib.parse
import urllib.request
from collections import OrderedDict

HELPER_VERSION = "0.5.17.5"  # paired Remote helper and extension release
DEFAULT_URL = ""           # the extension passes the stream URL per cast
DEFAULT_TV = ""            # the extension passes the chosen renderer's IP per cast
DMR_PORT = 9197
AVT = "urn:schemas-upnp-org:service:AVTransport:1"
PIDFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy.pid")
STATEFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-state.json")  # survives --serve restarts
PROXY_LOG = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-cast.log")  # last cast proxy's output (debug)
PROXY_ERR_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-error.json")  # proxy->control: source expired (410/403)
PROXY_CTL_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-ctl.json")    # control->proxy: switch the cast between live and the recording
PROXY_NOLIVE_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-nolive")         # proxy->control: this cast has no live edge to return to
PROXY_SEEK_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-seekable")         # proxy->control: this cast carries its own timeline, so it can be moved through
PROXY_ENDED_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-ended.json")      # proxy->control: VOD episode reached natural end (for auto-play next)
PROXY_STATE_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-state.json")  # proxy->control: latest TV state/pos/dur to avoid duplicate SOAP storms
# The live stream this cast is replaying and where from. Held here because the playlist is served on
# one thread and re-anchored on another, and both have to agree on which moment the cast starts at.
_REPLAY = {"anchor": None, "t0": 0.0, "gd": 0, "window": 43200.0,
           "live": 0, "at": 0.0, "text": "",
           # a growing recording served as one open window: its media playlist url, the open
           # listing last built from it, when, and the span it covered then
           "rec": "", "rec_text": "", "rec_at": 0.0, "rec_dur": 0.0,
           # the window stitched to the live edge: the recording up to its edge when the cast
           # started (base), then every live segment seen since, kept by sequence number (tail);
           # tail_seq is the last sequence the source has listed
           "stitch": False, "base": None, "tail": None, "tail_seq": -1}
# When this proxy last finished handing the receiver a segment. Segments leaving the proxy are the
# one account of a load making progress that does not depend on the receiver's own reading of it.
_SEG_SERVED = {"at": 0.0}
# The last report of the page's player the popup sent along with a ping (see _ping).
_PAGE_NOTE = {"last": ""}
TOKEN_DIR = os.path.join(os.path.expanduser("~"), ".streaming-lan-cast")
YTDLP_STAMP = os.path.join(TOKEN_DIR, "ytdlp-refreshed")   # touched each time _refresh_ytdlp runs
TOKEN_FILE = os.path.join(TOKEN_DIR, "token")   # per-install secret shared with the extension
LOGFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast.log")   # caster diagnostics (pythonw has no console)
LOG_MAX = 50 * 1024 * 1024   # at this size the log rotates to LOGFILE.old (fresh log, never mixed with
                             # the old one); disk use stays bounded to ~2x this (current + one .old)
# Advertised on the HTTP response so the renderer treats it as a LIVE, non-seekable
# broadcast (OP=00 = no seek; sender-paced / sliding-window live flags).
DLNA_LIVE_CF = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=8D500000000000000000000000000000"
DLNA_VOD_CF  = "DLNA.ORG_OP=10;DLNA.ORG_CI=1;DLNA.ORG_FLAGS=01700000000000000000000000000000"
MIME = "video/mpeg"
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0   # CREATE_NO_WINDOW on Windows; 0 (no-op) on macOS/Linux
FROZEN = getattr(sys, "frozen", False)    # True inside the PyInstaller bundle (single-exe build)

# --- Process spawning and shared helpers -------------------------------------
# On Linux, ask the kernel to kill our long-running children (ffmpeg/streamlink) if THIS process
# dies by any means, even SIGKILL or a crash, which run no Python cleanup. Without this an ffmpeg
# that writes to files (not a pipe) never notices the helper died and leaks as an orphan.
try:
    import ctypes
    _LIBC = ctypes.CDLL("libc.so.6", use_errno=True) if sys.platform.startswith("linux") else None
except Exception:
    _LIBC = None

def _set_pdeathsig():
    """preexec_fn: PR_SET_PDEATHSIG=SIGKILL so the child can't outlive us. Linux-only; elsewhere the
    atexit/finally cleanups (which DO run on SIGTERM/normal exit) are the backstop."""
    if _LIBC is not None:
        _LIBC.prctl(1, signal.SIGKILL, 0, 0, 0)   # 1 = PR_SET_PDEATHSIG

_PDEATHSIG = _set_pdeathsig if _LIBC is not None else None


def _streamlink_cmd(*args):
    """Command to run streamlink. As a frozen .exe there's no `python -m streamlink`, so
    re-invoke this same executable with a shim flag that dispatches to the bundled
    streamlink CLI (handled at the top of main())."""
    if FROZEN:
        return [sys.executable, "--__sl", *args]
    if IS_WIN:
        return [sys.executable, os.path.abspath(__file__), "--__sl", *args]
    return [sys.executable, "-m", "streamlink", *args]


def _child_python():
    """Interpreter to spawn child python processes with. On Windows prefer
    pythonw.exe (no console); on macOS/Linux just use the current interpreter."""
    exe = sys.executable or "python3"
    if IS_WIN and exe.lower().endswith("python.exe"):
        w = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(w):
            return w
    return exe


HISTORY = os.path.join(TOKEN_DIR, "progress.json")
EVENTS = os.path.join(TOKEN_DIR, "events.jsonl")
PREFS = os.path.join(TOKEN_DIR, "recovery.json")
CAPTIONS = os.path.join(TOKEN_DIR, "captions.srt")
LAST_CAPTIONS = os.path.join(TOKEN_DIR, "last-captions.srt")
LAST_CAST_FILE = os.path.join(TOKEN_DIR, "last-cast.json")
REMOTE_TOKEN_FILE = os.path.join(TOKEN_DIR, "remote-token")
REMOTE_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "remote.html")
DEFAULT_REMOTE_PORT = 9989
STANDBY_AWAKE_SECS = 20 * 60
STANDBY_EXTEND_SECS = 10 * 60
STANDBY_MAX_SECS = 45 * 60
_caption = b""
_event_lock = threading.Lock()


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(path, value):
    fd, tmp = tempfile.mkstemp(dir=TOKEN_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    finally:
        _safe_unlink(tmp)


# Keep original cue times (integer milliseconds) separate from the per-track
# delay. Moving a track earlier and then back must never lose its first lines.
SUBTITLE_LIMIT = 2 * 1024 * 1024
SUBTITLE_BODY_LIMIT = 6 * 1024 * 1024
_SUB_TIME = r"(?:(?:\d{1,3}):)?\d{1,2}:\d{2}[.,]\d{1,3}"
_SUB_TIMING = re.compile(rf"^({_SUB_TIME})[ \t]+-->[ \t]+({_SUB_TIME})(?:[ \t].*)?$")


def _cue_ms(value):
    parts = value.replace(",", ".").split(":")
    seconds, fraction = parts.pop().split(".")
    minutes = int(parts.pop())
    if minutes > 59 or int(seconds) > 59:
        raise ValueError("Invalid subtitle timestamp.")
    return (((int(parts[0]) if parts else 0) * 60 + minutes) * 60 + int(seconds)) * 1000 + int(fraction.ljust(3, "0"))


def _parse_subtitles(text):
    if not isinstance(text, str) or len(text.encode()) > SUBTITLE_LIMIT or "\0" in text:
        raise ValueError("Choose a UTF-8 subtitle file up to 2 MiB.")
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    if re.search(r"(?im)^\[events\]\s*$", text):
        for line in text.splitlines():
            if not line.lower().startswith("dialogue:"):
                continue
            fields = line.split(",", 9)
            if len(fields) != 10 or not all(re.fullmatch(_SUB_TIME, t.strip()) for t in fields[1:3]):
                continue
            body = re.sub(r"\{[^{}]*\}", "", fields[9]).replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
            if body.strip():
                cues.append([_cue_ms(fields[1].strip()), _cue_ms(fields[2].strip()), body])
    else:
        for block in re.split(r"\n[ \t]*\n", text):
            lines = block.strip().split("\n")
            if lines[0].startswith(("NOTE ", "NOTE\t")) or lines[0] in ("NOTE", "STYLE", "REGION"):
                continue
            for i, line in enumerate(lines[:2]):
                m = _SUB_TIMING.fullmatch(line.strip())
                if m and len(lines) > i + 1:
                    body = "\n".join(lines[i+1:])
                    body = html.unescape(re.sub(r"<[^<>\n]{1,256}>", "", body))
                    if body.strip():
                        cues.append([_cue_ms(m[1]), _cue_ms(m[2]), body])
                    break
    return cues


def _subtitle_track(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid subtitle track.")
    label = raw.get("label", "Subtitles")
    delay = raw.get("delay", 0)
    if not isinstance(label, str) or type(delay) is not int or abs(delay) > 3600000:
        raise ValueError("Use a subtitle delay within one hour.")
    cues = _parse_subtitles(raw["text"]) if "text" in raw else raw.get("cues")
    if not isinstance(cues, list) or not 1 <= len(cues) <= 15000:
        raise ValueError("Choose a track with 1 to 15,000 readable subtitle lines.")
    clean = []
    for i, cue in enumerate(cues):
        if not isinstance(cue, list) or len(cue) != 3:
            raise ValueError("Invalid subtitle line.")
        start, end, text = cue
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= 360000000
                or not isinstance(text, str) or not text.strip() or len(text) > 4096 or "\0" in text):
            raise ValueError(f"Check the text and start/end times on line {i+1}.")
        clean.append([start, end, re.sub(r"\n(?:[ \t]*\n)+", "\n", text.replace("\r", "").strip())])
    clean.sort(key=lambda c: c[0])
    track = {"label": " ".join(label.split())[:80] or "Subtitles", "delay": delay, "cues": clean}
    if len(json.dumps(track, ensure_ascii=False).encode()) > SUBTITLE_LIMIT:
        raise ValueError("This subtitle track is too large.")
    return track


def _subtitle_catalog(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid subtitles.")
    tracks = raw.get("tracks", [])
    selected = raw.get("selected", -1)
    mode, size = raw.get("mode", "native"), raw.get("size", "medium")
    if not isinstance(tracks, list) or len(tracks) > 12:
        raise ValueError("Keep up to 12 subtitle tracks per video.")
    if (type(selected) is not int or not -1 <= selected < len(tracks)
            or mode not in ("native", "burn") or size not in ("small", "medium", "large")):
        raise ValueError("Invalid subtitle selection.")
    catalog = dict(revision=secrets.token_hex(12), selected=selected, mode=mode, size=size,
                   tracks=[_subtitle_track(t) for t in tracks])
    if len(json.dumps(catalog, ensure_ascii=False).encode()) > 5 * 1024 * 1024:
        raise ValueError("Keep the subtitle collection under 5 MiB.")
    return catalog


def _subtitle_bytes(track, vtt=False):
    def stamp(ms):
        seconds, fraction = divmod(ms, 1000)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02}:{minutes:02}:{seconds:02}{'.' if vtt else ','}{fraction:03}"
    blocks = []
    for start, end, text in track["cues"]:
        start, end = max(0, start + track["delay"]), end + track["delay"]
        if end <= 0:
            continue
        if vtt:
            text = html.escape(text, quote=False)
        blocks.append(f"{len(blocks)+1}\n{stamp(start)} --> {stamp(end)}\n{text}\n")
    if not blocks:
        raise ValueError("This delay would hide every subtitle.")
    body = ("WEBVTT\n\n" if vtt else "") + "\n".join(blocks)
    return body.replace("\n", "\r\n").encode("utf-8" if vtt else "utf-8-sig")


def _subtitle_output(catalog, kind, media, src_kind, src_vod):
    if catalog["selected"] < 0:
        return b""
    track = catalog["tracks"][catalog["selected"]]
    if catalog["mode"] == "burn":
        dash = media and src_vod and _proto_target(media, src_kind).startswith("dash://")
        if kind != "dlna" or not (dash or (media and src_kind == "hls" and src_vod)):
            raise ValueError("Burn-in needs an on-demand DLNA HLS or DASH video. Choose TV native.")
        ff = _ffmpeg_bin()
        if not ff or not _dash_encoder(ff):
            raise ValueError("Burn-in needs FFmpeg with an H.264 encoder.")
        try:
            filters = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True,
                                     timeout=5, creationflags=NO_WINDOW).stdout
        except (OSError, subprocess.TimeoutExpired):
            filters = b""
        if b" subtitles " not in filters:
            raise ValueError("Burn-in needs FFmpeg with the libass subtitles filter.")
    return _subtitle_bytes(track, vtt=kind == "cast")


def _write_subtitle(path, data):
    fd, tmp = tempfile.mkstemp(dir=TOKEN_DIR)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.replace(tmp, path)
    finally:
        _safe_unlink(tmp)


def _stage_subtitles(extra, catalog, data):
    if data:
        _write_subtitle(LAST_CAPTIONS, data)
        if catalog["mode"] == "burn":
            extra.extend(["--burn-subtitles", catalog["size"]])
        else:
            _write_subtitle(CAPTIONS, data)
            extra.append("--captions")
    else:
        _safe_unlink(LAST_CAPTIONS)
    if "--captions" not in extra:
        _safe_unlink(CAPTIONS)


def _key(url):
    return hashlib.sha256(url.encode()).hexdigest()


def event(name, **metrics):
    # Only controlled names and numeric metrics. Never export raw upstream errors or URLs.
    record = dict(time=time.strftime("%Y-%m-%dT%H:%M:%S%z"), pid=os.getpid(), event=name)
    record.update({k:v for k,v in metrics.items() if isinstance(v, (int, float))})
    try:
        with _event_lock:
            if os.path.isfile(EVENTS) and os.path.getsize(EVENTS) > 2_000_000:
                os.replace(EVENTS, EVENTS + ".old")
            with open(EVENTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
    except OSError:
        pass


_events_cache = {"key": None, "rows": []}


def _cast_events(pid):
    """Bound popup reads and exclude other sessions, URLs and request headers."""
    if not pid:
        return []
    try:
        st = os.stat(EVENTS)
        ckey = (EVENTS, pid, st.st_size, st.st_mtime_ns)
        if _events_cache["key"] == ckey:
            return list(_events_cache["rows"])
        with open(EVENTS, "rb") as f:
            f.seek(max(0, st.st_size - 16384))
            if f.tell():
                f.readline()
            rows = [json.loads(line) for line in f if line.endswith(b"\n")]
        result = []
        for row in reversed(rows):
            if row.get("pid") != pid:
                continue
            result.append(row)
            if row["event"] == "proxy-start":
                break
        result.reverse()
        _events_cache["key"] = ckey
        _events_cache["rows"] = result
        return list(result)
    except (OSError, ValueError, KeyError):
        return []


def _checkpoint(url, pos, dur, state, retries):
    if not dur or not (0 < pos <= dur):
        return
    try:
        history = _load(HISTORY)
        history.pop(_key(url), None)
        history[_key(url)] = dict(pos=pos, dur=dur, state=state, retries=retries,
                                  ts=time.time(), pid=os.getpid())
        _save(HISTORY, dict(list(history.items())[-50:]))
    except OSError:
        event("checkpoint-write-error")


def _same_track(ctrl, url):
    try:
        response = soap(ctrl, "GetPositionInfo", "<InstanceID>0</InstanceID>")
        track = re.search(r"<TrackURI>(.*?)</TrackURI>", response)
        return bool(track and html.unescape(track[1]) == url)
    except Exception:
        return False


def log(msg):
    # Truncated FFmpeg errors can start halfway through a signed media URL.
    msg = re.sub(r"\S*\?\S*=\S*", "[redacted]", str(msg))
    msg = re.sub(r"(?i)(?:https?|hls)://\S+|(?:cookie|authorization|token)\s*[:=].*|[A-Za-z0-9_-]{28,}", "[redacted]", str(msg))
    try:
        print(f"[cast] {msg}", flush=True)
    except Exception:
        pass  # no console (e.g. launched via pythonw)
    try:
        # At the cap, rotate the full log aside to LOGFILE.old (replacing any previous .old) so a fresh
        # log starts and old lines never mix with new ones. os.replace is atomic, so concurrent writers
        # at worst rotate a small fresh file twice.
        try:
            if os.path.getsize(LOGFILE) >= LOG_MAX:
                os.replace(LOGFILE, LOGFILE + ".old")
        except OSError:
            pass
        # create owner-only (0600): the log lives in the shared temp dir and can carry media
        # URLs, so don't leave it world-readable for other local users.
        fd = os.open(LOGFILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] [{HELPER_VERSION}] {msg}\n")
    except Exception:
        pass


def _rotate_log_on_version_change():
    """When a new helper version starts, archive the previous version's log to LOGFILE.old (replacing
    any existing .old) so an update never mixes old and new logs. The change is read from the version
    tag the last line carries; a log with no tagged line (older format, or empty) is left as is."""
    try:
        size = os.path.getsize(LOGFILE)
    except OSError:
        return
    if size == 0:
        return
    try:
        with open(LOGFILE, "rb") as f:
            f.seek(max(0, size - 4096))                     # the last line is enough to read the version
            tail = f.read().decode("utf-8", "replace").splitlines()
        last = next((ln for ln in reversed(tail) if ln.strip()), "")
        m = re.search(r"\[\d+\]\s+\[([^\]]+)\]", last)      # HH:MM:SS [pid] [ver] msg
        if m and m.group(1) != HELPER_VERSION:
            os.replace(LOGFILE, LOGFILE + ".old")
    except Exception:
        pass


def _install_safe_url_opener():
    """Restrict urllib to HTTP(S) only. build_opener() can't do this: it only *replaces* the
    http/https defaults, leaving File/FTP/Data handlers registered, so a file:// or ftp:// URL
    we're handed (e.g. a spoofed SSDP LOCATION) would still read a local file. So build the
    OpenerDirector by hand with just the http(s) machinery + UnknownHandler -> any non-http(s)
    URL raises URLError instead, closing that SSRF / local-file-disclosure class process-wide."""
    opener = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler(), urllib.request.UnknownHandler(),
              urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
              urllib.request.HTTPRedirectHandler(), urllib.request.HTTPErrorProcessor(),
              urllib.request.HTTPDefaultErrorHandler(),
              # carry cookies across fetches: a tokenized HLS playlist often sets a session cookie
              # that its segments need. Without this the segments 404/403 (the cast HLS proxy
              # fetches them itself, unlike the DLNA path where streamlink keeps the session).
              urllib.request.HTTPCookieProcessor()):
        opener.add_handler(h)
    urllib.request.install_opener(opener)


# --- PID management and proxy liveness ---------------------------------------
def _proxy_image_name():
    """Basename of the executable a detached proxy child runs as (for PID-identity checks)."""
    return os.path.basename(sys.executable or "python").lower()


# A cast proxy's argv always contains this token (the script / frozen-exe name) AND one of the
# serving-mode flags, so we can tell a real proxy from an unrelated process that reused a PID.
PROXY_IDENT = "streaming-lan-cast-helper"
PROXY_MODE_FLAGS = ("--proxy", "--cast")   # DLNA (MPEG-TS) and Google Cast (HLS) serving modes


def _read_pidfile():
    """The pid recorded in PIDFILE, or None if absent/garbage."""
    try:
        with open(PIDFILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_pidfile(pid):
    """Record the casting proxy's pid. The CONTROL SERVER writes this synchronously the instant
    it spawns the proxy (under its state lock), so proxy_alive() is true immediately, closing
    the window where state says 'casting' but the pidfile is still empty (a /status poll there
    would read 'stopped' and tear the fresh cast down)."""
    try:
        with open(PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except OSError:
        pass


def _remove_pidfile():
    """Remove PIDFILE, but only if it still names THIS process, so a proxy exiting late can't
    delete the pidfile of a newer proxy the control server already started."""
    pid = _read_pidfile()
    if pid is not None and pid != os.getpid():
        return
    try:
        os.remove(PIDFILE)
    except OSError:
        pass


def _arm_pidfile_cleanup():
    """Write our pid to the pidfile and drop it on normal exit + on SIGTERM, so a crashed or
    signalled proxy doesn't leave a stale PID. (When the control server launched us it already
    wrote the same pid; rewriting it is idempotent.) SIGINT is left to KeyboardInterrupt so the
    existing Ctrl+C shutdown paths still run."""
    _write_pidfile(os.getpid())
    atexit.register(_remove_pidfile)

    def _term(_signum, _frame):
        _remove_pidfile()
        raise SystemExit(0)
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError, AttributeError):
        pass   # not main thread / unsupported -> atexit still covers normal exit


def _pid_cmdline(pid):
    """Best-effort command line of a pid (Linux /proc, else `ps`); '' on failure."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=3)
        return out.stdout or ""
    except Exception:
        return ""


def _pid_is_proxy(pid):
    """True only if `pid` is alive AND is one of OUR cast proxies, not merely a process that
    reused the recorded PID. Without this an old crash-leaked pidfile + PID reuse would make us
    report a phantom cast and (in kill_previous_proxy) signal an unrelated process."""
    if pid is None:
        return False
    if IS_WIN:
        # Require the PID to be a python/our-exe image (CSV-parsed); tasklist doesn't expose the
        # command line without extra tooling, so image identity is the available check here.
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, creationflags=NO_WINDOW)
        line = (out.stdout or "").strip().lower()
        if not line or "no tasks" in line:
            return False
        image = line.split('","', 1)[0].lstrip('"')   # first CSV field = image name
        return ("python" in image) or (image == _proxy_image_name())
    try:
        os.kill(pid, 0)   # 0 = existence check; EPERM => alive but another user's => not ours
    except (ProcessLookupError, PermissionError, OSError, OverflowError):
        return False      # OverflowError: garbage/out-of-range pid in a corrupt pidfile
    cmd = _pid_cmdline(pid).lower()
    return bool(cmd) and PROXY_IDENT in cmd and any(f in cmd for f in PROXY_MODE_FLAGS)


def kill_previous_proxy():
    """Stop a cast proxy from a prior run so re-running == resync to live edge. Identity-checked
    so a stale pidfile pointing at a reused PID can't make us signal an unrelated process."""
    pid = _read_pidfile()
    if pid is None or not _pid_is_proxy(pid):
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, creationflags=NO_WINDOW)  # no console flash
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    log(f"resync: stopped previous proxy (pid {pid})")


def proxy_alive():
    """True if a cast proxy from a prior run is still running (PID-identity checked, so a
    recycled PID after a crash can't masquerade as the proxy)."""
    return _pid_is_proxy(_read_pidfile())


# --- Cast-state persistence --------------------------------------------------
# Single source of truth for the cast-state shape: the fields a /status or /cast snapshot
# returns, and the empty/default record. Defined once so adding a field is a one-line edit.
_CAST_SNAP_FIELDS = ("url", "device", "name", "title", "quality")


def _empty_cast_state():
    return {"url": "", "device": "", "name": "", "title": "", "quality": "best",
            "media": "", "headers": [], "epoch": 0, "kind": "dlna", "cast": {}}


def save_cast_state(d, grace_until=0.0):
    """Persist the current cast target so a --serve restart (or crash/update) can
    recover what's playing instead of showing an empty 'casting' view."""
    try:
        tmp = STATEFILE + ".tmp"
        rec = {k: d.get(k, "") for k in _CAST_SNAP_FIELDS}
        rec["media"] = d.get("media", "")        # sniffed direct media URL (generic-site casts)
        rec["headers"] = d.get("headers", []) or []
        rec["kind"] = d.get("kind", "dlna")      # dlna (SOAP) vs cast (Chromecast) target
        rec["cast"] = d.get("cast") or {}        # cast device details (port/uuid/name/model)
        rec["grace_until"] = grace_until   # survive a restart that lands mid quality-recast
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, STATEFILE)   # atomic
    except Exception as e:
        log(f"save_cast_state failed: {type(e).__name__}: {e}")


def load_cast_state():
    """Read the persisted cast target, or None if absent/invalid."""
    try:
        with open(STATEFILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def clear_cast_state():
    try:
        os.remove(STATEFILE)
    except OSError:
        pass
    _win_cache_clear()


# --- Per-install auth token --------------------------------------------------
def load_or_create_token():
    """Per-install secret the extension must present (X-LanCast-Token). Generated once,
    persisted to ~/.streaming-lan-cast/token so it survives restarts. Defends against any web page
    forging requests to the loopback control server (CSRF / drive-by casts)."""
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(16)
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        # create owner-only from the start (mode is honored on POSIX; ignored on Windows,
        # where secure_token_file() tightens the ACL instead)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
    except OSError as e:
        log(f"token persist failed: {type(e).__name__}: {e}")
    return tok


def secure_token_file():
    """Harden the token file to owner-only and report whether it is safe.
    Returns (ok, detail). POSIX: chmod 600 + verify no group/other bits (ok=False if it
    stays loose -> caller refuses to serve). Windows: restrict the ACL to the current user
    (best-effort; the user-profile ACL already scopes it, so Windows never hard-fails)."""
    if IS_WIN:
        try:
            user = getpass.getuser()
            r = subprocess.run(
                ["icacls", TOKEN_FILE, "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True, text=True, creationflags=NO_WINDOW)
            if r.returncode == 0:
                return True, f"ACL restricted to {user}"
            return True, f"icacls rc={r.returncode}; user-profile ACL still applies"
        except Exception as e:
            return True, f"icacls skipped ({type(e).__name__}); user-profile ACL still applies"
    # POSIX
    try:
        os.chmod(TOKEN_DIR, 0o700)
    except OSError:
        pass
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError as e:
        log(f"token chmod failed: {e}")
    try:
        mode = os.stat(TOKEN_FILE).st_mode & 0o777
    except OSError as e:
        return True, f"stat failed, skipping check ({e})"
    if mode & 0o077:
        return False, f"group/other-accessible (mode {oct(mode)})"
    return True, f"owner-only (mode {oct(mode)})"


# --- DLNA discovery and device description -----------------------------------
# DLNA device discovery: SSDP M-SEARCH for UPnP MediaRenderers,
# so the user picks a TV by name instead of hardcoding an IP. No new deps.
def _avtransport_control_url(desc_xml, base_url):
    """Extract the AVTransport <controlURL> from a UPnP device description and resolve it
    against base_url (handles relative paths and absolute-with-host correctly). Returns an
    absolute control URL or None. Shared by SSDP discovery and the direct --tv path."""
    for block in re.findall(r"<service>(.*?)</service>", desc_xml, re.S):
        if "AVTransport" in block:
            m = re.search(r"<controlURL>(.*?)</controlURL>", block, re.S)
            if m:
                ctrl = urllib.parse.urljoin(base_url, m.group(1).strip())
                # pin to the device's own host: a spoofed/hostile description can't redirect our
                # SOAP POSTs at some other LAN service (request-forgery).
                if urllib.parse.urlparse(ctrl).hostname != urllib.parse.urlparse(base_url).hostname:
                    return None
                return ctrl
            break
    return None


def _parse_dlna_device(location):
    """Fetch a UPnP device description and return a device dict if it's an
    AVTransport-capable MediaRenderer; else None."""
    try:
        with urllib.request.urlopen(location, timeout=4) as r:
            xml = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    ctrl = _avtransport_control_url(xml, location)
    if not ctrl:
        return None  # not a renderer we can drive
    name = re.search(r"<friendlyName>(.*?)</friendlyName>", xml, re.S)
    udn = re.search(r"<UDN>(.*?)</UDN>", xml, re.S)
    model = re.search(r"<modelName>(.*?)</modelName>", xml, re.S)
    host = urllib.parse.urlparse(location).hostname
    return {
        "id": (udn.group(1).strip() if udn else host),
        "name": html.unescape(name.group(1).strip()) if name else host,
        "host": host,
        "model": html.unescape(model.group(1).strip()) if model else "",
        "kind": "dlna",
        "control_url": ctrl,
    }


# The last socket error a device scan hit, and where. When a scan comes back empty, the log can
# then say the sockets failed instead of implying there are no devices. Each scan resets it.
_DISC_ERR = {"errno": 0, "name": "", "where": "", "logged": 0.0, "last": ""}


def _disc_note(where, exc):
    err = getattr(exc, "errno", None)
    if not err:
        return
    _DISC_ERR.update(errno=err, name=errno_mod.errorcode.get(err, str(err)), where=where)


def _primary_multicast_ip():
    """The local IP the OS uses to reach the multicast group: the right NIC,
    found instantly without enumerating adapters."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("239.255.255.250", 1900))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def _ssdp_search(src_ip, timeout):
    """One SSDP M-SEARCH from src_ip ('' = default NIC); return a set of LOCATION URLs."""
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
    ).encode("ascii")
    locs = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        if src_ip:
            s.bind((src_ip, 0))
        s.settimeout(0.4)
        s.sendto(msg, ("239.255.255.250", 1900))
        s.sendto(msg, ("239.255.255.250", 1900))   # 2 probes; UDP can drop
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            m = re.search(r"LOCATION:\s*(\S+)", data.decode("utf-8", "replace"), re.I)
            if m:
                locs.add(m.group(1).strip())
    except OSError as e:
        _disc_note("ssdp", e)
    finally:
        s.close()
    return locs


def discover_dlna_renderers(timeout=1.8):
    """Fast SSDP discovery of DLNA MediaRenderers: probe ALL real LAN interfaces
    in PARALLEL (one timeout window total, not per-NIC), then fetch device
    descriptions in parallel. Tailscale/VPN/APIPA IPs are filtered out."""
    from concurrent.futures import ThreadPoolExecutor
    srcs = _candidate_source_ips()
    locs = set()
    with ThreadPoolExecutor(max_workers=max(2, len(srcs))) as ex:
        for found in ex.map(lambda ip: _ssdp_search(ip, timeout), srcs):
            locs |= found
    if not locs:                      # last resort: OS default interface
        locs = _ssdp_search("", timeout)
    devices, seen = [], set()
    if locs:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for dev in ex.map(_parse_dlna_device, list(locs)):
                if dev and dev["id"] not in seen:
                    seen.add(dev["id"])
                    devices.append(dev)
    devices.sort(key=lambda d: d["name"].lower())
    return devices


# --- Device cache, stream metadata and sanitising ----------------------------
# Device cache so /devices is instant after the first scan.
_dev_cache = []
_dev_lock = threading.Lock()
_dev_scanned = False


def _refresh_devices():
    global _dev_cache, _dev_scanned
    pinned = os.environ.get("SLC_RENDERER_URL")
    if pinned:
        renderer = _parse_dlna_device(pinned)
        devs = [renderer] if renderer and renderer["id"] == os.environ.get("SLC_RENDERER_ID", renderer["id"]) else []
    else:
        devs = discover_all_devices()
    with _dev_lock:
        _dev_cache = devs
        _dev_scanned = True


def cached_devices():
    with _dev_lock:
        if _dev_scanned:
            return list(_dev_cache)
    _refresh_devices()   # first ever call: scan synchronously (~1.6s)
    with _dev_lock:
        return list(_dev_cache)


def peek_device_by_host(host, kind=""):
    """A discovered device by host WITHOUT triggering a scan (None if unknown). Lets /cast learn
    a target's kind (dlna vs cast) + cast details from the warm cache without blocking. A host
    reachable both ways has an entry per way; `kind` names the one wanted, else the preferred."""
    if not host:
        return None
    with _dev_lock:
        cache = list(_dev_cache) if _dev_scanned else []
    ways = [d for d in cache if d.get("host") == host]
    if kind:
        for d in ways:
            if d.get("kind") == kind:
                return d
    return next((d for d in ways if d.get("preferred")), ways[0] if ways else None)


_meta_cache = OrderedDict()
_META_CACHE_MAX = 64           # bound the cache in the long-lived --serve daemon
_meta_lock = threading.Lock()


def _quality_rank(q):
    m = re.match(r"(\d+)p(\d+)?", q)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (-1, 0)


def _yt_codec_family(vc):
    vc = vc or ""
    if vc.startswith("av01"):
        return "AV1"
    if vc.startswith(("vp9", "vp09")):
        return "VP9"
    if vc.startswith("avc"):
        return "H.264"
    return (vc.split(".")[0] or "?")[:6]


def _youtube_meta(url):
    """{title, author, qualities, matrix} for a YouTube VOD via yt-dlp (streamlink only sees 360p there).
    'qualities' is the flat height ladder the classic dropdown consumes; 'matrix' is the full
    resolution -> fps -> [codec/range/itag/bitrate] tree the cascading quality menu consumes. Returns
    None for a live stream or on failure, so stream_meta falls back to streamlink (live's own ladder)."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception:
        return None
    if info.get("is_live"):
        return None
    tree = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if not (f.get("url") and f.get("protocol") == "https" and f.get("height")):
            continue
        rng = "HDR" if "HDR" in (f.get("dynamic_range") or "").upper() else "SDR"
        tree.setdefault(f["height"], {}).setdefault(int(f.get("fps") or 0), []).append(
            {"codec": _yt_codec_family(f.get("vcodec")), "range": rng,
             "itag": f["format_id"], "tbr": round((f.get("tbr") or 0) / 1000, 1)})
    cr = {"AV1": 2, "H.264": 1, "VP9": 0}
    matrix = []
    for h in sorted(tree, reverse=True):
        fpss = [{"fps": fp, "opts": sorted(tree[h][fp], key=lambda o: (-cr.get(o["codec"], 0), o["range"] != "SDR", -o["tbr"]))}
                for fp in sorted(tree[h], reverse=True)]
        matrix.append({"res": h, "fps": fpss})
    return {"title": (info.get("title") or "").strip(),
            "author": (info.get("uploader") or "").strip(),
            "qualities": [f"{r['res']}p" for r in matrix],
            "matrix": matrix}


def stream_meta(url):
    """One `streamlink --json` call: returns {title, author, qualities[]}.
    Cached per-url (~90s) so /qualities and the /cast title worker reuse it.
    Qualities are real renditions (best/worst aliases dropped), highest first.
    YouTube VODs are resolved with yt-dlp instead (streamlink caps them at 360p)."""
    now = time.time()
    with _meta_lock:
        c = _meta_cache.get(url)
        if c and now - c[0] < 90:
            return c[1]
    if "youtube.com" in url or "youtu.be" in url:
        ym = _youtube_meta(url)
        if ym is not None:
            with _meta_lock:
                _meta_cache[url] = (now, ym)
                _meta_cache.move_to_end(url)
                while len(_meta_cache) > _META_CACHE_MAX:
                    _meta_cache.popitem(last=False)
            return ym
    meta = {"title": "", "author": "", "qualities": []}
    try:
        out = subprocess.run(
            _streamlink_cmd("--json", "--", url),
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
        md = data.get("metadata") or {}
        meta["title"] = (md.get("title") or "").strip()
        meta["author"] = (md.get("author") or "").strip()
        streams = data.get("streams") or {}
        qs = [q for q in streams
              if q not in ("best", "worst", "best-unfiltered", "worst-unfiltered")]
        qs.sort(key=_quality_rank, reverse=True)
        meta["qualities"] = qs
    except Exception:
        pass
    with _meta_lock:
        _meta_cache[url] = (now, meta)
        _meta_cache.move_to_end(url)
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.popitem(last=False)   # evict oldest
    return meta


def fetch_stream_title(url):
    """Display string for the current stream (title, author), or ''."""
    m = stream_meta(url)
    title, author = m["title"], m["author"]
    if title and author and author.lower() not in title.lower():
        return f"{title} - {author}"
    return title or author


def _proto_target(url, src_kind=""):
    """Prefix the streamlink protocol plugin so it's selected regardless of the URL's
    extension/query (.m3u8 -> hls://, .mpd -> dash://; otherwise passed as-is)."""
    low = url.lower()
    if low.startswith(("hls://", "dash://")):
        return url
    if ".m3u8" in low or src_kind == "hls":
        return "hls://" + url
    if ".mpd" in low or src_kind == "dash":
        return "dash://" + url
    return url


def _parse_hdr_pairs(hdrs):
    out = {}
    for raw in hdrs or ():
        if "=" in raw and (":" not in raw or raw.index("=") < raw.index(":")):
            k, v = raw.split("=", 1)
        elif ":" in raw:
            k, v = raw.split(":", 1)
        else:
            continue
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out


def _fmt_dlna_dur(sec):
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60.0
    return f"{h}:{m:02d}:{s:06.3f}"


def _parse_time_seek(hdr):
    """Parse DLNA `TimeSeekRange.dlna.org: npt=<start>-[<end>]` into start seconds, or None."""
    if not hdr:
        return None
    m = re.search(r"npt\s*=\s*([0-9:.]+)", hdr, re.I)
    if not m:
        return None
    tok = m.group(1)
    try:
        if ":" in tok:
            parts = [float(p) for p in tok.split(":")]
            if len(parts) == 3:
                return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
            if len(parts) == 2:
                return parts[0] * 60.0 + parts[1]
        return float(tok)
    except ValueError:
        return None


def _dash_duration(text):
    """Only finite, unprotected MPEG-DASH presentations have a seekable timeline."""
    import xml.etree.ElementTree as ET
    if not text or "<!DOCTYPE" in text:
        return 0
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return 0
    if (root.tag.split("}")[-1] != "MPD" or root.get("type","static") != "static"
            or any(e.tag.split("}")[-1] == "ContentProtection" for e in root.iter())):
        return 0
    value = root.get("mediaPresentationDuration", "")
    periods = root.findall("{*}Period")
    if not value and len(periods) == 1:
        value = periods[0].get("duration", "")
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", value)
    if not match:
        return 0
    return sum(float(n or 0)*scale for n,scale in zip(match.groups(), (3600,60,1)))


def _dash_tracks(text, quality):
    import xml.etree.ElementTree as ET
    videos, audio = [], []
    for group in ET.fromstring(text).findall(".//{*}AdaptationSet"):
        for rep in group.findall("{*}Representation"):
            data = {**group.attrib, **rep.attrib}
            kind = data.get("contentType") or data.get("mimeType", "").split("/")[0]
            codec = data.get("codecs", "").lower()
            if kind in ("video","audio"):
                family = codec.split(".")[0]
                if family in ("av01","vp09","vp9","hev1","hvc1","avc1","mp4a","opus","ac-3","ec-3"):
                    event("track-" + family)
            if kind == "video":
                height = int(data["height"]) if re.fullmatch(r"[0-9]{1,5}", data.get("height","")) else 0
                videos.append((height, codec.startswith(("avc", "h264"))))
            elif kind == "audio":
                audio.append(codec.startswith("mp4a"))
    limit = int(quality[:-1]) if re.fullmatch(r"[0-9]{2,4}p",quality) else 1080
    vi = max(range(len(videos)), default=0, key=lambda i: (
        videos[i][1], videos[i][0] <= limit,
        videos[i][0] if videos[i][0] <= limit else -videos[i][0]))
    ai = audio.index(True) if True in audio else 0
    event("dash-tracks", videos=len(videos), audio=len(audio), height=videos[vi][0] if videos else 0,
          avc=bool(videos and videos[vi][1]), aac=bool(audio and audio[ai]))
    return vi, ai, bool(videos and not videos[vi][1]), bool(audio and not audio[ai])


def _dash_selected_height(text, vi):
    import xml.etree.ElementTree as ET
    heights = []
    try:
        for group in ET.fromstring(text).findall(".//{*}AdaptationSet"):
            for rep in group.findall("{*}Representation"):
                data = {**group.attrib, **rep.attrib}
                kind = data.get("contentType") or data.get("mimeType", "").split("/")[0]
                if kind == "video":
                    h = int(data["height"]) if re.fullmatch(r"[0-9]{1,5}", data.get("height", "")) else 0
                    heights.append(h)
    except Exception:
        return 0
    return heights[vi] if 0 <= vi < len(heights) else 0


def _dash_encoder(ff, skip=()):
    # Test the actual driver, not just whether the binary lists an encoder.
    # Cache per ffmpeg binary + mtime across proxy child processes to save ~300-500ms per cast.
    cache_path = os.path.join(TOKEN_DIR, "encoder-cache.json")
    ff_mtime = 0
    try:
        ff_mtime = int(os.path.getmtime(ff))
    except OSError:
        pass
    if not skip:
        cached = _load(cache_path)
        if (isinstance(cached, dict) and cached.get("ff") == ff
                and cached.get("mtime") == ff_mtime and cached.get("encoder") in
                ("h264_vaapi", "h264_qsv", "libx264", "libopenh264")):
            return cached["encoder"]
    candidates = []
    if sys.platform.startswith("linux"):
        if os.path.exists("/dev/dri/renderD128"):
            candidates.append("h264_vaapi")
        candidates.append("h264_qsv")
    elif IS_WIN:
        candidates.append("h264_qsv")
    candidates += ["libx264", "libopenh264"]
    for encoder in candidates:
        if encoder in skip:
            continue
        try:
            if encoder == "h264_vaapi":
                cmd = [ff, "-v", "error", "-vaapi_device", "/dev/dri/renderD128",
                       "-f", "lavfi", "-i", "color=s=320x240",
                       "-vf", "format=nv12|vaapi,hwupload",
                       "-frames:v", "1", "-c:v", "h264_vaapi", "-f", "null", "-"]
            else:
                cmd = [ff, "-v", "error", "-f", "lavfi", "-i", "color=s=320x240",
                       "-frames:v", "1", "-c:v", encoder, "-f", "null", "-"]
            test = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                  creationflags=NO_WINDOW)
            if test.returncode == 0:
                if not skip:
                    try:
                        os.makedirs(TOKEN_DIR, exist_ok=True)
                        _save(cache_path, {"ff": ff, "mtime": ff_mtime, "encoder": encoder})
                    except OSError:
                        pass
                return encoder
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def _prune_dash_root(root, vi, ai):
    """Prune a single-period MPD to only the selected video (vi) and audio (ai) representations
    so FFmpeg opens and seeks 2 streams instead of 8+. Returns True if pruned safely, else False."""
    periods = root.findall("{*}Period")
    if len(periods) != 1:
        return False
    period = periods[0]
    v_items, a_items = [], []
    for group in period.findall("{*}AdaptationSet"):
        reps = group.findall("{*}Representation")
        if not reps:
            continue
        # Only prune AdaptationSets using independent SegmentTemplate or SegmentBase (skip SegmentList)
        for rep in reps:
            if rep.find("{*}SegmentList") is not None or group.find("{*}SegmentList") is not None:
                return False
            data = {**group.attrib, **rep.attrib}
            kind = data.get("contentType") or data.get("mimeType", "").split("/")[0]
            if kind == "video":
                v_items.append((group, rep))
            elif kind == "audio":
                a_items.append((group, rep))
    if not (0 <= vi < len(v_items)):
        return False
    keep_v = v_items[vi][1]
    keep_a = a_items[ai][1] if 0 <= ai < len(a_items) else None
    if len(v_items) <= 1 and len(a_items) <= 1:
        return False  # already minimal; nothing to prune
    keep_set = {keep_v} | ({keep_a} if keep_a is not None else set())
    for group in list(period.findall("{*}AdaptationSet")):
        reps = group.findall("{*}Representation")
        if not reps:
            continue
        # Check if this AdaptationSet holds video/audio reps we inspected
        touched = False
        for rep in list(reps):
            data = {**group.attrib, **rep.attrib}
            kind = data.get("contentType") or data.get("mimeType", "").split("/")[0]
            if kind in ("video", "audio"):
                touched = True
                if rep not in keep_set:
                    group.remove(rep)
        if touched and not group.findall("{*}Representation"):
            period.remove(group)
    return True


def _serve_dash_manifest(text, source, track_indices=None):
    """Give FFmpeg a known-length MPD (optionally pruned to selected tracks) on loopback."""
    import xml.etree.ElementTree as ET
    m_ns = re.match(r"\s*(?:<\?xml[^>]*\?>\s*)?<MPD\b[^>]*\bxmlns=\"([^\"]+)\"", text)
    if m_ns:
        ET.register_namespace("", m_ns.group(1))
    else:
        ET.register_namespace("", "urn:mpeg:dash:schema:mpd:2011")
    root = ET.fromstring(text)  # already validated as a finite MPD by _dash_duration
    bases = root.findall("{*}BaseURL")
    if not bases:
        base = ET.Element("BaseURL")
        root.insert(0, base)
        bases = [base]
    for base in bases:
        base.text = urllib.parse.urljoin(source, (base.text or ".").strip())
    pruned = False
    if track_indices is not None:
        pruned = _prune_dash_root(root, track_indices[0], track_indices[1])
    payload = ET.tostring(root, encoding="utf-8")
    route = "/" + secrets.token_urlsafe(24) + ".mpd"

    class Manifest(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path != route:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/dash+xml")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Manifest)
    server.pruned = pruned
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}{route}"


class _DashBuffer:
    """Start fetching before SetURI. Samsung probes the start and opens it again.
    Both requests can read the same initial packets, without a second source fetch.
    Also indexes retained MPEG-TS PAT/PMT + video IDR keyframes by PTS so pause->resume
    and short in-buffer skips serve directly from RAM in milliseconds."""
    BLOCK_BYTES = 188 * 175   # 32,900 bytes (~32 KiB, exact multiple of 188-byte TS packets)
    LOOKAHEAD_BLOCKS = 1024   # ~32 MiB ahead of active playback
    HISTORY_BLOCKS = 1024     # ~32 MiB retained behind active playback for instant RAM seek/resume

    def __init__(self, cmd, *, start_sec=0.0):
        self.cv = threading.Condition()
        self.blocks = {}
        self.end = 0
        self.consumed = 0
        self.closed = False
        self.finished = False
        self.manifest_error = False
        self.start_sec = float(start_sec or 0.0)
        self._pat_pkt = None
        self._pmt_pkt = None
        self._pmt_pid = None
        self._video_pid = None
        self._ts_tail = b""
        self.keyframes = []   # list of (pts_sec, block_index, byte_offset, pat_pmt_bytes)
        self.errors = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=self.errors, creationflags=NO_WINDOW)
        except OSError:
            self.errors.close()
            raise
        threading.Thread(target=self._read, daemon=True).start()

    def _index_block(self, blk_idx, chunk):
        """Scan 188-byte TS packets in chunk to capture PAT, PMT, and video IDR keyframe PTS offsets."""
        data = self._ts_tail + chunk
        tail_len = len(self._ts_tail)
        n = len(data)
        i = 0
        found = []
        while i + 188 <= n:
            if data[i] != 0x47:
                nxt = data.find(0x47, i + 1)
                if nxt < 0:
                    i = n
                    break
                i = nxt
                continue
            pkt = data[i:i + 188]
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            pusi = bool(pkt[1] & 0x40)
            afc = (pkt[3] >> 4) & 3
            if pid == 0 and pusi and (afc & 1):
                self._pat_pkt = pkt
                if self._pmt_pid is None:
                    p = 4 + (1 + pkt[4] if (afc & 2) else 0)
                    if p < 188:
                        p += 1 + pkt[p]  # pointer_field
                        # PAT header is 8 bytes; program entries are 4 bytes each
                        sec_end = min(184, p + 3 + (((pkt[p + 1] & 0x0F) << 8) | pkt[p + 2]) - 4) if p + 8 <= 188 else 0
                        pos = p + 8
                        while pos + 4 <= sec_end:
                            prog_num = (pkt[pos] << 8) | pkt[pos + 1]
                            if prog_num != 0:
                                self._pmt_pid = ((pkt[pos + 2] & 0x1F) << 8) | pkt[pos + 3]
                                break
                            pos += 4
            elif self._pmt_pid is not None and pid == self._pmt_pid and pusi and (afc & 1):
                self._pmt_pkt = pkt
                if self._video_pid is None:
                    p = 4 + (1 + pkt[4] if (afc & 2) else 0)
                    if p < 188:
                        p += 1 + pkt[p]
                        if p + 12 <= 188:
                            sec_len = ((pkt[p + 1] & 0x0F) << 8) | pkt[p + 2]
                            prog_info_len = ((pkt[p + 10] & 0x0F) << 8) | pkt[p + 11]
                            sec_end = min(184, p + 3 + sec_len - 4)
                            pos = p + 12 + prog_info_len
                            while pos + 5 <= sec_end:
                                stype = pkt[pos]
                                epid = ((pkt[pos + 1] & 0x1F) << 8) | pkt[pos + 2]
                                es_info_len = ((pkt[pos + 3] & 0x0F) << 8) | pkt[pos + 4]
                                if stype in (0x1B, 0x24, 0x02):  # H.264 / HEVC / MPEG-2 video
                                    self._video_pid = epid
                                    break
                                pos += 5 + es_info_len
            elif (self._video_pid is not None and pid == self._video_pid and pusi
                  and (afc & 2) and pkt[4] >= 1 and (pkt[5] & 0x40)
                  and self._pat_pkt is not None and self._pmt_pkt is not None):
                # Video packet with random_access_indicator + PUSI -> parse PES PTS
                p = 4 + 1 + pkt[4]
                if (afc & 1) and p + 14 <= 188 and pkt[p] == 0 and pkt[p + 1] == 0 and pkt[p + 2] == 1 \
                        and (pkt[p + 7] & 0x80) and pkt[p + 8] >= 5:
                    pts = (((pkt[p + 9] & 0x0E) << 29) | (pkt[p + 10] << 22) | ((pkt[p + 11] & 0xFE) << 14)
                           | (pkt[p + 12] << 7) | (pkt[p + 13] >> 1)) / 90000.0
                    blk_off = i - tail_len
                    if blk_off >= 0:
                        found.append((pts, blk_idx, blk_off, self._pat_pkt + self._pmt_pkt))
            i += 188
        self._ts_tail = data[i:]
        return found

    def find_ram_seek(self, target_sec):
        """Return (kf_pts, block_index, byte_offset, pat_pmt_bytes) if target_sec is covered by
        a retained independently-decodable keyframe in RAM, else None."""
        target_sec = float(target_sec)
        with self.cv:
            if self.closed or not self.keyframes:
                return None
            best = None
            for entry in self.keyframes:
                pts, bidx, boff, hdrs = entry
                if bidx not in self.blocks:
                    continue
                if pts <= target_sec + 1.0:
                    best = entry
                else:
                    break
            if best is None:
                return None
            pts, bidx, boff, hdrs = best
            if target_sec - pts > 4.5:
                return None
            # Require at least one block present right at/after bidx
            if bidx not in self.blocks:
                return None
            return best

    def _read(self):
        try:
            while True:
                with self.cv:
                    self.cv.wait_for(lambda: self.closed or self.end - self.consumed < self.LOOKAHEAD_BLOCKS)
                    if self.closed:
                        return
                chunk = self.proc.stdout.read(self.BLOCK_BYTES)
                if not chunk:
                    break
                blk_idx = self.end
                kfs = self._index_block(blk_idx, chunk)
                with self.cv:
                    self.blocks[blk_idx] = chunk
                    self.end += 1
                    if kfs:
                        self.keyframes.extend(kfs)
                    self.cv.notify_all()
            code = self.proc.wait()
            if not self.closed:
                self.errors.seek(0)
                errors = self.errors.read(8192)
                self.manifest_error = bool(re.search(rb"unable to read (?:to )?manifest", errors, re.I))
                status = re.findall(rb"HTTP (?:error )?([45]\d\d)", errors)
                event("dash-eof", code=code, blocks=self.end, http=int(status[-1]) if status else 0)
                if code:
                    _PUSH["failed"] = True
        finally:
            self.errors.close()
            self.proc.stdout.close()
            with self.cv:
                self.finished = True
                self.cv.notify_all()

    def prime(self, min_blocks=3, timeout=12):
        with self.cv:
            self.cv.wait_for(lambda: self.end >= min_blocks or self.finished, timeout=timeout)
            event("dash-ready", blocks=self.end)
            return self.end > 0

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()

    def send(self, writer, stream_id, start_index=0, start_offset=0, prefix=b"", seek_sec=0.0):
        index = start_index
        offset = start_offset
        sent = 0
        first_logged = False
        t0 = time.monotonic()
        try:
            if prefix:
                writer.write(prefix)
                sent += len(prefix)
            while True:
                with self.cv:
                    self.cv.wait_for(lambda: self.closed or self.finished or index < self.end)
                    if self.closed or _PUSH["stream"] != stream_id or index not in self.blocks:
                        break
                    chunk = self.blocks[index]
                if offset:
                    chunk = chunk[offset:]
                    offset = 0
                if chunk:
                    writer.write(chunk)
                    sent += len(chunk)
                    if not first_logged:
                        first_logged = True
                        event("first-bytes", seek=seek_sec, ms=round((time.monotonic() - t0) * 1000, 1))
                index += 1
                with self.cv:
                    if _PUSH["stream"] == stream_id:
                        self.consumed = index
                        evict = index - self.HISTORY_BLOCKS - 1
                        if evict >= 0:
                            self.blocks.pop(evict, None)
                            if self.keyframes and self.keyframes[0][1] <= evict:
                                self.keyframes = [k for k in self.keyframes if k[1] > evict]
                        _PUSH.update(sent=sent, queued=max(0, self.end - index) * self.BLOCK_BYTES, last=time.monotonic())
                    self.cv.notify_all()
        except OSError as exc:
            event("receiver-closed", errno=exc.errno, sent=sent)
            if _PUSH["stream"] == stream_id:
                _PUSH["closed"] = time.monotonic()


def _ffmpeg_hls_cmd(ff, url, hdrs=(), start_at=-1.0, *, dash=False, tracks=(0,0), encoder=None,
                    quality="best", src_height=0, fast_probe=True, burn=None):
    """Remux finite HLS or DASH to TS, preserving the TV's time origin."""
    cmd = [ff, "-v", "error", "-nostdin", "-rw_timeout", "12000000",
           "-protocol_whitelist", "http,https,tcp,tls,crypto"]
    if fast_probe:
        cmd += ["-probesize", "262144", "-analyzeduration", "500000"]
    if burn:
        if not encoder:
            raise ValueError("No H.264 encoder for subtitles.")
        if encoder == "h264_vaapi":
            cmd += ["-vaapi_device", "/dev/dri/renderD128"]
    elif dash and len(tracks) > 2 and tracks[2] and encoder == "h264_vaapi":
        cmd += ["-vaapi_device", "/dev/dri/renderD128",
                "-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi"]
    cmd += ["-f", "dash" if dash else "hls"]
    if not dash:
        cmd += ["-allowed_extensions", "ALL", "-extension_picky", "0", "-seg_max_retry", "3"]
    ua = ""
    hdr_lines = []
    for k, v in _parse_hdr_pairs(hdrs).items():
        if k.lower() == "user-agent":
            ua = v
        else:
            hdr_lines.append(f"{k}: {v}")
    if ua:
        cmd += ["-user_agent", ua]
    if hdr_lines:
        cmd += ["-headers", "\r\n".join(hdr_lines) + "\r\n"]
    if start_at and start_at > 0.5:
        cmd += ["-ss", f"{start_at:.3f}"]
    cmd += ["-i", url, "-map", f"0:v:{tracks[0]}", "-map", f"0:a:{tracks[1]}?",
            "-c", "copy", "-f", "mpegts", "-mpegts_flags", "+resend_headers",
            "-muxdelay", "0", "-muxpreload", "0",
            "-flush_packets", "1"]
    if burn or (dash and len(tracks) > 2):
        low_bw = (quality or "").lower() in ("wifi", "low", "720p", "480p", "360p")
        env_br = os.environ.get("SLC_BITRATE_K", "").strip()
        if low_bw:
            max_w, max_h, v_br, v_max, a_br = 1280, 720, 1800, 2400, 128
        else:
            v_br = int(env_br) if env_br.isdigit() and 500 <= int(env_br) <= 20000 else 3200
            max_w, max_h, v_max, a_br = 1920, 1080, int(v_br * 1.25), 128
        need_scale = (src_height == 0) or (src_height > max_h)
        if burn:
            # libass needs software frames and absolute movie time. Restore the
            # relative timestamps afterwards so the muxer adds the seek only once.
            size = {"small": 15, "medium": 20, "large": 26}[burn]
            path = LAST_CAPTIONS.replace("\\", "/").replace(":", "\\:").replace("'", "'\\\\\\''")
            filters = [f"scale=w=min({max_w}\\,iw):h=-2"] if need_scale else []
            if start_at > 0.5:
                filters.append(f"setpts=PTS+{start_at:.3f}/TB")
            filters.append(f"subtitles=filename='{path}':force_style='FontSize={size},Outline=1,Shadow=0'")
            if start_at > 0.5:
                filters.append(f"setpts=PTS-{start_at:.3f}/TB")
            filters.append("format=nv12" if encoder in ("h264_qsv", "h264_vaapi") else "format=yuv420p")
            if encoder == "h264_vaapi":
                filters.append("hwupload")
            cmd += ["-vf", ",".join(filters), "-c:v", encoder, "-b:v", f"{v_br}k",
                    "-maxrate", f"{v_max}k", "-bufsize", f"{v_max}k", "-g", "48"]
            if encoder in ("h264_qsv", "libx264"):
                cmd += ["-preset", "veryfast"]
        elif tracks[2] and encoder:
            if encoder == "h264_vaapi":
                vf = f"format=nv12|vaapi,hwupload,scale_vaapi=w=min({max_w}\\,iw):h=-2" if need_scale else "format=nv12|vaapi,hwupload"
                cmd += ["-vf", vf, "-c:v", "h264_vaapi",
                        "-b:v", f"{v_br}k", "-maxrate", f"{v_max}k", "-bufsize", f"{v_max}k", "-g", "48"]
            else:
                pixel = "nv12" if encoder == "h264_qsv" else "yuv420p"
                vf = f"scale=w=min({max_w}\\,iw):h=-2,format={pixel}" if need_scale else f"format={pixel}"
                cmd += ["-vf", vf, "-c:v", encoder,
                        "-b:v", f"{v_br}k", "-maxrate", f"{v_max}k", "-bufsize", f"{v_max}k", "-g", "48"]
                if encoder != "libopenh264":
                    cmd += ["-preset", "veryfast"]
        if dash and len(tracks) > 3 and tracks[3]:
            cmd += ["-c:a", "aac", "-ac", "2", "-b:a", f"{a_br}k"]
    if start_at and start_at > 0.5:
        cmd += ["-output_ts_offset", f"{start_at:.3f}"]
    cmd += ["pipe:1"]
    return cmd


def probe_stream(target, header_cfg=""):
    """Pre-flight a sniffed media target with `streamlink --json` so a doomed cast
    (DRM-protected, offline, unsupported) fails fast with a clear reason instead of
    silently leaving the TV black. Returns (ok, reason, detail):
      ok=True             -> streamlink resolved playable streams
      reason='drm'        -> DRM-protected (uncasteable by design)
      reason='unplayable' -> no plugin / offline / geo-blocked / other resolve failure
    Never raises: if the probe itself can't run, it soft-passes so a transient hiccup
    doesn't block a stream that might actually play. header_cfg is a private streamlink
    --config file with the replay headers (keeps Cookie out of argv)."""
    opts = ["--json"]
    if header_cfg:
        opts += ["--config", header_cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", target),
                             capture_output=True, text=True, creationflags=NO_WINDOW, timeout=25)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return True, "", ""          # couldn't probe -> don't block the cast
    if data.get("streams"):
        return True, "", ""
    err = (data.get("error") or "").strip()
    low = err.lower()
    if "drm" in low or "protected" in low:
        return False, "drm", err
    return False, "unplayable", (err or "streamlink could not resolve the stream")


def _source_reachable(url, headers):
    """True if a small authenticated GET of url succeeds, i.e. the cast's own reverse-proxy could serve
    it. Used to override a streamlink 'unplayable' verdict for an already-resolved CDN playlist or DASH
    manifest that streamlink's resolver rejects but the proxy serves fine (streamlink has no handler for
    a bare manifest; some hosts only hand their fragmented-MP4 media playlist to a plain GET). headers is
    the replay list ('Name=Value'); a manifest needs only Referer/Origin/User-Agent, so the Cookie is not
    sent. A source that declares its own key delivery (SAMPLE-AES, ContentProtection) is reported
    unreachable so the DRM rejection stands."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" not in body          # plain/AES-128 HLS is castable; SAMPLE-AES is DRM
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" not in body   # a protected presentation stands rejected, like SAMPLE-AES
    return "mpegurl" in ct or ct.startswith("video/")


def _declares_drm(url, headers):
    """True when a playlist or manifest declares key delivery of its own: SAMPLE-AES in an HLS
    playlist, or ContentProtection in a DASH manifest. Such a stream needs the page's license
    exchange to play, which a cast receiver does not have. headers as for _source_reachable."""
    try:
        h = {}
        for x in (headers or []):
            name, sep, value = x.partition("=")
            if sep and name.lower() in ("referer", "origin", "user-agent"):
                h[name] = value
        h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-65535"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(200_000)
    except Exception:
        return False
    if body[:64].lstrip().startswith(b"#EXTM3U"):
        return b"SAMPLE-AES" in body
    if "dash+xml" in ct or (body.lstrip()[:1] == b"<" and b"<MPD" in body[:4096]):
        return b"ContentProtection" in body
    return False


# headers the extension is allowed to replay to streamlink (the ones a player needs to
# fetch a protected stream). Anything else is dropped: no arbitrary header injection.
# This set is the SECURITY BOUNDARY; keep it in sync with the extension's WANT list in
# extension/background.js (that list must be a subset of this one).
_REPLAY_HEADERS = {"referer", "origin", "user-agent", "cookie"}


def parse_replay_headers(raw):
    """Parse the extension's headers payload (JSON object {Name: Value}) into streamlink
    'Name=Value' strings. Sanitised: allow-listed names only, no CR/LF, bounded length/count."""
    if not raw:
        return []
    try:
        obj = json.loads(raw)
    except Exception:
        return []
    if not isinstance(obj, dict):
        return []
    out = []
    for k, v in obj.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        if k.lower() not in _REPLAY_HEADERS:
            continue
        if any(c in k or c in v for c in ("\r", "\n")):
            continue
        out.append(f"{k}={v[:4096]}")
        if len(out) >= 6:
            break
    return out


_QUALITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")   # must start alphanumeric (no leading '-')
_ITAG_RE = re.compile(r"^itag:[A-Za-z0-9]+$")               # the quality menu picks an exact yt-dlp format id


def _safe_quality(value):
    """Quality selector, validated. streamlink takes it as a trailing POSITIONAL, so an
    unvalidated value like '--http-proxy=...' could masquerade as a streamlink option; restrict
    it to a conservative charset and fall back to 'best'. 'itag:<id>' is also allowed (the quality menu
    picks one); run_cast intercepts it before streamlink, so it never reaches streamlink as an arg."""
    value = (value or "").strip()
    return value if (value and (_QUALITY_RE.match(value) or _ITAG_RE.match(value))) else "best"


def _safe_unlink(path):
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _write_header_config(headers):
    """Write replay headers to a PRIVATE (0600) streamlink --config file and return its path
    ('' if none). Credentials (Cookie) then reach streamlink via the config file instead of argv:
    argv is world-readable via /proc/<pid>/cmdline, a config file is owner-only."""
    if not headers:
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix="slc-hdr-", suffix=".conf")   # mkstemp creates 0600
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for h in headers:
                f.write(f"http-header={h}\n")
        return path
    except OSError:
        return ""


def _redact_url(url):
    """A URL with its query string stripped, for logging. Signed/tokenised query params don't
    belong in the (shared-temp-dir) log even though it's now created owner-only."""
    return (url or "").split("?", 1)[0]


def _candidate_source_ips():
    """Fast (no subprocess) list of local IPv4 source addresses to probe, with
    loopback / APIPA / Tailscale-CGNAT filtered out. Returns [''] (default NIC)
    if none survive."""
    ips = set()
    p = _primary_multicast_ip()
    if p:
        ips.add(p)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        if ip.startswith("100."):                      # Tailscale CGNAT 100.64.0.0/10
            try:
                if 64 <= int(ip.split(".")[1]) <= 127:
                    continue
            except (IndexError, ValueError):
                pass
        out.append(ip)
    return out or [""]


def lan_ip(target):
    """Host IP to advertise to the TV for the local proxy URL. It MUST be on the TV's
    subnet, never a Tailscale/VPN address (the TV can't reach 100.64.0.0/10). The OS
    routing table can pick a VPN source IP when Tailscale hijacks the LAN subnet, so we
    prefer a same-subnet host address and only fall back to the routing choice."""
    route_ip = ""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 9))
        route_ip = s.getsockname()[0]
    except OSError:
        pass
    finally:
        s.close()

    t = target.split(".")

    def shared(ip):                                # count of matching leading octets with the TV
        n = 0
        for x, y in zip(t, (ip or "").split(".")):
            if x != y:
                break
            n += 1
        return n

    if shared(route_ip) >= 3:
        return route_ip                            # routing already chose a same-/24 NIC -> trust it
    # routing went out a VPN/other NIC (e.g. Tailscale hijacking the subnet). _candidate_source_ips()
    # already drops Tailscale/APIPA/loopback, so pick the real host IP closest to the TV's subnet.
    cands = _candidate_source_ips()
    best = max(cands, key=shared) if cands else ""
    if best and shared(best) >= 1:
        if best != route_ip:
            log(f"lan_ip: routing chose {route_ip or '?'} (off-subnet); using {best} for the TV")
        return best
    return route_ip or "127.0.0.1"


# --- UPnP AVTransport SOAP and DIDL control ----------------------------------
def _dlna_control_for(tv, given=""):
    """The AVTransport control url of the renderer at tv: the one discovery read off its description
    when the device was listed, else the one an SSDP search turns up for that host now, else the
    description at the port and path Samsung's Tizen sets serve it on. '' when nothing answers. A
    url handed in is taken only when it names that same host."""
    if given and urllib.parse.urlparse(given).hostname == tv:
        return given
    try:
        for d in discover_dlna_renderers(timeout=2.5):
            if d.get("host") == tv and d.get("control_url"):
                return d["control_url"]
    except Exception as e:
        log(f"dlna: discovery failed ({type(e).__name__})")
    try:
        return discover_control_url(tv, DMR_PORT)
    except (Exception, SystemExit) as e:
        log(f"dlna: no device description at {tv}:{DMR_PORT}/dmr ({type(e).__name__})")
    return ""


def discover_control_url(tv, port):
    base = f"http://{tv}:{port}/dmr"
    with urllib.request.urlopen(base, timeout=5) as r:
        desc = r.read().decode("utf-8", "replace")
    ctrl = _avtransport_control_url(desc, base)
    if not ctrl:
        raise SystemExit("Could not find AVTransport controlURL in the TV's description")
    return ctrl


def soap(control_url, action, inner, retries=3):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{AVT}">{inner}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    last = None
    polling = action in ("GetTransportInfo", "GetPositionInfo")
    interactive = action in ("Pause", "Play", "Seek", "Stop")
    if polling:
        retries = 1
    elif interactive:
        retries = min(retries, 2)
    req_timeout = 2.5 if polling else (4.0 if interactive else 10)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(control_url, data=body, method="POST")
            req.add_header("Content-Type", 'text/xml; charset="utf-8"')
            req.add_header("SOAPAction", f'"{AVT}#{action}"')
            with urllib.request.urlopen(req, timeout=req_timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if polling:
                event("tv-state-timeout" if action == "GetTransportInfo" else "tv-position-timeout",
                      http=getattr(e, "code", 0))
            elif attempt + 1 < retries:
                time.sleep(0.25 if interactive else 0.6)
    raise last


def _caption_url(url):
    return urllib.parse.urljoin(url, "/captions.srt?v=" + hashlib.sha256(_caption).hexdigest()[:12])


def _didl(url, title, upnp_class, protocol_info, duration=0.0):
    """Shared DIDL-Lite metadata envelope for SetAVTransportURI (namespaces, item wrapper,
    title + res). Only upnp:class and protocolInfo differ between the live-TS and HLS paths."""
    dur_attr = f' duration="{_fmt_dlna_dur(duration)}"' if duration and duration > 0 else ""
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:sec="http://www.sec.co.kr/dlna">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{html.escape(title)}</dc:title>"
        f"<upnp:class>{upnp_class}</upnp:class>"
        f'<res protocolInfo="{protocol_info}"{dur_attr}>{html.escape(url)}</res>'
        + (f'<sec:CaptionInfoEx sec:type="srt">{html.escape(_caption_url(url))}</sec:CaptionInfoEx>'
           if _caption else "")
        + "</item></DIDL-Lite>"
    )


def didl(stream_url, title, duration=0.0):
    if duration and duration > 0:
        cls = "object.item.videoItem.movie"
        proto = f"http-get:*:{MIME}:{DLNA_VOD_CF}"
        return _didl(stream_url, title, cls, proto, duration=duration)
    cls = "object.item.videoItem.videoBroadcast"
    proto = f"http-get:*:{MIME}:{DLNA_LIVE_CF}"
    return _didl(stream_url, title, cls, proto)


def set_and_play(control_url, url, title, duration=0.0):
    log("SetAVTransportURI ...")
    soap(control_url, "SetAVTransportURI",
         f"<InstanceID>0</InstanceID><CurrentURI>{html.escape(url)}</CurrentURI>"
         f"<CurrentURIMetaData>{html.escape(didl(url, title, duration=duration))}</CurrentURIMetaData>")
    time.sleep(0.35)
    log("Play ...")
    try:
        soap(control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    except Exception as e:
        log(f"Play got no response ({type(e).__name__}); TV likely auto-plays from SetURI")


def transport_state(control_url):
    try:
        resp = soap(control_url, "GetTransportInfo", "<InstanceID>0</InstanceID>")
        m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", resp)
        return m.group(1) if m else "?"
    except Exception as e:
        return f"err:{e}"


RC_SVC = "urn:schemas-upnp-org:service:RenderingControl:1"


def _rendering_url(control_url):
    if not control_url:
        return ""
    if "AVTransport1" in control_url:
        return control_url.replace("AVTransport1", "RenderingControl1")
    if "AVTransport" in control_url:
        return control_url.replace("AVTransport", "RenderingControl")
    p = urllib.parse.urlparse(control_url)
    return f"{p.scheme}://{p.netloc}/upnp/control/RenderingControl1"


def _soap_rc(rc_url, action, body_xml):
    env = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{RC_SVC}">{body_xml}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode()
    req = urllib.request.Request(
        rc_url, data=env,
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPACTION": f'"{RC_SVC}#{action}"'})
    with urllib.request.urlopen(req, timeout=4) as r:
        return r.read().decode("utf-8", "replace")


def _parse_hms_sec(txt):
    if not txt:
        return 0.0
    m = re.match(r"^\s*(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*$", txt.strip())
    if not m:
        return 0.0
    return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))


def _fmt_hms(sec):
    s = max(0, int(round(float(sec))))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _tv_position_info(control_url):
    try:
        resp = soap(control_url, "GetPositionInfo", "<InstanceID>0</InstanceID>")
        rm = re.search(r"<RelTime>(.*?)</RelTime>", resp)
        dm = re.search(r"<TrackDuration>(.*?)</TrackDuration>", resp)
        return {"pos": _parse_hms_sec(rm.group(1)) if rm else 0.0,
                "dur": _parse_hms_sec(dm.group(1)) if dm else 0.0}
    except Exception:
        return {"pos": 0.0, "dur": 0.0}


def _tv_mute_only(control_url):
    rc = _rendering_url(control_url)
    if not rc:
        return False
    try:
        r2 = _soap_rc(rc, "GetMute", "<InstanceID>0</InstanceID><Channel>Master</Channel>")
        mm = re.search(r"<CurrentMute>(\d+|true|false)</CurrentMute>", r2, re.I)
        if mm:
            return mm.group(1).lower() in ("1", "true")
    except Exception:
        pass
    return False


def _tv_volume_info(control_url):
    rc = _rendering_url(control_url)
    vol, muted = -1, False
    if not rc:
        return {"volume": vol, "muted": muted}
    from concurrent.futures import ThreadPoolExecutor
    def _get_vol():
        try:
            r1 = _soap_rc(rc, "GetVolume", "<InstanceID>0</InstanceID><Channel>Master</Channel>")
            vm = re.search(r"<CurrentVolume>(\d+)</CurrentVolume>", r1)
            return int(vm.group(1)) if vm else -1
        except Exception:
            return -1
    def _get_mute():
        try:
            r2 = _soap_rc(rc, "GetMute", "<InstanceID>0</InstanceID><Channel>Master</Channel>")
            mm = re.search(r"<CurrentMute>(\d+|true|false)</CurrentMute>", r2, re.I)
            return mm.group(1).lower() in ("1", "true") if mm else False
        except Exception:
            return False
    with ThreadPoolExecutor(max_workers=2) as ex:
        fv = ex.submit(_get_vol)
        fm = ex.submit(_get_mute)
        vol = fv.result()
        muted = fm.result()
    return {"volume": vol, "muted": muted}


class _TsPace:
    """Media seconds an MPEG-TS stream has delivered, read off the presentation timestamps of its
    elementary streams, so delivery can be held against the wall clock: a source that delivers
    less media than the time that passes is starving the player. Each PID is clocked by the
    highest timestamp seen on it, which rides out the reordering of video frames; a timestamp that
    jumps back or leaps ahead is a discontinuity and restarts that count without adding to it. The
    stream's media is the most any one PID has delivered."""
    def __init__(self):
        self.buf = b""
        self.clocks = {}        # pid -> [highest timestamp seen, media counted]

    @property
    def media(self):
        return max((c[1] for c in self.clocks.values()), default=0.0)

    def feed(self, chunk):
        b = self.buf + chunk
        i = 0
        n = len(b)
        while i + 188 <= n:
            if b[i] != 0x47 or (i + 188 < n and b[i + 188] != 0x47):
                i += 1
                continue
            if b[i + 1] & 0x40:                              # a payload unit starts here
                afc = (b[i + 3] >> 4) & 0x3
                p = i + 4 + (1 + b[i + 4] if afc & 0x2 else 0)
                if afc & 0x1 and p + 14 <= i + 188 and b[p] == 0 and b[p + 1] == 0 and b[p + 2] == 1 \
                        and (b[p + 7] & 0x80) and b[p + 8] >= 5:
                    pts = (((b[p + 9] & 0x0E) << 29) | (b[p + 10] << 22) | ((b[p + 11] & 0xFE) << 14)
                           | (b[p + 12] << 7) | (b[p + 13] >> 1)) / 90000.0
                    pid = ((b[i + 1] & 0x1F) << 8) | b[i + 2]
                    c = self.clocks.get(pid)
                    if c is None:
                        self.clocks[pid] = [pts, 0.0]
                    elif pts > c[0]:
                        if pts - c[0] < 30:
                            c[1] += pts - c[0]
                        c[0] = pts
                    elif c[0] - pts > 2:
                        c[0] = pts                           # jumped back: a new timeline
            i += 188
        self.buf = b[i:]


_PUSH = {"sent": 0, "media": 0.0, "queued": 0, "since": 0.0}   # the live push's last state, for the stop log


# --- Live MPEG-TS HTTP server (DLNA push) ------------------------------------
# Live HTTP server: serves the stream as non-seekable live, fresh per connect.
def make_handler(target, quality, sl_flags, extra_sl=(), tv="", hold=0.0, hold_ref=None, remux="", direct_cmd_fn=None, is_vod=False, duration=0.0):
    # remux: path to ffmpeg, when the source's transport stream is to be rewritten on the way
    # through (a stream carrying no PCR clock, which a television's demuxer may not play for long).
    # hold_ref, if given, is a 1-element list whose value the adaptive monitor mutates at runtime;
    # the writer reads it each iteration so the hold-delay depth can grow/shrink live. Falls back
    # to the fixed `hold` when absent (e.g. the DLNA path).
    def _hold():
        return hold_ref[0] if hold_ref is not None else hold
    class LiveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1" if (is_vod and duration > 0) else "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _send_live_headers(self, seek_sec=0.0):
            self.send_response(200)
            if _caption:
                self.send_header("CaptionInfo.sec", _caption_url(self.server.caption_base))
            self.send_header("Content-Type", MIME)
            self.send_header("transferMode.dlna.org", "Streaming")
            if is_vod and duration > 0:
                self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
                self.send_header("TimeSeekRange.dlna.org",
                                 f"npt={seek_sec:.3f}-{duration:.3f}/{duration:.3f}")
            else:
                self.send_header("contentFeatures.dlna.org", DLNA_LIVE_CF)
            self.send_header("Accept-Ranges", "none")
            # the TS-mode Cast receiver pulls this with fetch() from its https origin, which
            # enforces CORS (DLNA players don't care; the header is inert for them)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

        def _foreign(self):
            # fail CLOSED: only the cast target (and loopback) may pull the stream. tv is always
            # set on a real cast, so an empty tv refusing everyone is the safe default.
            return self.client_address[0] not in (tv, "127.0.0.1")

        def _serve_caption(self):
            if self.path.split("?")[0] != "/captions.srt":
                return False
            if not _caption:
                self.send_error(404)
                return True
            self.send_response(200)
            self.send_header("Content-Type", "application/x-subrip; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(_caption)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(_caption)
                event("caption-request")
            return True

        def do_HEAD(self):
            if self._foreign():
                self.send_error(403)
                return
            if self._serve_caption():
                return
            tsr = _parse_time_seek(self.headers.get("TimeSeekRange.dlna.org", ""))
            self._send_live_headers(seek_sec=tsr or 0.0)

        def do_GET(self):
            if self._foreign():
                log(f"proxy: refused {self.client_address[0]} (not the cast target {tv})")
                self.send_error(403)
                return
            if self._serve_caption():
                return
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            tsr_raw = self.headers.get("TimeSeekRange.dlna.org", "")
            tsr = _parse_time_seek(tsr_raw)
            seek_sec = max(0.0, min(tsr, max(0.0, duration - 1.0))) if (tsr is not None and duration > 0) else 0.0
            log(f"TV connected ({self.client_address[0]}) -> streamlink target: {_redact_url(target)} "
                + (f"(VOD seek={seek_sec:.1f}s/{duration:.0f}s{(' hdr=' + tsr_raw) if tsr_raw else ''})"
                   if (is_vod and duration > 0) else f"(continuous live, hold={_hold():.0f}s)"))
            stream_id = time.monotonic_ns()
            _PUSH.update(stream=stream_id, last=time.monotonic(), failed=False, closed=0,
                         sent=0, media=0.0, queued=0, since=time.monotonic())
            if getattr(self.server, "dash_buffer", None):
                start_index, start_offset, prefix = 0, 0, b""
                ram_hit = False
                resp_seek = seek_sec
                with self.server.dash_lock:
                    buf = self.server.dash_buffer
                    prepared = self.server.prepared
                    if prepared and abs(prepared[0] - seek_sec) < 1.5:
                        buf.close()
                        self.server.dash_buffer = buf = prepared[1]
                        self.server.dash_seek = seek_sec
                        self.server.prepared = None
                    elif (abs(self.server.dash_seek - seek_sec) < 0.5
                          and 0 in buf.blocks and not (buf.finished and not buf.end)):
                        pass  # replay opening packets (e.g. Samsung probe -> playback at same seek_sec)
                    else:
                        # Check if requested seek/reconnect (e.g. pause->resume or ±10s/±30s skip)
                        # falls inside our PTS/IDR-indexed RAM ring buffer!
                        hit = buf.find_ram_seek(seek_sec) if seek_sec > 0.5 else None
                        if hit is not None:
                            kf_pts, start_index, start_offset, prefix = hit
                            resp_seek = kf_pts
                            ram_hit = True
                        else:
                            buf.close()
                            buf = self.server.dash_buffer = _DashBuffer(direct_cmd_fn(seek_sec), start_sec=seek_sec)
                            self.server.dash_seek = seek_sec
                self._send_live_headers(seek_sec=resp_seek)
                event("stream-open", seek=seek_sec, duration=duration, ram=1 if ram_hit else 0)
                buf.send(self.wfile, stream_id, start_index=start_index,
                         start_offset=start_offset, prefix=prefix, seek_sec=seek_sec)
                return
            self._send_live_headers(seek_sec=seek_sec)
            event("stream-open", seek=seek_sec, duration=duration)
            # DLNA-faithful robustness, in two parts:
            #  (1) ONE HTTP response kept open indefinitely; a READER thread RESPAWNS streamlink
            #      across its restarts instead of ending the response when the source hiccups.
            #      (Ending it made the player rebuild from scratch on every blip:
            #      currentTime reset to 0 and stuck on "loading".)
            #  (2) a server-side HOLD buffer (the set-top box's reservoir): the WRITER releases
            #      only bytes that arrived >= `hold` seconds ago, so during a source outage it
            #      keeps feeding the client from the reserve and the receiver never underruns.
            #      hold=0 -> release immediately.
            import collections
            Q = collections.deque()          # (arrival_monotonic, chunk)
            qlock = threading.Lock()
            done = threading.Event()          # set when the source is dead OR the client left
            MAXQ = 64 * 1024 * 1024
            state = {"grand": 0, "gen": 0, "reader_bytes": 0}
            cmd = direct_cmd_fn(seek_sec) if direct_cmd_fn else _streamlink_cmd(*sl_flags, *extra_sl, "--stdout", "--", target, quality)

            def reader():
                duds = 0
                while not done.is_set():
                    state["gen"] += 1
                    errf = tempfile.TemporaryFile()
                    ff = None
                    try:
                        sl = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf,
                                              creationflags=NO_WINDOW)
                        if remux and not direct_cmd_fn:
                            # The stream is rewritten on the way through: same codecs, a fresh
                            # transport layer with a PCR clock and regular tables.
                            ff = subprocess.Popen([remux, "-v", "error", "-nostdin",
                                                   "-probesize", "1000000", "-analyzeduration", "1000000",
                                                   "-i", "pipe:0", "-c", "copy", "-f", "mpegts",
                                                   "-muxdelay", "0", "-muxpreload", "0",
                                                   "-flush_packets", "1", "pipe:1"],
                                                  stdin=sl.stdout, stdout=subprocess.PIPE, stderr=errf,
                                                  creationflags=NO_WINDOW)
                            sl.stdout.close()         # leaves ffmpeg as the only reader of streamlink
                    except Exception as e:
                        log(f"proxy: streamlink spawn failed: {type(e).__name__}: {str(e)[:80]}")
                        break
                    out = ff.stdout if ff else sl.stdout
                    seg = 0
                    _run_t0 = time.monotonic()
                    pace, _checked, _warned = _TsPace(), 0.0, 0.0
                    try:
                        while not done.is_set():
                            if is_vod and state["reader_bytes"] >= MAXQ:
                                while not done.is_set() and state["reader_bytes"] >= MAXQ // 2:
                                    time.sleep(0.05)
                                if done.is_set():
                                    break
                            chunk = out.read(188 * 350)
                            if not chunk:
                                break                     # streamlink ended -> respawn at live edge
                            with qlock:
                                Q.append((time.monotonic(), chunk))
                                state["reader_bytes"] += len(chunk)
                                # The queue holds what the client has not taken yet; past the cap
                                # the oldest of it goes, so a client that stopped reading cannot
                                # grow it without bound.
                                if not is_vod:
                                    while Q and state["reader_bytes"] > MAXQ:
                                        state["reader_bytes"] -= len(Q.popleft()[1])
                            seg += len(chunk)
                            pace.feed(chunk)
                            if _PUSH.get("stream") == stream_id:
                                _PUSH.update(media=pace.media, queued=state["reader_bytes"], last=time.monotonic())
                            # Media delivered against time passed. Once a minute the run's pace
                            # is logged, and a source more than 6s behind the clock is named as
                            # starving the player: nothing here can make it deliver faster, and a
                            # restart would only leave the player without data for longer.
                            _now = time.monotonic()
                            _ran = _now - _run_t0
                            if _ran >= 15 and _now - _checked >= 5:
                                _checked = _now
                                _lag = _ran - pace.media
                                if _now - state.get("paced", 0.0) >= 60:
                                    state["paced"] = _now
                                    log(f"proxy: run {state['gen']} delivered {pace.media:.0f}s of media in "
                                        f"{_ran:.0f}s ({seg * 8 / _ran / 1e6:.1f} Mbit/s)")
                                if _lag > 6 and pace.media > 0 and _now - _warned >= 30:
                                    _warned = _now
                                    log(f"proxy: the source is starving the player: {pace.media:.0f}s of "
                                        f"media in {_ran:.0f}s ({seg * 8 / _ran / 1e6:.1f} Mbit/s)")
                    finally:
                        if direct_cmd_fn:
                            code = sl.poll()
                            if code is None and not done.is_set():
                                try:
                                    code = sl.wait(timeout=0.25)
                                except subprocess.TimeoutExpired:
                                    pass
                            try:
                                errf.seek(max(0, os.fstat(errf.fileno()).st_size - 8192))
                                errors = errf.read(8192)
                                status = re.findall(rb"HTTP (?:error )?([45]\d\d)", errors)
                                event("reader-cancelled" if done.is_set() else "ffmpeg-exit",
                                      code=code, bytes=seg, http=int(status[-1]) if status else 0,
                                      timeout=b"timed out" in errors.lower(),
                                      errors=len(errors.splitlines()))
                            except OSError:
                                pass
                            if code and not done.is_set() and _PUSH.get("stream") == stream_id:
                                _PUSH["failed"] = True
                        for proc in (sl, ff):
                            if proc is None:
                                continue
                            try:
                                proc.terminate()
                                try:
                                    proc.wait(timeout=2)
                                except subprocess.TimeoutExpired:
                                    proc.kill(); proc.wait()
                            except Exception:
                                pass
                        try:
                            out.close()
                        except Exception:
                            pass
                        if seg < 100000 or not done.is_set():
                            # A run that ends on its own, however much it delivered, says why on its
                            # stderr: that and its pace tell a starved source from a dropped one.
                            try:
                                errf.seek(0)
                                err = errf.read().decode("utf-8", "replace").strip()
                                _tail = " | ".join(ln.strip() for ln in err.splitlines()[-3:])[-240:]
                                _secs = max(0.1, time.monotonic() - _run_t0)
                                log(f"proxy: streamlink run {state['gen']} ended on its own after {_secs:.0f}s, "
                                    f"{seg // 1024}KB ({seg * 8 / _secs / 1e6:.1f} Mbit/s) {_tail}")
                            except Exception:
                                pass
                        try:
                            errf.close()
                        except Exception:
                            pass
                    if done.is_set():
                        break
                    if is_vod and seg > 100000:
                        log("proxy: VOD stream reached EOF")
                        break
                    duds = duds + 1 if seg < 100000 else 0
                    if duds == 2:
                        event("source-empty")
                    if duds >= (3 if direct_cmd_fn else 40):            # source dead for a long stretch -> stop
                        log("proxy: source not delivering; ending stream")
                        break
                    time.sleep(0.25 if duds else 0.05)    # brief pause, then respawn at live edge
                done.set()

            rt = threading.Thread(target=reader, daemon=True)
            rt.start()
            # HOLD-DELAY (DVR-style time-shift): release only bytes that arrived >= `hold` seconds
            # ago. In steady state this just delivers the stream `hold` seconds late (so the
            # receiver sits ~hold behind the true live edge, reading already-settled content like a
            # PC player does). The payoff is during a SOURCE STALL: no new bytes arrive, but the
            # "arrived >= hold ago" cutoff keeps advancing through the reserve already in Q, so the
            # server KEEPS FEEDING the receiver and it never underruns for stalls shorter than hold.
            # No receiver-side seeking needed (that fought mpegts and caused reload storms).
            _told = time.monotonic()
            try:
                while True:
                    cutoff = time.monotonic() - _hold()
                    out = []
                    with qlock:
                        while Q and (Q[0][0] <= cutoff or done.is_set()):
                            c = Q.popleft()[1]
                            state["reader_bytes"] -= len(c)
                            out.append(c)
                            if len(out) >= 64:
                                break
                    if out:
                        for c in out:
                            self.wfile.write(c)
                            state["grand"] += len(c)
                        if _PUSH.get("stream") == stream_id:
                            _PUSH.update(sent=state["grand"], queued=state["reader_bytes"])
                    if time.monotonic() - _told >= 60:
                        # What the television has taken against what the source delivered: a
                        # queue that grows is a television that is not keeping up.
                        _told = time.monotonic()
                        _el = _told - _PUSH["since"]
                        log(f"proxy: television took {state['grand'] // 1024}KB in {_el:.0f}s "
                            f"({state['grand'] * 8 / max(1.0, _el) / 1e6:.1f} Mbit/s); source delivered "
                            f"{_PUSH['media']:.0f}s of media; {state['reader_bytes'] // 1024}KB waiting")
                    elif done.is_set() and not Q:
                        break                 # source dead and reserve drained
                    else:
                        time.sleep(0.03)      # nothing aged past the hold window yet
            except OSError as exc:
                event("receiver-closed", errno=exc.errno, sent=state["grand"], queued=state["reader_bytes"])
                if _PUSH.get("stream") == stream_id:
                    _PUSH["closed"] = time.monotonic()
            finally:
                done.set()                    # stop the reader
            log(f"proxy: stream ended (sent {state['grand']} bytes over {state['gen']} streamlink runs)")

    return LiveHandler


def _proxy_playlist_note(text):
    """Secret-free one-line description of a playlist the proxy served, to diagnose why a receiver
    rejects a load (media vs master, low-latency parts, fragmented-MP4, codecs, encryption). No URIs are
    included, so no signed query strings reach the log."""
    bits = ["master" if "#EXT-X-STREAM-INF" in text else "media"]
    if bits[0] == "master":
        codecs = re.findall(r'CODECS="([^"]+)"', text)
        if codecs:
            bits.append("codecs=" + ",".join(sorted({c.strip() for cs in codecs for c in cs.split(",")}))[:48])
    else:
        bits.append(f"segs={text.count('#EXTINF')}")
    if "#EXT-X-PART" in text or "#EXT-X-PRELOAD-HINT" in text:
        bits.append("LL")
    if "#EXT-X-MAP" in text:
        bits.append("fMP4")
    km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", text)
    if km:
        bits.append("enc=" + km.group(1))
    if "#EXT-X-ENDLIST" in text:
        bits.append("VOD")
    return " ".join(bits)


def _ll_fetch_url(source, req_path):
    """Build the origin URL for a low-latency playlist request: keep the source's own query (token) but
    drop any stale _HLS_msn/_HLS_part/_HLS_skip baked into it, and append only the receiver's current ones
    (from req_path). Duplicate _HLS_msn makes the origin replay the sniffed sequence and the stream stalls."""
    base, _, sq = source.partition("?")
    keep = "&".join(kv for kv in sq.split("&") if kv and not kv.split("=", 1)[0].startswith("_HLS_"))
    fwd = ""
    if "?" in req_path:
        fwd = "&".join(kv for kv in req_path.split("?", 1)[1].split("&") if kv.split("=", 1)[0].startswith("_HLS_"))
    q = "&".join(x for x in (keep, fwd) if x)
    return base + ("?" + q if q else "")


def _absolutize_mpd(text, manifest_url):
    """A DASH manifest served from the proxy must keep resolving its media against the source, not the
    proxy: a player resolves relative URLs from wherever it fetched the manifest. Top-level relative
    BaseURLs (direct under <MPD>, i.e. before the first Period) are joined onto the manifest URL; a
    manifest with no top-level base gets the manifest URL injected as one, which restores the original
    resolution root for everything deeper (a root-relative path keeps the source host, a
    directory-relative one the manifest's directory, and an absolute URL is never affected)."""
    from xml.sax.saxutils import escape, unescape
    m = re.search(r"<MPD\b[^>]*>", text)
    if not m:
        return text
    top_end = text.find("<Period")
    if top_end < 0:
        top_end = len(text)
    top = text[m.end():top_end]
    base_re = re.compile(r"(<BaseURL[^>]*>)([^<]*)(</BaseURL>)")
    tops = [t.strip() for _o, t, _c in base_re.findall(top)]
    if any(t and "://" not in unescape(t) for t in tops):
        def _fix(mo):
            t = unescape(mo.group(2).strip())
            if not t or "://" in t:
                return mo.group(0)
            return mo.group(1) + escape(urllib.parse.urljoin(manifest_url, t)) + mo.group(3)
        return text[:m.end()] + base_re.sub(_fix, top) + text[top_end:]
    if any(tops):
        return text                      # top-level bases are absolute; nothing resolves off the proxy
    return text[:m.end()] + "<BaseURL>" + escape(manifest_url) + "</BaseURL>" + text[m.end():]


def _mpd_video_heights(text):
    """Distinct video heights a DASH manifest offers, tallest first. Representations carry height=;
    audio ones carry none, and AdaptationSet-level maxHeight is a different (capitalised) attribute."""
    return sorted({int(h) for h in re.findall(r'\bheight="(\d+)"', text)}, reverse=True)


def _mpd_filter_height(text, height):
    """The manifest reduced to the video Representations at the chosen height (every codec at that
    height stays, so the player still picks one it can decode); audio is untouched. When no
    Representation matches, the full manifest comes back: a stale pick must not black out the cast."""
    blocks = re.compile(r"<Representation\b[^>]*?/>|<Representation\b.*?</Representation>", re.S)
    hexp = re.compile(r'\bheight="(\d+)"')
    if not any(m and int(m.group(1)) == height
               for m in (hexp.search(b) for b in blocks.findall(text))):
        return text
    def _keep(mo):
        m = hexp.search(mo.group(0))
        return mo.group(0) if (not m or int(m.group(1)) == height) else ""
    return blocks.sub(_keep, text)


def make_hls_proxy(source_url, hdr_map, tv="", media_kind="hls", quality="", fallbacks=None,
                   dvr_urls=None, dvr_anchor=None, relink=None):
    """Authenticating reverse-proxy for the receiver. Injects the sniffed headers/token the CDN
    requires and adds Access-Control-Allow-Origin so the https receiver can fetch this http LAN
    endpoint. media_kind 'hls' rewrites every playlist URL to route back through here (so segments and
    nested playlists inherit those headers + CORS); 'file' streams a direct media file at /live.<ext>
    and forwards byte-range requests so the receiver can seek; 'dash' serves the manifest at /live.mpd
    with its URLs resolved against the source, and the receiver fetches the media from the origin.
    relink() resolves the page again and returns the new source URL. The proxy calls it when the
    source refuses the URL being served, since a signed URL can stop being accepted mid-cast."""
    HDRS = dict(hdr_map or {})
    HDRS.setdefault("User-Agent", "Mozilla/5.0")
    # Mimic a browser's in-player fetch. Some CDNs hotlink-protect their segments by requiring the
    # Sec-Fetch-* headers a real player request carries (they 403/decoy anything that looks like a
    # non-browser fetch), even with no token or cookie. Sec-Fetch-Site must MATCH what a browser sends:
    # same-origin when the player and the media share a host, else cross-site (a mismatched value can trip
    # the check). Derive it from the sniffed Referer vs the media host; default same-origin when there's no
    # Referer (an in-player same-origin fetch, e.g. the player embedded on its own CDN). setdefault -> a
    # sniffed value still wins.
    HDRS.setdefault("Accept", "*/*")
    _ref = next((v for k, v in HDRS.items() if k.lower() == "referer"), "")
    _mh = urllib.parse.urlsplit(source_url).netloc
    HDRS.setdefault("Sec-Fetch-Site",
                    "cross-site" if (_ref and urllib.parse.urlsplit(_ref).netloc != _mh) else "same-origin")
    HDRS.setdefault("Sec-Fetch-Mode", "cors")
    HDRS.setdefault("Sec-Fetch-Dest", "empty")

    # Keep-alive session: reuse CDN connections so each segment doesn't pay a fresh TLS handshake
    # (per-segment handshakes add latency that can stall playback). Falls back to urllib if the
    # requests library is unavailable.
    class _UpstreamError(Exception):
        def __init__(self, code): self.code = code
    try:
        import requests
        _sess = requests.Session()
        # curl_cffi fetches with a real browser's TLS/HTTP2 fingerprint, which a CDN bot-check that
        # refuses a plain HTTP client accepts. Hosts signal that refusal as 403 or 410. Optional
        # dependency: when it's absent the refusal stands (no retry).
        try:
            from curl_cffi import requests as _cffi_requests
            _cffi_sess = _cffi_requests.Session()
        except Exception:
            _cffi_sess = None

        class _Resp:
            # .read() over iter_content (curl_cffi exposes the streamed body only there, not via .content):
            # read(-1) drains the whole body, read(n>=0) yields the next chunk.
            def __init__(self, r): self.headers = r.headers; self._it = r.iter_content(chunk_size=65536)
            def read(self, n=-1):
                if n is None or n < 0:
                    return b"".join(self._it)
                try:
                    return next(self._it)
                except StopIteration:
                    return b""

        # Headers the browser impersonation sets itself to match its fingerprint - our sniffed values would
        # desync it, so on the retry keep only the request-specific ones (Referer/Origin/Cookie/...).
        _IMPERSONATE_OWNS = ("user-agent", "accept", "accept-encoding", "accept-language",
                             "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")

        def _fetch(url, timeout=10):
            r = _sess.get(url, headers=HDRS, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess is not None:
                r.close()
                hdrs = {k: v for k, v in HDRS.items() if k.lower() not in _IMPERSONATE_OWNS}
                r = _cffi_sess.get(url, headers=hdrs, stream=True, timeout=timeout, impersonate="chrome")
            if r.status_code >= 400:
                code = r.status_code; r.close(); raise _UpstreamError(code)
            return _Resp(r)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            r = _sess.get(url, headers=h, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess is not None:
                r.close()
                ch = {k: v for k, v in h.items() if k.lower() not in _IMPERSONATE_OWNS}
                r = _cffi_sess.get(url, headers=ch, stream=True, timeout=timeout, impersonate="chrome")
            return r.status_code, r.headers, r.iter_content(65536), r
    except ImportError:
        def _fetch(url, timeout=10):
            try:
                return urllib.request.urlopen(urllib.request.Request(url, headers=HDRS), timeout=timeout)
            except urllib.error.HTTPError as e:
                raise _UpstreamError(e.code)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            try:
                r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
                status = r.getcode() or 200
            except urllib.error.HTTPError as e:
                status, r = e.code, e
            def _it():
                while True:
                    c = r.read(65536)
                    if not c:
                        break
                    yield c
            return status, r.headers, _it(), r

    def _rewrite(text, base):
        # point every URL (segment, variant, key, map) at /p?u=<absolute> so it stays proxied
        out = []
        for ln in text.splitlines():
            s = ln.rstrip("\r")
            if not s.strip():
                out.append(s); continue
            if s.startswith("#"):
                m = re.search(r'URI="([^"]+)"', s)
                if m:
                    au = urllib.parse.urljoin(base, m.group(1))
                    s = s[:m.start(1)] + "/p?u=" + urllib.parse.quote(au, safe="") + s[m.end(1):]
                out.append(s); continue
            au = urllib.parse.urljoin(base, s.strip())
            out.append("/p?u=" + urllib.parse.quote(au, safe=""))
        return "\n".join(out) + "\n"

    def _qparam(path, key):
        """Every value for a query key, unquoted without parse_qs's +->space rule - a proxied segment url
        can carry a literal '+' in a base64 signature that '+'->space would corrupt into a 404."""
        qs = path.split("?", 1)[1] if "?" in path else ""
        return [urllib.parse.unquote(kv[len(key) + 1:]) for kv in qs.split("&") if kv.startswith(key + "=")]

    dbg = {"m3u8": False, "seg": False, "segn": 0, "refused": False, "err": 0, "dewrap": False, "frange": 0, "paths": set()}   # log the first of each event only once
    cur = {"src": source_url}      # the playlist being served; recovery below may move it to a fallback
    _spawned = time.monotonic()
    _fallbacks = [f for f in (fallbacks or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _relink_lock = threading.Lock()
    _relink_at = [0.0]

    def _relink_src(stale):
        """The source url to serve once `stale` is refused: newly resolved from the page, or '' when
        there is none. Requests refused together share one resolve, and a new one runs at most
        every 20s."""
        with _relink_lock:
            if cur["src"] != stale:
                return cur["src"]          # a request refused at the same time already resolved it
            if not relink or time.monotonic() - _relink_at[0] < 20:
                return ""
            _relink_at[0] = time.monotonic()
            src = relink() or ""
            if src and src != stale:
                cur["src"] = src
                log(f"proxy: source url refused; resolved the page again -> "
                    f"{_redact_url(src).rsplit('/', 1)[-1][:40]}")
                return src
            log("proxy: source url refused; resolving the page again gave no new url")
            return ""

    # --- The live tail of a window stitched to the live edge -------------------------------------
    # The source serves a live segment for only a few minutes after it leaves its listing, while
    # the window has to offer every one of them until the cast ends. So the listing is read here
    # every second, each new segment is fetched the moment it is known and written under the tail
    # cache, and /t/<seq> serves it from there. The segment the source announces ahead of listing
    # it is fetched as well: it arrives as it is produced, which puts its last byte in the cache
    # the moment the segment ends.
    def _tail_source_text():
        """The live listing, from a url re-resolved from the page once this one is refused."""
        try:
            return _fetch(cur["src"], timeout=6).read().decode("utf-8", "replace")
        except _UpstreamError:
            _fresh = _relink_src(cur["src"])
            if not _fresh:
                raise
            return _fetch(_fresh, timeout=6).read().decode("utf-8", "replace")

    def _tail_fetch(seq, out=None, begin=None):
        """Fetch tail segment `seq` into the cache, handing each piece to `out` as it arrives when a
        receiver is waiting on it; begin() is called ahead of the first piece, so the response's
        status can wait for the fetch to produce something. The entry is already marked busy by
        the caller. True once the file is complete."""
        _ent = (_REPLAY["tail"] or {}).get(seq)
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        _n = 0
        try:
            if not _ent:
                raise _UpstreamError(404)
            with _WIN["cv"]:
                _WIN["tried"][seq] = _ent[0]
            os.makedirs(os.path.dirname(_path), exist_ok=True)
            with open(_path, "wb") as f:
                r = _fetch(_ent[0], timeout=12)
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    f.flush()
                    _n += len(chunk)
                    if out is not None:
                        # A receiver that stops reading (it moved elsewhere) does not stop the
                        # fetch: the segment is kept for whenever it is asked for again.
                        try:
                            if begin is not None:
                                begin()
                                begin = None
                            out.write(chunk)
                            if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                                _SEG_SERVED["at"] = time.monotonic()
                        except OSError:
                            out = None
                    with _WIN["cv"]:
                        _WIN["size"][seq] = _n
                        _WIN["cv"].notify_all()
            if _n == 0:
                raise _UpstreamError(204)
            with _WIN["cv"]:
                _WIN["state"][seq] = "done"
                _WIN["bytes"] += _n
                _WIN["cv"].notify_all()
            return True
        except Exception as e:
            with _WIN["cv"]:
                _WIN["tries"][seq] = _WIN["tries"].get(seq, 0) + 1
                _WIN["state"][seq] = "wait" if _WIN["tries"][seq] < 3 else "fail"
                _WIN["size"].pop(seq, None)
                _WIN["failed"] += 1
                _nf = _WIN["failed"]
                _WIN["cv"].notify_all()
            try:
                os.remove(_path)
            except OSError:
                pass
            if _nf <= 5 or _nf % 50 == 0:
                _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                log(f"proxy: tail segment {seq} could not be fetched ({_why}); {_nf} so far")
            return False

    def _tail_worker():
        """Fetches the tail segments nothing has reached for yet, newest first: the edge is what is
        being played, and the rest has minutes before the source stops serving it."""
        while True:
            with _WIN["cv"]:
                while True:
                    _pend = [k for k, v in _WIN["state"].items() if v == "wait"]
                    if _pend or _WIN["stop"]:
                        break
                    _WIN["cv"].wait(1.0)
                if _WIN["stop"]:
                    return
                _seq = max(_pend)
                _WIN["state"][_seq] = "busy"
                _WIN["size"][_seq] = 0
            _tail_fetch(_seq)

    def _tail_serve(seq, h):
        """Answer a receiver's request for tail segment `seq` from the cache, following the file as
        a worker fills it, or fetching the segment here when nobody has yet. An error status goes
        out while nothing has been sent; once the body has begun, a failure ends the connection
        and the receiver's retry gets it again."""
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
            if _st in (None, "wait", "fail"):
                _WIN["state"][seq] = "busy"
                _WIN["size"][seq] = 0
                _st = "mine"

        def _head(length=None):
            h.send_response(200)
            h.send_header("Content-Type", "video/mp2t")
            h._cors(([("Content-Length", str(length))] if length is not None else []) + [("Connection", "close")])
            h.end_headers()

        if _st == "done":
            _n = os.path.getsize(_path)
            _head(_n)
            with open(_path, "rb") as f:
                shutil.copyfileobj(f, h.wfile, 262144)
            _SEG_SERVED["at"] = time.monotonic()
            return
        if _st == "mine":
            _begun = []
            if not _tail_fetch(seq, h.wfile, lambda: (_head(), _begun.append(1))) and not _begun:
                h.send_error(502)
            _SEG_SERVED["at"] = time.monotonic()
            return
        # Being fetched by a worker: hand over what has landed, then each piece as it does. The
        # worker creates the file right after marking the entry busy; wait for that.
        _until = time.monotonic() + 15.0
        while not os.path.exists(_path) and time.monotonic() < _until:
            with _WIN["cv"]:
                if _WIN["state"].get(seq) != "busy":
                    break
                _WIN["cv"].wait(0.1)
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
        if _st == "done" and os.path.exists(_path):
            _tail_serve(seq, h)             # it completed while this waited
            return
        if _st != "busy" or not os.path.exists(_path):
            h.send_error(502)              # the fetch failed; the receiver's retry fetches it here
            return
        _head()
        _sent = 0
        with open(_path, "rb") as f:
            while True:
                with _WIN["cv"]:
                    while _WIN["state"].get(seq) == "busy" and _WIN["size"].get(seq, 0) <= _sent:
                        _WIN["cv"].wait(0.2)
                    _st, _have = _WIN["state"].get(seq), _WIN["size"].get(seq, 0)
                if _st not in ("busy", "done"):
                    return
                chunk = f.read(262144)
                if chunk:
                    h.wfile.write(chunk)
                    _sent += len(chunk)
                    _SEG_SERVED["at"] = time.monotonic()
                elif _st == "done" and _sent >= _have:
                    return

    def _tail_keeper():
        """Builds the window and keeps it growing: the recording as it stands when the cast starts,
        read once, as the base; then the live listing read every second, each segment it adds
        fetched as it appears."""
        _rt = ""
        for _ in range(3):
            try:
                _rt = _fetch(_REPLAY["rec"], timeout=8).read().decode("utf-8", "replace")
            except Exception:
                _rt = ""
            if _rt.lstrip().startswith("#EXTM3U"):
                break
            time.sleep(1.0)
        _b = (_stitch_base(_rt, _REPLAY["rec"]) if _rt.lstrip().startswith("#EXTM3U")
              else {"lines": [], "dur": 0.0, "end": None, "n": 0})
        with _WIN["cv"]:
            _REPLAY["base"] = _b
            _REPLAY["tail"] = OrderedDict()
        if _b["n"]:
            log(f"proxy: window base is {_b['n']} recording segments, {_b['dur'] / 3600:.2f}h, "
                f"ending {_b['end'].strftime('%H:%M:%S') if _b['end'] else '?'} UTC")
        else:
            log("proxy: the recording could not be read; the window starts at the live edge")
        for _ in range(2):
            threading.Thread(target=_tail_worker, daemon=True).start()
        _err_at, _rep_at, _ended = 0.0, time.monotonic(), False
        while not _WIN["stop"]:
            _t0 = time.monotonic()
            try:
                _text = _tail_source_text()
            except Exception as e:
                _text = ""
                if time.monotonic() - _err_at > 60:
                    _err_at = time.monotonic()
                    _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                    log(f"proxy: the live listing could not be read ({_why}); the tail waits")
            if _text.lstrip().startswith("#EXTM3U"):
                with _WIN["cv"]:
                    _tail = _REPLAY["tail"]
                    _was, _n0 = _REPLAY["tail_seq"], len(_tail)
                    _REPLAY["tail_seq"] = _stitch_tail(_text, cur["src"], _b["end"], _tail, _was)
                    _tail_announce(_text, cur["src"], _tail, _REPLAY["tail_seq"])
                    for _sq, _e in _tail.items():
                        _st = _WIN["state"].get(_sq)
                        if _st is None or (_st == "fail" and _WIN["tried"].get(_sq) != _e[0]):
                            _WIN["state"][_sq] = "wait"
                    if _was < 0 and _REPLAY["tail_seq"] >= 0:
                        _t0s = next(iter(_tail.values()))[2]
                        log(f"proxy: live tail starts at sequence {next(iter(_tail))}"
                            + (f", {_t0s.strftime('%H:%M:%S')} UTC" if _t0s else ""))
                    if len(_tail) != _n0 or _REPLAY["tail_seq"] != _was or not _REPLAY["rec_text"]:
                        _REPLAY["rec_text"] = _stitched_text(_b, _tail)
                        _REPLAY["rec_dur"] = _b["dur"] + sum(e[1] for e in _tail.values())
                    _WIN["cv"].notify_all()
                if "#EXT-X-ENDLIST" in _text and not _ended:
                    _ended = True
                    log("proxy: the broadcast ended; the window stays as it is")
                    _WIN["ended_at"] = time.monotonic()
            if time.monotonic() - _rep_at > 600:
                _rep_at = time.monotonic()
                with _WIN["cv"]:
                    _kept = sum(1 for v in _WIN["state"].values() if v == "done")
                    _gb, _nf = _WIN["bytes"] / 1e9, _WIN["failed"]
                log(f"proxy: the tail holds {_kept} live segments, {_gb:.2f} GB on disk"
                    + (f"; {_nf} could not be fetched" if _nf else ""))
            time.sleep(max(0.2, (5.0 if _ended else 1.0) - (time.monotonic() - _t0)))

    if _REPLAY["rec"] and _REPLAY["stitch"]:
        threading.Thread(target=_tail_keeper, daemon=True).start()
    _dvrs = [f for f in (dvr_urls or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _dvr = {"src": None, "text": None, "at": 0.0}   # resolved recording playlist, briefly cached
    if dvr_anchor:
        _REPLAY.update(anchor=dvr_anchor, t0=time.monotonic())

    # In-flight direct-file responses. Seeking makes the receiver stop reading the response it has and
    # open a new range request, so the old one is left blocked writing to a socket nobody drains while
    # still holding its upstream connection. Hosts that serve a limited number of connections at a time
    # then keep the new request waiting, which shows up as a seek that hangs. Each new file request
    # therefore supersedes the ones the receiver left behind.
    _files, _files_lock, _files_seq = {}, threading.Lock(), [0]

    def _claim_file_stream(sock):
        """Register this response and drop the ones the receiver stopped reading. A stream still
        delivering bytes is left alone, so a player that fetches over several connections keeps them."""
        now = time.monotonic()
        with _files_lock:
            _files_seq[0] += 1
            for st in _files.values():
                if st["sock"] is sock or now - st["wrote"] < 1:
                    continue
                st["live"] = False
                if st["up"] is not None:
                    try:
                        st["up"].close()           # hand the upstream connection back
                    except Exception:
                        pass
                try:
                    st["sock"].shutdown(socket.SHUT_RDWR)   # release a write that nobody is reading
                except OSError:
                    pass
            _files[_files_seq[0]] = {"sock": sock, "up": None, "live": True, "wrote": now}
            return _files_seq[0]

    def _track_file_stream(fid, up):
        """Attach the upstream response to a claimed stream; False once it has been superseded."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["up"] = up
            return st["live"]

    def _file_stream_tick(fid):
        """Mark progress on a stream and report whether it is still wanted."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["wrote"] = time.monotonic()
            return st["live"]

    def _drop_file_stream(fid, up):
        with _files_lock:
            _files.pop(fid, None)
        if up is not None:
            try:
                up.close()
            except Exception:
                pass

    def _align_to_request(req_range, status, uh):
        """Ranging headers to answer with, plus how many leading bytes to drop, when the host starts a
        range response earlier than asked (some ignore Range and send the file from the top). Keeping
        the receiver's own offsets is what lets it seek: bytes delivered under the wrong offset decode
        at the wrong timestamp, leaving the playhead in a hole. Returns (status, range, length, skip)."""
        crange, clen = uh.get("Content-Range"), uh.get("Content-Length")
        m = re.match(r"bytes=(\d+)-", req_range or "")
        if not m:
            return status, crange, clen, 0
        want = int(m.group(1))
        got = re.match(r"bytes\s+(\d+)-\d*/(\d+|\*)", crange or "")
        if got:
            start, total = int(got.group(1)), (None if got.group(2) == "*" else int(got.group(2)))
        elif status == 200:
            start = 0
            total = int(clen) if (clen or "").isdigit() else None
        else:
            return status, crange, clen, 0
        if start >= want:
            return status, crange, clen, 0
        skip = want - start
        if total is None:
            return status, crange, clen, skip
        return 206, f"bytes {want}-{total - 1}/{total}", str(total - want), skip

    class HlsProxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def do_OPTIONS(self):
            self.send_response(204); self._cors(); self.send_header("Content-Length", "0"); self.end_headers()
        def _serve_m3u8(self, text, base):
            body = _rewrite(text, base).encode()
            self.send_response(200); self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self._cors([("Content-Length", str(len(body))), ("Connection", "close")]); self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self._foreign():
                if not dbg["refused"]:
                    dbg["refused"] = True
                    log(f"proxy: REFUSED {self.client_address[0]} (cast target is {tv}): client can't reach the stream")
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            res_tail = p                      # what we're serving, for an upstream-error log
            if _dvrs and len(dbg["paths"]) < 6 and p not in dbg["paths"]:
                dbg["paths"].add(p)
                log(f"proxy: target requested {p}")
            try:
                if media_kind == "file":
                    # Direct media file: forward the receiver's Range so it can seek; relay the ranging
                    # headers (status 206 + Content-Range) the player needs.
                    req_range = self.headers.get("Range")
                    fid, up = _claim_file_stream(self.connection), None
                    try:
                        status, uh, body_it, up = _fetch_ranged(source_url, req_range)
                        if not _track_file_stream(fid, up):
                            return
                        ct = uh.get("Content-Type") or ""
                        if not ct.startswith("video/"):   # many direct-download hosts serve the file as
                            ct = "video/webm" if p.endswith(".webm") else "video/mp4"   # octet-stream; the receiver needs a video type
                        status, crange, clen, skip = _align_to_request(req_range, status, uh)
                        extra = [("Accept-Ranges", "bytes")]
                        if crange:
                            extra.append(("Content-Range", crange))
                        if clen is not None:
                            extra.append(("Content-Length", clen))
                        else:
                            extra.append(("Connection", "close"))
                        if dbg["frange"] < 60:
                            dbg["frange"] += 1
                            log(f"proxy: file {req_range or 'from the top'} -> upstream {status} "
                                f"{uh.get('Content-Range') or 'unranged'}"
                                + (f", trimming {skip}B to line up" if skip else ""))
                        self.send_response(status)
                        self.send_header("Content-Type", ct)
                        self._cors(extra); self.end_headers()
                        for chunk in body_it:
                            if not _file_stream_tick(fid):
                                self.close_connection = True
                                break
                            if not chunk:
                                continue
                            if skip:
                                if len(chunk) <= skip:
                                    skip -= len(chunk); continue
                                chunk, skip = chunk[skip:], 0
                            self.wfile.write(chunk)
                    finally:
                        _drop_file_stream(fid, up)
                    return
                if p == "/dvr.m3u8" and _dvrs:
                    # The recording of the broadcast being cast live. Resolved lazily (first candidate
                    # whose fetch is an HLS playlist) and cached briefly: a rewound player refetches
                    # nothing, and a growing snapshot stays reasonably fresh across seeks.
                    now = time.time()
                    if _dvr["text"] is None or now - _dvr["at"] > 8:
                        def _txt(u):
                            try:
                                return _fetch(u).read().decode("utf-8", "replace")
                            except Exception:
                                return None
                        if _dvr["src"] is None:
                            _dvr["src"] = _recording_among(_dvrs, _txt, quality) or None
                        if _dvr["src"]:
                            t = _txt(_dvr["src"])
                            if t:
                                _dvr.update(text=t, at=now)
                    if _dvr["text"] is None:
                        self.send_error(404)
                        return
                    if not dbg.get("dvr"):
                        dbg["dvr"] = True
                        log(f"proxy: receiver fetched /dvr.m3u8 [{_proxy_playlist_note(_dvr['text'])}]")
                    self._serve_m3u8(_dvr["text"], _dvr["src"])
                    return
                if media_kind == "dash" and p == "/live.mpd":
                    # Fetched from the source per request, so a dynamic manifest refreshes through the
                    # proxy; the media itself is fetched by the receiver straight from the origin, which
                    # the absolutized URLs point at.
                    r = _fetch(source_url)
                    text = r.read().decode("utf-8", "replace")
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.mpd [{len(text)}B manifest] (client {self.client_address[0]})")
                    text = _absolutize_mpd(text, source_url)
                    _qm = re.match(r"(\d+)", quality or "")
                    if _qm:
                        text = _mpd_filter_height(text, int(_qm.group(1)))
                    body = text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/dash+xml")
                    self._cors([("Content-Length", str(len(body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if p == "/window.m3u8" and _REPLAY["rec"]:
                    # The window's master: one variant, the listing below, with its codecs named.
                    _body = _window_master(_REPLAY["rec"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"] and _REPLAY["stitch"]:
                    # The window stitched to the live edge: the recording as it stood when the cast
                    # started, then every live segment since, kept up by _tail_keeper. The listing
                    # only ever grows at its end: a segment once listed keeps its place, its duration
                    # and its content, which is what lets the player carry on across each refresh.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    with _WIN["cv"]:
                        _until = time.monotonic() + 4.0
                        while not _REPLAY["rec_text"] and time.monotonic() < _until:
                            _WIN["cv"].wait(0.25)
                        _body = (_REPLAY["rec_text"] or "").encode("utf-8")
                    if not _body:
                        self.send_error(503); return
                    _hd = [("Connection", "close")]
                    if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                        # Hours of two-second segments make a long listing, read every couple of
                        # seconds; compressed it is a few percent of that.
                        _body = gzip.compress(_body, 6)
                        _hd.append(("Content-Encoding", "gzip"))
                    _hd.append(("Content-Length", str(len(_body))))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors(_hd)
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"]:
                    # A growing recording served as one open window. The source regenerates it
                    # every half minute or so; it is read again at most every 5s and served open.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    if time.monotonic() - _REPLAY["rec_at"] > 5.0 or not _REPLAY["rec_text"]:
                        try:
                            _rt = _fetch(_REPLAY["rec"]).read().decode("utf-8", "replace")
                        except Exception:
                            _rt = ""
                        if _rt.lstrip().startswith("#EXTM3U"):
                            _REPLAY["rec_text"], _REPLAY["rec_dur"] = _window_playlist(_rt, _REPLAY["rec"])
                            _REPLAY["rec_at"] = time.monotonic()
                            if not dbg.get("winspan") or time.monotonic() - dbg["winspan"] > 600:
                                dbg["winspan"] = time.monotonic()
                                log(f"proxy: window spans {_REPLAY['rec_dur'] / 3600:.2f}h of the recording")
                    if not _REPLAY["rec_text"]:
                        self.send_error(503); return
                    _body = _REPLAY["rec_text"].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8" and _REPLAY["anchor"]:
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [replay from {_REPLAY['anchor']['seq']}] "
                            f"(client {self.client_address[0]})")
                    # The edge moves while the cast runs, so it is read again, briefly cached: the
                    # player refetches this every few seconds and the source's own window is 30s.
                    if time.monotonic() - _REPLAY["at"] > 2.0 or not _REPLAY["text"]:
                        _up = None
                        try:
                            _up = _fetch(cur["src"]).read().decode("utf-8", "replace")
                        except Exception:
                            _up = None
                        if _up:
                            _tail = [l.strip() for l in _up.splitlines()
                                     if l.strip() and not l.startswith("#")]
                            _n = _seq_in(_tail[-1]) if _tail else 0
                            if _n:
                                _REPLAY["live"] = _n
                        if _REPLAY["live"]:
                            _REPLAY["text"] = _dvr_playlist(_REPLAY["anchor"], _REPLAY["live"],
                                                            _REPLAY["window"])
                            _REPLAY["at"] = time.monotonic()
                    _body = (_REPLAY["text"] or "").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8":
                    # Forward only the receiver's blocking-reload params, dropping the source's stale ones
                    # (see _ll_fetch_url). The rewrite base stays the playlist being served.
                    _src = cur["src"]
                    try:
                        r = _fetch(_ll_fetch_url(_src, self.path))
                    except _UpstreamError as e:
                        # A host that mints per-request signatures can kill the chosen url between the
                        # classify fetch and this one. Name the timing (it separates a spent/expired
                        # signature from a dead source). A source resolved from its page gets a newly
                        # signed url from the page right away. Otherwise, or when that yields none, give
                        # the same url one more chance for a flaky edge, then move to a sniffed sibling:
                        # the stream the page itself is playing provably serves.
                        log(f"proxy: source playlist {e.code} {time.monotonic() - _spawned:.0f}s after "
                            f"spawn; " + ("resolving the page again" if relink else "retrying once"))
                        r = None
                        _fresh = _relink_src(_src) if relink else ""
                        if _fresh:
                            try:
                                r = _fetch(_ll_fetch_url(_fresh, self.path))
                            except _UpstreamError as e4:
                                log(f"proxy: re-resolved url -> {e4.code}")
                        if r is None:
                            time.sleep(1.0)
                            try:
                                r = _fetch(_ll_fetch_url(cur["src"], self.path))
                            except _UpstreamError as e2:
                                log(f"proxy: retry -> {e2.code}")
                                for fb in _fallbacks:
                                    if fb == cur["src"]:
                                        continue
                                    try:
                                        r = _fetch(fb)
                                    except _UpstreamError as e3:
                                        log(f"proxy: fallback {_redact_url(fb).rsplit('/', 1)[-1][:40]} -> {e3.code}")
                                        continue
                                    cur["src"] = fb
                                    log("proxy: source url stayed dead; casting the stream the page is playing instead")
                                    break
                        if r is None:
                            raise e
                    text = r.read().decode("utf-8", "replace")
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [{_proxy_playlist_note(text)}] (client {self.client_address[0]})")
                    self._serve_m3u8(text, cur["src"])
                    return
                if p.startswith("/t/"):
                    # A segment of the window's live tail, by its sequence in the listing. Served
                    # from the cache once fetched; followed as it lands while the keeper is fetching
                    # it; fetched here, and kept, when nothing has reached for it yet.
                    try:
                        _seq = int(p[3:])
                    except ValueError:
                        self.send_error(400); return
                    if not (_REPLAY["tail"] or {}).get(_seq):
                        self.send_error(404); return
                    _SEG_SERVED["at"] = time.monotonic()
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    _tail_serve(_seq, self)
                    return
                if p == "/p" or p.startswith("/s/") or p.startswith("/r/"):
                    _seg_t0 = time.monotonic()
                    _SEG_SERVED["at"] = _seg_t0    # a segment in flight is progress too, not only a finished one
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    if p.startswith("/s/"):
                        # A replay's playlist names its segments by number alone, so the url is built
                        # back here from the one the anchor was taken from, under whichever of the
                        # source's generations last answered: a listing spanning a day crosses several,
                        # in both directions from where it was anchored.
                        if not _REPLAY["anchor"]:
                            self.send_error(404); return
                        try:
                            u = _seq_url(_REPLAY["anchor"]["tpl"], int(p[3:]))
                        except ValueError:
                            self.send_error(400); return
                        if _REPLAY["gd"]:
                            u = _lmt_url(u, _lmt_in(u) + _REPLAY["gd"])
                    elif p.startswith("/r/"):
                        # A segment of the window, named by its file under the recording's playlist.
                        if not _REPLAY["rec"] or "/" in p[3:] or ".." in p:
                            self.send_error(404); return
                        u = urllib.parse.urljoin(_REPLAY["rec"], p[3:])
                    else:
                        u = (_qparam(self.path, "u") or [""])[0]
                    if not u:
                        self.send_error(400); return
                    res_tail = _redact_url(u).rsplit("/", 1)[-1] or p
                    is_pl = u.split("?")[0].endswith(".m3u8")
                    try:
                        r = _fetch(_ll_fetch_url(u, self.path) if is_pl else u)   # forward blocking-reload for a nested LL chunklist
                    except _UpstreamError as e:
                        # A replay playing forward crosses out of the generation it was anchored in,
                        # and the next one refuses the numbers that are not its own. Refusal is the
                        # only thing a wrong generation returns, so the next one up is safe to ask.
                        r = None
                        if e.code == 404 and _REPLAY["anchor"] and _lmt_in(u):
                            # A day of broadcast spans several of the source's generations, and each
                            # refuses the numbers that are not its own. Refusal is all a wrong one
                            # returns, so its neighbours can be asked in turn: earlier for the stretch
                            # before the anchor, later for the stretch after it. The one that answers
                            # is remembered, since the next segment asked for is usually beside it.
                            _base = _lmt_in(u) - _REPLAY["gd"]
                            for _d in (d for i in range(1, 7) for d in (-i, i)):
                                _try = _REPLAY["gd"] + _d
                                try:
                                    r = _fetch(_lmt_url(u, _base + _try))
                                    _REPLAY["gd"] = _try
                                    break
                                except _UpstreamError:
                                    continue
                        if r is None:
                            raise
                        if not dbg.get("gen"):
                            dbg["gen"] = True
                            log("proxy: the replay crossed into a later media generation")
                    ctype = r.headers.get("Content-Type", "")
                    if is_pl or "mpegurl" in ctype:
                        self._serve_m3u8(r.read().decode("utf-8", "replace"), u)
                        return
                    first = r.read(65536)
                    ct = ctype
                    # A segment can carry a header ahead of the real media: some hosts prepend a tiny
                    # valid image (e.g. a 1x1 PNG, then MPEG-TS) so an image-only CDN accepts the upload.
                    # Strip to where the media starts so the decoder gets a clean stream.
                    if first[:1] == b"\x89" or first[:3] == b"\xff\xd8\xff" or first[:3] == b"GIF" or ct.startswith("image/"):
                        _k, _at = _media_signature(first)
                        if _at > 0:
                            first = first[_at:]
                            ct = "video/mp2t" if _k == "ts" else "video/mp4"
                            if not dbg["dewrap"]:
                                dbg["dewrap"] = True
                                log(f"proxy: stripped a {_at}-byte image header off segments ({_k})")
                    # A segment served under a non-media Content-Type (some sites label fMP4/TS as
                    # text/html or an image type): label it from its own bytes so the receiver's player
                    # accepts it (fMP4 starts with an MP4 box; TS with a 0x47 sync byte).
                    if (not ct) or "text/html" in ct or "octet-stream" in ct or ct.startswith("image/"):
                        if first[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx", b"mdat"):
                            ct = "video/mp4"
                        elif first[:1] == b"\x47":
                            ct = "video/mp2t"
                        else:
                            ct = ct or "video/mp2t"
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self._cors([("Connection", "close")]); self.end_headers()
                    _sent = 0
                    if first:
                        self.wfile.write(first)
                        _sent = len(first)
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        _sent += len(chunk)
                        if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                            _SEG_SERVED["at"] = time.monotonic()   # bytes still moving = still progressing
                    # What one segment costs, for the first few of a cast. Playback cannot begin until
                    # the receiver has identified the media, and it identifies it by reading a whole
                    # segment, so this is the size and the wait the first frame is behind.
                    _SEG_SERVED["at"] = time.monotonic()
                    if dbg["segn"] < 3:
                        dbg["segn"] += 1
                        log(f"proxy: segment {dbg['segn']} served {_sent / 1048576:.1f}MB in "
                            f"{time.monotonic() - _seg_t0:.1f}s")
                    return
                self.send_error(404)
            except _UpstreamError as e:
                if dbg["err"] < 4:               # the CDN rejected a segment/playlist -> the receiver can't play it
                    dbg["err"] += 1
                    log(f"proxy: upstream {e.code} for {res_tail}")
                if p in ("/live.m3u8", "/live.mpd") and e.code in (403, 404, 410):
                    # the MAIN source is gone (a signed url that expired) - flag it so the control server's
                    # /status can tell the popup the stream expired and to reload the page. A per-segment
                    # error (the /p path) isn't fatal, so only flag the manifest paths.
                    try:
                        with open(PROXY_ERR_FILE, "w", encoding="utf-8") as _ef:
                            json.dump({"code": e.code, "ts": time.time()}, _ef)
                    except Exception:
                        pass
                try: self.send_error(e.code)     # propagate the CDN's 404/etc so the player retries correctly
                except Exception: pass
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            except Exception as e:
                try:
                    log(f"proxy: HLS fetch failed ({p}): {type(e).__name__}: {str(e)[:80]}")
                    self.send_error(502)
                except Exception:
                    pass
    return HlsProxy


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # TVs/Chromecasts reset connections constantly (closing keep-alives, seeking); those are
        # benign, so don't spew a traceback for them. Real handler errors are logged via log().
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


# --- Google Cast (Chromecast / Android TV) -----------------------------------
# Cast speaks a TLS+protobuf protocol (not DLNA/SOAP) and its receiver plays HLS, not raw
# MPEG-TS, so cast targets get the HLS proxy below instead of the live.ts server. pychromecast
# (+ zeroconf) is imported lazily so a DLNA-only install never needs it.
def discover_cast_devices(timeout=2.0):
    """mDNS browse for _googlecast._tcp devices. Returns device dicts (kind='cast'); [] if
    zeroconf isn't installed (cast support is optional)."""
    try:
        from zeroconf import Zeroconf, ServiceBrowser
    except Exception:
        return []
    found = {}

    def _txt(props, key):
        v = props.get(key.encode()) if isinstance(props, dict) else None
        if v is None and isinstance(props, dict):
            v = props.get(key)
        return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else (v or "")

    class _Listener:
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name, timeout=1500)
            except Exception:
                info = None
            if not info:
                return
            try:
                addrs = info.parsed_addresses()
            except Exception:
                addrs = []
            host = next((a for a in addrs if ":" not in a), addrs[0] if addrs else None)
            if not host:
                return
            props = info.properties or {}
            uid = _txt(props, "id") or name
            found[uid] = {
                "id": "cast:" + uid,
                "name": _txt(props, "fn") or host,
                "host": host,
                "model": _txt(props, "md") or "",
                "kind": "cast",
                "port": info.port or 8009,
                "uuid": _txt(props, "id"),
            }

        def update_service(self, *a):
            pass

        def remove_service(self, *a):
            pass

    try:
        zc = Zeroconf()
    except Exception as e:
        zc = None                      # no multicast socket on this network
        _disc_note("mdns", e)
    if zc is not None:
        try:
            ServiceBrowser(zc, "_googlecast._tcp.local.", _Listener())
            time.sleep(timeout)
        except Exception:
            pass
        finally:
            try:
                zc.close()
            except Exception:
                pass
    return list(found.values())


CAST_HOSTS_FILE = os.path.join(TOKEN_DIR, "cast-hosts.json")   # hosts confirmed as Cast devices (persisted)
_known_cast_hosts = None


def _cast_hosts():
    """Hosts known to be Cast devices. A TV's Cast port sleeps in standby, so once a host is seen answering
    Cast it's remembered (persisted across restarts) and kept on the Cast path rather than demoted to the
    DLNA player, which can't run the branded receiver."""
    global _known_cast_hosts
    if _known_cast_hosts is None:
        try:
            with open(CAST_HOSTS_FILE, encoding="utf-8") as f:
                _known_cast_hosts = set(json.load(f))
        except Exception:
            _known_cast_hosts = set()
    return _known_cast_hosts


def _remember_cast_host(host):
    hosts = _cast_hosts()
    if host and host not in hosts:
        hosts.add(host)
        try:
            os.makedirs(TOKEN_DIR, exist_ok=True)
            with open(CAST_HOSTS_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(hosts), f)
        except Exception:
            pass


def discover_all_devices():
    """DLNA (SSDP) + Cast (mDNS) renderers, discovered in parallel and merged. One physical device
    can answer on both (an Android TV, a modern TV with Chromecast built-in): each way of reaching
    it is listed as its own entry, the entries of one host share a group, and one of them is marked
    preferred. Cast is preferred: it drives the branded receiver (own title, tolerant playback,
    remote exit) over a plain HLS proxy; SLC_PREFER_DLNA=1 prefers the DLNA (MPEG-TS/SOAP) entry."""
    from concurrent.futures import ThreadPoolExecutor
    devs = []
    _DISC_ERR.update(errno=0, name="", where="")
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(discover_dlna_renderers), ex.submit(discover_cast_devices)]
        for f in futs:
            try:
                devs += f.result()
            except Exception:
                pass
    prefer_dlna = os.environ.get("SLC_PREFER_DLNA") == "1"
    by_host = {}
    for d in devs:
        if d.get("host"):
            by_host.setdefault(d["host"], {})
            by_host[d["host"]].setdefault(d.get("kind") or "dlna", d)   # one entry per way of reaching it
    # A TV with Chromecast built-in advertises Cast (mDNS) unreliably and its Cast port sleeps in
    # standby, so a Cast device can show up over DLNA only. A host known to be one, or whose Cast
    # port answers, gets a Cast entry beside its DLNA one; pychromecast connects by host:port
    # and fetches the uuid/model itself. Its DLNA entry is kept, as the other way of reaching it.
    for h, ways in by_host.items():
        if "cast" in ways:
            _remember_cast_host(h)
    known = _cast_hosts()
    for h, ways in by_host.items():
        if "cast" not in ways and "dlna" in ways and (h in known or _tcp_open(h, 8009, timeout=1.5)):
            d = ways["dlna"]
            log(f"discover: {d.get('name', h)} is a Cast device too")
            ways["cast"] = {"id": "cast:" + h, "name": d["name"], "host": h, "model": d.get("model", ""),
                            "kind": "cast", "port": 8009}
            _remember_cast_host(h)
    out = [d for d in devs if not d.get("host")]
    for h, ways in by_host.items():
        for kind, d in ways.items():
            d["group"] = h
            d["preferred"] = (kind == ("dlna" if prefer_dlna else "cast")) if len(ways) > 1 else True
            out.append(d)
    out.sort(key=lambda d: (d["name"].lower(), d.get("kind") != ("dlna" if prefer_dlna else "cast")))
    if not out and _DISC_ERR["errno"]:
        # An empty scan while the LAN sockets are failing points at this computer, so the log says so.
        # Logged once per cause and again after 10 minutes, since scans repeat every few seconds.
        _what = f"{_DISC_ERR['name']} ({_DISC_ERR['where']})"
        if _what != _DISC_ERR["last"] or time.monotonic() - _DISC_ERR["logged"] > 600:
            _DISC_ERR.update(last=_what, logged=time.monotonic())
            _hint = (" On macOS this is the Local Network permission: allow the helper's Python under "
                     "System Settings > Privacy & Security > Local Network (a Homebrew Python upgrade "
                     "installs a new binary, which loses it)." if sys.platform == "darwin" else
                     " A firewall or a VPN that owns the LAN route can cause it.")
            log(f"discover: nothing answered, and the LAN sockets failed with {_what}.{_hint}")
    return out


def _tcp_open(host, port, timeout=4):
    """True if a TCP connect to host:port succeeds. The Cast service (:8009) stops listening when
    the TV is in standby/off (it still answers ping), so we check this before connecting. Otherwise
    pychromecast retries the connection forever and the cast hangs showing 'casting' with a blank TV."""
    try:
        with socket.create_connection((host, int(port or 8009)), timeout=timeout):
            return True
    except OSError as e:
        _disc_note("tcp", e)
        return False


# --- Keeping the computer awake while a cast runs ---------------------------------------------
# A computer left alone suspends after a while, and a suspended computer stops serving the TV. For as
# long as a cast process runs it holds the operating system's request to stay awake, which every
# platform drops by itself when the process ends, however it ends. The screen still turns off and
# locks wherever the system can be asked for the one without the other: Windows, macOS, GNOME and
# KDE. A desktop that only takes the screensaver's request (COSMIC among them) keeps the screen on
# and unlocked until the cast ends, or until the user locks it.
_AWAKE = {"held": [], "conn": None}


def _holding(argv):
    """Start a process that holds a stay-awake request while this one lives; True if it is still
    running a moment later, which is when the request was granted (a refused one exits at once)."""
    try:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    except OSError:
        return False
    time.sleep(0.4)
    return p.poll() is None


def _keep_awake(why):
    """Ask the system to stay awake for as long as this process runs. Returns what was held, for the
    log, or '' when nothing could be."""
    held = []
    if IS_WIN:
        try:
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            # Held by the calling thread, which is the cast's main thread for the whole cast.
            if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
                held.append("system-required")
        except Exception as e:
            log(f"awake: Windows request failed: {type(e).__name__}")
    elif sys.platform == "darwin":
        exe = shutil.which("caffeinate")
        if exe and _holding([exe, "-i", "-w", str(os.getpid())]):
            held.append("caffeinate")
    else:
        # logind's lock covers suspend + lid-close when permitted; tail exits with this
        # process, and the lock with it.
        inh, tail = shutil.which("systemd-inhibit"), shutil.which("tail")
        if inh and tail:
            if _holding([inh, "--what=sleep:handle-lid-switch", "--who=Streaming LAN Cast", f"--why={why}",
                         "--mode=block", tail, f"--pid={os.getpid()}", "-f", "/dev/null"]):
                held.append("logind+lid")
            elif _holding([inh, "--what=sleep", "--who=Streaming LAN Cast", f"--why={why}",
                           "--mode=block", tail, f"--pid={os.getpid()}", "-f", "/dev/null"]):
                held.append("logind")
        # The desktop decides its own idle suspend, so it is asked too, through whichever interface
        # it serves: GNOME's and KDE's hold off the suspend alone, the screensaver's holds off the
        # screen's timers as well. The request lives as long as this connection to the session bus.
        try:
            from jeepney import DBusAddress, new_method_call
            from jeepney.io.blocking import open_dbus_connection
            from jeepney.wrappers import unwrap_msg
            conn = open_dbus_connection(bus="SESSION")
            bus = DBusAddress("/org/freedesktop/DBus", bus_name="org.freedesktop.DBus",
                              interface="org.freedesktop.DBus")

            def owned(name):
                return bool(unwrap_msg(conn.send_and_get_reply(
                    new_method_call(bus, "NameHasOwner", "s", (name,)), timeout=3))[0])
            if owned("org.gnome.SessionManager"):
                a = DBusAddress("/org/gnome/SessionManager", bus_name="org.gnome.SessionManager",
                                interface="org.gnome.SessionManager")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "susu", ("streaming-lan-cast", 0, why, 4)), timeout=3))   # 4: suspend
                held.append("gnome-session")
            elif owned("org.freedesktop.PowerManagement"):
                a = DBusAddress("/org/freedesktop/PowerManagement/Inhibit",
                                bus_name="org.freedesktop.PowerManagement",
                                interface="org.freedesktop.PowerManagement.Inhibit")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "ss", ("Streaming LAN Cast", why)), timeout=3))
                held.append("power-management")
            elif owned("org.freedesktop.ScreenSaver"):
                a = DBusAddress("/org/freedesktop/ScreenSaver", bus_name="org.freedesktop.ScreenSaver",
                                interface="org.freedesktop.ScreenSaver")
                unwrap_msg(conn.send_and_get_reply(new_method_call(
                    a, "Inhibit", "ss", ("Streaming LAN Cast", why)), timeout=3))
                held.append("screensaver")
            if held and held[-1] not in ("logind", "logind+lid"):
                _AWAKE["conn"] = conn      # the desktop's request lasts while this connection is open
            else:
                conn.close()
        except Exception as e:
            log(f"awake: session bus request failed: {type(e).__name__}: {str(e)[:60]}")
    _AWAKE["held"] = held
    return " + ".join(held)


# --- Phone remote helpers: token, LAN access, media probe, lid-awake guard ---
_REMOTE_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#10151d"/>'
    '<path d="M12 24V16a4 4 0 0 1 4-4h32a4 4 0 0 1 4 4v26a4 4 0 0 1-4 4H36" '
    'fill="none" stroke="#5eead4" stroke-width="4.2" stroke-linecap="round" stroke-linejoin="round"/>'
    '<path d="M12 32a18 18 0 0 1 18 18M12 40a10 10 0 0 1 10 10" '
    'fill="none" stroke="#5eead4" stroke-width="4.2" stroke-linecap="round"/>'
    '<circle cx="14" cy="48" r="2.5" fill="#5eead4"/>'
    '</svg>'
)

_REMOTE_MANIFEST = json.dumps({
    "name": "LAN Cast Remote",
    "short_name": "LAN Cast",
    "start_url": "/remote",
    "scope": "/remote",
    "display": "standalone",
    "background_color": "#0f141b",
    "theme_color": "#0f141b",
    "icons": [{"src": "/remote/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
})


def load_or_create_remote_token(rotate=False):
    """Dedicated per-install secret for the phone web remote (separate from the main
    extension/admin token so the phone can never call /quit or arbitrary /cast)."""
    if not rotate:
        try:
            with open(REMOTE_TOKEN_FILE, encoding="utf-8") as f:
                tok = f.read().strip()
            if tok:
                return tok
        except OSError:
            pass
    tok = secrets.token_hex(16)
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        fd = os.open(REMOTE_TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
    except OSError as e:
        log(f"remote token persist failed: {type(e).__name__}: {e}")
    return tok


def _is_private_client(ip_str):
    """True only for loopback, RFC1918 LAN, link-local, ULA, or Tailscale CGNAT (100.64/10)."""
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.split("%", 1)[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if addr.is_loopback or addr.is_private or addr.is_link_local:
            return True
        if isinstance(addr, ipaddress.IPv4Address):
            if addr in ipaddress.IPv4Network("100.64.0.0/10"):
                return True
        return False
    except ValueError:
        return False


def _strip_host_port(host_hdr):
    raw = (host_hdr or "").strip()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end != -1 else raw.lower()
    return raw.split(":", 1)[0].lower()


def _remote_host_ok(host_hdr, allow_lan=False):
    """Validate Host header to defeat DNS rebinding while permitting local LAN / Tailscale."""
    host = _strip_host_port(host_hdr)
    if not host:
        return False
    remote = os.environ.get("SLC_SERVE_HOST", "").strip().lower()
    if host in ("127.0.0.1", "localhost", "::1") or (remote and host == remote):
        return True
    if not allow_lan:
        return False
    if _is_private_client(host):
        return True
    if host.endswith(".local") or host.endswith(".ts.net"):
        return bool(re.match(r"^[a-z0-9][a-z0-9.-]{0,250}$", host))
    return False


def _best_lan_ip(prefer_tv=""):
    if prefer_tv:
        ip = lan_ip(prefer_tv)
        if ip and not ip.startswith("127."):
            return ip
    cands = [ip for ip in _candidate_source_ips() if ip and not ip.startswith("127.")]
    return cands[0] if cands else "127.0.0.1"


def _probe_media_expired(url, hdrs=()):
    """Lightweight check before phone reconnect. Returns 'expired' only on confirmed
    HTTP 401/403/410 from upstream; returns 'ok' otherwise so transient errors never block."""
    if not url or not url.startswith(("http://", "https://")):
        return "ok"
    req_headers = {"Range": "bytes=0-63"}
    for k, v in _parse_hdr_pairs(hdrs).items():
        if k.lower() in ("referer", "origin", "user-agent", "cookie"):
            req_headers[k] = v
    req_headers.setdefault("User-Agent", "Mozilla/5.0")
    try:
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        with urllib.request.urlopen(req, timeout=4) as r:
            r.read(64)
            return "ok"
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 410):
            return "expired"
        return "ok"
    except Exception:
        return "ok"


def save_last_cast(rec, *, required=False):
    """Persist the reconnectable cast snapshot owner-only (0600)."""
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=TOKEN_DIR)
        try:
            if not IS_WIN:
                os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False)
            os.replace(tmp, LAST_CAST_FILE)
        finally:
            _safe_unlink(tmp)
    except OSError as e:
        log(f"save_last_cast failed: {type(e).__name__}: {e}")
        if required:
            raise


def load_last_cast():
    try:
        with open(LAST_CAST_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


class AwakeGuard:
    """Server-owned stay-awake lock (including Linux lid-switch inhibit) so the laptop
    stays reachable for phone control while casting and through a post-disconnect
    reconnect window, then cleanly releases on Stop or timeout."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._win_stop = None
        self._active = False
        self._lid_protected = False
        self._mode = ""
        self._reason = ""
        atexit.register(self.release)

    def acquire(self, why="Casting to TV"):
        with self._lock:
            self._reason = why
            if self._active:
                if self._proc is None or self._proc.poll() is None:
                    return self._mode
                self._active = False
                self._proc = None
                self._lid_protected = False
                self._mode = ""
            if IS_WIN:
                ev = threading.Event()
                ready = threading.Event()
                ok_box = [False]

                def _win_hold():
                    try:
                        import ctypes
                        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
                        if ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED):
                            ok_box[0] = True
                        ready.set()
                        ev.wait()
                        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                    except Exception:
                        ready.set()

                threading.Thread(target=_win_hold, daemon=True).start()
                ready.wait(timeout=1.5)
                if ok_box[0]:
                    self._win_stop = ev
                    self._active = True
                    self._lid_protected = False
                    self._mode = "windows-system"
                return self._mode
            if sys.platform == "darwin":
                exe = shutil.which("caffeinate")
                if exe:
                    try:
                        p = subprocess.Popen([exe, "-i"], stdin=subprocess.PIPE,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        time.sleep(0.15)
                        if p.poll() is None:
                            self._proc = p
                            self._active = True
                            self._lid_protected = False
                            self._mode = "caffeinate"
                    except OSError:
                        pass
                return self._mode
            # Linux: prefer sleep:handle-lid-switch so closing the lid does not suspend.
            inh = shutil.which("systemd-inhibit")
            cat = shutil.which("cat")
            if inh and cat:
                for what, mode, lid_ok in (
                    ("sleep:handle-lid-switch", "logind+lid", True),
                    ("sleep", "logind", False),
                ):
                    try:
                        p = subprocess.Popen(
                            [inh, f"--what={what}", "--who=Streaming LAN Cast",
                             f"--why={why}", "--mode=block", cat],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        time.sleep(0.18)
                        if p.poll() is None:
                            self._proc = p
                            self._active = True
                            self._lid_protected = lid_ok
                            self._mode = mode
                            log(f"awake-guard: acquired ({mode})")
                            return self._mode
                    except OSError:
                        continue
            return self._mode

    def release(self):
        with self._lock:
            was_active = self._active
            self._active = False
            self._lid_protected = False
            self._mode = ""
            self._reason = ""
            if self._win_stop is not None:
                try:
                    self._win_stop.set()
                except Exception:
                    pass
                self._win_stop = None
            p = self._proc
            self._proc = None
            if p is not None:
                try:
                    if p.stdin:
                        p.stdin.close()
                except OSError:
                    pass
                try:
                    p.terminate()
                    p.wait(timeout=1.5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            if was_active:
                log("awake-guard: released")

    def status(self, standby_until=0.0):
        with self._lock:
            alive = self._active and (self._proc is None or self._proc.poll() is None)
            if self._active and not alive:
                self._active = False
                self._lid_protected = False
                self._mode = ""
            rem = max(0, int(round(standby_until - time.time()))) if standby_until else 0
            return {
                "active": alive,
                "lid_protected": bool(alive and self._lid_protected),
                "mode": self._mode if alive else "",
                "platform": "windows" if IS_WIN else ("macos" if sys.platform == "darwin" else "linux"),
                "standby_remaining": rem if alive else 0,
            }


def _cast_connect(host, port, uuid, model, name, timeout=15):
    """Connect to a Cast device by host (no rediscovery needed) and wait for it to be ready."""
    import pychromecast
    from uuid import UUID
    u = None
    if uuid:
        try:
            u = UUID(uuid)
        except (ValueError, AttributeError, TypeError):
            u = None
    cc = pychromecast.get_chromecast_from_host(
        (host, int(port or 8009), u, model or None, name or None), timeout=timeout)
    cc.wait(timeout=timeout)
    return cc


# The Cast receiver app id: our branded receiver by default, overridable via SLC_CAST_APP_ID (e.g.
# CC1AD845 for Google's Default Media Receiver). Quitting it returns the device to its home screen,
# BUT calling quit on a device that's already idle spuriously RELAUNCHES it (showing the receiver
# splash), so every quit below is guarded by checking this is still the running app.
_CAST_RECEIVER_APP = os.environ.get("SLC_CAST_APP_ID", "C4B6F8FF")


def cast_quit(host, port, uuid, model, name):
    """Stop playback on a cast device (back to home). Only quits if OUR media receiver is still
    the running app. Quitting an already-idle device just relaunches its splash screen."""
    try:
        cc = _cast_connect(host, port, uuid, model, name, timeout=8)
        if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
            cc.quit_app()
            time.sleep(0.5)
        cc.disconnect()
    except Exception as e:
        log(f"cast quit failed: {type(e).__name__}: {str(e)[:80]}")


def _refresh_ytdlp():
    """Upgrade the pip-managed yt-dlp, at most once a week. YouTube stops honouring the urls an
    out-of-date yt-dlp resolves: its CDN serves the first stretch of a VOD and then refuses every
    further range, so a cast dies part-way in. A helper installed months ago needs a newer yt-dlp
    than it shipped with. The frozen Windows build has no pip, and its bundled yt-dlp.exe is
    replaced by the installer on each release, so it sits this out."""
    if getattr(sys, "frozen", False) or not _ytdlp_cmd():
        return
    try:
        if time.time() - os.path.getmtime(YTDLP_STAMP) < 7 * 86400:
            return
    except OSError:
        pass
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        open(YTDLP_STAMP, "w").close()   # stamped before the attempt, so a failure waits its turn too
        def _ver():
            return subprocess.run(_ytdlp_cmd() + ["--version"], capture_output=True, text=True,
                                  timeout=30, creationflags=NO_WINDOW).stdout.strip()
        was = _ver()
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
                       capture_output=True, text=True, timeout=300, creationflags=NO_WINDOW)
        now = _ver()
        log(f"yt-dlp {was} is current" if was == now else f"yt-dlp {was} -> {now}")
    except Exception as e:
        log(f"yt-dlp refresh skipped: {type(e).__name__}: {str(e)[:60]}")


def _refresh_ytdlp_loop():
    while True:
        _refresh_ytdlp()
        time.sleep(24 * 3600)


def create_control_servers(port, remote_port=None, start_bg=True):
    self_script = os.path.abspath(__file__)
    _rotate_log_on_version_change()   # a helper update starts a fresh log (old one -> LOGFILE.old)
    TOKEN = load_or_create_token()
    _tok_ok, _tok_detail = secure_token_file()
    log(f"token file: {TOKEN_FILE} ({_tok_detail})")
    if not _tok_ok:
        log(f"ABORT: token file is not owner-only ({_tok_detail}); fix its permissions "
            f"(chmod 600 {TOKEN_FILE}) and restart.")
        raise SystemExit(1)
    log("pairing token loaded")   # never log the full secret
    remote_token = {"val": load_or_create_remote_token()}
    awake_guard = AwakeGuard()

    state = _empty_cast_state()  # current cast (for /status + relaunch)
    last_cast = load_last_cast()  # full reconnect snapshot (kept server-side, never exposes headers/media)
    was_casting = {"v": False}
    standby = {"until": 0.0, "cap": 0.0}
    pair_pin = {"code": "", "expires": 0.0}
    pair_fails = {}              # client_ip -> [timestamps]
    ext_seen = {"at": 0.0}       # last extension heartbeat on /tv/info?ext=1
    pending_ep = {"id": 0, "action": "", "ts": 0.0}
    grace = {"until": 0.0}  # during a quality re-cast the proxy briefly looks dead; don't drop state then
    stopping = {"until": 0.0}  # during a clean Stop, report idle while --stop tears the proxy down (SOAP-then-kill)
    epoch = {"n": 0}           # bumped each (re)cast so a stale title worker can detect it's outdated
    _rec_cache = {}            # candidate set -> (recording url, when), so a repeat ask is free
    _rec_by_page = {}          # page url -> recording url, so a re-cast keeps offering the jump
    dvr_state = {"urls": [], "told": False}   # the current cast's recording, once the extension names one
    _auto_seek = {"until": 0.0, "done": True}  # auto-jump fresh DLNA VOD to Chrome player position on first /ping
    _state_lock = threading.Lock()  # serialize all state read-modify-write (ThreadingHTTPServer = parallel handlers)
    _tv_cv = threading.Condition()  # coalesce /tv/info polls + prioritize user commands ahead of background polls
    _tv_cache = {
        "pid": None, "epoch": 0, "gen": 0, "at": 0.0, "vol_at": 0.0, "cmd_wall": 0.0,
        "state": "", "pos": 0.0, "dur": 0.0, "volume": -1, "muted": False,
        "inflight": False, "vol_inflight": False, "cmd_waiters": 0,
    }

    def _tv_cache_reset(pid=None, ep=0):
        with _tv_cv:
            _tv_cache.update(pid=pid, epoch=ep, gen=_tv_cache["gen"] + 1,
                             at=0.0, vol_at=0.0, cmd_wall=0.0,
                             state="", pos=0.0, dur=0.0, volume=-1, muted=False)
            _tv_cv.notify_all()

    def _write_ctl(req):
        tmp = PROXY_CTL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(req, f)
        os.replace(tmp, PROXY_CTL_FILE)

    # recover an in-flight cast after a --serve restart (crash / code update / reboot of just the server)
    _saved = load_cast_state()
    _saved_grace = 0.0
    if _saved:
        try:
            _saved_grace = float(_saved.get("grace_until", 0) or 0)
        except (TypeError, ValueError):
            _saved_grace = 0.0
    if _saved and _saved.get("url") and (proxy_alive() or time.time() < _saved_grace):
        for k in state:
            if k in _saved:                       # round-trip explicit values, incl. device=""
                state[k] = _saved[k]
        grace["until"] = max(grace["until"], time.time() + 10)   # re-arm so first /status won't clear it
        was_casting["v"] = True
        awake_guard.acquire(f"Casting to {state.get('name') or state.get('device') or 'TV'}")
        log(f"recovered cast state: {state['name'] or state['device']} <- {state['url']}")
    else:
        clear_cast_state()   # stale state from a proxy that already exited

    def build_cast_args(u, d, qy, media, kind="dlna", cast=None, title="",
                        src_kind="", src_vod=False, src_ll=False, fallbacks=None, dvr=None,
                        dvr_start=-1.0, start_at=-1.0, dvr_back=0.0, dvr_window=0.0,
                        meta=False, thumb="", others=False, awake=True):
        """(url, device, quality, media, kind) -> proxy CLI argv. kind 'cast' targets a Chromecast
        (HLS + pychromecast); 'dlna' targets a UPnP renderer (MPEG-TS + SOAP). Replay headers are
        NOT here. They ride in the env (see launch). --managed = control server owns kill+pidfile."""
        extra = [u, ("--cast" if kind == "cast" else "--proxy"), "--low-latency", "--managed"]
        if d:
            extra += ["--tv", d]
        if qy and qy != "best":
            extra += ["--quality", qy]
        if media:
            extra += ["--media-url", media]
        if fallbacks:
            extra += ["--fallback-media", json.dumps(fallbacks[:4])]
        if ((dvr_back and dvr_back > 0) or (dvr_window and dvr_window > 0)) and not dvr:
            # Only where there is no recording to rewind into: that path is proven, this one replays
            # a live stream by asking its own numbering for earlier segments. A window with no
            # distance behind the edge is cast as that window, opening at its edge.
            if dvr_back and dvr_back > 0:
                extra += ["--dvr-back", str(dvr_back)]
            if dvr_window and dvr_window > 0:
                extra += ["--dvr-window", str(dvr_window)]
        if dvr:
            extra += ["--dvr-media", json.dumps(dvr[:4])]
            if dvr_start is not None and dvr_start >= 0:
                extra += ["--dvr-start", str(dvr_start)]
        elif start_at is not None and start_at >= 0:
            extra += ["--start-at", str(start_at)]
        if src_kind:                          # classifier's verdict -> proxy skips its own source probe
            extra += ["--src-kind", src_kind]
            if src_vod:
                extra += ["--src-vod"]
            if src_ll:
                extra += ["--src-ll"]
        if title:
            extra += ["--title", title]      # shown on the renderer instead of the raw URL
        if meta:
            extra += ["--meta"]
            if thumb.startswith(("http://", "https://")):
                extra += ["--thumb", thumb]
        if others:
            extra += ["--others"]
        if not awake:
            extra += ["--no-awake"]
        if kind == "cast" and cast:
            if cast.get("port"):
                extra += ["--cast-port", str(cast["port"])]
            if cast.get("uuid"):
                extra += ["--cast-uuid", cast["uuid"]]
            if cast.get("name"):
                extra += ["--cast-name", cast["name"]]
            if cast.get("model"):
                extra += ["--cast-model", cast["model"]]
        if kind == "dlna" and cast and cast.get("control_url"):
            extra += ["--dlna-control", cast["control_url"]]
        return extra

    def launch(extra, headers=None):
        # frozen build: re-invoke the exe itself (no separate python + script); script build:
        # run the current interpreter on this file. Replay headers ride in the environment
        # (SLC_HEADERS), not argv, so credentials stay out of /proc/<pid>/cmdline.
        cmd = ([sys.executable] + extra) if FROZEN else [_child_python(), self_script] + extra
        try:
            out = open(PROXY_LOG, "w")   # capture the proxy's [cast] logs (retries, restarts, stop reason)
        except OSError:
            out = subprocess.DEVNULL
        kw = dict(stdin=subprocess.DEVNULL, stdout=out,
                  stderr=subprocess.STDOUT, close_fds=True)
        if headers:
            env = os.environ.copy()
            env["SLC_HEADERS"] = "\n".join(headers)
            kw["env"] = env
        if IS_WIN:
            kw["creationflags"] = 0x00000008 | NO_WINDOW   # DETACHED_PROCESS | CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True                 # detach on macOS/Linux
        proc = subprocess.Popen(cmd, **kw)
        if out is not subprocess.DEVNULL:
            out.close()                  # child keeps its own dup; we don't need ours
        return proc

    trace = {"pid": None, "start": 0.0}

    def _spawn_proxy(extra, headers):
        """Stop the current proxy and start a new one, recording its pid SYNCHRONOUSLY so
        proxy_alive() is true the instant the cast is registered (no startup teardown race)."""
        kill_previous_proxy()
        proc = launch(extra, headers)
        _write_pidfile(proc.pid)
        trace.update(pid=proc.pid, start=time.time())
        return proc.pid

    def relaunch_current(u, d, qy, media, headers, kind="dlna", cast=None, title=""):
        """Re-cast the given stream at quality qy (snapshot args, not live state reads)."""
        extra = build_cast_args(u, d, qy, media, kind, cast, title, last_cast.get("src_kind", ""),
                                last_cast.get("src_vod", False), last_cast.get("src_ll", False), dvr=dvr_state["urls"])
        if last_cast.get("has_captions") and os.path.isfile(LAST_CAPTIONS):
            with open(LAST_CAPTIONS, "rb") as file:
                _stage_subtitles(extra, last_cast.get("subtitles", {"mode": "native"}), file.read(SUBTITLE_BODY_LIMIT))
        last_cast["quality"] = qy
        save_last_cast(last_cast)
        return _spawn_proxy(extra, headers)

    def _checkpoint_for(url):
        if not url:
            return {}
        return _load(HISTORY).get(_key(url), {}) or {}

    def _last_cast_summary_locked():
        if not last_cast or not (last_cast.get("url") or last_cast.get("media")):
            return {"available": False}
        cp = _checkpoint_for(last_cast.get("url", ""))
        pos = float(cp.get("pos") or last_cast.get("pos") or 0.0)
        dur = float(cp.get("dur") or last_cast.get("dur") or 0.0)
        return {
            "available": True,
            "title": last_cast.get("title") or last_cast.get("name") or "Last video",
            "name": last_cast.get("name") or last_cast.get("device") or "",
            "device": last_cast.get("device") or "",
            "kind": last_cast.get("kind") or "dlna",
            "pos": pos,
            "dur": dur,
            "end_reason": last_cast.get("end_reason") or "",
            "ended_at": float(last_cast.get("ended_at") or 0.0),
            "started_at": float(last_cast.get("started_at") or 0.0),
            "has_captions": bool(last_cast.get("has_captions")),
            "subtitle_revision": last_cast.get("subtitles", {}).get("revision", ""),
            "subtitle_count": len(last_cast.get("subtitles", {}).get("tracks", [])),
            "subtitle_mode": last_cast.get("subtitles", {}).get("mode", "native"),
        }

    def _sync_cast_liveness_locked():
        """Compute active cast state, reconcile orphan proxies, and arm the post-disconnect
        standby awake window whenever an active cast drops unexpectedly."""
        now = time.time()
        if now < stopping["until"]:
            alive = False
            snap = {k: _empty_cast_state()[k] for k in _CAST_SNAP_FIELDS}
            return alive, snap
        alive = proxy_alive() or now < grace["until"]
        if alive and not state.get("url") and now >= grace["until"]:
            kill_previous_proxy()
            try:
                os.remove(PIDFILE)
            except OSError:
                pass
            alive = False
        if alive:
            was_casting["v"] = True
            standby["until"] = 0.0
            standby["cap"] = 0.0
        else:
            if was_casting["v"]:
                was_casting["v"] = False
                if last_cast:
                    cp = _checkpoint_for(last_cast.get("url", ""))
                    if cp.get("pos"):
                        last_cast["pos"] = float(cp["pos"])
                    if cp.get("dur"):
                        last_cast["dur"] = float(cp["dur"])
                    reason = "disconnected"
                    try:
                        with open(PROXY_ENDED_FILE, encoding="utf-8") as _ef:
                            _ed = json.load(_ef)
                        if now - float(_ed.get("ts", 0)) < 120:
                            reason = "completed"
                    except Exception:
                        pass
                    if reason == "disconnected":
                        try:
                            with open(PROXY_ERR_FILE, encoding="utf-8") as _ef:
                                _pe = json.load(_ef)
                            if now - float(_pe.get("ts", 0)) < 90 and _pe.get("code") in (401, 403, 410):
                                reason = "expired"
                        except Exception:
                            pass
                    last_cast["ended_at"] = now
                    last_cast["end_reason"] = reason
                    save_last_cast(last_cast)
                # Keep laptop awake for a reconnect window so the user can reconnect from their phone.
                standby["until"] = now + STANDBY_AWAKE_SECS
                standby["cap"] = now + STANDBY_MAX_SECS
                awake_guard.acquire("Waiting for phone remote reconnect")
            state.update(_empty_cast_state())
            clear_cast_state()
        snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
        return alive, snap

    def _ensure_pair_pin():
        now = time.time()
        if not pair_pin["code"] or now >= pair_pin["expires"] - 60:
            pair_pin["code"] = f"{secrets.randbelow(1000000):06d}"
            pair_pin["expires"] = now + 600
        return pair_pin["code"], pair_pin["expires"]

    def _do_stop():
        trace.update(pid=None, start=0.0)
        event("manual-stop")
        _safe_unlink(CAPTIONS)
        _safe_unlink(PROXY_ERR_FILE)
        _safe_unlink(PROXY_ENDED_FILE)
        _safe_unlink(PROXY_STATE_FILE)
        _tv_cache_reset()
        with _state_lock:
            epoch["n"] += 1
            was_casting["v"] = False
            standby["until"] = 0.0
            standby["cap"] = 0.0
            if last_cast:
                cp = _checkpoint_for(last_cast.get("url", ""))
                if cp.get("pos"):
                    last_cast["pos"] = float(cp["pos"])
                if cp.get("dur"):
                    last_cast["dur"] = float(cp["dur"])
                last_cast["ended_at"] = time.time()
                last_cast["end_reason"] = "stopped"
                save_last_cast(last_cast)
            dev = state.get("device") or ""
            kind = state.get("kind", "dlna")
            cinfo = state.get("cast") or {}
            pid = _read_pidfile()
            state.update(_empty_cast_state())
            grace["until"] = 0
            clear_cast_state()
            stopping["until"] = time.time() + 6
            argv = ["--stop"]
            if dev:
                argv += ["--tv", dev]
            if kind == "cast":
                argv += ["--cast"]
                if cinfo.get("port"):
                    argv += ["--cast-port", str(cinfo["port"])]
                if cinfo.get("uuid"):
                    argv += ["--cast-uuid", cinfo["uuid"]]
                if cinfo.get("name"):
                    argv += ["--cast-name", cinfo["name"]]
                if cinfo.get("model"):
                    argv += ["--cast-model", cinfo["model"]]
            if kind == "dlna" and cinfo.get("control_url"):
                argv += ["--dlna-control", cinfo["control_url"]]
            if pid is not None:
                argv += ["--kill-pid", str(pid)]
            launch(argv)
        awake_guard.release()
        return {"ok": True, "stopped": True}

    def _current_subtitles_locked():
        # Migrate old single-sidecar snapshots only when the editor opens.
        if "subtitles" not in last_cast:
            tracks = []
            if last_cast.get("has_captions"):
                try:
                    with open(LAST_CAPTIONS, encoding="utf-8-sig") as file:
                        tracks.append(_subtitle_track({"text": file.read(SUBTITLE_LIMIT)}))
                except (ValueError, OSError):
                    pass
            last_cast["subtitles"] = _subtitle_catalog({"tracks": tracks, "selected": len(tracks)-1})
        return last_cast["subtitles"]

    def _save_subtitles_offline(edits, revision):
        with _state_lock:
            if (not revision or revision != last_cast.get("subtitles", {}).get("revision")
                    or proxy_alive() or time.time() < grace["until"]):
                return 409, {"ok": False, "error": "Playback changed. Reload the tracks first."}
            data = _subtitle_output(edits, last_cast.get("kind"), last_cast.get("media"),
                                    last_cast.get("src_kind"), last_cast.get("src_vod"))
            if data:
                _write_subtitle(LAST_CAPTIONS, data)
            else:
                _safe_unlink(LAST_CAPTIONS)
            updated = dict(last_cast, subtitles=edits, has_captions=bool(data))
            save_last_cast(updated, required=True)
            last_cast.update(updated)
            epoch["n"] += 1
            return 200, {"ok": True}

    def _do_reconnect(from_start=False, explicit_t=None, edits=None, revision=None):
        with _state_lock:
            current_epoch = epoch["n"]
            lc = dict(last_cast) if last_cast else {}
            if edits is not None and (not revision or revision != lc.get("subtitles", {}).get("revision")):
                return 409, {"ok": False, "error": "The video or subtitles changed. Reload the tracks first."}
            currently_alive = proxy_alive()
            if edits is not None and (not currently_alive or time.time() < stopping["until"]):
                return 409, {"ok": False, "error": "Playback stopped. Save your changes for resume."}
            cur_kind = state.get("kind", lc.get("kind", "dlna"))
            cur_dev = state.get("device") or lc.get("device") or ""
            cur_cinfo = dict(state.get("cast") or lc.get("cast") or {})
        if not lc or not (lc.get("url") or lc.get("media")):
            return 400, {"ok": False, "reason": "no_last_cast", "error": "No recent video to reconnect. Start one from the laptop first."}
        device = lc.get("device") or ""
        kind = lc.get("kind") or "dlna"
        cinfo = dict(lc.get("cast") or {})
        catalog = edits if edits is not None else lc.get("subtitles")
        if catalog:
            data = _subtitle_output(catalog, kind, lc.get("media", ""), lc.get("src_kind", ""), lc.get("src_vod"))
        pinned = os.environ.get("SLC_RENDERER_URL")
        if pinned and device != urllib.parse.urlparse(pinned).hostname:
            return 400, {"ok": False, "reason": "tv_unreachable", "error": "Configured TV address changed."}

        # Determine resume position: live TV pos -> checkpoint -> saved pos.
        resume_pos = 0.0
        if not from_start:
            if explicit_t is not None:
                resume_pos = max(0.0, float(explicit_t))
            else:
                live_pos = None
                if currently_alive and cur_kind == "dlna" and cur_dev:
                    live_ctrl = cur_cinfo.get("control_url") or _dlna_control_for(cur_dev, "")
                    if live_ctrl:
                        try:
                            info = _tv_position_info(live_ctrl)
                            if info.get("pos") or info.get("dur"):
                                live_pos = float(info.get("pos") or 0.0)
                        except Exception:
                            live_pos = None
                if currently_alive and cur_kind == "cast":
                    snap = _load(PROXY_STATE_FILE)
                    if snap.get("pid") and snap["pid"] == _read_pidfile():
                        live_pos = float(snap.get("pos") or 0)
                cp = _checkpoint_for(lc.get("url", ""))
                pos = live_pos or float(cp.get("pos") or lc.get("pos") or 0.0)
                dur = float(cp.get("dur") or lc.get("dur") or 0.0)
                if edits is not None:
                    resume_pos = max(0.0, live_pos if live_pos is not None else pos)
                elif dur > 30 and pos >= dur - 8:
                    resume_pos = max(0.0, dur - 20.0)
                elif pos > 5:
                    resume_pos = max(0.0, pos - 3.0)
                else:
                    resume_pos = max(0.0, live_pos if live_pos is not None else pos)

        # Verify target TV reachability before killing/relaunching.
        if kind == "dlna":
            ctrl = _dlna_control_for(device, cinfo.get("control_url", ""))
            if not ctrl:
                try:
                    _refresh_devices()
                except Exception:
                    pass
                dev_ref = peek_device_by_host(device, "dlna")
                ctrl = (dev_ref or {}).get("control_url") or _dlna_control_for(device, "")
            if not ctrl:
                event("phone-reconnect-tv-unreachable")
                return 503, {"ok": False, "reason": "tv_unreachable",
                             "error": "TV is not responding on the network. Make sure it is powered on, then try again."}
            cinfo["control_url"] = ctrl

        # Pre-check direct media freshness; try fallback playlists if the primary expired.
        media = lc.get("media") or ""
        headers = list(lc.get("headers") or [])
        fallbacks = list(lc.get("fallbacks") or [])
        if media:
            if _probe_media_expired(media, headers) == "expired":
                chosen = ""
                for fb in fallbacks:
                    if _probe_media_expired(fb, headers) != "expired":
                        chosen = fb
                        break
                if not chosen:
                    event("phone-reconnect-expired")
                    return 410, {
                        "ok": False,
                        "reason": "source_expired",
                        "error": "This video's stream link expired. Open the laptop, refresh the page, and cast again.",
                    }
                media = chosen
                fallbacks = [fb for fb in fallbacks if fb != chosen]

        extra = build_cast_args(
            lc.get("url", ""), device, lc.get("quality", "best"), media, kind, cinfo,
            lc.get("title", ""), lc.get("src_kind", ""), bool(lc.get("src_vod")),
            bool(lc.get("src_ll")), fallbacks=fallbacks, dvr=lc.get("dvr") or None,
            start_at=resume_pos, meta=bool(lc.get("meta")), thumb=lc.get("thumb", ""),
            others=bool(lc.get("others")), awake=bool(lc.get("awake", True)),
        )
        with _state_lock:
            # A different phone, a new episode or Stop may have won during the probes.
            if epoch["n"] != current_epoch or (edits is not None and currently_alive and not proxy_alive()):
                return 409, {"ok": False, "error": "Playback changed. Reload the tracks first."}
            if catalog:
                _stage_subtitles(extra, catalog, data)
            elif lc.get("has_captions") and kind == "dlna" and os.path.isfile(LAST_CAPTIONS):
                with open(LAST_CAPTIONS, "rb") as file:
                    _write_subtitle(CAPTIONS, file.read(SUBTITLE_BODY_LIMIT))
                extra.append("--captions")
            if currently_alive and kind == "dlna" and cinfo.get("control_url"):
                try:
                    soap(cinfo["control_url"], "Stop", "<InstanceID>0</InstanceID>", retries=1)
                except Exception:
                    pass
            stopping["until"] = 0.0
            standby["until"] = 0.0
            standby["cap"] = 0.0
            _safe_unlink(PROXY_ERR_FILE)
            _safe_unlink(PROXY_NOLIVE_FILE)
            _safe_unlink(PROXY_SEEK_FILE)
            _safe_unlink(PROXY_CTL_FILE)
            _safe_unlink(PROXY_ENDED_FILE)
            _safe_unlink(PROXY_STATE_FILE)
            _tv_cache_reset()
            _auto_seek["done"] = True
            _spawn_proxy(extra, headers)
            epoch["n"] += 1
            this_epoch = epoch["n"]
            grace["until"] = time.time() + 12
            was_casting["v"] = True
            state.update(
                url=lc.get("url", ""), device=device, name=lc.get("name", ""),
                title=lc.get("title", ""), quality=lc.get("quality", "best"),
                media=media, headers=headers, epoch=this_epoch, kind=kind, cast=cinfo,
            )
            save_cast_state(state, grace["until"])
            if catalog:
                last_cast.update(subtitles=catalog, has_captions=bool(data))
            last_cast.update(
                media=media, fallbacks=fallbacks, cast=cinfo,
                started_at=time.time(), ended_at=0.0, end_reason="", pos=resume_pos,
            )
            save_last_cast(last_cast)
        awake_guard.acquire(f"Casting to {lc.get('name') or device or 'TV'}")
        event("phone-reconnect", pos=resume_pos)
        log(f"phone-remote: reconnect -> {lc.get('name') or device} at {int(resume_pos)}s")
        return 200, {
            "ok": True,
            "reconnecting": True,
            "pos": resume_pos,
            "title": lc.get("title", ""),
            "device": device,
            "name": lc.get("name", ""),
            "session": trace["pid"],
        }

    def _remote_state_payload(touch_standby=True):
        with _state_lock:
            alive, snap = _sync_cast_liveness_locked()
            dev = state.get("device") or ""
            kind = state.get("kind", "dlna")
            cinfo = dict(state.get("cast") or {})
            lc_summary = _last_cast_summary_locked()
            now = time.time()
            if touch_standby and not alive and standby["until"] > now:
                standby["until"] = min(standby["cap"], max(standby["until"], now + STANDBY_EXTEND_SECS))
            sb_until = standby["until"]
            ext_on = (now - ext_seen["at"]) < 20.0
            ep_busy = bool(pending_ep["action"] and (now - pending_ep["ts"]) < 20.0)
        perror = None
        try:
            with open(PROXY_ERR_FILE, encoding="utf-8") as _ef:
                _pe = json.load(_ef)
            if time.time() - _pe.get("ts", 0) < 90:
                perror = _pe.get("code", 410)
        except Exception:
            pass
        _seekable = ""
        try:
            with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                _seekable = (_sf.read(16) or "vod").strip()
        except OSError:
            _seekable = ""
        tv = {"reachable": False, "state": "STOPPED", "pos": 0.0, "dur": 0.0, "volume": -1, "muted": False}
        if alive and kind == "dlna" and dev:
            ctrl = cinfo.get("control_url") or _dlna_control_for(dev, "")
            if ctrl:
                cur_pid = _read_pidfile()
                with _state_lock:
                    cur_ep = state.get("epoch") or 0
                now_wall = time.time()
                now_mono = time.monotonic()
                with _tv_cv:
                    if _tv_cache["pid"] != cur_pid or _tv_cache["epoch"] != cur_ep:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, at=0.0, vol_at=0.0,
                                         state="", pos=0.0, dur=0.0, volume=-1, muted=False)
                    cmd_wall = _tv_cache["cmd_wall"]
                    need_vol = (now_mono - _tv_cache["vol_at"]) >= 8.0 or _tv_cache["volume"] < 0
                    want_vol_fetch = need_vol and not _tv_cache["vol_inflight"]
                    if want_vol_fetch:
                        _tv_cache["vol_inflight"] = True
                if want_vol_fetch:
                    def _bg_rvol(c_url, c_pid, c_ep):
                        v = _tv_volume_info(c_url)
                        with _tv_cv:
                            _tv_cache["vol_inflight"] = False
                            if _tv_cache["pid"] == c_pid and _tv_cache["epoch"] == c_ep and v["volume"] >= 0:
                                _tv_cache["volume"] = v["volume"]
                                _tv_cache["muted"] = v["muted"]
                                _tv_cache["vol_at"] = time.monotonic()
                            _tv_cv.notify_all()
                    threading.Thread(target=_bg_rvol, args=(ctrl, cur_pid, cur_ep), daemon=True).start()
                proxy_snap = None
                try:
                    with open(PROXY_STATE_FILE, encoding="utf-8") as _sf:
                        _ps = json.load(_sf)
                    if (_ps.get("pid") == cur_pid
                            and now_wall - float(_ps.get("ts", 0)) < 2.8
                            and float(_ps.get("ts", 0)) >= cmd_wall):
                        proxy_snap = _ps
                except Exception:
                    pass
                if proxy_snap is not None:
                    with _tv_cv:
                        vol, muted = _tv_cache["volume"], _tv_cache["muted"]
                    tv = {
                        "reachable": True,
                        "state": str(proxy_snap.get("state") or ""),
                        "pos": float(proxy_snap.get("pos") or 0.0),
                        "dur": float(proxy_snap.get("dur") or 0.0),
                        "volume": int(vol),
                        "muted": bool(muted),
                    }
                else:
                    st = transport_state(ctrl)
                    if not (st.startswith("err:") or st == "?"):
                        pinfo = _tv_position_info(ctrl)
                        vinfo = _tv_volume_info(ctrl)
                        tv = {
                            "reachable": True,
                            "state": st,
                            "pos": float(pinfo["pos"]),
                            "dur": float(pinfo["dur"]),
                            "volume": int(vinfo["volume"]),
                            "muted": bool(vinfo["muted"]),
                        }
                if tv["pos"] > 0 or tv["dur"] > 0:
                    with _state_lock:
                        if last_cast:
                            if tv["pos"] > 0:
                                last_cast["pos"] = tv["pos"]
                            if tv["dur"] > 0:
                                last_cast["dur"] = tv["dur"]
                            lc_summary = _last_cast_summary_locked()
        elif alive and kind == "cast":
            tv["reachable"] = True
            tv["state"] = "PLAYING"
            sample = _load(PROXY_STATE_FILE)
            if sample.get("pid") == _read_pidfile():
                tv["pos"] = sample.get("pos", 0)
        return {
            "ok": True,
            "version": HELPER_VERSION,
            "casting": alive,
            "session": trace["pid"],
            "started": trace["start"],
            "title": snap.get("title") or (lc_summary.get("title", "") if lc_summary.get("available") else ""),
            "device": snap.get("device") or "",
            "name": snap.get("name") or snap.get("device") or (lc_summary.get("name", "") if lc_summary.get("available") else ""),
            "kind": kind if alive else (lc_summary.get("kind", "dlna") if lc_summary.get("available") else "dlna"),
            "quality": snap.get("quality") or "best",
            "seekable": _seekable if alive else "",
            "perror": perror,
            "events": _cast_events(trace["pid"]) if trace["pid"] else [],
            "tv": tv,
            "last_cast": lc_summary,
            "auto_recover": bool(_load(PREFS).get("auto", True)),
            "extension_online": ext_on,
            "ep_switching": ep_busy,
            "awake": awake_guard.status(sb_until),
        }

    def _remote_control_action(q):
        act = (q.get("action", [""])[0]).strip().lower()
        if act == "stop":
            return 200, _do_stop()
        if act == "sleep":
            with _state_lock:
                standby["until"] = 0.0
                standby["cap"] = 0.0
            awake_guard.release()
            event("phone-release-awake")
            return 200, {"ok": True, "awake": awake_guard.status(0.0)}
        if act == "auto_recover":
            enabled = (q.get("enabled", ["1"])[0]).strip() in ("1", "true", "yes")
            try:
                _save(PREFS, {"auto": enabled})
            except OSError:
                return 500, {"ok": False, "error": "Could not save setting"}
            return 200, {"ok": True, "auto_recover": enabled}
        if act == "episode":
            delta = 1 if (q.get("delta", ["1"])[0]).strip() not in ("-1", "prev") else -1
            with _state_lock:
                if (time.time() - ext_seen["at"]) >= 20.0:
                    return 503, {"ok": False, "error": "Laptop browser extension is not connected."}
                pending_ep["id"] += 1
                pending_ep["action"] = "next_ep" if delta > 0 else "prev_ep"
                pending_ep["ts"] = time.time()
                req_id = pending_ep["id"]
            event("phone-episode-" + ("next" if delta > 0 else "prev"))
            return 200, {"ok": True, "queued": True, "id": req_id, "action": pending_ep["action"]}

        with _state_lock:
            alive = proxy_alive()
            dev = state.get("device") or ""
            kind = state.get("kind", "dlna")
            cinfo = dict(state.get("cast") or {})
        if not alive:
            return 409, {"ok": False, "error": "Not currently casting."}

        # Check whether buffered DASH seek should route via PROXY_CTL_FILE.
        _seekable = ""
        try:
            with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                _seekable = (_sf.read(16) or "").strip()
        except OSError:
            pass

        if kind == "dlna":
            ctrl = cinfo.get("control_url") or _dlna_control_for(dev, "")
            if not ctrl:
                return 503, {"ok": False, "error": "TV control endpoint unavailable."}
            cur_pid = _read_pidfile()
            with _state_lock:
                cur_ep = state.get("epoch") or 0

            def _cache_sync(**fields):
                now_m, now_w = time.monotonic(), time.time()
                with _tv_cv:
                    _tv_cache["pid"] = cur_pid
                    _tv_cache["epoch"] = cur_ep
                    _tv_cache["gen"] += 1
                    _tv_cache["cmd_wall"] = now_w
                    if "state" in fields:
                        _tv_cache["state"] = fields["state"]
                        _tv_cache["at"] = now_m
                    if "pos" in fields:
                        _tv_cache["pos"] = float(fields["pos"])
                        _tv_cache["at"] = now_m
                    if "volume" in fields:
                        _tv_cache["volume"] = int(fields["volume"])
                        _tv_cache["vol_at"] = now_m
                    if "muted" in fields:
                        _tv_cache["muted"] = bool(fields["muted"])
                        _tv_cache["vol_at"] = now_m
                    _tv_cv.notify_all()

            try:
                if act in ("pause", "play", "toggle", "seek", "skip", "volume", "mute"):
                    event("phone-" + act)
                if act == "pause":
                    soap(ctrl, "Pause", "<InstanceID>0</InstanceID>")
                    _cache_sync(state="PAUSED_PLAYBACK")
                    return 200, {"ok": True, "state": "PAUSED_PLAYBACK"}
                if act == "play":
                    soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
                    _cache_sync(state="PLAYING")
                    return 200, {"ok": True, "state": "PLAYING"}
                if act == "toggle":
                    st = transport_state(ctrl)
                    if st == "PAUSED_PLAYBACK":
                        soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
                        _cache_sync(state="PLAYING")
                        return 200, {"ok": True, "state": "PLAYING"}
                    soap(ctrl, "Pause", "<InstanceID>0</InstanceID>")
                    _cache_sync(state="PAUSED_PLAYBACK")
                    return 200, {"ok": True, "state": "PAUSED_PLAYBACK"}
                if act in ("seek", "skip"):
                    if act == "seek" and _seekable == "dash":
                        with _tv_cv:
                            cached_dur = float(_tv_cache["dur"] or 0.0)
                        t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                        if cached_dur > 2:
                            t = min(t, cached_dur - 2.0)
                        with open(PROXY_CTL_FILE, "w", encoding="utf-8") as _cf:
                            json.dump({"go": "seek", "t": t}, _cf)
                        _cache_sync(pos=t)
                        return 200, {"ok": True, "pos": t, "buffered": True}
                    pinfo = _tv_position_info(ctrl)
                    if act == "skip":
                        delta = float((q.get("delta", ["0"])[0]) or 0)
                        t = max(0.0, pinfo["pos"] + delta)
                    else:
                        t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                    if pinfo["dur"] > 2:
                        t = min(t, pinfo["dur"] - 2.0)
                    if _seekable == "dash":
                        with open(PROXY_CTL_FILE, "w", encoding="utf-8") as _cf:
                            json.dump({"go": "seek", "t": t}, _cf)
                        _cache_sync(pos=t)
                        return 200, {"ok": True, "pos": t, "buffered": True}
                    hms = _fmt_hms(t)
                    soap(ctrl, "Seek", f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{hms}</Target>")
                    _cache_sync(pos=t)
                    return 200, {"ok": True, "pos": t, "target": hms}
                if act == "volume":
                    lvl = max(0, min(100, int(round(float((q.get("level", ["20"])[0]) or 20)))))
                    rc = _rendering_url(ctrl)
                    _soap_rc(rc, "SetVolume",
                             f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{lvl}</DesiredVolume>")
                    _cache_sync(volume=lvl)
                    return 200, {"ok": True, "volume": lvl}
                if act == "mute":
                    rc = _rendering_url(ctrl)
                    raw = (q.get("muted", ["toggle"])[0]).strip().lower()
                    nxt = (not _tv_volume_info(ctrl)["muted"]) if raw == "toggle" else raw in ("1", "true", "yes")
                    _soap_rc(rc, "SetMute",
                             f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredMute>{1 if nxt else 0}</DesiredMute>")
                    _cache_sync(muted=nxt)
                    return 200, {"ok": True, "muted": nxt}
                return 400, {"ok": False, "error": f"Unknown action: {act}"}
            except Exception as e:
                log(f"phone/control {act} failed: {type(e).__name__}: {e}")
                return 502, {"ok": False, "error": "TV did not accept command."}
        else:
            # Google Cast path: seek via PROXY_CTL_FILE when seekable.
            if act == "seek" and _seekable:
                t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                try:
                    with open(PROXY_CTL_FILE, "w", encoding="utf-8") as _cf:
                        json.dump({"go": "seek", "t": t}, _cf)
                    return 200, {"ok": True, "pos": t}
                except OSError:
                    return 500, {"ok": False, "error": "Seek failed."}
            return 400, {"ok": False, "error": "This action is supported on DLNA TVs."}

    def _remote_info_payload():
        with _state_lock:
            dev = state.get("device") or (last_cast.get("device") if last_cast else "") or ""
            sb_until = standby["until"]
            code, exp = _ensure_pair_pin()
            rtok = remote_token["val"]
        lan = _best_lan_ip(dev)
        serve_host = os.environ.get("SLC_SERVE_HOST", "").strip()
        rport = remote_bound["port"]
        return {
            "ok": True,
            "enabled": bool(rport) or bool(serve_host),
            "port": rport,
            "lan_ip": lan,
            "lan_url": f"http://{lan}:{rport}/remote" if rport else "",
            "serve_host": serve_host,
            "token": rtok,
            "pin": code,
            "pin_expires": exp,
            "awake": awake_guard.status(sb_until),
        }

    remote_bound = {"port": 0}

    class _RemoteMixin:
        def _send_raw(self, data, content_type, code=200, extra_headers=None):
            if isinstance(data, str):
                data = data.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def _remote_authed(self):
            rt = self.headers.get("X-LanCast-Remote", "")
            mt = self.headers.get("X-LanCast-Token", "")
            if (rt and secrets.compare_digest(rt, remote_token["val"])) or (mt and secrets.compare_digest(mt, TOKEN)):
                return True
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return False

        def _serve_remote_get(self, path, q):
            if path in ("/remote", "/remote/"):
                try:
                    with open(REMOTE_HTML_PATH, "rb") as f:
                        html_bytes = f.read()
                except OSError:
                    self._send_raw("Phone remote UI file (remote.html) not found next to helper.",
                                   "text/plain; charset=utf-8", 503)
                    return True
                self._send_raw(html_bytes, "text/html; charset=utf-8")
                return True
            if path == "/remote/manifest.webmanifest":
                self._send_raw(_REMOTE_MANIFEST, "application/manifest+json; charset=utf-8")
                return True
            if path == "/remote/icon.svg":
                self._send_raw(_REMOTE_ICON_SVG, "image/svg+xml; charset=utf-8")
                return True
            if path == "/remote/subtitles":
                if self._remote_authed():
                    with _state_lock:
                        catalog = _current_subtitles_locked() if last_cast else None
                        kind = last_cast.get("kind", "dlna")
                    if catalog:
                        self._json({"ok": True, "subtitles": catalog, "kind": kind})
                    else:
                        self._json({"ok": False, "error": "Start a video first."}, 409)
                return True
            if path == "/remote/state":
                if not self._remote_authed():
                    return True
                self._json(_remote_state_payload(touch_standby=True))
                return True
            return False

        def _subtitle_post(self, path, length):
            # Large UTF-8 payloads have their own authenticated, bounded path.
            if path == "/remote/subtitles":
                if not self._remote_authed():
                    return
            elif not self._authed():
                return
            if not 0 < length <= SUBTITLE_BODY_LIMIT:
                self._json({"ok": False, "error": "Keep the subtitle request under 6 MiB."}, 413)
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Invalid subtitle request.")
                if path == "/cast":
                    form = payload.get("form")
                    if not isinstance(form, str) or len(form.encode()) > 262144:
                        raise ValueError("Invalid cast request.")
                    q = urllib.parse.parse_qs(form)
                    catalog = _subtitle_catalog(payload.get("subtitles"))
                    self._cast(q, catalog)
                elif payload.get("action") == "import":
                    self._json({"ok": True, "track": _subtitle_track(payload.get("track"))})
                elif payload.get("action") in ("apply", "save"):
                    edits = _subtitle_catalog(payload.get("subtitles"))
                    revision = payload["subtitles"].get("revision")
                    if payload["action"] == "save":
                        code, response = _save_subtitles_offline(edits, revision)
                    else:
                        code, response = _do_reconnect(edits=edits, revision=revision)
                    if code == 200:
                        response["revision"] = edits["revision"]
                    self._json(response, code)
                else:
                    raise ValueError("Invalid subtitle action.")
            except (UnicodeError, RecursionError, json.JSONDecodeError):
                self._json({"ok": False, "error": "Invalid UTF-8 subtitle request."}, 400)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
            except OSError:
                self._json({"ok": False, "error": "Could not prepare subtitles or restart playback."}, 500)

        def _serve_remote_post(self, path, q):
            if path == "/remote/pair":
                ip = self.client_address[0]
                now = time.time()
                with _state_lock:
                    recent = [t for t in pair_fails.get(ip, []) if now - t < 60.0]
                    pair_fails[ip] = recent
                    if len(recent) >= 6:
                        self._json({"ok": False, "error": "Too many attempts. Wait a minute and try again."}, 429)
                        return True
                    pin_in = (q.get("pin", [""])[0]).strip()
                    tok_in = (q.get("token", [""])[0]).strip()
                    ok_pin = bool(pin_in and pair_pin["code"] and now < pair_pin["expires"]
                                  and secrets.compare_digest(pin_in, pair_pin["code"]))
                    ok_tok = bool(tok_in and (secrets.compare_digest(tok_in, remote_token["val"])
                                              or secrets.compare_digest(tok_in, TOKEN)))
                    if ok_pin or ok_tok:
                        pair_fails.pop(ip, None)
                        rtok = remote_token["val"]
                        self._json({"ok": True, "token": rtok})
                        return True
                    pair_fails[ip].append(now)
                self._json({"ok": False, "error": "Invalid pairing code or token."}, 401)
                return True
            if path == "/remote/control":
                if not self._remote_authed():
                    return True
                code, resp = _remote_control_action(q)
                self._json(resp, code)
                return True
            if path == "/remote/reconnect":
                if not self._remote_authed():
                    return True
                from_start = (q.get("from_start", [""])[0]).strip() == "1"
                raw_t = (q.get("t", [""])[0]).strip()
                explicit_t = None
                if raw_t:
                    try:
                        explicit_t = float(raw_t)
                    except ValueError:
                        explicit_t = None
                try:
                    code, resp = _do_reconnect(from_start=from_start, explicit_t=explicit_t)
                except (ValueError, OSError):
                    code, resp = 400, {"ok": False, "error": "Could not restore subtitles. Choose TV native or Off and save."}
                self._json(resp, code)
                return True
            return False

    class CtrlHandler(_RemoteMixin, http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # no keep-alive: each request closes cleanly

        def log_message(self, *a):
            pass

        def _allow_origin(self):
            # echo ONLY a browser-extension origin (never "*"): lets the extension read
            # responses while blocking arbitrary web pages from reading them.
            o = self.headers.get("Origin", "")
            return o if (o.startswith("moz-extension://") or o.startswith("chrome-extension://")) else ""

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            ao = self._allow_origin()
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def do_OPTIONS(self):
            # CORS preflight: only extension origins are allowed; a web page's preflight
            # gets no CORS headers, so it can't send the X-LanCast-Token header at all.
            ao = self._allow_origin()
            self.send_response(204)
            if ao:
                self.send_header("Access-Control-Allow-Origin", ao)
                self.send_header("Access-Control-Allow-Headers", "X-LanCast-Token, X-LanCast-Remote, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _authed(self):
            if not secrets.compare_digest(self.headers.get("X-LanCast-Token", ""), TOKEN):
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return False
            return True

        def _host_ok(self):
            # Defense-in-depth vs DNS rebinding: a rebound page becomes same-origin with this
            # loopback server, so only accept a loopback Host. The token is still the primary
            # gate; this rejects the rebinding class before dispatch. Port is ignored.
            if not _remote_host_ok(self.headers.get("Host", ""), allow_lan=False):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def do_GET(self):
            if not self._host_ok():
                return
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path.startswith("/remote") and u.path not in ("/remote/info",):
                if self._serve_remote_get(u.path, q):
                    return
            if not self._authed():
                return
            handler = {
                "/devices": self._devices,
                "/qualities": self._qualities,
                "/quality": self._quality,
                "/stop": self._stop,
                "/rewind": self._rewind,
                "/status": self._status,
                "/ping": self._ping,
                "/tv/info": self._tv_info,
                "/tv/control": self._tv_control,
                "/remote/info": self._remote_info,
            }.get(u.path)
            if handler:
                handler(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            # /cast carries the captured request headers (incl. Cookie) in the POST body, not the
            # URL/query string, so credentials never land in a URL or access log (and the helper
            # forwards them to streamlink via env + a 0600 config file, never argv).
            if not self._host_ok():
                return
            u = urllib.parse.urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = 0
            if u.path == "/remote/subtitles" or (u.path == "/cast" and self.headers.get_content_type() == "application/json"):
                return self._subtitle_post(u.path, length)
            if length > 262144:   # legit /cast bodies are a few KB; cap to bound memory
                self._json({"ok": False, "error": "request too large"}, 413)
                return
            body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
            q = urllib.parse.parse_qs(body)
            if u.path in ("/remote/pair", "/remote/control", "/remote/reconnect"):
                if self._serve_remote_post(u.path, q):
                    return
            if not self._authed():
                return
            if u.path == "/remote/reset-token":
                with _state_lock:
                    remote_token["val"] = load_or_create_remote_token(rotate=True)
                    pair_pin["code"] = ""
                    pair_pin["expires"] = 0.0
                self._json(_remote_info_payload())
                return
            if u.path == "/recovery":
                try:
                    if "auto" in q:
                        _save(PREFS, {"auto": q["auto"][0] == "1"})
                    if "clear" in q:
                        _save(HISTORY, {})
                    entry = _load(HISTORY).get(_key(q.get("url", [""])[0]), {})
                    result = dict(ok=True, progress=entry, auto=_load(PREFS).get("auto", True),
                                  active=bool(entry and entry["pid"] == _read_pidfile() and proxy_alive()))
                    if "events" in q or "recent" in q:
                        result["events"] = []
                        if os.path.isfile(EVENTS):
                            with open(EVENTS, encoding="utf-8") as f:
                                if "events" not in q:
                                    f.seek(max(0, os.path.getsize(EVENTS)-4096))
                                    if f.tell():
                                        f.readline()
                                result["events"] = [json.loads(line) for line in f if line.endswith("\n")][-2000:]
                    self._json(result)
                except (OSError, ValueError):
                    self._json({"ok": False, "error": "Recovery storage unavailable"})
            elif u.path == "/cast":
                self._cast(q)
            elif u.path == "/qualities":       # POST so the page's Cookie (for reading its ladder) stays out of the URL
                self._qualities(q)
            elif u.path == "/recording":       # POST for the same reason: the candidates carry page headers
                self._recording(q)
            elif u.path == "/tv/control":
                self._tv_control(q)
            elif u.path == "/quit":
                self._quit(q)
            else:
                self._json({"ok": False, "error": "not found"}, 404)

        def _cast(self, q, catalog=None):
            url = (q.get("url", [""])[0]).strip()
            device = (q.get("device", [""])[0]).strip()   # chosen TV host/IP
            pinned = os.environ.get("SLC_RENDERER_URL")
            if pinned and (device != urllib.parse.urlparse(pinned).hostname or not peek_device_by_host(device, "dlna")):
                self._json({"ok": False, "error": "Configured TV is unavailable. Check its network address."})
                return
            name = (q.get("name", [""])[0]).strip()        # friendly name (for status)
            title = (q.get("title", [""])[0]).strip()      # stream title (for status)
            quality = _safe_quality(q.get("quality", [""])[0])
            media = (q.get("media", [""])[0]).strip()      # a single sniffed media URL (fallback)
            medias_raw = (q.get("medias", [""])[0]).strip()  # all sniffed HLS URLs (JSON): understand + cast the master
            headers = parse_replay_headers(q.get("headers", [""])[0])
            media_probed = False
            medias = []                                    # sniffed sibling playlists (fallbacks for the proxy)
            src_kind, src_vod, src_ll = "", False, False   # the classifier's verdict -> the proxy skips re-probing
            if media and not (media.startswith("http://") or media.startswith("https://")):
                media = ""    # ignore a bogus media URL -> fall back to resolving the page
            # A player living on a browser-internal page (an extension-hosted viewer) has no fetchable
            # page url, but its sniffed media is castable all the same; the page url is then only
            # display context, and everything downstream that touches it already falls back.
            if not (url.startswith("http://") or url.startswith("https://") or media):
                self._json({"ok": False, "error": "invalid URL: " + url[:60]})
                return
            # Cast a rendition by its OWN url from the page's ladder (the extension reads it - inline, or
            # resolved in-page - so it's freshly minted). A numeric pick -> that height; "best"/no pick ->
            # the highest. This also avoids casting the sniffed VARIANT playlist, whose signed url some hosts
            # make single-use (a classify probe plus the proxy fetch would then 410) - see probe_media=False.
            # Empty (no ladder, e.g. a live cam) -> the sniffed path below still runs.
            picked_url = ""
            try:
                _lad = {int(k): v for k, v in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
            except Exception:
                _lad = {}
            if _lad:
                _qh = re.match(r"(\d+)", quality or "")
                _k = int(_qh.group(1)) if _qh else max(_lad)
                _cand = _lad.get(_k, "")
                if isinstance(_cand, str) and _cand.startswith(("http://", "https://")):
                    picked_url = _cand
            if medias_raw or picked_url:
                # General path: understand the sniffed HLS stream from its content and cast a media
                # (variant) playlist. When a quality was picked, try that quality's own url first, and fall
                # back to the sniffed (playing) quality if it can't be cast - so a stale/unavailable pick
                # never breaks casting.
                try:
                    medias = json.loads(medias_raw) if medias_raw else []
                except Exception:
                    medias = []
                medias = [m for m in medias if isinstance(m, str)] if isinstance(medias, list) else []
                hmap = _headers_list_to_map(headers)
                model = None
                if picked_url:
                    cand = _classify_stream([picked_url], hmap, probe_media=False)   # picked quality's own stream
                    if cand["source"] and cand["castable"]:
                        model = cand
                        log(f"control: quality {quality} -> its own stream")
                if model is None and medias:
                    model = _classify_stream(medias, hmap)          # fallback: the sniffed (playing) quality
                if model is not None:
                    if not model["source"] or not model["castable"]:
                        reason = model["reason"] or "unplayable"
                        log(f"control: cast rejected ({reason}) {_redact_url(model['source'])[:70]}")
                        _emsg = {"obfuscated": "this server hides the video inside images - try another server",
                                 "drm": "this stream is DRM-protected"}
                        self._json({"ok": False, "reason": reason,
                                    "error": _emsg.get(reason, f"stream not castable ({reason})")})
                        return
                    # Cast the MEDIA (variant) playlist, not the master. The receiver plays a bare media
                    # playlist reliably but fails to load a proxied master, even a single-variant one. The
                    # signed URLs are TTL-based (re-fetchable within the window), so casting the variant
                    # directly is safe. Pick the requested quality (or the highest); a live stream keeps its
                    # fresh chunklist below.
                    vs = model["variants"]
                    pick = next((v for v in vs if v["quality"] == quality), None) or (vs[0] if vs else None)
                    media = pick["url"] if pick else model["source"]
                    # A rendition taller than the TV's H.264 decoder cap (_H264_MAXH, ~1088) won't decode -
                    # a portrait / very-tall video hits this. Drop to the tallest rendition that fits. The
                    # page ladder is keyed by height, so pick the highest entry <= the cap and cast it.
                    if pick and pick.get("height", 0) > _H264_MAXH and pick.get("vcodec", "") in ("h264", ""):
                        try:
                            _lad = {int(k): u for k, u in (json.loads(q.get("ladder", ["{}"])[0] or "{}")).items()}
                        except Exception:
                            _lad = {}
                        _fit = max((k for k in _lad if k <= _H264_MAXH and isinstance(_lad[k], str)
                                    and _lad[k].startswith(("http://", "https://"))), default=None)
                        if _fit is not None:
                            _alt = _classify_stream([_lad[_fit]], hmap, probe_media=False)
                            if _alt.get("source") and _alt.get("castable") and _alt.get("variants"):
                                model, pick = _alt, _alt["variants"][0]
                                media = pick["url"]
                                log(f"control: rendition too tall for the decoder -> {pick.get('height', 0)}p")
                    media_probed = True
                    # a LIVE stream: cast the fresh media the classifier chose, not a stale/wrong/AV1 variant
                    if model["live"] and model["source"]:
                        media = model["source"]
                    # The classifier already fetched + understood the source (HLS, live/VOD, low-latency),
                    # so hand the verdict to the proxy: it can skip re-fetching to re-probe (a slow, and on
                    # single-use hosts wasteful, second look at the same URL before the TV even loads).
                    src_kind = "hls"
                    src_vod = not model["live"]
                    src_ll = model["low_latency"]
            # ignore an in-flight proxy during a Stop window: it's being torn down, so a re-cast
            # should start a fresh one rather than be told it's "already" casting (empty target).
            if proxy_alive() and time.time() >= stopping["until"]:
                with _state_lock:
                    snap = {k: state[k] for k in _CAST_SNAP_FIELDS}
                self._json({"ok": True, "already": True, **snap})
                return
            if media and not media_probed:
                # single sniffed URL (older extension / a direct file): pre-flight it so a DRM/offline
                # stream fails fast with a clear message instead of leaving the TV black. Headers (Cookie)
                # reach the probe via a private 0600 --config file, not argv.
                if ".mpd" in media.lower():
                    # Static DASH manifests don't need a slow doomed streamlink subprocess; one
                    # authenticated GET verifies both reachability and absence of DRM.
                    ok, reason, detail = True, "", ""
                    try:
                        _mh = {}
                        for _x in (headers or []):
                            _n, _sep, _v = _x.partition("=")
                            if _sep and _n.lower() in ("referer", "origin", "user-agent"):
                                _mh[_n] = _v
                        _mh.setdefault("User-Agent", "Mozilla/5.0")
                        with urllib.request.urlopen(urllib.request.Request(media, headers=_mh), timeout=6) as _mr:
                            _mct = (_mr.headers.get("Content-Type") or "").lower()
                            _mbody = _mr.read(200_000)
                        if b"ContentProtection" in _mbody or b"SAMPLE-AES" in _mbody:
                            ok, reason, detail = False, "drm", "the stream declares its own key delivery"
                        elif _dash_duration(_mbody.decode("utf-8", "replace")):
                            src_kind, src_vod = "dash", True
                        elif not ("dash+xml" in _mct or (b"<MPD" in _mbody[:4096]) or "mpegurl" in _mct):
                            ok, reason, detail = False, "unplayable", "source is not a playable DASH manifest"
                    except Exception as _me:
                        ok, reason, detail = False, "unplayable", f"could not fetch manifest ({type(_me).__name__})"
                else:
                    cfg = _write_header_config(headers)
                    try:
                        ok, reason, detail = probe_stream(_proto_target(media), cfg)
                    finally:
                        _safe_unlink(cfg)
                    if _declares_drm(media, headers):
                        # streamlink's verdict aside (a probe that could not run passes): a stream that
                        # declares its own key delivery cannot play on the receiver.
                        ok, reason, detail = False, "drm", "the stream declares its own key delivery"
                    if not ok and reason == "unplayable" and _source_reachable(media, headers):
                        # streamlink's resolver can't open some CDN media playlists (fragmented-MP4, a
                        # .mp4/ path) that the cast's own reverse-proxy serves fine -> trust the proxy.
                        ok, reason, detail = True, "", ""
                if not ok:
                    log(f"control: probe rejected ({reason}) {_redact_url(media)[:80]} -> {detail[:120]}")
                    self._json({"ok": False, "reason": reason, "error": detail})
                    return
            # pick the cast protocol: the way the popup chose, when the device is known to answer
            # that way; else the discovered device's own kind; default DLNA. For cast, carry the
            # device's connect details.
            kind = (q.get("kind", [""])[0]).strip().lower()
            dev = peek_device_by_host(device, kind)
            if dev and dev.get("kind"):
                kind = dev["kind"]
            if kind not in ("cast", "dlna"):
                kind = "dlna"
            cinfo = {}
            if kind == "cast":
                cinfo = {"port": (dev or {}).get("port", 8009), "uuid": (dev or {}).get("uuid", ""),
                         "name": (dev or {}).get("name", name), "model": (dev or {}).get("model", "")}
            elif kind == "dlna":
                # the control url discovery read off the renderer's own description. Sets serve that
                # description at different paths, so the proxy gets the url passed in directly
                cinfo = {"control_url": (dev or {}).get("control_url", ""), "name": (dev or {}).get("name", name)}
            # Sniffed sibling playlists ride along as fallbacks: a host that mints per-request
            # signatures can kill the chosen url between the classify fetch and the proxy's own,
            # while the stream the page itself is playing provably serves.
            _fb = [m for m in medias if m != media]
            # The recording of the ongoing broadcast, when the page has one. The extension resolves it
            # while the page plays and sends the answer here; the proxy then serves it at /dvr.m3u8, so
            # the cast can rewind across the whole stream while watching live stays on the edge.
            dvr_state["urls"], dvr_state["told"] = [], False
            _dvr_done = (q.get("dvrrec", [""])[0]).strip()
            if not _dvr_done.startswith(("http://", "https://")):
                _dvr_done = _rec_by_page.get(url, "")     # resolved on an earlier cast of this page
            if not _dvr_done.startswith(("http://", "https://")) and "kick.com" in url and kind == "cast":
                _dvr_done = _kick_recording(url, quality)  # the site names it, sniffed or not
            if _dvr_done.startswith(("http://", "https://")):
                dvr_state["urls"] = [_dvr_done]
                _rec_by_page[url] = _dvr_done
                while len(_rec_by_page) > 24:
                    _rec_by_page.pop(next(iter(_rec_by_page)))
            try:
                _dvr_start = float((q.get("dvrstart", [""])[0]) or -1)
            except ValueError:
                _dvr_start = -1.0
            # Where the page's own player sits, for a source with no separate recording: a VOD casts
            # from there instead of from its beginning.
            try:
                _start_at = float((q.get("start", [""])[0]) or -1)
            except ValueError:
                _start_at = -1.0
            try:
                _dvr_back = max(0.0, float((q.get("behind", [""])[0]) or 0))   # how far behind its edge the page sits
            except ValueError:
                _dvr_back = 0.0
            try:
                _dvr_win = max(0.0, float((q.get("window", [""])[0]) or 0))    # and how much of it the source offers
            except ValueError:
                _dvr_win = 0.0
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg:
                log(f"control: page reports live/behind/window {_pg[:40]}")
            # What the cast shows to the other devices on the network, and whether they can control it:
            # both off unless the extension's settings say otherwise.
            _meta = (q.get("meta", [""])[0]).strip() == "1"
            _thumb = (q.get("thumb", [""])[0]).strip()[:500]
            _others = (q.get("others", [""])[0]).strip() == "1"
            _awake = (q.get("awake", [""])[0]).strip() != "0"     # on unless the settings turn it off
            if _dvr_back > 0 or _dvr_win > 0:
                log(f"control: page sits {int(_dvr_back)}s behind its edge, window {_dvr_win / 3600:.1f}h")
            extra = build_cast_args(url, device, quality, media, kind, cinfo, title,
                                    src_kind, src_vod, src_ll, fallbacks=_fb,
                                    dvr=dvr_state["urls"], dvr_start=_dvr_start,
                                    start_at=_start_at, dvr_back=_dvr_back, dvr_window=_dvr_win,
                                    meta=_meta, thumb=_thumb, others=_others, awake=_awake)
            try:
                if catalog is None:
                    caption = q.get("caption", [""])[0]
                    catalog = _subtitle_catalog({"selected": 0, "tracks": [{"text": caption}]} if caption else {})
                cap_bytes = _subtitle_output(catalog, kind, media, src_kind, src_vod)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            already, this_epoch = None, 0
            with _state_lock:
                if proxy_alive() and time.time() >= stopping["until"]:   # re-check atomically
                    already = {k: state[k] for k in _CAST_SNAP_FIELDS}
                else:
                    _stage_subtitles(extra, catalog, cap_bytes)
                    stopping["until"] = 0  # a fresh cast cancels any pending stop-suppression
                    standby["until"] = 0.0
                    standby["cap"] = 0.0
                    _safe_unlink(PROXY_ERR_FILE)         # clear a stale expired-source flag from a prior cast
                    _safe_unlink(PROXY_NOLIVE_FILE)      # and a stale "no live edge" marker
                    _safe_unlink(PROXY_SEEK_FILE)        # and a stale "this one can be moved through"
                    _safe_unlink(PROXY_CTL_FILE)         # and any stale seek/rewind command
                    _safe_unlink(PROXY_ENDED_FILE)       # and any stale episode-ended flag
                    _safe_unlink(PROXY_STATE_FILE)       # and any stale proxy TV snapshot
                    _no_auto = (q.get("noautoseek", [""])[0]).strip() == "1"
                    if kind == "dlna" and (src_vod or ".mpd" in media.lower()) and _start_at < 1 and not _no_auto:
                        _auto_seek["until"] = time.time() + 15.0
                        _auto_seek["done"] = False
                    else:
                        _auto_seek["done"] = True
                    _pid = _spawn_proxy(extra, headers)  # kill old (if any) + launch + record pid
                    epoch["n"] += 1
                    this_epoch = epoch["n"]
                    _tv_cache_reset(_pid, this_epoch)
                    grace["until"] = time.time() + 10   # cover the child's startup window
                    was_casting["v"] = True
                    state.update(url=url, device=device, name=name, title=title, quality=quality,
                                 media=media, headers=headers, epoch=this_epoch, kind=kind, cast=cinfo)
                    save_cast_state(state, grace["until"])
                    last_cast.clear()
                    last_cast.update(
                        url=url, device=device, name=name, title=title, quality=quality,
                        media=media, headers=headers, kind=kind, cast=cinfo,
                        src_kind=src_kind, src_vod=src_vod, src_ll=src_ll, fallbacks=_fb,
                        dvr=list(dvr_state["urls"]), meta=_meta, thumb=_thumb,
                        others=_others, awake=_awake, has_captions=bool(cap_bytes), subtitles=catalog,
                        started_at=time.time(), ended_at=0.0, end_reason="",
                        pos=max(0.0, _start_at) if _start_at > 0 else 0.0, dur=0.0,
                    )
                    save_last_cast(last_cast)
            if already is not None:
                self._json({"ok": True, "already": True, **already})
                return
            if _awake:
                awake_guard.acquire(f"Casting to {name or device or 'TV'}")

            def _title_worker(u2, ep):
                t = fetch_stream_title(u2)
                with _state_lock:
                    if t and state.get("url") == u2 and state.get("epoch") == ep:  # still this cast
                        state["title"] = t
                        save_cast_state(state, grace["until"])
                        if last_cast.get("url") == u2:
                            last_cast["title"] = t
                            save_last_cast(last_cast)
            threading.Thread(target=_title_worker, args=(url, this_epoch), daemon=True).start()

            log(f"control: cast {_redact_url(url)} -> {name or device or 'default'}")
            self._json({"ok": True, "url": url, "device": device, "name": name,
                        "title": title, "quality": quality})

        def _devices(self, q):
            if q.get("fresh", [""])[0] == "1":
                _refresh_devices()          # live scan -> drops powered-off devices
            self._json({"ok": True, "devices": cached_devices()})

        def _qualities(self, q):
            qurl = (q.get("url", [""])[0]).strip()
            raw_h = (q.get("h", [""])[0]).strip()          # sniffed source: list the master playlist's variants
            raw_urls = (q.get("urls", [""])[0]).strip()    # all HLS URLs the tab sniffed (the master is often one)
            if raw_h or raw_urls:
                try:
                    hmap = json.loads(raw_h) if raw_h else {}
                except Exception:
                    hmap = {}
                if not isinstance(hmap, dict):
                    hmap = {}
                try:
                    urls = json.loads(raw_urls) if raw_urls else []
                except Exception:
                    urls = []
                urls = [u for u in urls if isinstance(u, str)] if isinstance(urls, list) else []
                if not urls and qurl:
                    urls = [qurl]
                log("qualities: names=" + ", ".join(u.split("?")[0].rsplit("/", 1)[-1][:44] for u in urls[:24]))
                # A watch page can inline its whole rendition ladder ({height:url}); only the playing quality
                # is ever sniffed, so when the page supplied that ladder it is the authoritative list. Prefer
                # it and skip probing for a master: guessing/fetching master URLs the host doesn't serve is
                # wasted, slow work once the page has already told us every quality. A live cam room inlines
                # no ladder, so it still resolves the sniffed master for its variants.
                raw_lad = (q.get("ladder", [""])[0]).strip()
                try:
                    ladder = {int(k): v for k, v in (json.loads(raw_lad) or {}).items()} if raw_lad else {}
                except Exception:
                    ladder = {}
                by_h, vs = {}, []                          # height -> label, richest label kept
                if not ladder:
                    # A DASH manifest lists its heights itself, and guessing master-playlist siblings
                    # against one burns seconds of 404s. When the first url doesn't even claim to be an
                    # HLS playlist, one content probe decides the family before any guessing starts.
                    probed = {}
                    _first = urls[0] if urls else ""
                    if _first and not _first.split("?")[0].lower().endswith((".m3u8", ".m3u")):
                        probed[_first] = _fetch_playlist(_first, hmap)
                    if probed.get(_first) and "<MPD" in probed[_first]:
                        for hgt in _mpd_video_heights(probed[_first]):
                            by_h[hgt] = f"{hgt}p"
                    else:
                        _mu, vs, _t = _resolve_sniffed_master(urls, hmap)
                        for v in vs:
                            mm = re.match(r"(\d+)", v["quality"])
                            if mm:
                                by_h[int(mm.group(1))] = v["quality"]
                        if not by_h:
                            # no HLS among the urls; a DASH manifest later in the list still counts
                            for _u in urls:
                                _t2 = probed[_u] if _u in probed else _fetch_playlist(_u, hmap)
                                if _t2 and "<MPD" in _t2:
                                    for hgt in _mpd_video_heights(_t2):
                                        by_h[hgt] = f"{hgt}p"
                                    break
                for hgt in ladder:
                    by_h.setdefault(hgt, f"{hgt}p")
                quals = [by_h[hgt] for hgt in sorted(by_h, reverse=True)] or [v["quality"] for v in vs]
                log(f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {len(vs)}"
                    + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
                    + f" [ldiag={(q.get('ldiag', [''])[0])[:130]}]")
                self._json({"ok": True, "qualities": quals, "matrix": []})
                return
            m = stream_meta(qurl) if qurl else {"qualities": []}
            self._json({"ok": True, "qualities": m.get("qualities", []), "matrix": m.get("matrix", [])})

        def _recording(self, q):
            """Which of a tab's sniffed playlists is the recording of the broadcast it is playing, if
            any. Answered here rather than at cast time so the sniffer can ask while the page plays and
            the popup opens already knowing; the answer is cached per candidate set, since resolving it
            costs one fetch per candidate."""
            try:
                urls = json.loads((q.get("urls", [""])[0]).strip() or "[]")
            except Exception:
                urls = []
            urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))][:6]
            page = (q.get("page", [""])[0]).strip()
            if not urls:
                # Nothing sniffed yet; a Kick page still names its recording through the site's api.
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0])) if "kick.com" in page else ""
                self._json({"ok": True, "rec": rec, "live": _kick_live(page)})
                return
            try:
                hmap = json.loads((q.get("h", [""])[0]).strip() or "{}")
            except Exception:
                hmap = {}
            if not isinstance(hmap, dict):
                hmap = {}
            key = _safe_quality(q.get("quality", [""])[0]) + "\n" + "\n".join(sorted(urls))
            hit = _rec_cache.get(key)
            if hit and time.time() - hit[1] < 300:
                self._json({"ok": True, "rec": hit[0], "live": _kick_live(page)})
                return
            rec = _recording_among(urls, lambda u: _fetch_playlist(u, hmap),
                                   _safe_quality(q.get("quality", [""])[0]))
            if not rec and "kick.com" in page:
                rec = _kick_recording(page, _safe_quality(q.get("quality", [""])[0]))
            _rec_cache[key] = (rec, time.time())
            while len(_rec_cache) > 24:
                _rec_cache.pop(next(iter(_rec_cache)))
            log(f"recording: {'resolved' if rec else 'none'} among {len(urls)} sniffed playlist(s)")
            # Whether the broadcast is still running travels with the answer, so a page that is
            # showing its recording still gets its live edge offered.
            self._json({"ok": True, "rec": rec, "live": _kick_live(page)})

        def _rewind(self, q):
            # Switch the running cast between the live edge and the recording. Written for the proxy
            # to pick up on its next tick: the swap is one player load inside the cast that is already
            # running, so neither a relaunch nor a fresh page resolve has to happen first.
            with _state_lock:
                active = proxy_alive() and state.get("url") and state.get("kind") in ("cast", "dlna")
                has_dvr = bool(dvr_state["urls"])
            if not active:
                self._json({"ok": False, "error": "not casting"})
                return
            if (q.get("live", [""])[0]).strip():
                req = {"go": "live"}
            elif (q.get("behind", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                try:
                    b = max(0.0, float((q.get("behind", ["0"])[0]) or 0))
                except ValueError:
                    b = 0.0
                req = {"go": "behind", "behind": b}
            elif (q.get("seek", [""])[0]).strip() and os.path.exists(PROXY_SEEK_FILE):
                # Move within what this cast is already playing. A recording is a source to switch to;
                # this is the same source at another moment, which is all a cast carrying its own
                # timeline needs to be asked for.
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "seek", "t": t}
            elif has_dvr:
                try:
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                except ValueError:
                    t = 0.0
                req = {"go": "dvr", "t": t}
            else:
                self._json({"ok": False, "error": "no recording for this cast"})
                return
            try:
                _write_ctl(req)
            except OSError as e:
                self._json({"ok": False, "error": f"ctl write failed: {e}"})
                return
            log(f"control: rewind -> {req}")
            self._json({"ok": True, **req})

        def _relaunch_locked(self, **changes):
            """Apply state changes and re-cast the current stream (caller holds _state_lock).
            Returns the response dict. Used by /quality."""
            if not state["url"]:
                state.update(changes)
                return {"ok": True, "casting": False}
            state.update(changes)
            u2, d2 = state["url"], state["device"]
            m2, h2 = state["media"], state["headers"]
            k2, c2 = state.get("kind", "dlna"), state.get("cast") or {}
            t2 = state.get("title", "")
            epoch["n"] += 1
            state["epoch"] = epoch["n"]
            grace["until"] = time.time() + 10        # tolerate the brief proxy gap during relaunch
            save_cast_state(state, grace["until"])
            if k2 == "dlna" and proxy_alive():
                try:
                    soap(c2.get("control_url") or _dlna_control_for(d2), "Stop", "<InstanceID>0</InstanceID>")
                except Exception:
                    event("replacement-stop-failed")
            relaunch_current(u2, d2, state["quality"], m2, h2, k2, c2, t2)
            return {"ok": True, "casting": True}

        def _quality(self, q):
            val = _safe_quality(q.get("value", [""])[0])
            with _state_lock:
                if state["url"] and val == state["quality"]:
                    resp = {"ok": True, "quality": val, "casting": True, "unchanged": True}  # no-op
                else:
                    resp = self._relaunch_locked(quality=val)
                resp["quality"] = val
            self._json(resp)

        def _remote_info(self, q):
            self._json(_remote_info_payload())

        def _stop(self, q):
            self._json(_do_stop())

        def _status(self, q):
            with _state_lock:
                alive, snap = _sync_cast_liveness_locked()
                sb_until = standby["until"]
                lc_summary = _last_cast_summary_locked()
            # a fatal proxy error (the source url expired: 410/403) written by the running proxy: surface it
            # so the popup can tell the user the stream expired and to reload the page.
            perror = None
            try:
                with open(PROXY_ERR_FILE, encoding="utf-8") as _ef:
                    _pe = json.load(_ef)
                if time.time() - _pe.get("ts", 0) < 90:
                    perror = _pe.get("code", 410)
            except Exception:
                pass
            _nolive = os.path.exists(PROXY_NOLIVE_FILE)
            _seekable = ""
            try:
                with open(PROXY_SEEK_FILE, encoding="utf-8") as _sf:
                    _seekable = (_sf.read(16) or "vod").strip()
            except OSError:
                _seekable = ""
            _dvr_on = bool(alive and dvr_state["urls"])
            if _dvr_on and not dvr_state.get("told"):
                dvr_state["told"] = True
                log("control: offering rewind to the popup (recording resolved)")
            self._json({"ok": True, "casting": alive, **snap,
                        "session": trace["pid"], "started": trace["start"],
                        "events": _cast_events(trace["pid"]),
                        "awake": awake_guard.status(sb_until),
                        "last_cast": lc_summary,
                        **({"perror": perror} if perror else {}),
                        **({"dvr": True} if _dvr_on else {}),
                        **({"nolive": True} if (alive and _nolive) else {}),
                        **({"seekable": _seekable} if (alive and _seekable) else {})})

        def _ping(self, q):
            # The popup reports what the page's own player says each time it reads it, so the
            # point it offers can be followed in the log; only a changed report is written.
            _pg = (q.get("pg", [""])[0]).strip()
            if _pg and _pg != _PAGE_NOTE["last"]:
                _PAGE_NOTE["last"] = _pg
                log(f"control: page reports live/behind/window {_pg[:90]}")
            if _pg.startswith("0/") and not _auto_seek["done"]:
                if time.time() < _auto_seek["until"] and os.path.exists(PROXY_SEEK_FILE):
                    _m = re.search(r"/t(\d+)/d(\d+)", _pg)
                    if _m:
                        _t_sec, _d_sec = int(_m.group(1)), int(_m.group(2))
                        if _t_sec >= 10 and (_d_sec == 0 or _t_sec < _d_sec - 10):
                            _auto_seek["done"] = True
                            try:
                                with open(PROXY_CTL_FILE, "w", encoding="utf-8") as _cf:
                                    json.dump({"go": "seek", "t": float(_t_sec), "auto": True}, _cf)
                                log(f"control: auto-seek DLNA VOD to Chrome player position {_t_sec}s")
                            except OSError:
                                pass
                elif time.time() >= _auto_seek["until"]:
                    _auto_seek["done"] = True
            resp = {"ok": True, "pong": True, "version": HELPER_VERSION}
            self._json(resp)

        def _dlna_ctrl_url(self):
            with _state_lock:
                dev = state.get("device") or ""
                kind = state.get("kind", "dlna")
                cinfo = state.get("cast") or {}
            if kind != "dlna" or not dev:
                return ""
            return cinfo.get("control_url") or _dlna_control_for(dev, "")

        def _tv_info(self, q):
            remote_cmd = None
            with _state_lock:
                alive = proxy_alive()
                dev = state.get("device") or ""
                kind = state.get("kind", "dlna")
                cinfo = state.get("cast") or {}
                cur_url = state.get("url") or ""
                cur_ep = state.get("epoch") or 0
                if (q.get("ext", [""])[0]).strip() == "1":
                    now = time.time()
                    ext_seen["at"] = now
                    if pending_ep["action"] and (now - pending_ep["ts"]) < 20.0:
                        remote_cmd = {"id": pending_ep["id"], "action": pending_ep["action"]}
                        pending_ep["action"] = ""
            cur_pid = _read_pidfile()
            ended_info = None
            try:
                with open(PROXY_ENDED_FILE, encoding="utf-8") as _ef:
                    _ed = json.load(_ef)
                if time.time() - float(_ed.get("ts", 0)) < 120:
                    ended_info = _ed
            except Exception:
                pass
            if not alive or kind != "dlna" or not dev:
                self._json({
                    "ok": True, "casting": alive, "state": "STOPPED",
                    "pos": 0.0, "dur": 0.0, "volume": -1, "muted": False,
                    "ended": bool(ended_info),
                    "ended_url": (ended_info or {}).get("url", ""),
                    "ended_at": (ended_info or {}).get("ts", 0),
                    **({"remote_cmd": remote_cmd} if remote_cmd else {}),
                })
                return
            ctrl = cinfo.get("control_url") or _dlna_control_for(dev, "")
            if not ctrl:
                self._json({"ok": False, "error": "no control url",
                            **({"remote_cmd": remote_cmd} if remote_cmd else {})})
                return
            # Prefer the proxy's own recent TV poll when fresh and newer than any interactive command,
            # avoiding duplicate SOAP traffic to the TV while keeping /tv/info sub-millisecond.
            now_mono = time.monotonic()
            now_wall = time.time()
            with _tv_cv:
                if _tv_cache["pid"] != cur_pid or _tv_cache["epoch"] != cur_ep:
                    _tv_cache.update(pid=cur_pid, epoch=cur_ep, at=0.0, vol_at=0.0,
                                     state="", pos=0.0, dur=0.0, volume=-1, muted=False)
                cmd_wall = _tv_cache["cmd_wall"]
                need_vol = (now_mono - _tv_cache["vol_at"]) >= 8.0 or _tv_cache["volume"] < 0
                want_vol_fetch = need_vol and not _tv_cache["vol_inflight"]
                if want_vol_fetch:
                    _tv_cache["vol_inflight"] = True

            # Refresh volume/mute off the critical path when stale (every ~8s, in parallel).
            if want_vol_fetch:
                def _bg_vol(c_url, c_pid, c_ep):
                    v = _tv_volume_info(c_url)
                    with _tv_cv:
                        _tv_cache["vol_inflight"] = False
                        if _tv_cache["pid"] == c_pid and _tv_cache["epoch"] == c_ep and v["volume"] >= 0:
                            _tv_cache["volume"] = v["volume"]
                            _tv_cache["muted"] = v["muted"]
                            _tv_cache["vol_at"] = time.monotonic()
                        _tv_cv.notify_all()
                threading.Thread(target=_bg_vol, args=(ctrl, cur_pid, cur_ep), daemon=True).start()

            proxy_snap = None
            try:
                with open(PROXY_STATE_FILE, encoding="utf-8") as _sf:
                    _ps = json.load(_sf)
                if (_ps.get("pid") == cur_pid
                        and now_wall - float(_ps.get("ts", 0)) < 2.8
                        and float(_ps.get("ts", 0)) >= cmd_wall):
                    proxy_snap = _ps
            except Exception:
                pass

            if proxy_snap is not None:
                st = str(proxy_snap.get("state") or "")
                pos = float(proxy_snap.get("pos") or 0.0)
                dur = float(proxy_snap.get("dur") or 0.0)
                with _tv_cv:
                    if _tv_cache["pid"] == cur_pid and _tv_cache["epoch"] == cur_ep and now_wall >= _tv_cache["cmd_wall"]:
                        _tv_cache.update(state=st, pos=pos, dur=dur, at=time.monotonic())
                    vol, muted = _tv_cache["volume"], _tv_cache["muted"]
                self._json({
                    "ok": True, "casting": True, "url": cur_url, "state": st,
                    "pos": pos, "dur": dur,
                    "volume": vol, "muted": muted,
                    "ended": bool(ended_info),
                    "ended_url": (ended_info or {}).get("url", ""),
                    "ended_at": (ended_info or {}).get("ts", 0),
                    **({"remote_cmd": remote_cmd} if remote_cmd else {}),
                })
                return

            # Coalesced live SOAP poll (parallel GetTransportInfo + GetPositionInfo), yielding to commands.
            do_fetch = False
            start_gen = 0
            with _tv_cv:
                while _tv_cache["cmd_waiters"] > 0:
                    _tv_cv.wait(timeout=0.5)
                if _tv_cache["state"] and (time.monotonic() - _tv_cache["at"]) < 0.9:
                    st, pos, dur = _tv_cache["state"], _tv_cache["pos"], _tv_cache["dur"]
                    vol, muted = _tv_cache["volume"], _tv_cache["muted"]
                elif _tv_cache["inflight"]:
                    _tv_cv.wait_for(lambda: not _tv_cache["inflight"], timeout=3.0)
                    st, pos, dur = _tv_cache["state"], _tv_cache["pos"], _tv_cache["dur"]
                    vol, muted = _tv_cache["volume"], _tv_cache["muted"]
                else:
                    _tv_cache["inflight"] = True
                    start_gen = _tv_cache["gen"]
                    do_fetch = True

            if do_fetch:
                from concurrent.futures import ThreadPoolExecutor
                st, pinfo = "", {"pos": 0.0, "dur": 0.0}
                try:
                    with ThreadPoolExecutor(max_workers=2) as ex:
                        fst = ex.submit(transport_state, ctrl)
                        fpi = ex.submit(_tv_position_info, ctrl)
                        st = fst.result()
                        pinfo = fpi.result()
                finally:
                    with _tv_cv:
                        _tv_cache["inflight"] = False
                        if (not (st.startswith("err:") or st == "?")
                                and _tv_cache["pid"] == cur_pid
                                and _tv_cache["epoch"] == cur_ep
                                and _tv_cache["gen"] == start_gen):
                            _tv_cache.update(state=st, pos=pinfo["pos"], dur=pinfo["dur"], at=time.monotonic())
                        vol, muted = _tv_cache["volume"], _tv_cache["muted"]
                        _tv_cv.notify_all()
                if st.startswith("err:") or st == "?":
                    self._json({"ok": False, "error": "Waiting for TV",
                                **({"remote_cmd": remote_cmd} if remote_cmd else {})})
                    return
                pos, dur = pinfo["pos"], pinfo["dur"]
            elif not st or st.startswith("err:") or st == "?":
                self._json({"ok": False, "error": "Waiting for TV",
                            **({"remote_cmd": remote_cmd} if remote_cmd else {})})
                return

            self._json({
                "ok": True, "casting": True, "url": cur_url, "state": st,
                "pos": pos, "dur": dur,
                "volume": vol, "muted": muted,
                "ended": bool(ended_info),
                "ended_url": (ended_info or {}).get("url", ""),
                "ended_at": (ended_info or {}).get("ts", 0),
                **({"remote_cmd": remote_cmd} if remote_cmd else {}),
            })

        def _tv_control(self, q):
            if "pid" in q and q["pid"][0] != str(_read_pidfile()):
                self._json({"ok": False, "error": "Cast changed"})
                return
            act = (q.get("action", [""])[0]).strip().lower()
            if act in ("pause", "play", "toggle", "seek", "skip", "volume", "mute"):
                event("command-" + act)
            if act == "clear_ended":
                _safe_unlink(PROXY_ENDED_FILE)
                self._json({"ok": True})
                return
            ctrl = self._dlna_ctrl_url()
            if not ctrl:
                self._json({"ok": False, "error": "not casting to DLNA"})
                return
            cur_pid = _read_pidfile()
            with _state_lock:
                cur_ep = state.get("epoch") or 0
            with _tv_cv:
                _tv_cache["cmd_waiters"] += 1
            try:
                if act == "pause":
                    soap(ctrl, "Pause", "<InstanceID>0</InstanceID>")
                    with _tv_cv:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, gen=_tv_cache["gen"] + 1,
                                         state="PAUSED_PLAYBACK", at=time.monotonic(), cmd_wall=time.time())
                    self._json({"ok": True, "state": "PAUSED_PLAYBACK"})
                elif act == "play":
                    soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
                    with _tv_cv:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, gen=_tv_cache["gen"] + 1,
                                         state="PLAYING", at=time.monotonic(), cmd_wall=time.time())
                    self._json({"ok": True, "state": "PLAYING"})
                elif act == "toggle":
                    with _tv_cv:
                        cached_st = (_tv_cache["state"]
                                     if (_tv_cache["pid"] == cur_pid and _tv_cache["epoch"] == cur_ep
                                         and time.monotonic() - _tv_cache["at"] < 2.5
                                         and _tv_cache["state"] in ("PLAYING", "PAUSED_PLAYBACK"))
                                     else "")
                    st = cached_st or transport_state(ctrl)
                    if st == "PAUSED_PLAYBACK":
                        soap(ctrl, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
                        nxt_st = "PLAYING"
                    else:
                        soap(ctrl, "Pause", "<InstanceID>0</InstanceID>")
                        nxt_st = "PAUSED_PLAYBACK"
                    with _tv_cv:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, gen=_tv_cache["gen"] + 1,
                                         state=nxt_st, at=time.monotonic(), cmd_wall=time.time())
                    self._json({"ok": True, "state": nxt_st})
                elif act == "seek":
                    t = max(0.0, float((q.get("t", ["0"])[0]) or 0))
                    with _tv_cv:
                        cached_dur = (_tv_cache["dur"]
                                      if (_tv_cache["pid"] == cur_pid and _tv_cache["epoch"] == cur_ep
                                          and _tv_cache["dur"] > 2)
                                      else 0.0)
                    dur = cached_dur or _tv_position_info(ctrl)["dur"]
                    if dur > 2:
                        t = min(t, dur - 2.0)
                    hms = _fmt_hms(t)
                    soap(ctrl, "Seek", f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{hms}</Target>")
                    with _tv_cv:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, gen=_tv_cache["gen"] + 1,
                                         pos=t, dur=dur or _tv_cache["dur"], at=time.monotonic(), cmd_wall=time.time())
                    log(f"tv/control: Seek -> {hms}")
                    self._json({"ok": True, "pos": t, "target": hms})
                elif act == "skip":
                    delta = float((q.get("delta", ["0"])[0]) or 0)
                    now_m = time.monotonic()
                    with _tv_cv:
                        age = now_m - _tv_cache["at"]
                        if (_tv_cache["pid"] == cur_pid and _tv_cache["epoch"] == cur_ep
                                and age < 1.2 and _tv_cache["dur"] > 2):
                            est_pos = _tv_cache["pos"] + (age if _tv_cache["state"] == "PLAYING" else 0.0)
                            pinfo = {"pos": est_pos, "dur": _tv_cache["dur"]}
                        else:
                            pinfo = None
                    if pinfo is None:
                        pinfo = _tv_position_info(ctrl)
                    t = max(0.0, pinfo["pos"] + delta)
                    if pinfo["dur"] > 2:
                        t = min(t, pinfo["dur"] - 2.0)
                    hms = _fmt_hms(t)
                    soap(ctrl, "Seek", f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{hms}</Target>")
                    with _tv_cv:
                        _tv_cache.update(pid=cur_pid, epoch=cur_ep, gen=_tv_cache["gen"] + 1,
                                         pos=t, dur=pinfo["dur"] or _tv_cache["dur"],
                                         at=time.monotonic(), cmd_wall=time.time())
                    log(f"tv/control: Skip {delta:+.0f}s -> {hms}")
                    self._json({"ok": True, "pos": t, "target": hms})
                elif act == "volume":
                    lvl = max(0, min(100, int(round(float((q.get("level", ["20"])[0]) or 20)))))
                    rc = _rendering_url(ctrl)
                    _soap_rc(rc, "SetVolume",
                             f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{lvl}</DesiredVolume>")
                    with _tv_cv:
                        _tv_cache.update(volume=lvl, vol_at=time.monotonic())
                    self._json({"ok": True, "volume": lvl})
                elif act == "mute":
                    rc = _rendering_url(ctrl)
                    raw = (q.get("muted", ["toggle"])[0]).strip().lower()
                    if raw == "toggle":
                        with _tv_cv:
                            has_cached = (_tv_cache["pid"] == cur_pid and _tv_cache["epoch"] == cur_ep
                                          and _tv_cache["vol_at"] > 0 and (time.monotonic() - _tv_cache["vol_at"]) < 10.0)
                            cur = _tv_cache["muted"] if has_cached else None
                        if cur is None:
                            cur = _tv_mute_only(ctrl)
                        nxt = not cur
                    else:
                        nxt = raw in ("1", "true", "yes")
                    _soap_rc(rc, "SetMute",
                             f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredMute>{1 if nxt else 0}</DesiredMute>")
                    with _tv_cv:
                        _tv_cache.update(muted=nxt, vol_at=time.monotonic())
                    self._json({"ok": True, "muted": nxt})
                else:
                    self._json({"ok": False, "error": f"unknown action: {act}"}, 400)
            except Exception as e:
                log(f"tv/control {act} failed: {type(e).__name__}: {e}")
                self._json({"ok": False, "error": str(e)}, 500)
            finally:
                with _tv_cv:
                    _tv_cache["cmd_waiters"] -= 1
                    _tv_cv.notify_all()

        def _quit(self, q):
            # Graceful self-shutdown so an installer can replace our exe without killing us from
            # outside. A running exe stays locked, and a per-user installer's taskkill can't reach
            # a helper that happens to run elevated. A process can always end itself, though, so a
            # token-gated loopback call frees the file even when an external kill would be denied.
            self._json({"ok": True, "quitting": True})
            def _shutdown():
                time.sleep(0.3)   # let the response flush before the process dies
                try:
                    with _state_lock:
                        kind = state.get("kind", "dlna")
                        cinfo = state.get("cast") or {}
                        dev = state.get("device") or ""
                        state.update(_empty_cast_state())
                        clear_cast_state()
                    if kind == "cast" and dev:
                        cast_quit(dev, cinfo.get("port"), cinfo.get("uuid"),
                                  cinfo.get("model"), cinfo.get("name"))
                    kill_previous_proxy()   # stop the detached cast child so it frees the exe too
                    _safe_unlink(PIDFILE)
                    awake_guard.release()
                except Exception:
                    pass
                os._exit(0)
            threading.Thread(target=_shutdown, daemon=True).start()

    class RemoteHandler(_RemoteMixin, http.server.BaseHTTPRequestHandler):
        """Dedicated LAN HTTP handler for the phone remote UI. Only accepts private/LAN/Tailscale
        client IPs and ONLY exposes /remote* endpoints (never /cast, /quit, or /devices)."""
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def _gate(self):
            if not _is_private_client(self.client_address[0]):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            if not _remote_host_ok(self.headers.get("Host", ""), allow_lan=True):
                self._json({"ok": False, "error": "forbidden"}, 403)
                return False
            return True

        def do_GET(self):
            if not self._gate():
                return
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                self.send_response(302)
                self.send_header("Location", "/remote")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self._serve_remote_get(u.path, q):
                return
            self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            if not self._gate():
                return
            u = urllib.parse.urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                length = 0
            if u.path == "/remote/subtitles":
                return self._subtitle_post(u.path, length)
            if length > 16384:
                self._json({"ok": False, "error": "request too large"}, 413)
                return
            body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else ""
            q = urllib.parse.parse_qs(body)
            if self._serve_remote_post(u.path, q):
                return
            self._json({"ok": False, "error": "not found"}, 404)

    def _standby_watchdog():
        while True:
            time.sleep(5)
            try:
                with _state_lock:
                    alive, _snap = _sync_cast_liveness_locked()
                    sb = standby["until"]
                if not alive and sb and time.time() >= sb:
                    with _state_lock:
                        standby["until"] = 0.0
                        standby["cap"] = 0.0
                    awake_guard.release()
            except Exception:
                pass

    if start_bg:
        def _dev_loop():
            while True:
                try:
                    _refresh_devices()
                except Exception:
                    pass
                time.sleep(25)
        threading.Thread(target=_dev_loop, daemon=True).start()
        threading.Thread(target=_standby_watchdog, daemon=True).start()
        # Custom releases are paired with the unpacked extension.
        threading.Thread(target=_refresh_ytdlp_loop, daemon=True).start()  # keeps YouTube resolves working

    httpd = ThreadingHTTPServer(("127.0.0.1", port), CtrlHandler)
    rhttpd = None
    if remote_port is None:
        env_rp = os.environ.get("SLC_REMOTE_PORT", "").strip()
        try:
            remote_port = int(env_rp) if env_rp else DEFAULT_REMOTE_PORT
        except ValueError:
            remote_port = DEFAULT_REMOTE_PORT
    if remote_port and remote_port > 0:
        for cand_port in (remote_port, remote_port + 1):
            try:
                rhttpd = ThreadingHTTPServer(("0.0.0.0", cand_port), RemoteHandler)
                remote_bound["port"] = rhttpd.server_address[1]
                break
            except OSError as e:
                log(f"phone remote port {cand_port} unavailable ({e})")
    elif remote_port == 0:
        # Ephemeral port for tests
        try:
            rhttpd = ThreadingHTTPServer(("127.0.0.1", 0), RemoteHandler)
            remote_bound["port"] = rhttpd.server_address[1]
        except OSError:
            pass
    ctx = {
        "token": TOKEN,
        "remote_token": remote_token,
        "state": state,
        "last_cast": last_cast,
        "awake_guard": awake_guard,
        "standby": standby,
        "ext_seen": ext_seen,
        "pending_ep": pending_ep,
        "remote_bound": remote_bound,
    }
    return httpd, rhttpd, ctx


def serve_control(port, remote_port=None):
    httpd, rhttpd, _ctx = create_control_servers(port, remote_port=remote_port, start_bg=True)
    if rhttpd is not None:
        threading.Thread(target=rhttpd.serve_forever, daemon=True).start()
        log(f"phone remote on http://{_best_lan_ip()}:{rhttpd.server_address[1]}/remote")
    log(f"control server on http://127.0.0.1:{port}  (/cast?url=  /stop  /ping  /devices  /remote)")
    httpd.serve_forever()


# --- Entry points: per-mode runners (stop/cast/proxy) and main() dispatch ---
def run_stop(args):
    target = int(args.kill_pid) if args.kill_pid.isdigit() else 0
    managed = bool(args.kill_pid)
    # DLNA: tell the TV to Stop (clean) BEFORE killing the proxy. Cast targets are NOT
    # pre-quit here. The proxy's own (guarded) atexit quits the receiver when we kill it;
    # a second quit on an already-idle device would spuriously relaunch its splash. Only act
    # if our proxy is still the live one (a quick re-cast may have replaced it).
    if (not args.cast) and ((not managed) or (target and _pid_is_proxy(target))):
        try:
            soap(_dlna_control_for(args.tv, getattr(args, "dlna_control", "")), "Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass   # TV unreachable/off -> still tear the proxy down below
        time.sleep(0.4)
    if managed:
        # kill EXACTLY the proxy the control server named (its guarded atexit quits the cast),
        # and touch the pidfile only if it still refers to it. STATEFILE was already cleared
        # by the control server under its lock, so don't clear it here.
        if target and _pid_is_proxy(target):
            if IS_WIN:
                # taskkill /F is a hard TerminateProcess, so the proxy's atexit (which quits the Cast
                # receiver) never runs; a buffered VOD then keeps playing off its buffer and errors out
                # when it can't reach the killed proxy. Quit the receiver directly first. Linux reaches
                # the same _quit through the SIGTERM handler below, so it only needs the kill.
                if args.cast:
                    cast_quit(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
                subprocess.run(["taskkill", "/PID", str(target), "/T", "/F"],
                               capture_output=True, creationflags=NO_WINDOW)
            else:
                try:
                    os.kill(target, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        if _read_pidfile() == target:
            _safe_unlink(PIDFILE)
    else:
        kill_previous_proxy()
        if args.cast:
            # standalone fallback: if no live proxy quit it, stop the receiver directly (guarded)
            cast_quit(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
        _safe_unlink(PIDFILE)
        clear_cast_state()   # standalone `--stop` also clears the persisted cast
    return


def _resolve_hls_url(page_url, quality, hdr_map):
    """Resolve a page URL to the source's own HLS playlist URL with streamlink, so the native Shaka
    player (which needs HLS, not a TS pipe) can play sites that aren't a fetchable .m3u8 (Twitch, Kick,
    YouTube, etc.). Twitch resolves to its low-latency HLS. Returns '' if streamlink can't resolve the
    stream. Only asks for the URL (--stream-url); it does not stream or transcode."""
    opts = ["--stream-url"]
    if "twitch.tv" in page_url:
        opts += ["--twitch-low-latency"]          # Twitch's native LL-HLS = the low latency we want
    cfg = _write_header_config([f"{k}={v}" for k, v in (hdr_map or {}).items()])
    if cfg:
        opts += ["--config", cfg]
    try:
        out = subprocess.run(_streamlink_cmd(*opts, "--", page_url, quality or "best"),
                             capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
        url = ""
        for ln in (out.stdout or "").splitlines():   # --stream-url prints the resolved URL on stdout
            ln = ln.strip()
            if ln.startswith("http"):
                url = ln
        if not url:
            log(f"cast: streamlink could not resolve a stream ({(out.stderr or '').strip()[-120:]})")
        return url
    except Exception as e:
        log(f"cast: streamlink resolve error: {type(e).__name__}: {str(e)[:80]}")
        return ""
    finally:
        if cfg:
            _safe_unlink(cfg)


def _hls_is_vod(url, hdr_map):
    """True if the HLS at url is a finite VOD (it carries #EXT-X-ENDLIST or #EXT-X-PLAYLIST-TYPE:VOD),
    so it can be cast as a seekable BUFFERED stream instead of LIVE. Follows one master -> variant hop
    to reach the media playlist. Returns False on any error or when it can't tell, so a live stream is
    never wrongly marked seekable."""
    def _peek(u):
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(u, headers=h), timeout=6) as r:
            return r.read(3_000_000).decode("utf-8", "replace")   # keep original case: signed URLs are case-sensitive
    def _has_endlist(text):
        t = text.lower()
        return "#ext-x-endlist" in t or "#ext-x-playlist-type:vod" in t
    try:
        text = _peek(url)
        if _has_endlist(text):
            return True
        if "#ext-x-stream-inf" in text.lower():        # master playlist: the ENDLIST is in the variant
            for ln in text.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    return _has_endlist(_peek(urllib.parse.urljoin(url, ln)))   # ln keeps its original case
        return False
    except Exception:
        return False


def _seq_in(url):
    """The sequence number a segment url carries, or 0 when it is not numbered that way."""
    m = re.search(r"/sq/(\d+)", url)
    return int(m.group(1)) if m else 0


def _seq_url(tpl, n):
    """The same segment url with its sequence number replaced."""
    return re.sub(r"/sq/\d+", "/sq/%d" % n, tpl, count=1)


def _lmt_url(tpl, n):
    """The same segment url attributed to another of the source's media generations."""
    return re.sub(r"lmt%3D\d+", "lmt%%3D%d" % n, tpl)


def _reach(tpl, seq, answers, gens=6):
    """The url for this segment number, attributed to whichever generation actually holds it, or ''.
    A source's generations carry successive stretches of the numbering and do not overlap, so a
    number offered to the wrong one is refused rather than answered with another moment: what comes
    back for one that answers is the segment asked for."""
    base = _seq_url(tpl, seq)
    cur = _lmt_in(base)
    for n in ([cur - i for i in range(gens)] if cur else [0]):
        cand = _lmt_url(base, n) if cur else base
        if answers(cand):
            return cand
    return ""


def _lmt_in(url):
    m = re.search(r"lmt%3D(\d+)", url)
    return int(m.group(1)) if m else 0


def _dvr_anchor(text, base_url, back_s, answers, probes=9, keep=17280):
    """Where a replay of a live stream should start, this many seconds behind its edge, for a source
    that numbers its segments. Such a url can be asked for an earlier number, but the number only
    counts inside the media generation the url belongs to: read into another one it returns a
    different moment rather than an earlier one, which plays as content from the wrong time. So the
    deepest point that still answers is closed in on, and the replay starts there instead.

    text/base_url are the live playlist and where it came from; answers(url) reports whether a
    segment url returns media. Returns the anchor, or None when this source is not numbered that way,
    which is every source that is not a YouTube live stream.
    """
    segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not segs:
        return None
    tpl = urllib.parse.urljoin(base_url, segs[-1])
    m = re.search(r"/sq/(\d+)", tpl)
    if not m:
        return None
    live = int(m.group(1))
    durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text)]
    dur = durs[-1] if durs else 0.0
    if dur <= 0:
        md = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
        dur = float(md.group(1)) if md else 0.0
    if dur <= 0:
        return None
    want = max(1, live - int(round(max(0.0, back_s) / dur)))
    at = _reach(tpl, want, answers)
    seq = want
    if not at:
        # Further back than the source keeps. Close in on the oldest number it still answers for,
        # rather than refusing outright: the deepest it reaches is the most of the ask that exists.
        lo, hi = want, live          # lo is out of reach, hi is within it
        for _ in range(probes):
            if hi - lo <= 1:
                break
            mid = (lo + hi) // 2
            if _reach(tpl, mid, answers):
                hi = mid
            else:
                lo = mid
        seq = hi
        at = _reach(tpl, seq, answers)
    if not at or seq >= live:
        return None
    # Where the listing starts, which is not where playback does. A viewer who rewound an hour wants
    # to move around from there in both directions, so the replay carries everything the source still
    # holds and simply opens at the hour they asked for. The oldest kept is tried outright, since a
    # broadcast usually reaches past the span worth listing; closing in on it is for when it does not.
    floor = max(1, live - keep)
    if floor < seq:
        if not _reach(tpl, floor, answers):
            lo, hi = floor, seq      # lo is out of reach, hi is within it
            for _ in range(probes):
                if hi - lo <= 1:
                    break
                mid = (lo + hi) // 2
                if _reach(tpl, mid, answers):
                    hi = mid
                else:
                    lo = mid
            floor = hi
    else:
        floor = seq
    # The anchor carries the generation that holds it, so the playlist built from it asks the right
    # one for every segment it lists.
    return {"tpl": at, "seq": seq, "floor": floor, "dur": dur, "live": live, "want": want}


def _seg_answers(url, hdr_map):
    """Whether a segment url returns media, which is how a number is found to be within reach."""
    try:
        req = urllib.request.Request(url, headers=dict(hdr_map or {}))
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read(1)
        return True
    except Exception:
        return False


def _ver_at_least(ver, want):
    """True when a dotted version string such as '1.36' (a trailing letter allowed) is at least the
    tuple `want`."""
    return tuple(int(x) for x in re.findall(r"\d+", str(ver or ""))[:len(want)]) >= want


def _dvr_playlist(anchor, live, window_s):
    """The window of the broadcast on offer, ending at the edge it has reached now: a plain live
    playlist the player refetches, so the edge keeps growing and the oldest end moves forward with
    the broadcast, the same window the source publishes. It is cast as a live stream, which gets it
    the cast framework's own live bar over the whole window.

    Each entry names only its number. The url they are all built from is the proxy's, and writing it
    out in full on every line is what would make half a day weigh tens of megabytes."""
    dur = anchor["dur"]
    span = max(1, int(round(max(60.0, window_s) / dur)))
    first = max(1, live - span + 1)
    out = ["#EXTM3U", "#EXT-X-VERSION:3",
           f"#EXT-X-TARGETDURATION:{int(dur) + 1}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for n in range(first, live + 1):
        out += [f"#EXTINF:{dur:.3f},", f"/s/{n}"]
    return "\n".join(out) + "\n"


def _cf_get(url, headers=None, timeout=12):
    """GET url and return (status, text). Uses curl_cffi with a browser TLS fingerprint when it is
    installed, since some hosts answer a plain client with a bot check; falls back to urllib."""
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    try:
        from curl_cffi import requests as _cr
        r = _cr.get(url, headers=h, timeout=timeout, impersonate="chrome")
        return r.status_code, r.text
    except ImportError:
        pass
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.getcode() or 200, r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""


_KICK_REC = {}      # channel slug -> (media playlist url, resolved at)


# The #EXT-X-STREAM-INF attributes a recording's master gave its media playlist, by that playlist's
# url: a window is handed to the player behind a master built from them (see _window_master).
_REC_INF = {}
# Whether a Kick channel is live as of its last recording lookup, by channel slug.
_KICK_LIVE = {}


def _kick_live(page_url):
    """True when the Kick channel a page shows is live as of its last recording lookup."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    return bool(m and _KICK_LIVE.get(m.group(1)))


def _window_master(rec):
    """A master playlist with one variant, the window's media playlist, carrying the codecs. Told the
    codecs up front, the player loads straight from the listing. Left to find them out, it reads a
    whole segment from the middle of the listing first, and on a window hours deep that is one of the
    recording's long segments: the read takes seconds, the player anchors its live edge to a listing
    that old, and a read that runs long has the load given up as unsupported."""
    inf = _REC_INF.get(rec, "")
    attrs = []
    for key in ("BANDWIDTH", "RESOLUTION", "FRAME-RATE"):
        m = re.search(key + r"=([^,\s]+)", inf)
        if m:
            attrs.append(f"{key}={m.group(1)}")
    m = re.search(r'CODECS="([^"]+)"', inf)
    attrs.append(f'CODECS="{m.group(1) if m else "avc1.4D402A,mp4a.40.2"}"')
    if not any(a.startswith("BANDWIDTH=") for a in attrs):
        attrs.insert(0, "BANDWIDTH=7000000")
    attrs.append("CLOSED-CAPTIONS=NONE")
    return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n#EXT-X-STREAM-INF:" + ",".join(attrs) + "\n/win.m3u8\n"


def _cast_card(page_url, title, thumb=""):
    """The title, subtitle and image a cast shows on the receiver and on the cast controls of the
    other devices on the network: for a Kick channel its broadcast title, the channel and its
    category, and the channel's picture; for a YouTube video its title and author with the
    video's own thumbnail; for any other page the title the cast already has, the site, and
    the image the page names for itself, when it names one."""
    sub, img = "", thumb if thumb.startswith(("http://", "https://")) else ""
    try:
        host = urllib.parse.urlsplit(page_url or "").netloc.lower()
    except ValueError:
        host = ""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)/?$", page_url or "")
    if m:
        try:
            st, body = _cf_get(f"https://kick.com/api/v2/channels/{m.group(1)}")
            j = json.loads(body) if st == 200 else {}
            ls, user = j.get("livestream") or {}, j.get("user") or {}
            title = ls.get("session_title") or title
            cat = ((ls.get("categories") or [{}])[0] or {}).get("name") or ""
            sub = " · ".join(x for x in (user.get("username") or m.group(1), cat) if x)
            img = user.get("profile_pic") or img
        except Exception:
            pass
    elif "youtube.com" in host or "youtu.be" in host:
        vid = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", page_url or "")
        if vid:
            img = f"https://i.ytimg.com/vi/{vid.group(1)}/hqdefault.jpg"
        try:
            meta = stream_meta(page_url)
            title, sub = meta.get("title") or title, meta.get("author") or ""
        except Exception:
            pass
    else:
        sub = host.replace("www.", "")
    card = {"metadataType": 0, "title": (title or "")[:120]}
    if sub:
        card["subtitle"] = sub[:120]
    if img:
        card["images"] = [{"url": img}]
    return card


def _kick_recording(page_url, quality=""):
    """The media playlist of the recording Kick keeps of a channel's running broadcast, or ''. The
    channel's current livestream names a video, and that video's source is the master playlist of
    a recording that grows for as long as the broadcast runs. The rendition is picked as the cast
    asked (a height, else the highest). Answers are kept for a minute per channel."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    if not m:
        return ""
    slug = m.group(1)
    hit = _KICK_REC.get(slug)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    rec = ""
    try:
        st, body = _cf_get(f"https://kick.com/api/v2/channels/{slug}")
        live_id = (json.loads(body).get("livestream") or {}).get("id") if st == 200 else None
        if st == 200:
            _KICK_LIVE[slug] = bool(live_id)
        uuid = ""
        if live_id:
            st, body = _cf_get(f"https://kick.com/api/v1/channels/{slug}")
            for ls in (json.loads(body).get("previous_livestreams") or []) if st == 200 else []:
                if ls.get("id") == live_id:
                    uuid = (ls.get("video") or {}).get("uuid") or ""
                    break
        if uuid:
            st, body = _cf_get(f"https://kick.com/api/v1/video/{uuid}")
            master = json.loads(body).get("source") if st == 200 else ""
            if master:
                st, text = _cf_get(master)
                variants = _parse_master_variants(master, text) if st == 200 else []
                if variants:
                    want = re.match(r"(\d+)", quality or "")
                    pick = next((v for v in variants if want and int(v.get("height") or 0) == int(want.group(1))), None)
                    pick = pick or variants[0]
                    rec = pick["url"]
                    _REC_INF[rec] = pick.get("inf", "")
                    log(f"recording: kick keeps one of this broadcast ({pick['quality']} of {len(variants)} offered)")
        if not rec:
            log("recording: kick keeps none of this broadcast" + ("" if live_id else " (not live)"))
    except Exception as e:
        log(f"recording: kick lookup failed: {type(e).__name__}: {str(e)[:60]}")
    _KICK_REC[slug] = (rec, time.time())
    return rec


def _window_playlist(text, base):
    """A growing recording's media playlist as an open live listing: the end marker and the playlist
    type go, so the player keeps refetching it and the edge keeps moving, and each segment is named
    by its own file under /r/ so the listing stays small over hours. Returns (listing, span in s)."""
    out, dur = [], 0.0
    for ln in text.splitlines():
        t = ln.strip()
        if not t:
            continue
        if t.startswith("#"):
            if t.startswith(("#EXT-X-ENDLIST", "#EXT-X-PLAYLIST-TYPE")):
                continue
            m = re.match(r"#EXTINF:([\d.]+)", t)
            if m:
                dur += float(m.group(1))
            out.append(t)
            continue
        if re.match(r"https?://", t):
            out.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(base, t), safe=""))
        else:
            out.append("/r/" + t)
    return "\n".join(out) + "\n", dur


def _hls_entries(text):
    """(start datetime or None, duration, uri, discontinuity) per segment of a media playlist, plus
    the media sequence of its first entry. Dates come from the PROGRAM-DATE-TIME tags, carried
    forward by the durations where a segment has none of its own; discontinuity is True for a
    segment a DISCONTINUITY tag precedes."""
    out, pdt, dur, seq, disc = [], None, None, 0, False
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(ln.split(":", 1)[1])
            except ValueError:
                pass
        elif ln == "#EXT-X-DISCONTINUITY":
            disc = True
        elif ln.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                pdt = datetime.datetime.fromisoformat(ln.split(":", 1)[1].strip().replace("Z", "+00:00"))
            except ValueError:
                pdt = None
        elif ln.startswith("#EXTINF:"):
            try:
                dur = float(ln[8:].split(",")[0])
            except ValueError:
                dur = None
        elif ln and not ln.startswith("#"):
            out.append((pdt, dur or 0.0, ln, disc))
            pdt = (pdt + datetime.timedelta(seconds=dur or 0.0)) if pdt else None
            disc = False
    return out, seq


def _stitch_base(rec_text, rec_base):
    """The recording as the opening stretch of a stitched window: its segments as /r/ names, the
    span they cover, and the instant the last of them ends, which is where the live tail begins."""
    entries, _ = _hls_entries(rec_text)
    lines, dur, end = [], 0.0, None
    for pdt, d, uri, disc in entries:
        if disc and lines:
            lines.append("#EXT-X-DISCONTINUITY")
        if pdt and (not lines or disc):
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
        lines.append(f"#EXTINF:{d:.3f},")
        lines.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(rec_base, uri), safe="")
                     if re.match(r"https?://", uri) else "/r/" + uri)
        dur += d
        if pdt:
            end = pdt + datetime.timedelta(seconds=d)
    return {"lines": lines, "dur": dur, "end": end, "n": len(entries)}


def _stitch_tail(live_text, live_base, base_end, tail, last_seq):
    """Append to the tail the live segments not listed before: those with a sequence past the last
    one listed, leaving out any that begins before the recording's edge, which the recording covers.
    A segment announced earlier (see _tail_announce) is replaced by its listed self. Returns the
    last sequence listed. tail maps sequence -> (url, duration, start datetime, discontinuity)."""
    entries, seq0 = _hls_entries(live_text)
    for i, (pdt, d, uri, disc) in enumerate(entries):
        seq = seq0 + i
        if seq <= last_seq:
            continue
        last_seq = seq
        if base_end and pdt and pdt < base_end - datetime.timedelta(seconds=0.5):
            continue                          # covered by the recording
        tail[seq] = (urllib.parse.urljoin(live_base, uri), d, pdt, disc)
    return last_seq


def _tail_announce(live_text, live_base, tail, last_seq):
    """Add to the tail the segment the source announces ahead of listing it: the first PREFETCH
    line names the one being produced, which goes under the sequence after the last listed, with
    that one's duration and the instant it ends at. Its listing then replaces both. Returns the
    sequence added, or -1 when nothing is announced or it is in already."""
    pf = re.findall(r"^#EXT-X-PREFETCH:(\S+)", live_text, re.M)
    if not pf or last_seq < 0 or last_seq not in tail or (last_seq + 1) in tail:
        return -1
    url, d, pdt, _ = tail[last_seq]
    tail[last_seq + 1] = (urllib.parse.urljoin(live_base, pf[0]), d,
                          (pdt + datetime.timedelta(seconds=d)) if pdt else None, False)
    return last_seq + 1


def _stitched_text(base, tail):
    """The whole window as one open live playlist: the recording's segments, a discontinuity,
    then the live tail by sequence number. Only ever grows at its end. The target duration is the
    tail's, since that is the cadence the player reads the listing at and the distance it keeps
    from the edge; the recording's longer segments sit behind the edge, where neither matters."""
    _td = max((e[1] for e in tail.values()), default=2.0)
    out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{max(1, int(_td + 0.5))}",
           "#EXT-X-MEDIA-SEQUENCE:0"]
    out += base["lines"]
    first = True
    for seq, (url, d, pdt, disc) in tail.items():
        if first or disc:
            out.append("#EXT-X-DISCONTINUITY")
            if pdt:
                out.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
            first = False
        out.append(f"#EXTINF:{d:.3f},")
        out.append(f"/t/{seq}")
    return "\n".join(out) + "\n"


# The window's live tail on disk, under the temp directory, for as long as the cast runs. state maps
# a sequence to "wait" (listed, nobody fetching it yet), "busy" (being fetched; size is how much of
# it is on disk so far), "done" or "fail"; tried is the url the last fetch of it used, tries how
# many fetches of it have failed. A fetch is given three attempts before the segment is let go.
_WIN = {"dir": "", "state": {}, "size": {}, "tried": {}, "tries": {}, "cv": threading.Condition(),
        "bytes": 0, "failed": 0, "stop": False, "ended_at": 0.0}


def _win_cache_dir():
    """This cast's tail cache, created on first use and dropped when the cast ends."""
    with _WIN["cv"]:
        if not _WIN["dir"]:
            d = os.path.join(tempfile.gettempdir(), f"streaming-lan-cast-win-{os.getpid()}")
            os.makedirs(d, exist_ok=True)
            atexit.register(_win_cache_clear)
            _WIN["dir"] = d
        return _WIN["dir"]


def _win_cache_clear():
    """Drop this cast's tail cache, and any left behind by a cast proxy that has exited."""
    _WIN["stop"] = True
    if _WIN["dir"]:
        shutil.rmtree(_WIN["dir"], ignore_errors=True)
        _WIN["dir"] = ""
    try:
        names = os.listdir(tempfile.gettempdir())
    except OSError:
        return
    for name in names:
        m = re.fullmatch(r"streaming-lan-cast-win-(\d+)", name)
        if m and int(m.group(1)) != os.getpid() and not _pid_is_proxy(int(m.group(1))):
            shutil.rmtree(os.path.join(tempfile.gettempdir(), name), ignore_errors=True)


def _recording_among(candidates, fetch_text, quality=""):
    """The recording of a broadcast among sniffed playlists, told apart by content: a media playlist
    that ends in #EXT-X-ENDLIST (the window of a live stream never carries one), or a master whose
    first variant does. What gets cast is a media playlist either way: it names its segments directly,
    while a master adds a level of indirection whose own url can be session-scoped and outlive its
    usefulness.

    Which media playlist, though, is a question the sniffed ones cannot answer. They are whichever
    renditions the page's own player reached for, and a player that adapts reaches for several, so
    taking the first that ends leaves the cast on whatever the page happened to be watching. A master
    names the ladder, so when one is among the candidates the rendition is picked from there: the
    requested height, or the highest offered. Only with no master to read does a sniffed media
    playlist stand on its own.

    fetch_text(url) returns the playlist text or None. Returns the chosen url, or ''."""
    media, master, master_text = "", "", ""
    for u in candidates:
        t = fetch_text(u)
        if not t or not t.lstrip().startswith("#EXTM3U"):
            continue
        if "#EXT-X-STREAM-INF" in t:
            if master:
                continue
            v = next((ln.strip() for ln in t.splitlines() if ln.strip() and not ln.startswith("#")), "")
            vt = fetch_text(urllib.parse.urljoin(u, v)) if v else None
            if vt and "#EXT-X-ENDLIST" in vt:
                master, master_text = u, t
        elif "#EXT-X-ENDLIST" in t and not media:
            media = u
    if master:
        variants = _parse_master_variants(master, master_text)
        if variants:
            want = re.match(r"(\d+)", quality or "")
            pick = None
            if want:
                pick = next((v for v in variants if int(v.get("height") or 0) == int(want.group(1))), None)
            pick = pick or variants[0]          # highest, which is what "best" and no pick both mean
            log(f"recording: {pick['quality']} of {len(variants)} offered"
                + (f" (asked for {quality})" if quality else ""))
            return pick["url"]
    return media or master


def _fetch_playlist(url, hdr_map, timeout=8):
    """GET an .m3u8 with the sniffed headers; return its body text, or None on any error (logging the
    HTTP status so a wrong guessed name (404) reads differently from a signature-locked one (403))."""
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except Exception as e:
        code = getattr(e, "code", None)
        log(f"variants: fetch {_redact_url(url)} -> {('HTTP ' + str(code)) if code else type(e).__name__}")
        return None


def _page_hls_ladder(page_url, hdr_map):
    """Some players inline the whole quality ladder in the watch-page HTML - a JSON list of {quality, url}
    HLS renditions - before the player fetches any single one, so the sniffer only ever sees the playing
    quality's playlist and the menu looks empty/thin. Fetch the page with the page's own headers and read
    those already-signed per-quality master URLs so the menu is complete. Returns {height:int -> url},
    header-authenticated and bounded; empty on any failure (never raises)."""
    if not (page_url or "").startswith(("http://", "https://")):
        return {}
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(page_url, headers=h), timeout=6) as r:
            html = r.read(2_000_000).decode("utf-8", "replace")
    except Exception:
        return {}
    if ".m3u8" not in html:
        return {}
    ladder = {}
    for o in re.findall(r'\{(?:[^{}]|"[^"]*")*\}', html):        # each flat JSON object in the page
        if ".m3u8" not in o:
            continue
        qm = re.search(r'"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?', o)
        um = re.search(r'"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"', o)
        if not (qm and um):
            continue
        hgt = int(qm.group(1))
        if not (100 <= hgt <= 4320):
            continue
        try:
            u = json.loads('"' + um.group(1) + '"')             # unescape the JS string (\/ etc.) safely
        except Exception:
            u = um.group(1).replace("\\/", "/")
        ladder[hgt] = u
    return ladder


def _codec_family(codecs):
    """Coarse video-codec family from an HLS/DASH CODECS string, for compatibility decisions
    ('' if none/audio-only)."""
    c = (codecs or "").lower()
    if "avc1" in c or "avc3" in c or "h264" in c:
        return "h264"
    if "hvc1" in c or "hev1" in c or "hevc" in c or "h265" in c:
        return "hevc"
    if "vp09" in c or "vp9" in c:
        return "vp9"
    if "av01" in c:
        return "av1"
    if "vp08" in c or "vp8" in c:
        return "vp8"
    return "other" if any(t and not t.startswith("mp4a") and not t.startswith("ec-3") and not t.startswith("ac-3")
                          for t in c.split(",")) else ""


# H.264 first: the one video codec every Cast receiver decodes. When a master offers a resolution in
# several codecs, the most broadly castable is picked so the default plays anywhere; a receiver that
# reports wider support (see stream capabilities) can override this later.
_VCODEC_ORDER = {"h264": 4, "av1": 3, "hevc": 2, "vp9": 1, "vp8": 1}

# Max frame height a TV's H.264 decoder handles. ~1088 (1920x1088) is the near-universal cap regardless of
# panel size - 4K/8K TVs still decode H.264 only to ~1080p (they use HEVC/AV1 above that). A taller H.264
# rendition (a portrait / very-tall video) is auto-dropped to the tallest that fits. Overridable for the
# rare TV whose H.264 decoder genuinely does 4K (SLC_H264_MAXH=2160).
try:
    _H264_MAXH = int(os.environ.get("SLC_H264_MAXH", "1088") or 1088)
except ValueError:
    _H264_MAXH = 1088


def _parse_master_variants(url, text):
    """Video variants ([{quality, url, height, bw, codecs, vcodec}] highest-first, one per resolution) of
    an HLS master playlist body. [] if it carries no #EXT-X-STREAM-INF with a RESOLUTION (i.e. it is a
    media playlist, not a master). When a resolution is offered in several codecs the most broadly
    castable (H.264) is kept. Variant URIs are resolved against url."""
    lines = text.splitlines()
    out = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        mres = re.search(r"RESOLUTION=\d+x(\d+)", ln)
        if not mres:
            continue                                     # audio-only / no resolution -> not a pickable quality
        mfps = re.search(r"FRAME-RATE=([\d.]+)", ln)
        mbw = re.search(r"BANDWIDTH=(\d+)", ln)
        mcod = re.search(r'CODECS="([^"]+)"', ln)
        uri = next((s.strip() for s in lines[i + 1:] if s.strip() and not s.strip().startswith("#")), "")
        if not uri:
            continue
        height = int(mres.group(1)); fps = int(round(float(mfps.group(1)))) if mfps else 0
        codecs = mcod.group(1) if mcod else ""
        out.append({"quality": f"{height}p" + (str(fps) if fps > 30 else ""),
                    "url": urllib.parse.urljoin(url, uri), "height": height,
                    "bw": int(mbw.group(1)) if mbw else 0,
                    "codecs": codecs, "vcodec": _codec_family(codecs), "inf": ln.strip()})
    best = {}
    for v in out:
        cur = best.get(v["quality"])
        key = (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"])
        if cur is None or key > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
            best[v["quality"]] = v
    return sorted(best.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)


_MASTER_NAMES = ("index.m3u8", "master.m3u8", "playlist.m3u8")


def _master_url_candidates(url):
    """Sibling- and parent-directory master-playlist URLs to try when a sniffed HLS URL is a media
    (variant) playlist. A player fetches the master once then rides a variant, so the sniffer usually
    captures the variant while the master sits beside it or one directory up (some hosts give each
    rendition its own subdirectory under a shared master). Renditions are commonly named by suffixing the
    master stem with '-'-joined tags (e.g. index-f3-v1-a1, hls-1080p-<hash>), so progressively dropping
    trailing '-' groups recovers stem candidates; the conventional index/master/playlist names are also
    tried, in the same directory first and then the parent. The query string is preserved (hosts sign the
    whole URL), the sniffed URL itself is excluded, and the list is bounded. Highest-priority first."""
    sp = urllib.parse.urlsplit(url)
    # Keep the auth token the host signs into the query, but drop the low-latency blocking-reload params
    # (_HLS_msn/_HLS_part/_HLS_skip): a master playlist has no parts, so a chunklist's _HLS_ query makes
    # the host reject the derived master URL.
    cq = "&".join(kv for kv in sp.query.split("&") if kv and not kv.split("=", 1)[0].lower().startswith("_hls_"))
    base, _, fname = sp.path.rpartition("/")
    stem = fname[:-5] if fname.endswith(".m3u8") else fname
    parts = stem.split("-")
    stems = [f"{'-'.join(parts[:i])}.m3u8" for i in range(1, len(parts))][:3]   # drop trailing '-' groups
    mc = re.match(r"chunklist_.*_([a-z]+)$", stem)   # chunklist_N_video_<n>_llhls -> llhls.m3u8 (LL master)
    if mc:
        stems.insert(0, mc.group(1) + ".m3u8")
    dirs = [(base, stems + list(_MASTER_NAMES))]
    parent = base.rpartition("/")[0]
    if parent and parent != base:
        # a rendition can live in its own subdirectory: try the shared master by the conventional names
        # and by the sniffed file's own name one level up (some packagers reuse the manifest filename).
        dirs.append((parent, [fname] + [n for n in _MASTER_NAMES if n != fname]))
    out, seen = [], set()
    for d, names in dirs:
        for nm in names:
            p = f"{d}/{nm}"
            if p == sp.path or p in seen:                # skip the sniffed URL itself / duplicates
                continue
            seen.add(p)
            out.append(urllib.parse.urlunsplit((sp.scheme, sp.netloc, p, cq, "")))
    return out[:8]


def _playlist_shape(text):
    """A short, secret-free descriptor of a playlist that didn't parse as a master, for diagnosing a new
    host from the log. Only #EXT-X-STREAM-INF attribute lines are surfaced; segment/variant URI lines
    (which carry signed query strings) are never logged."""
    if not text:
        return ""
    if "#EXTM3U" not in text[:64]:
        return " [not m3u8]"
    infs = [ln.strip()[18:][:80] for ln in text.splitlines() if ln.startswith("#EXT-X-STREAM-INF")]
    if infs:
        return f" [STREAM-INF x{len(infs)}: {' | '.join(infs[:3])}]"
    if "#EXTINF" in text:
        return " [media playlist]"
    return " [no STREAM-INF]"


def _headers_list_to_map(headers):
    """['Referer=...', 'Cookie=...'] (the replay list) -> {'Referer': '...', ...} for a fetch. The first
    '=' splits, so a value that itself contains '=' (a signed URL) is preserved."""
    out = {}
    for h in (headers or []):
        name, sep, value = h.partition("=")
        if sep and name:
            out[name] = value
    return out


def _resolve_sniffed_master(urls, hdr_map):
    """From the HLS URLs a tab sniffed (newest-first), return (master_url, variants): the URL that is (or
    leads to) the multi-quality master and its video variants, highest-first. A player fetches the master
    once then rides a variant, and separate audio/video tracks or low-latency live playback only work when
    the *master* is cast (so the receiver pairs the tracks and adapts) - yet the sniffer usually reports a
    variant. So this tries each sniffed URL as a master, then falls back to guessing sibling/parent master
    URLs from the newest one (see _master_url_candidates), keeping the richest. Returns (newest_url, []) if
    nothing lists variants. Fetches are time-bounded so an unresponsive host can't stall the caller. Uses
    the sniffed Referer/Origin the host requires. Returns (master_url, variants, playlist_text): the body
    is the master's (or the newest sniffed body when no master was found) so a caller can classify it
    without re-fetching."""
    urls = [u for u in (urls or []) if u and u.startswith(("http://", "https://"))]
    if not urls:
        return "", [], None
    seen, best_url, best, best_text, first_text = set(), urls[0], [], None, None
    merged = {}                                          # quality -> variant, unioned across every master
    deadline = time.monotonic() + 7
    # A live stream sniffs a dozen media chunklists but usually no master. A chunklist/segment is very
    # unlikely to BE a master, so probing them first only burns the time budget before the derived
    # sibling/parent guesses (where a live master like llhls.m3u8 actually is) are reached. Probe the
    # plausible masters (non-chunklist sniffed URLs) and the derived guesses first, but DEFER the
    # chunklist-named URLs to the end rather than dropping them, so an unconventionally chunklist-named
    # master is still tried within the deadline when nothing better was found.
    def _worth_probing(u):
        f = u.split("?")[0].rsplit("/", 1)[-1].lower()
        return not (f.startswith("chunklist") or f.endswith((".ts", ".m4s", ".aac", ".mp4")))
    likely = [u for u in urls if _worth_probing(u)]
    deferred = [u for u in urls if not _worth_probing(u)]

    def _probe(seq):
        nonlocal best_url, best, best_text, first_text
        for u in seq:
            if time.monotonic() >= deadline:
                return True                              # out of the time budget -> stop
            if u in seen:
                continue
            seen.add(u)
            text = _fetch_playlist(u, hdr_map, timeout=3)
            if u == urls[0]:
                first_text = text
            if text is None:
                continue
            vs = _parse_master_variants(u, text)
            for v in vs:                                 # some hosts split qualities across per-quality masters
                cur = merged.get(v["quality"])
                if cur is None or (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"]) > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
                    merged[v["quality"]] = v
            if len(vs) > len(best):
                best_url, best, best_text = u, vs, text   # the single richest master = the adaptive cast source
            if len(best) >= 2:                            # one master already lists the full ladder; stop probing
                return True
        return False

    # Probe the sniffed URLs first. Only derive+probe sibling/parent master candidates when NONE of the
    # sniffed URLs is itself a master: guessing master URLs the host doesn't serve is a slow 404 walk that
    # burns the time budget (and delays the cast) once we already hold the master. A live stream that
    # sniffed only chunklists finds no master here, so it still falls through to the guesses + deferred.
    done = _probe(likely)
    if not done and not best:
        _probe(_master_url_candidates(urls[0]) + deferred)
    variants = sorted(merged.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)
    if variants:
        log(f"master: {best_url.split('?')[0][-52:]} -> {len(variants)} ({', '.join(v['quality'] for v in variants)})")
    else:
        log(f"master: none for {urls[0].split('?')[0][-52:]}{_playlist_shape(first_text)}")
    return best_url, variants, (best_text if best else first_text)


def _hls_variants(url, hdr_map):
    """Video variants (highest-first, one per resolution) of the master behind one sniffed URL, or [].
    Convenience wrapper over _resolve_sniffed_master for callers that hold a single URL."""
    return _resolve_sniffed_master([url], hdr_map)[1]


def _prefer_h264_codec(url):
    """Request H.264 in place of AV1 when a URL pins the video codec through a query param (e.g. a
    ...codec...=av1 selector). Cast targets decode H.264 universally but AV1 only spottily, so normalise
    to the broadly-decodable baseline rather than cast a codec the TV can't decode."""
    return re.sub(r'([?&][^=&]*codec[^=&]*=)av1(?=&|$)', r'\g<1>h264', url, flags=re.IGNORECASE)


def _media_signature(buf):
    """Locate a media container inside buf (which may carry a wrapper header). Returns (kind, offset):
    'ts'/'fmp4' and the byte offset where it begins (0 = plain media, >0 = wrapped), or ('', -1) if
    none is found (a genuine image)."""
    if not buf:
        return "", -1
    n = len(buf)

    def _kind_at(o):                                    # what media, if any, begins exactly at o
        if o + 8 <= n and buf[o + 4:o + 8] in (b"ftyp", b"styp", b"moof", b"sidx"):
            return "fmp4"
        if 0 <= o < n and buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts"
        return ""

    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        # a leading PNG: walk its chunks to IEND for the exact end. A byte scan can match a false sync
        # inside a larger PNG's data and cut the media at the wrong offset; the media begins right after
        # the PNG, so take that offset when a container actually starts there.
        i = 8
        while i + 12 <= n:
            ln = int.from_bytes(buf[i:i + 4], "big")
            typ = buf[i + 4:i + 8]
            i += 12 + ln
            if typ == b"IEND":
                k = _kind_at(i)
                if k:
                    return k, i
                break
            if i > n:
                break
    for tag in (b"ftyp", b"styp", b"moof", b"sidx"):    # an ISO-BMFF box: 4-byte size then the type
        i = buf.find(tag, 4)
        while i >= 4:
            sz = int.from_bytes(buf[i - 4:i], "big")
            if 8 <= sz <= 50_000_000:
                return "fmp4", i - 4
            i = buf.find(tag, i + 1)
    for o in range(min(n, 4096)):                       # MPEG-TS: 0x47 at 3 consecutive 188B boundaries
        if buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts", o
    return "", -1


def _classify_stream(urls, hdr_map, probe_media=True):
    """Understand a sniffed HLS stream from its content, not its URL shape. Picks the media playlist to cast
    (resolving a master to its variants first) and describes the structure the cast path and the user need.
    Returns:
      {source, role: 'master'|'media', variants, video_codec, container: 'ts'|'fmp4'|'?',
       live: bool, low_latency: bool, separate_av: bool, encryption: ''|'aes-128'|'drm',
       castable: bool, reason: ''|'drm'}
    Reads at most one extra media playlist (for container/liveness/encryption). Header-authenticated,
    bounded. This is the general model every delivery type is reduced to."""
    urls = [_prefer_h264_codec(u) for u in urls]   # cast the broadly-decodable H.264 rendition, not AV1
    master_url, variants, master_text = _resolve_sniffed_master(urls, hdr_map)
    # With a real master use it; with no master cast a bare media playlist - but prefer a video/muxed one
    # over a separate audio-only rendition (a live stream splits video and audio into their own chunklists,
    # and the newest sniffed one is often the audio track, which alone plays as sound with no picture).
    # (_resolve_sniffed_master returns urls[0] as master_url even when it found no master, so key on variants.)
    if variants:
        src = master_url
    elif urls:
        src = next((u for u in urls
                    if "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), urls[0])
    else:
        src = ""
    model = {"source": src, "role": "master" if variants else "media", "variants": variants,
             "video_codec": variants[0]["vcodec"] if variants else "", "container": "?",
             "live": True, "low_latency": False, "separate_av": False, "encryption": "",
             "castable": bool(src), "reason": ""}
    # A resolved master tells us the delivery shape: whether audio is a separate rendition and whether it
    # is low-latency.
    if master_text and variants:
        model["separate_av"] = "#EXT-X-MEDIA:TYPE=AUDIO" in master_text
        if "#EXT-X-PART" in master_text or "PRELOAD-HINT" in master_text:
            model["low_latency"] = True
    # The player rides a specific media chunklist - the freshest sniffed non-audio one, distinct from the
    # master. Probe (and cast) that rather than a master variant: a variant URL parsed from the master can
    # lack params the host requires on the real chunklist, making it read as VOD/unavailable when it's live.
    fresh = ""
    if variants:
        fresh = next((u for u in urls
                      if u != master_url
                      and u.split("?")[0].endswith(".m3u8")
                      and "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), "")
    # read one media playlist: the sniffed chunklist the player rides (or the top master variant, or the
    # source itself when it's already media). Reuse a carried-over body only when it's the media we need;
    # otherwise fetch it (the sniffed-master resolver skips chunklists, so a bare-media source's body isn't
    # carried through - without this the container and low-latency flags stay unknown and a live LL stream
    # is cast without live-edge handling). Drop stale blocking-reload params so the probe fetch can't block.
    if probe_media:
        probe = fresh or (variants[0]["url"] if variants else src)
        probe = re.sub(r"&_HLS_[^&]*", "", probe) if probe else probe
        mt = master_text if (master_text and not variants) else (_fetch_playlist(probe, hdr_map, timeout=3) if probe else None)
        if mt is None:
            # the probe couldn't read the media playlist (a signed chunklist can refuse a second fetch);
            # fall back to VOD rather than the initial live guess, since casting a VOD as live drops the
            # seek bar entirely, the worse outcome
            model["live"] = False
    else:
        # Don't fetch the media just to classify it: its signed URL can be single-use (some hosts' per-quality
        # variant playlist 410s on the 2nd fetch), and the proxy fetches it exactly once when it serves - so a
        # classify probe here would burn the token and leave the proxy with a 410. This path is only for a
        # quality picked from a video page's ladder, so it is VOD.
        mt = master_text if (master_text and not variants) else None
        model["live"] = False
    if mt:
        model["container"] = "fmp4" if ("#EXT-X-MAP" in mt or ".m4s" in mt) else ("ts" if ".ts" in mt else "?")
        model["live"] = not ("#EXT-X-ENDLIST" in mt or "PLAYLIST-TYPE:VOD" in mt)
        if "#EXT-X-PART" in mt or "PRELOAD-HINT" in mt:
            model["low_latency"] = True
        km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", mt)
        if km:
            meth = km.group(1).upper()
            model["encryption"] = "drm" if meth.startswith("SAMPLE-AES") else meth.lower()
        # Image-named segments (.image/.png/.jpg...): most hosts still serve REAL media bytes under those
        # names (naming is free; the player never looks at it), while a few embed the video inside actual
        # pictures, which the receiver can't decode. Judge by the BYTES, not the name: fetch the head of
        # the first segment and locate a media container in it. media_at gives the byte offset (0 = plain
        # media; >0 = media wrapped behind a header the proxy strips); -1 = no media found = truly a
        # picture, reject.
        _segs = [ln.strip() for ln in mt.splitlines() if ln.strip() and not ln.startswith("#")]
        _names = [s.split("?")[0].lower() for s in _segs]
        if _names and sum(s.endswith((".image", ".png", ".jpg", ".jpeg", ".webp", ".gif")) for s in _names[:5]) >= min(2, len(_names)):
            _plu = probe if probe_media else src
            _su = urllib.parse.urljoin(_plu or src, _segs[0]) if _segs else ""
            _head = b""
            try:
                _h = dict(hdr_map or {})
                _h["Range"] = "bytes=0-65535"
                with urllib.request.urlopen(urllib.request.Request(_su, headers=_h), timeout=6) as _r:
                    _head = _r.read(65536)
            except Exception as _e:
                log(f"stream: image-named segment fetch failed ({type(_e).__name__}); rejecting")
            _kind, _at = _media_signature(_head)
            log(f"stream: image-named segment {_su.split('?')[0].rsplit('/', 1)[-1][:40]} "
                f"{len(_head)}B head={_head[:16].hex()} -> {_kind or 'no-media'}@{_at}")
            if _at >= 0:
                # real media under an image name (offset 0), or behind a small image header the proxy
                # strips before serving (offset >0, e.g. a 1x1 PNG prepended so an image CDN accepts it)
                model["container"] = _kind
            else:
                model["castable"], model["reason"] = False, "obfuscated"   # no media at all = a real picture
    # For a live master stream, cast the fresh sniffed chunklist probed above rather than a master variant,
    # which can resolve to a stale or wrong sub-stream (rolled off, or a codec the receiver can't play).
    # fresh is only set when a master resolved, so the override applies to master streams only.
    if model["live"] and fresh:
        model["source"] = fresh
    if model["encryption"] == "drm":
        model["castable"], model["reason"] = False, "drm"
    log(f"stream: {model['role']} {model['container']} {'live' if model['live'] else 'vod'}"
        f"{' LL' if model['low_latency'] else ''}{' split-av' if model['separate_av'] else ''}"
        f" vcodec={model['video_codec'] or '?'}{(' enc=' + model['encryption']) if model['encryption'] else ''}"
        f" src={model['source'].split('?')[0].rsplit('/', 1)[-1][:44]}"
        f" -> {'cast' if model['castable'] else 'reject:' + model['reason']}")
    return model


def _classify_source(url, hdr_map):
    """Probe the cast source once. Returns (kind, is_vod, container, low_latency): kind 'file' for a direct
    media file (served with byte-range seeking), 'hls' for a playlist (reverse-proxied), or 'dash' for a
    DASH manifest (served rewritten at /live.mpd; the receiver fetches the media from the origin);
    container is the extension to expose ('mp4'/'webm'/'mpd'); low_latency marks an LL-HLS media playlist.
    A direct file is always seekable; an HLS with #EXT-X-ENDLIST or a static DASH is too. Falls back to
    ('hls', False, 'mp4', False) on any error, i.e. the current live behavior."""
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        h["Range"] = "bytes=0-8191"
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=6) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            head = r.read(8192)
    except Exception:
        return ("hls", False, "mp4", False)
    u = url.split("?")[0].lower()
    if "mpegurl" in ct or u.endswith(".m3u8") or head[:7] == b"#EXTM3U":
        # a low-latency media playlist (blocking reload / partial segments) has a short live window, so
        # the cast must ride near the edge with a shallow buffer or Shaka can't find enough to start.
        ll = b"CAN-BLOCK-RELOAD" in head or b"#EXT-X-PART" in head or b"PRELOAD-HINT" in head
        return ("hls", _hls_is_vod(url, hdr_map), "mp4", ll)
    # A DASH manifest travels under its own type, a bare .mpd path, or just as XML whose root is <MPD>
    # (hosts serve it as text/xml or octet-stream too). type="dynamic" marks a live presentation; a
    # static one (the default) is a seekable VOD.
    if "dash+xml" in ct or u.endswith(".mpd") or (head.lstrip()[:1] == b"<" and b"<MPD" in head):
        return ("dash", b'type="dynamic"' not in head, "mpd", False)
    if ct.startswith(("video/", "audio/")) or u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
        return ("file", True, "webm" if ("webm" in ct or u.endswith(".webm")) else "mp4", False)
    return ("hls", False, "mp4", False)


def _ytdlp_cmd():
    """argv prefix to run yt-dlp (SLC_YTDLP override, else the copy shipped beside the helper/exe,
    else one on PATH), or None if it isn't installed. Used only for YouTube VODs, where streamlink
    caps at 360p. The shipped copy comes first because YouTube refuses the urls an out-of-date
    yt-dlp resolves, and that copy is the one the installer and _refresh_ytdlp keep current."""
    cand = os.environ.get("SLC_YTDLP")
    if not cand:
        for d in (os.path.dirname(sys.executable or ""), os.path.dirname(os.path.abspath(__file__))):
            for name in ("yt-dlp", "yt-dlp.exe"):   # .exe covers the bundled Windows binary
                p = os.path.join(d, name)
                if d and os.path.exists(p):
                    cand = p
                    break
            if cand:
                break
    cand = cand or shutil.which("yt-dlp")
    return [cand] if cand else None


def _ffmpeg_bin():
    """Path to ffmpeg (SLC_FFMPEG override, else the binary shipped next to the helper/exe, else one
    on PATH, else /usr/bin/ffmpeg), or None. The shipped binary comes first for the same reason
    yt-dlp's does: it is the one this release was built and tested against."""
    cand = os.environ.get("SLC_FFMPEG")
    if not cand:
        for d in (os.path.dirname(sys.executable or ""), os.path.dirname(os.path.abspath(__file__))):
            for name in ("ffmpeg", "ffmpeg.exe"):   # .exe covers the bundled Windows binary
                p = os.path.join(d, name)
                if d and os.path.exists(p):
                    cand = p
                    break
            if cand:
                break
    cand = cand or shutil.which("ffmpeg")
    if not cand and os.path.exists("/usr/bin/ffmpeg"):
        cand = "/usr/bin/ffmpeg"
    return cand or None


def _resolve_youtube(page_url, max_h=2160, itag=None, codecs="avc"):
    """yt-dlp resolve for a YouTube URL. Returns {'kind':'vod', 'video':url, 'audio':url, 'ua':ua,
    'height':h, ...} for a recorded video (streamlink only exposes 360p for those; yt-dlp reaches the
    DASH ladder), {'kind':'live'} for a live stream (kept on streamlink, which gives its 1080p HLS), or
    None when yt-dlp is unavailable / extraction fails. With itag, that exact video format is used (the
    quality menu picks one); otherwise the best direct-URL (non-SABR) format up to max_h is chosen.
    codecs="avc" restricts the pick to H.264 (what the remux muxes into MPEG-TS); codecs="any" ranks
    every codec (av1 > h264 > vp9) for a path that plays the DASH file as-is."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception as e:
        log(f"cast: yt-dlp resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return None
    if info.get("is_live"):
        return {"kind": "live"}
    fmts = info.get("formats") or []
    def _direct(f):
        return f.get("url") and f.get("protocol") == "https"
    auds = [f for f in fmts if _direct(f) and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")]
    if not auds:
        return None
    def _vok(f):
        # codecs="avc": H.264 only (what remuxes into MPEG-TS and decodes on every Cast target).
        # codecs="any": the mp4-contained codecs (AV1/H.264) the as-is DASH path can index and play;
        # VP9 rides WebM, whose index this path doesn't parse.
        vc = f.get("vcodec") or ""
        return vc.startswith("avc") if codecs == "avc" else vc.startswith(("av01", "avc"))
    if itag:
        vids = [f for f in fmts if str(f.get("format_id")) == str(itag) and _direct(f)
                and _vok(f) and f.get("acodec") in (None, "none")]
        if not vids:
            return None
        v = vids[0]
    else:
        vids = [f for f in fmts if _direct(f) and _vok(f)
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if not vids:
            return None
        def _vrank(f):
            vc = f.get("vcodec") or ""
            codec_pref = 2 if vc.startswith("av01") else (1 if vc.startswith("avc") else 0)   # av1 > h264 > vp9
            sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0   # prefer SDR (lighter to render than HDR)
            return (f.get("height") or 0, f.get("fps") or 0, sdr, codec_pref, f.get("tbr") or 0)
        v = max(vids, key=_vrank)
    v_avc = None
    if codecs == "any":
        # the as-is DASH path needs mp4 audio too (opus rides WebM); the remux re-encodes to AAC anyway
        auds = [f for f in auds if (f.get("acodec") or "").startswith("mp4a")] or auds
        # companion H.264 rendition for the manifest: the player keeps a variant every TV decodes and
        # picks the best its hardware can actually play (an AV1 profile a decoder rejects would
        # otherwise leave no playable variant at all)
        avcs = [f for f in fmts if _direct(f) and (f.get("vcodec") or "").startswith("avc")
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if avcs and not (v.get("vcodec") or "").startswith("avc"):
            def _arank(f):
                sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0
                return (f.get("height") or 0, f.get("fps") or 0, sdr, f.get("tbr") or 0)
            v_avc = max(avcs, key=_arank)
    # Prefer the original soundtrack. A video with dubbed tracks lists all of them; yt-dlp gives the
    # original the highest language_preference and puts "original" in its format_note, so dubs rank lower.
    def _audio_rank(f):
        note = (f.get("format_note") or "").lower()
        return (f.get("language_preference") or 0, 1 if "original" in note else 0, f.get("tbr") or 0)
    a = max(auds, key=_audio_rank)
    ua = (v.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    return {"kind": "vod", "video": v["url"], "audio": a["url"], "ua": ua, "height": v.get("height"),
            # the picked format dicts and runtime feed the on-demand DASH manifest
            "v": v, "a": a, "v_avc": v_avc, "duration": info.get("duration"),
            # exact format pair for the parallel yt-dlp download of the complete file (chunked, so it
            # runs at line rate where a plain streamed fetch of the same URL is throttled to about
            # playback speed). The file keeps the same H.264 pick as the stream: TV receivers decode
            # H.264 universally, while an AV1 or VP9 file can render black or crash the receiver app.
            "fmt": (f"{v.get('format_id')}+{a.get('format_id')}"
                    if v.get("format_id") and a.get("format_id") else "")}


def _youtube_format_urls(page_url, format_ids):
    """Newly issued source URLs for the given yt-dlp format ids of a YouTube video ({id: url}; ids
    it no longer lists are left out). Empty when yt-dlp is unavailable or the extraction fails."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return {}
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        fmts = json.loads(out.stdout or "").get("formats") or []
    except Exception as e:
        log(f"cast: yt-dlp re-resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return {}
    want = {str(i) for i in format_ids}
    return {str(f["format_id"]): f["url"] for f in fmts
            if str(f.get("format_id")) in want and f.get("url") and f.get("protocol") == "https"}


def _dash_url_refresher(page_url, format_ids, upstreams, min_gap=10.0):
    """refresh(path, stale_url) for _make_dash_server over a YouTube video: re-resolves the formats
    behind upstreams (path -> source URL; format_ids: path -> yt-dlp format id) and swaps in the new
    URL of each file whose byte length is unchanged (the manifest's byte ranges hold only for the
    same file). Fetches refused together share one re-resolve, and a new one runs at most every
    min_gap seconds. Returns the URL to retry on, or None when there is none."""
    lock = threading.Lock()
    last = [0.0]
    def _clen(u):
        return urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("clen", [""])[0]
    def refresh(path, stale):
        with lock:
            cur = upstreams.get(path)
            if cur and cur != stale:
                return cur                     # another refused fetch already brought a new one
            if time.monotonic() - last[0] < min_gap:
                return None
            last[0] = time.monotonic()
            got = _youtube_format_urls(page_url, format_ids.values())
            renewed = 0
            for p, fid in format_ids.items():
                new = got.get(str(fid))
                if new and _clen(new) == _clen(upstreams.get(p, "")):
                    upstreams[p] = new
                    renewed += 1
            log(f"cast: re-resolved the youtube urls ({renewed}/{len(format_ids)} renewed)")
            new = upstreams.get(path)
            return new if new != stale else None
    return refresh


def _probe_dash_ranges(url, ua):
    """Locate the header and index of a DASH mp4 by fetching its first bytes and walking the box
    tree. Returns (init_end, index_start, index_end) byte offsets (init = ftyp+moov, index = sidx),
    or None when the layout isn't the expected fragmented mp4."""
    req = urllib.request.Request(url, headers={"Range": "bytes=0-262143", "User-Agent": ua})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            head = r.read()
    except Exception as e:
        log(f"cast: DASH probe fetch failed: {type(e).__name__}: {str(e)[:60]}")
        return None
    off, moov_end, sidx = 0, 0, None
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):          # 64-bit box length
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if size <= 0:
            break
        if typ == b"moov":
            moov_end = off + size
        elif typ == b"sidx":
            sidx = (off, off + size - 1)
            break
        off += size
    if moov_end and sidx:
        return (moov_end - 1, sidx[0], sidx[1])
    log(f"cast: DASH probe found no mp4 index (moov={bool(moov_end)}, first bytes {head[4:8]!r})")
    return None


def _build_mpd(duration, vlist, a):
    """On-demand DASH manifest over the proxied DASH files (video<i>.mp4 / audio.mp4 next to it).
    It declares the full runtime up front and carries the header/index byte ranges, so the player
    shows the complete timeline immediately and fetches any fragment with one range request. One
    video AdaptationSet per rendition: the player keeps only the variants this device can decode,
    so an AV1 profile a TV rejects just drops to the H.264 companion instead of failing the load."""
    ar = a["_ranges"]
    ab = int((a.get("tbr") or 128) * 1000)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
           'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" '
           f'mediaPresentationDuration="PT{float(duration):.3f}S" minBufferTime="PT2S">',
           '  <Period>']
    for i, v in enumerate(vlist):
        vr = v["_ranges"]
        vb = int((v.get("tbr") or 5000) * 1000)
        out += ['    <AdaptationSet contentType="video" mimeType="video/mp4">',
                f'      <Representation id="v{i}" bandwidth="{vb}" codecs="{v.get("vcodec")}" '
                f'width="{int(v.get("width") or 0)}" height="{int(v.get("height") or 0)}" '
                f'frameRate="{int(v.get("fps") or 30)}">',
                f'        <BaseURL>video{i}.mp4</BaseURL>',
                f'        <SegmentBase indexRange="{vr[1]}-{vr[2]}"><Initialization range="0-{vr[0]}"/></SegmentBase>',
                '      </Representation>',
                '    </AdaptationSet>']
    out += ['    <AdaptationSet contentType="audio" mimeType="audio/mp4">',
            f'      <Representation id="a" bandwidth="{ab}" codecs="{a.get("acodec")}" '
            f'audioSamplingRate="{int(a.get("asr") or 44100)}">',
            '        <BaseURL>audio.mp4</BaseURL>',
            f'        <SegmentBase indexRange="{ar[1]}-{ar[2]}"><Initialization range="0-{ar[0]}"/></SegmentBase>',
            '      </Representation>',
            '    </AdaptationSet>',
            '  </Period>',
            '</MPD>', '']
    return "\n".join(out)


def _make_dash_server(mpd_text, upstreams, ua, tv="", refresh=None):
    """DASH endpoint for the receiver: serves manifest.mpd and forwards ranged fetches of the DASH
    files (upstreams: local path -> source URL) to the source CDN, so fragments stream on demand (a
    seek anywhere lands with one range request; nothing is fetched ahead). Reachable only by the
    cast target + loopback. Range is not a CORS-safelisted request header, so OPTIONS preflights
    are answered too. When the source refuses a URL (403/410), refresh(path, url) gets a new URL for
    the same file and the fetch is retried once on it. The receiver then sees one slow fragment
    instead of an error that stops playback."""
    class _DashHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a):
            pass
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges")
            self.send_header("Cache-Control", "no-store")
        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            path = self.path.split("?")[0]
            if path == "/manifest.mpd":
                body = mpd_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/dash+xml")
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            up = upstreams.get(path)
            if not up:
                self.send_error(404)
                return
            hdrs = {"User-Agent": ua}
            if self.headers.get("Range"):
                hdrs["Range"] = self.headers["Range"]
            def _refuse(code):
                # The receiver reads this cross-origin, so an error carrying no CORS headers reaches it
                # as an opaque transport failure instead of the status the source actually sent.
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                except Exception:
                    pass
            try:
                try:
                    r = urllib.request.urlopen(urllib.request.Request(up, headers=hdrs), timeout=20)
                except urllib.error.HTTPError as e:
                    fresh = refresh(path, up) if refresh and e.code in (403, 410) else None
                    if not fresh:
                        raise
                    log(f"cast: DASH {path} refused by the source: {e.code}; retrying on a new url")
                    r = urllib.request.urlopen(urllib.request.Request(fresh, headers=hdrs), timeout=20)
            except urllib.error.HTTPError as e:
                log(f"cast: DASH {path} refused by the source: {e.code}")
                _refuse(e.code)
                return
            except OSError as e:
                log(f"cast: DASH {path} unreachable: {type(e).__name__}: {str(e)[:60]}")
                _refuse(502)
                return
            try:
                with r:
                    self.send_response(r.status)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        if r.headers.get(h):
                            self.send_header(h, r.headers[h])
                    self._cors()
                    self.end_headers()
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass                   # the receiver dropped the request, which a seek does routinely
            except OSError as e:
                log(f"cast: DASH {path} broke mid-body: {type(e).__name__}: {str(e)[:60]}")
    return _DashHandler


def _start_youtube_remux(yt, tmpdir):
    """Remux the YouTube H.264 video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio -> AAC for broad HLS compatibility. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = yt["ua"]
    # -hls_playlist_type event (not vod): ffmpeg rewrites index.m3u8 after every segment, so playback
    # can start while the remux is still running. vod only writes the playlist at the very end, which
    # would stall the cast. All segments are kept (no sliding window), so seeking works; ffmpeg adds
    # #EXT-X-ENDLIST when it finishes, turning it into a fully seekable VOD.
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-user_agent", ua, "-i", yt["video"],
           "-user_agent", ua, "-i", yt["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    # ffmpeg gets a real log-file handle, not subprocess.DEVNULL: under the no-console frozen helper
    # (CREATE_NO_WINDOW) a DEVNULL stdout/stderr leaves ffmpeg producing no segments. The log in tmpdir
    # also captures a remux failure (cleaned up with the dir).
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()   # the child keeps its own dup
    return proc


def _mp4_moov_at_end(url, hdr_map):
    """True if a progressive MP4 keeps its moov after mdat (not fast-start): a Cast receiver never
    reaches the index and sits in 'loading', so the file has to be remuxed to play. False for a
    fast-start MP4 (moov first), a fragmented MP4 (moof, which streams fine), and on any probe
    failure, where casting the file directly is still worth a try."""
    hdrs = {"Range": "bytes=0-262143"}
    hdrs.update(hdr_map)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=12) as r:
            head = r.read(262144)
    except Exception as e:
        log(f"cast: fast-start probe failed: {type(e).__name__}: {str(e)[:60]}")
        return False
    off = 0
    while off + 8 <= len(head):
        size = int.from_bytes(head[off:off + 4], "big")
        typ = head[off + 4:off + 8]
        if size == 1 and off + 16 <= len(head):          # 64-bit box length
            size = int.from_bytes(head[off + 8:off + 16], "big")
        if typ == b"moov":
            return False              # index before media -> already fast-start
        if typ in (b"mdat", b"moof"):
            return typ == b"mdat"     # mdat first -> moov is at the end; moof -> fragmented (streams fine)
        if size <= 0:
            break
        off += size
    return False


def _start_file_remux(url, hdr_map, tmpdir):
    """Remux a direct media file a Cast device can't start (e.g. a progressive MP4 with its moov at
    the end) into a growing MPEG-TS HLS playlist in tmpdir: video copied (no re-encode), audio -> AAC.
    The event playlist plays while ffmpeg runs and gains #EXT-X-ENDLIST (fully seekable) when it
    finishes. Returns the ffmpeg Popen, or None if ffmpeg isn't installed. Killed with the helper."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    pre = []
    ua = hdr_map.get("User-Agent")
    if ua:
        pre += ["-user_agent", ua]
    extra = "".join(f"{k}: {v}\r\n" for k, v in hdr_map.items() if k.lower() != "user-agent")
    if extra:
        pre += ["-headers", extra]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y", *pre, "-i", url,
           "-map", "0:v:0?", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


def _hls_video_codec(url, hdr_map):
    """Best-effort video codec of an HLS source: 'h264', 'av1', 'hevc', or '' if unknown. Reads a
    master's CODECS attribute, else probes the media playlist's fMP4 init segment (#EXT-X-MAP) for its
    codec box. Used to decide whether to transcode a codec the Cast target can't decode (AV1) to H.264."""
    def _name(s):
        s = s.lower()
        if "av01" in s or "av1c" in s: return "av1"
        if "hev1" in s or "hvc1" in s or "hvcc" in s: return "hevc"
        if "avc1" in s or "avc3" in s or "avcc" in s: return "h264"
        return ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdr_map), timeout=10) as r:
            txt = r.read(1000000).decode("utf-8", "replace")
    except Exception:
        return ""
    if "#EXT-X-STREAM-INF" in txt:                       # master: the CODECS attribute names the codec
        m = re.search(r'CODECS="([^"]+)"', txt)
        return _name(m.group(1)) if m else ""
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)      # media playlist: read the fMP4 init's codec box
    if not m:
        return ""
    try:
        init = urllib.parse.urljoin(url, m.group(1))
        hd = dict(hdr_map); hd["Range"] = "bytes=0-8191"
        with urllib.request.urlopen(urllib.request.Request(init, headers=hd), timeout=10) as r:
            head = r.read(8192)
        return _name(head.decode("latin1", "replace"))
    except Exception:
        return ""


def _hls_media_parts(url, hdr_map):
    """Resolve an HLS url to its media playlist and return (init_url, [(start_s, seg_url), ...]) with
    URIs absolute and each segment's cumulative start time (following one master -> variant hop). The
    raw byte fetch works for any segment naming."""
    def _get(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map), timeout=15) as r:
            return r.read(4000000).decode("utf-8", "replace")
    txt = _get(url)
    if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:
        for ln in txt.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                url = urllib.parse.urljoin(url, ln)
                txt = _get(url)
                break
    init = None
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
    if m:
        init = urllib.parse.urljoin(url, m.group(1))
    segs = []
    t = dur = 0.0
    for ln in txt.splitlines():
        ln = ln.strip()
        md = re.match(r"#EXTINF:([\d.]+)", ln)
        if md:
            dur = float(md.group(1))
        elif ln and not ln.startswith("#"):
            segs.append((t, urllib.parse.urljoin(url, ln)))
            t += dur
    return init, segs


def _start_transcode_h264(url, hdr_map, tmpdir, begin=0):
    """Transcode an HLS source a Cast target can't decode (e.g. AV1) into growing H.264+AAC fMP4 HLS in
    tmpdir, as SEPARATE audio and video renditions (init_v/seg_v_* and init_a/seg_a_*), cut on a 4s
    forced-keyframe cadence so segment numbers map to absolute time. The renditions have to stay
    separate: the source interleaves audio ~10s behind video, so a single muxed output would carry the
    audio a whole source-segment behind. The source is fed to ffmpeg as ONE CONTINUOUS stream over stdin (a
    thread fetches init+segments in order): ffmpeg's own HLS demuxer shifts this source's audio
    timestamps by hundreds of ms across segment boundaries, while the plain file demuxer over the same
    bytes keeps them exact. begin > 0 starts the feed at the source segment containing that time (the
    seek-restart path, so a far seek costs seconds instead of waiting for the encode to reach it); the
    output timestamps then run from 0 with both tracks sharing that segment's start as their zero, and
    the serving side re-times them onto the absolute timeline. Returns (Popen, base_seconds) - base is
    the absolute time of the epoch's zero - or None if unavailable."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    try:
        init_url, segs = _hls_media_parts(url, hdr_map)
    except Exception as e:
        log(f"transcode: source playlist fetch failed ({type(e).__name__})")
        return None
    if not segs:
        return None
    k0 = 0
    for i, (st, _u) in enumerate(segs):
        if st <= begin:
            k0 = i
        else:
            break
    base = segs[k0][0] if k0 else 0.0
    seg_urls = [u for _st, u in segs[k0:]]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-i", "pipe:0",
           "-map", "0:v:0?", "-map", "0:a:0?",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
           "-profile:v", "high", "-level:v", "4.0",         # pin the codec so the master's CODECS matches (avc1.640028)
           "-force_key_frames", "expr:gte(t,n_forced*4)",   # a keyframe every 4s -> uniform 4s segments
           "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           # temp_file: a segment is renamed into place only once whole, so "exists" == "complete".
           # Separate audio/video renditions so each track segments on its own PTS (source audio lags).
           "-hls_flags", "independent_segments+temp_file",
           "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init_%v.mp4",
           "-var_stream_map", "v:0,agroup:au,name:v a:0,agroup:au,name:a,default:yes",
           "-master_pl_name", "master.m3u8",
           "-hls_segment_filename", os.path.join(tmpdir, "seg_%v_%05d.m4s"),
           os.path.join(tmpdir, "stream_%v.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()

    def _feed():
        try:
            for u in ([init_url] if init_url else []) + seg_urls:
                data = None
                for _ in range(3):
                    try:
                        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map),
                                                    timeout=30) as r:
                            data = r.read()
                        break
                    except Exception:
                        time.sleep(1)
                if data is None:
                    log(f"transcode: source segment fetch failed; stopping the feed "
                        f"({u.rsplit('/', 1)[-1][:40]})")
                    break
                proc.stdin.write(data)
            proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass    # the encoder exited (cast torn down); nothing left to feed

    threading.Thread(target=_feed, daemon=True).start()
    return proc, base


def _hls_duration(url, hdr_map):
    """Total duration (seconds) of an HLS VOD, summing the media playlist's #EXTINF (following one
    master -> variant hop). 0 if unknown. Used to declare a transcode's full timeline up front so the
    receiver shows the duration and a seek bar immediately, before the transcode has finished."""
    def _get(u):
        with urllib.request.urlopen(urllib.request.Request(u, headers=hdr_map), timeout=10) as r:
            return r.read(4000000).decode("utf-8", "replace")
    try:
        txt = _get(url)
        if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:   # master -> follow the first variant
            for ln in txt.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    txt = _get(urllib.parse.urljoin(url, ln)); break
        return round(sum(float(x) for x in re.findall(r'#EXTINF:([\d.]+)', txt)), 3)
    except Exception:
        return 0


def _make_transcode_server(root, duration, source_url, hdr_map, seg_dur=4, tv="", state=None):
    """Serve an on-the-fly transcode as seekable VOD. The receiver loads /manifest.mpd, a static DASH
    MPD declaring the full duration up front (instant total time + seek bar) with SegmentTemplate
    mapping segment N of each track to [N*seg_dur, (N+1)*seg_dur); DASH is the delivery the receiver's
    player places strictly by the segments' internal timestamps (the same path YouTube VOD uses on it).
    Audio and video are SEPARATE representations so each segments on its own PTS and A/V sync holds
    (the source interleaves audio behind video, so a muxed output would drift). Each segment fetch
    long-polls the encoder's matching output; segments are renamed into place when whole (temp_file),
    so existing == complete. A fetch far outside what the current encode will reach soon relaunches
    the encoder at the source segment containing the target (a new 0-based epoch subdir); epoch
    segments are re-timed onto the absolute timeline as they are served (tfdt/sidx shifted by the
    epoch base), so a far seek starts in seconds instead of waiting for the encode to catch up. The
    equivalent HLS playlists stay served for debugging. Cast target + loopback only."""
    import math
    nseg = int(math.ceil(duration / seg_dur)) if duration > 0 else 0
    st = state if state is not None else {}
    st.setdefault("epochs", [{"base": 0.0, "dir": root}])   # oldest -> newest
    st.setdefault("lock", threading.Lock())
    st.setdefault("restarted", 0.0)
    st.setdefault("ts", {})    # per-track fMP4 timescales, read from the root inits

    def _boxes(d, s, e):
        i = s
        while i + 8 <= e:
            sz = int.from_bytes(d[i:i + 4], "big")
            if sz < 8:
                break
            yield d[i + 4:i + 8], i, sz
            i += sz

    def _timescale(kind):
        ts = st["ts"].get(kind)
        if ts:
            return ts
        try:
            d = open(os.path.join(root, f"init_{kind}.mp4"), "rb").read()
            i = d.find(b"mdhd")
            ver = d[i + 4]
            ts = int.from_bytes(d[i + 16:i + 20], "big") if ver == 0 else int.from_bytes(d[i + 24:i + 28], "big")
        except (OSError, ValueError, IndexError):
            ts = 48000 if kind == "a" else 12288
        st["ts"][kind] = ts
        return ts

    def _retime(data, base, tscale):
        # shift a 0-based epoch segment onto the absolute timeline: add the epoch base to the tfdt
        # baseMediaDecodeTime and the sidx earliest_presentation_time (the player places by these)
        if base <= 0:
            return data
        b = bytearray(data)
        off = int(round(base * tscale))
        for typ, i, sz in _boxes(b, 0, len(b)):
            if typ == b"sidx":
                ver = b[i + 8]
                sts = int.from_bytes(b[i + 16:i + 20], "big")
                soff = int(round(base * sts))
                if ver == 0:
                    cur = int.from_bytes(b[i + 20:i + 24], "big")
                    b[i + 20:i + 24] = (cur + soff).to_bytes(4, "big")
                else:
                    cur = int.from_bytes(b[i + 20:i + 28], "big")
                    b[i + 20:i + 28] = (cur + soff).to_bytes(8, "big")
            elif typ == b"moof":
                for _t2, i2, s2 in ((t, o, s) for t, o, s in _boxes(b, i + 8, i + sz) if t == b"traf"):
                    for t3, i3, _s3 in _boxes(b, i2 + 8, i2 + s2):
                        if t3 == b"tfdt":
                            ver = b[i3 + 8]
                            if ver == 0:
                                cur = int.from_bytes(b[i3 + 12:i3 + 16], "big")
                                b[i3 + 12:i3 + 16] = (cur + off).to_bytes(4, "big")
                            else:
                                cur = int.from_bytes(b[i3 + 12:i3 + 20], "big")
                                b[i3 + 12:i3 + 20] = (cur + off).to_bytes(8, "big")
        return bytes(b)

    def _frontier(ep):
        try:
            ns = [int(f[6:11]) for f in os.listdir(ep["dir"])
                  if f.startswith("seg_v_") and f.endswith(".m4s")]
            return max(ns) if ns else -1
        except (OSError, ValueError):
            return -1

    def _maybe_restart(t_abs):
        # the owning epoch won't produce this segment soon: relaunch the encoder right at the source
        # segment containing the target instead of making the receiver wait out the encode
        with st["lock"]:
            ep = st["epochs"][-1]
            proc = st.get("proc")
            alive = proc is not None and proc.poll() is None
            j = int((t_abs - ep["base"]) // seg_dur)
            if alive and 0 <= j <= _frontier(ep) + 12:
                return
            if time.monotonic() - st["restarted"] < 10:    # a fresh epoch needs a few seconds to flow
                return
            nd = os.path.join(root, f"e{int(t_abs)}")
            os.makedirs(nd, exist_ok=True)
            tc = _start_transcode_h264(source_url, hdr_map, nd, begin=t_abs)
            if tc:
                try:
                    if alive:
                        proc.terminate()
                except Exception:
                    pass
                st["proc"] = tc[0]
                st["epochs"].append({"base": tc[1], "dir": nd})
                st["restarted"] = time.monotonic()
                log(f"transcode: {int(t_abs)}s is outside the encode frontier -> "
                    f"restarting the encoder there (epoch base {tc[1]:.1f}s)")

    def _mpd():
        return (f'<?xml version="1.0" encoding="utf-8"?>\n'
                f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"'
                f' profiles="urn:mpeg:dash:profile:isoff-live:2011" type="static"'
                f' mediaPresentationDuration="PT{duration:.3f}S" minBufferTime="PT{seg_dur}S">\n'
                f' <Period id="0" start="PT0S">\n'
                f'  <AdaptationSet id="0" contentType="video" mimeType="video/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_v.mp4" media="seg_v_$Number%05d$.m4s"/>\n'
                f'   <Representation id="0" codecs="avc1.640028" bandwidth="3000000"/>\n'
                f'  </AdaptationSet>\n'
                f'  <AdaptationSet id="1" contentType="audio" mimeType="audio/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_a.mp4" media="seg_a_$Number%05d$.m4s"/>\n'
                f'   <Representation id="1" codecs="mp4a.40.2" bandwidth="160000" audioSamplingRate="48000">\n'
                f'    <AudioChannelConfiguration'
                f' schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>\n'
                f'   </Representation>\n'
                f'  </AdaptationSet>\n'
                f' </Period>\n'
                f'</MPD>\n').encode()

    def _master():
        # Real master: a video rendition + a default audio group, codecs declared so the receiver inits
        # its H.264/AAC decoders up front. avc1.640028 = H.264 High@4.0 (pinned by ffmpeg's -profile/
        # -level); mp4a.40.2 = AAC-LC.
        return ('#EXTM3U\n#EXT-X-VERSION:7\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="au",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,'
                'URI="stream_a.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=3200000,CODECS="avc1.640028,mp4a.40.2",AUDIO="au"\n'
                'stream_v.m3u8\n').encode()

    def _playlist(init, seg_prefix):
        out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{seg_dur + 1}",
               "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0",
               f'#EXT-X-MAP:URI="{init}"']
        for i in range(nseg):
            d = seg_dur if i < nseg - 1 else max(0.1, duration - (nseg - 1) * seg_dur)
            out += [f"#EXTINF:{d:.3f},", f"{seg_prefix}{i:05d}.m4s"]
        out.append("#EXT-X-ENDLIST")
        return ("\n".join(out) + "\n").encode()

    def _read_whole(fpath):
        # a segment counts once its top-level MP4 boxes close exactly at EOF (temp_file makes the rename
        # atomic; the box check also guards against a half-written read)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except OSError:
            return None
        i = 0
        while i + 8 <= len(data):
            sz = int.from_bytes(data[i:i + 4], "big")
            if sz < 8 or i + sz > len(data):
                return None
            i += sz
        return data if data and i == len(data) else None

    _dbg = {"pl": False, "seg": False}   # log the first playlist + first segment fetch only

    class _TCHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def _send(self, body, ctype):
            self.send_response(200); self.send_header("Content-Type", ctype)
            self._cors([("Content-Length", str(len(body)))]); self.end_headers(); self.wfile.write(body)
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            if p.endswith("manifest.mpd"):
                if not _dbg["pl"]:
                    _dbg["pl"] = True
                    log(f"transcode: receiver fetched the manifest ({nseg} segs, {int(duration)}s) "
                        f"client {self.client_address[0]}")
                self._send(_mpd(), "application/dash+xml"); return
            if p.endswith("master.m3u8"):
                self._send(_master(), "application/vnd.apple.mpegurl"); return
            if p.endswith("stream_v.m3u8"):
                self._send(_playlist("init_v.mp4", "seg_v_"), "application/vnd.apple.mpegurl"); return
            if p.endswith("stream_a.m3u8"):
                self._send(_playlist("init_a.mp4", "seg_a_"), "application/vnd.apple.mpegurl"); return
            m_init = re.match(r"/(init_[va]\.mp4)$", p)
            m_seg = re.match(r"/seg_([va])_(\d+)\.m4s$", p)
            data = None
            if m_init:
                fpath = os.path.join(root, m_init.group(1))    # fMP4 init (moov), written before seg 0
                deadline = time.monotonic() + 30
                while data is None and time.monotonic() < deadline:
                    data = _read_whole(fpath)
                    if data is None:
                        time.sleep(0.3)
            elif m_seg:
                kind, num = m_seg.group(1), int(m_seg.group(2))
                if num >= nseg + 2:
                    self.send_error(404); return
                t_abs = num * seg_dur
                deadline = time.monotonic() + 40
                base = 0.0
                while time.monotonic() < deadline:    # long-poll the encoder's output
                    with st["lock"]:
                        ep = st["epochs"][0]
                        for e in reversed(st["epochs"]):   # newest epoch covering this time
                            if t_abs >= e["base"] - 0.5:
                                ep = e
                                break
                    j = max(0, int((t_abs - ep["base"]) // seg_dur))
                    fpath = os.path.join(ep["dir"], f"seg_{kind}_{j:05d}.m4s")
                    # hold a segment until the same index of the other track exists too, so the receiver
                    # gets audio and video for a window together (a track appended much later than the
                    # other desyncs some TVs' MSE); a pair the encoder is long past serves solo
                    other = os.path.join(ep["dir"], f"seg_{'a' if kind == 'v' else 'v'}_{j:05d}.m4s")
                    data = _read_whole(fpath)
                    if data is not None:
                        if os.path.exists(other):
                            base = ep["base"]; break
                        try:
                            if time.time() - os.path.getmtime(fpath) > 6:
                                base = ep["base"]; break
                        except OSError:
                            pass
                        data = None
                    else:
                        _maybe_restart(t_abs)
                    time.sleep(0.25)
                if data is not None and base > 0:
                    data = _retime(data, base, _timescale(kind))
            else:
                self.send_error(404); return
            if data is None:
                log(f"transcode: {p} not ready -> 404")
                self.send_error(404); return
            if not _dbg["seg"]:
                _dbg["seg"] = True
                log(f"transcode: receiver fetched {p} ({len(data)} bytes)")
            self._send(data, "video/mp4")
    return _TCHandler


def _make_dir_server(root, tv=""):
    """CORS-enabled static file server rooted at root (the ffmpeg HLS output dir and the downloaded
    file), reachable only by the cast target + loopback. Serves byte ranges (206), which the receiver
    needs to seek within a local .mp4 (the stdlib handler alone answers every GET with the full body)."""
    class _DirHandler(http.server.SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def __init__(self, *a, **k):
            super().__init__(*a, directory=root, **k)
        def log_message(self, *a):
            pass
        def guess_type(self, path):
            if path.endswith(".m3u8"):
                return "application/vnd.apple.mpegurl"
            if path.endswith(".ts"):
                return "video/mp2t"
            if path.endswith((".m4s", ".mp4")):
                return "video/mp4"
            if path.endswith(".webm"):
                return "video/webm"
            return super().guess_type(path)
        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            super().end_headers()
        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            rng = (self.headers.get("Range") or "").strip()
            m = re.match(r"bytes=(\d*)-(\d*)$", rng)
            fpath = self.translate_path(self.path)
            if m and (m.group(1) or m.group(2)) and os.path.isfile(fpath):
                try:
                    size = os.path.getsize(fpath)
                    start = int(m.group(1)) if m.group(1) else max(0, size - int(m.group(2)))
                    end = min(int(m.group(2)), size - 1) if (m.group(1) and m.group(2)) else size - 1
                    if start >= size or start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Type", self.guess_type(fpath))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    with open(fpath, "rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0:
                            chunk = f.read(min(65536, left))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            left -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            super().do_GET()
    return _DirHandler


def _cast_subtitle_handler(base, tv, path, data):
    """Serve the WebVTT track on the existing receiver-only media port."""
    class Subtitled(base):
        def _vtt(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Range")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "text/vtt; charset=utf-8")
            self.send_header("Content-Length", str(0 if self.command == "OPTIONS" else len(data)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data)
                event("caption-request")

        def do_GET(self):
            if self.path == path:
                return self._vtt()
            return super().do_GET()

        def do_HEAD(self):
            if self.path == path:
                return self._vtt()
            return getattr(super(), "do_HEAD", lambda: self.send_error(501))()

        def do_OPTIONS(self):
            if self.path == path:
                return self._vtt()
            return getattr(super(), "do_OPTIONS", lambda: self.send_error(501))()
    return Subtitled


def run_cast(args):
    """Cast an HLS stream (live or VOD) to the branded receiver. The helper runs an authenticating HLS
    reverse-proxy (make_hls_proxy: injects the sniffed headers/token + CORS, rewrites playlist URLs
    to stay proxied); the receiver's native player handles playback: adaptive sync, gap-jumping,
    fragment/playlist retries and discontinuity handling. Sources that aren't a direct playlist
    (Twitch, etc.) are resolved to their HLS with streamlink first. A finite VOD is cast seekable."""
    import pychromecast
    from pychromecast.controllers import BaseController

    if not args.managed:
        kill_previous_proxy()
    _arm_pidfile_cleanup()
    ip = lan_ip(args.tv)
    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    hdr_map = {}
    for h in hdrs:
        if "=" in h:
            k, v = h.split("=", 1)
            hdr_map[k] = v

    source_url = args.media_url or args.url
    if not source_url:
        log("cast: no source URL to proxy")
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # Sites like Twitch/Kick/YouTube aren't a fetchable .m3u8: their stream URL is resolved fresh from
    # the page each time (a sniffed Twitch playlist URL expires quickly). Resolve those with streamlink
    # (Twitch gives its low-latency HLS); a direct .m3u8 is proxied directly. If a listed site can't be
    # resolved, fall back to proxying the given URL.
    _page = args.url or ""
    _low_latency = False
    _win_url, _win_open = "", False   # a window over a recording, opened only by the HLS path below
    _relink = None      # resolves the page again when the source refuses the url being served
    _yt_dir = None      # temp dir + ffmpeg proc, set when a YouTube VOD is remuxed locally
    _yt_ff = None
    _yt_dl = None       # parallel yt-dlp download of the complete file (full-seek hand-off)
    _tc_dur = None      # source duration (s) when transcoding: declare the full timeline for instant seek
    _tc_state = None    # transcode server state (current encoder proc + seek-restart epochs)
    _yt_fname = "full.mp4"   # the downloaded file's name in the serve dir (extension per container)
    _yt_dash = None     # (mpd, upstreams, ua) when YouTube is served as on-demand DASH
    _yt_refresh = None  # gets new DASH source URLs when the source refuses the current ones
    if ("youtube.com" in _page) or ("youtu.be" in _page):
        # A YouTube VOD is served as on-demand DASH: the receiver gets the complete timeline at once
        # (total duration + free seek from the first second) and every fragment is range-fetched from
        # the source on demand, so nothing is remuxed or downloaded ahead and the best rendition the
        # TV can decode (4K included) plays as-is. SLC_YT_REMUX=1 forces the H.264 remux path
        # instead; a failed index probe falls back to it on its own. A live YouTube stays on
        # streamlink below (it gives the 1080p HLS ladder).
        _qsel = getattr(args, "quality", "best") or "best"
        _im = re.match(r"itag:(\w+)$", _qsel)
        _qm = re.match(r"(\d+)p", _qsel)
        _maxh = int(_qm.group(1)) if _qm else int(os.environ.get("SLC_YT_MAXH", "2160") or 2160)
        yt = None
        if not os.environ.get("SLC_YT_REMUX"):
            yt = _resolve_youtube(_page, itag=_im.group(1), codecs="any") if _im else None
            if not (yt and yt.get("kind") in ("vod", "live")):
                yt = _resolve_youtube(_page, _maxh, codecs="any")
            if yt and yt.get("kind") == "vod" and float(yt.get("duration") or 0) > 0:
                _ar = _probe_dash_ranges(yt["audio"], yt["ua"])
                _vlist, _ups = [], {"/audio.mp4": yt["audio"]}
                _fids = {"/audio.mp4": yt["a"].get("format_id")}
                for _vf in (yt["v"], yt.get("v_avc")):
                    if not _vf:
                        continue
                    _vr = _probe_dash_ranges(_vf["url"], yt["ua"])
                    if _vr:
                        _vf["_ranges"] = _vr
                        _ups[f"/video{len(_vlist)}.mp4"] = _vf["url"]
                        _fids[f"/video{len(_vlist)}.mp4"] = _vf.get("format_id")
                        _vlist.append(_vf)
                if _vlist and _ar:
                    yt["a"]["_ranges"] = _ar
                    _yt_dash = (_build_mpd(yt["duration"], _vlist, yt["a"]), _ups, yt["ua"])
                    _yt_refresh = _dash_url_refresher(
                        _page, {k: v for k, v in _fids.items() if v}, _ups)
                    _hs = "+".join(f"{int(_vf.get('height') or 0)}p" for _vf in _vlist)
                    log(f"cast: youtube VOD -> on-demand DASH ({_hs}, full timeline)")
                else:
                    log("cast: DASH index probe failed; using the local remux instead")
        if _yt_dash is None and (yt is None or yt.get("kind") == "vod"):
            yt = _resolve_youtube(_page, itag=_im.group(1)) if _im else None   # H.264 pair for the remux
            if not (yt and yt.get("kind") == "vod"):
                yt = _resolve_youtube(_page, _maxh)
        if _yt_dash is None and yt and yt.get("kind") == "vod":
            _yt_dir = tempfile.mkdtemp(prefix="slc-yt-")
            _yt_ff = _start_youtube_remux(yt, _yt_dir)
            if _yt_ff:
                log(f"cast: youtube VOD -> yt-dlp + ffmpeg HLS remux ({yt.get('height')}p)")
                # In parallel, download the COMPLETE file with yt-dlp: its chunked fetches run at line
                # rate, while the streamed remux above is throttled by the host to ~playback speed. Once
                # the file lands, the cast is reloaded onto it (a local .mp4 served with byte ranges), so
                # the receiver gets the total duration and free seeking well before the remux would end.
                _ytcmd = _ytdlp_cmd()
                _dlf = yt.get("fmt")
                if _ytcmd and _dlf:
                    try:
                        _dlcmd = _ytcmd + ["-f", _dlf, "--no-playlist",
                                           "--merge-output-format", "mp4",
                                           "-o", os.path.join(_yt_dir, _yt_fname)]
                        _ffb = _ffmpeg_bin()
                        if _ffb:
                            _dlcmd += ["--ffmpeg-location", _ffb]
                        _dllog = open(os.path.join(_yt_dir, "yt-dlp.log"), "w")
                        _yt_dl = subprocess.Popen(_dlcmd + ["--", _page], stdin=subprocess.DEVNULL,
                                                  stdout=_dllog, stderr=subprocess.STDOUT,
                                                  creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
                        _dllog.close()
                        log(f"cast: downloading the full video in parallel "
                            f"({yt.get('height')}p file; free seek once it lands)")
                    except Exception as e:
                        _yt_dl = None
                        log(f"cast: parallel download not started: {type(e).__name__}")
            else:
                shutil.rmtree(_yt_dir, ignore_errors=True)
                _yt_dir = None
                log("cast: ffmpeg not found; falling back to streamlink (360p)")
    if _yt_dash is None and _yt_dir is None and any(
            site in _page for site in ("twitch.tv", "kick.com", "youtube.com", "youtu.be")):
        resolved = _resolve_hls_url(_page, getattr(args, "quality", None), hdr_map)
        if not resolved:
            # The site answers slowly or not at all now and then; one more ask a moment later
            # usually gets the stream that is there.
            time.sleep(2.0)
            resolved = _resolve_hls_url(_page, getattr(args, "quality", None), hdr_map)
        if resolved:
            log(f"cast: streamlink resolved {_page.split('//')[-1][:34]} -> HLS (native player)")
            source_url = resolved
            _low_latency = True   # these sources are stable enough to ride closer to the live edge
            _relink = lambda: _resolve_hls_url(_page, getattr(args, "quality", None), hdr_map)
        else:
            # A broadcast that has ended leaves nothing to resolve. Record that this cast has no live
            # edge behind it, whatever it ends up playing, so nothing offers a way back to one.
            try:
                open(PROXY_NOLIVE_FILE, "w").close()
            except OSError:
                pass
            if getattr(args, "dvr_media", "") and getattr(args, "dvr_start", -1) < 0:
                # The recording of it is right here, so open that from its beginning rather than
                # proxying a page url that serves no media. A named starting point is kept as asked.
                args.dvr_start = 0.0
                log(f"cast: no live stream at {_page[:44]}; opening its recording instead")
            else:
                # The page itself serves no media, so a cast of it can only fail on the television.
                # Report the failure to the popup instead, where it reads as the source being down.
                log(f"cast: could not resolve {_page[:48]} via streamlink; nothing to cast")
                try:
                    with open(PROXY_ERR_FILE, "w", encoding="utf-8") as _ef:
                        json.dump({"code": 503, "ts": time.time()}, _ef)
                except Exception:
                    pass
                _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # A sniffed HLS master + a resolution picked in the menu -> serve just that variant (no adaptive).
    # Skip this when the control server already resolved the exact media to cast (--src-kind): re-resolving
    # would refetch the source and walk sibling-master guesses again, delaying the cast for no gain.
    _vq = getattr(args, "quality", "best") or "best"
    if _yt_dir is None and args.media_url and re.match(r"\d+p", _vq) and not getattr(args, "src_kind", ""):
        for v in _hls_variants(source_url, hdr_map):
            if v["quality"] == _vq:
                source_url = v["url"]; log(f"cast: sniffed HLS -> variant {_vq}"); break

    # A direct progressive MP4 whose moov sits after mdat never starts on a Cast device (the native
    # player waits forever for the index). Remux it to a growing, immediately-playable HLS (seekable
    # once it ends), reusing the same local-VOD serve path as a YouTube VOD (the elif branch below).
    # Fast-start and fragmented files, and all HLS sources, keep the direct reverse-proxy. The
    # classification is stashed so the else branch below doesn't re-probe (and re-spend) the source URL.
    _src_cls = None
    if _yt_dash is None and _yt_dir is None:
        if getattr(args, "src_kind", ""):
            _src_cls = (args.src_kind, args.src_vod, "mp4", args.src_ll)
        else:
            _src_cls = _classify_source(source_url, hdr_map)
        if (_src_cls[0] == "file" and _src_cls[2] in ("mp4", "m4v", "mov")
                and _mp4_moov_at_end(source_url, hdr_map)):
            _rf = tempfile.mkdtemp(prefix="slc-ff-")
            _ff = _start_file_remux(source_url, hdr_map, _rf)
            if _ff:
                _yt_dir, _yt_ff = _rf, _ff
                log("cast: direct MP4 is not fast-start (moov at end) -> ffmpeg HLS remux")
            else:
                shutil.rmtree(_rf, ignore_errors=True)
                log("cast: MP4 not fast-start but ffmpeg is unavailable; casting as-is (may not start)")
        elif _src_cls[0] == "hls" and not os.environ.get("SLC_ALLOW_AV1"):
            # A Cast target that can't decode the source codec (AV1 on most TVs) fails the LOAD with a
            # decode error, not a proxy/manifest problem. Transcode an AV1 source to H.264 on the fly so
            # it plays; H.264 and unknown codecs keep the direct reverse-proxy (no needless transcode).
            # SLC_ALLOW_AV1=1 opts out for a TV that does decode AV1.
            if _hls_video_codec(source_url, hdr_map) == "av1":
                _rf = tempfile.mkdtemp(prefix="slc-tc-")
                _tc = _start_transcode_h264(source_url, hdr_map, _rf)
                if _tc:
                    _yt_dir, _yt_ff = _rf, _tc[0]
                    _d = _hls_duration(source_url, hdr_map)
                    if _d > 0:
                        _tc_dur = _d      # known duration -> full VOD playlist (instant seek); else event+reload
                    log("cast: source is AV1 (this TV can't decode it) -> transcoding to H.264"
                        + (f" ({int(_d)}s VOD, instant seek)" if _d > 0 else ""))
                else:
                    _tc = None
                    shutil.rmtree(_rf, ignore_errors=True)
                    log("cast: AV1 source but ffmpeg is unavailable; casting as-is (may not play)")

    _ct_load = "application/x-mpegurl"
    if _tc_dur is not None:
        # AV1 transcode with a known duration: serve a static DASH MPD (full timeline up front =
        # instant duration + seek bar) over long-polled segments, audio and video as separate
        # representations so A/V sync holds. Pre-buffer a lead of BOTH before LOAD so playback starts
        # behind the audio frontier (the source interleaves audio late); a far seek relaunches the
        # encoder at the target (epoch subdirs, re-timed while serving).
        _tc_state = {"proc": _yt_ff}
        httpd = ThreadingHTTPServer((ip, args.port),
                                    _make_transcode_server(_yt_dir, _tc_dur, source_url, hdr_map,
                                                           tv=args.tv, state=_tc_state))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _is_vod, _stream_type = True, "BUFFERED"
        _ct_load = "application/dash+xml"
        hls_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1&tc=1"
        _lead = min(8, max(0, int(_tc_dur // 4) - 1))   # audio+video segment index to pre-buffer to
        for _ in range(160):     # up to ~80s for the encoder to build an audio+video lead
            _av = (os.path.exists(os.path.join(_yt_dir, f"seg_v_{_lead:05d}.m4s"))
                   and os.path.exists(os.path.join(_yt_dir, f"seg_a_{_lead:05d}.m4s")))
            if _av or _yt_ff.poll() is not None:
                break
            time.sleep(0.5)
        if not os.path.exists(os.path.join(_yt_dir, "seg_v_00000.m4s")):
            log("cast: transcode produced no output (ffmpeg failed); aborting")
            try:
                _yt_ff.terminate()
            except Exception:
                pass
            shutil.rmtree(_yt_dir, ignore_errors=True)
            httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
        log(f"transcode DASH at {hls_url} -> cast (VOD, instant seek) to {args.cast_name or args.tv}")
    elif _yt_dash is not None:
        httpd = ThreadingHTTPServer((ip, args.port), _make_dash_server(*_yt_dash, tv=args.tv,
                                                                       refresh=_yt_refresh))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        _is_vod, _stream_type = True, "BUFFERED"
        _ct_load = "application/dash+xml"
        hls_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1"
        log(f"youtube DASH at {hls_url} -> cast (VOD, instant full seek) to {args.cast_name or args.tv}")
    elif _yt_dir is not None:
        # Local ffmpeg HLS remux (a YouTube VOD, or a non-fast-start direct file): serve the growing
        # output dir; wait for the first segment before LOAD.
        httpd = ThreadingHTTPServer((ip, args.port), _make_dir_server(_yt_dir, tv=args.tv))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # Cast the remux as a seekable BUFFERED VOD (?vod=1 tells the receiver to use BUFFERED and
        # drop the live delay). The playlist grows while ffmpeg writes; the cast gains its full seek
        # range from the parallel-download hand-off in the steady loop (or from ffmpeg's own
        # #EXT-X-ENDLIST when the remux finishes first).
        _is_vod, _stream_type = True, "BUFFERED"
        hls_url = f"http://{ip}:{args.port}/index.m3u8?vod=1"
        _ready = False
        for _ in range(60):     # up to ~30s for ffmpeg to lay down the init + first segment
            if os.path.exists(os.path.join(_yt_dir, "index.m3u8")) and \
               any(fn.startswith("seg") for fn in os.listdir(_yt_dir)):
                _ready = True
                break
            if _yt_ff.poll() is not None:     # ffmpeg exited before producing a segment
                break
            time.sleep(0.5)
        if not _ready:
            log("cast: remux produced no output (ffmpeg failed); aborting cast")
            try:
                _yt_ff.terminate()
            except Exception:
                pass
            shutil.rmtree(_yt_dir, ignore_errors=True)
            httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
        log(f"ffmpeg HLS remux at {hls_url} -> cast (VOD/seekable) to {args.cast_name or args.tv}")
    else:
        # Classify the source once: a direct media file (mp4/webm) is served with byte-range seeking; an
        # HLS playlist keeps the reverse-proxy path. A finite VOD (a file, or an HLS with #EXT-X-ENDLIST)
        # is cast as a seekable BUFFERED stream; a live source stays LIVE. ?vod=1 / ?ll=1 carry that to
        # the receiver (ll=1 also rides closer to the live edge). The proxy ignores the query.
        # The control server passes its own classification (--src-kind) for a sniffed HLS source, so reuse
        # it instead of refetching the source to re-probe (faster start; and it doesn't spend a single-use
        # token). Fall back to probing here for the single-URL path that carried no classification.
        if _src_cls is not None:
            _kind, _is_vod, _container, _ll = _src_cls
        elif getattr(args, "src_kind", ""):
            _kind, _is_vod, _container, _ll = args.src_kind, args.src_vod, "mp4", args.src_ll
        else:
            _kind, _is_vod, _container, _ll = _classify_source(source_url, hdr_map)
        if _kind == "dash":
            _container, _ct_load = "mpd", "application/dash+xml"
        if _ll and not _is_vod:
            _low_latency = True   # LL-HLS live: ride near the edge with a shallow buffer so it can start
        # A live stream asked to open behind its edge is replayed from there, when its own segments are
        # numbered and the numbers still answer. Settled here, before the cast url is built and before
        # anything is loaded, so a source that cannot do it simply casts its live edge as it always has
        # and nothing downstream is left describing a replay that is not happening.
        _replay_anchor = None
        _back = getattr(args, "dvr_back", 0) or 0
        if (_back > 0 or (getattr(args, "dvr_window", 0) or 0) > 0) and _kind == "hls" and not _is_vod:
            _pl = _fetch_playlist(source_url, hdr_map)
            if _pl:
                # Anchored at least a minute back even when the cast opens at the edge: the anchor
                # has to be a segment the source answers for behind the edge.
                _replay_anchor = _dvr_anchor(_pl, source_url, max(_back, 60.0),
                                             lambda u: _seg_answers(u, hdr_map))
            if _replay_anchor:
                _is_vod = True     # it offers a window to move through, not only an edge
                # The window the source itself publishes, which is what the page can move through and
                # therefore all this should offer. Given by the page when it knows; otherwise half a
                # day, which is the order these broadcasts keep.
                _win = getattr(args, "dvr_window", 0.0) or 43200.0
                _REPLAY.update(window=_win, live=_replay_anchor["live"], at=0.0, text="")
                _span = max(1, int(round(_win / _replay_anchor["dur"])))
                _first = max(1, _replay_anchor["live"] - _span + 1)
                if _back > 60:
                    # Where in that window the viewer asked to be.
                    args.start_at = max(0.0, (_replay_anchor["seq"] - _first) * _replay_anchor["dur"])
                    log(f"cast: window {_win / 3600:.1f}h, opening {_back / 3600:.1f}h behind its edge")
                    _got = int((_replay_anchor["live"] - _replay_anchor["seq"]) * _replay_anchor["dur"])
                    log(f"cast: replaying this live stream from {_got}s behind its edge, segment "
                        f"{_replay_anchor['seq']}"
                        + (f" ({int(_back)}s was asked for; it keeps no more)"
                           if _replay_anchor["seq"] > _replay_anchor["want"] else ""))
                else:
                    # A page at the edge opens the window at its edge, where a live load starts.
                    args.start_at = -1.0
                    log(f"cast: window {_win / 3600:.1f}h, opening at its edge")
            else:
                log("cast: this live source cannot be replayed from behind its edge; casting the edge")
        try:
            _fbs = json.loads(args.fallback_media) if args.fallback_media else []
        except Exception:
            _fbs = []
        try:
            _dvrs = json.loads(args.dvr_media) if args.dvr_media else []
        except Exception:
            _dvrs = []
        # A Kick broadcast keeps a recording that grows while it runs. Served open, it is one window
        # from the start of the broadcast to the recording's edge, which trails the live edge by up to
        # half a minute, and the points asked for are seeks within it rather than loads. A cast asked
        # to open at a point starts in the window; a cast of the edge keeps the low-latency live and
        # moves into the window the first time a point is asked for.
        _win_url, _win_open = "", False
        # Unless the cast was asked to let other devices on the network control it, the receiver
        # takes media commands from this sender alone; the load's url says so.
        _guard_q = "" if getattr(args, "others", False) else "&guard=1"
        if "kick.com" in _page and _kind == "hls" and not _is_vod and not _replay_anchor:
            _qsel = "" if args.quality == "best" else (args.quality or "")
            _rec = ""
            if _dvrs:
                _rec = _recording_among(_dvrs, lambda u: _fetch_playlist(u, hdr_map), _qsel) or ""
            if not _rec:
                _rec = _kick_recording(_page, _qsel)
            if _rec:
                # The window is stitched to the live edge: the recording as it stands when the cast
                # starts, then every live segment from there on, kept by the proxy for as long as
                # the cast runs, so the edge keeps the low-latency live and everything behind it can
                # be moved through. SLC_KICK_STITCH=0 serves the recording alone, whose edge trails
                # the live one by up to half a minute.
                _stitch = os.environ.get("SLC_KICK_STITCH", "1") != "0"
                _REPLAY.update(rec=_rec, rec_text="", rec_at=0.0, rec_dur=0.0, stitch=_stitch,
                               base=None, tail=None, tail_seq=-1)
                _win_url = f"http://{ip}:{args.port}/window.m3u8?rp=1" + ("&ll=1&ts=1" if _stitch else "") + _guard_q
                _win_open = True
                _is_vod = True
                if getattr(args, "dvr_start", -1) >= 0:
                    args.start_at = max(0.0, float(args.dvr_start))
                    args.dvr_start = -1.0
                    log(f"cast: opening the window over the recording at t={int(args.start_at)}s")
                else:
                    args.start_at = -1.0
                    log("cast: opening the window over the recording at its live edge"
                        if _stitch else "cast: opening the window over the recording at the recording's edge")
        httpd = ThreadingHTTPServer((ip, args.port),
                                    make_hls_proxy(source_url, hdr_map, tv=args.tv, media_kind=_kind,
                                                   dvr_anchor=_replay_anchor,
                                                   quality="" if args.quality == "best" else args.quality,
                                                   fallbacks=_fbs, dvr_urls=_dvrs, relink=_relink))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # A replayed window is loaded as live: the player keeps refetching it, and the cast framework
        # holds a moving seekable range for it and draws its live bar from that.
        _stream_type = "LIVE" if (_replay_anchor or _win_open or not _is_vod) else "BUFFERED"
        # A cast with its own timeline can be moved through, whether that timeline comes from a
        # finished video or from a live stream being replayed from behind its edge. The popup offers
        # the points to move to; this is how it learns there are any.
        if _is_vod:
            # Which timeline it is, not only that there is one. A recorded video shares its clock with
            # the page's own player, so a point on one is a point on the other. A live stream being
            # replayed starts its at the anchor, which is its own count: the page's position names a
            # moment that does not exist there.
            try:
                with open(PROXY_SEEK_FILE, "w", encoding="utf-8") as _sf:
                    _sf.write("replay" if (_replay_anchor or _win_open) else "vod")
            except OSError:
                pass
        _marks = []
        if _low_latency and _kind != "file" and not _replay_anchor and (not _win_open or _REPLAY["stitch"]):
            _marks.append("ll=1")
        if _replay_anchor or _win_open:
            _marks.append("rp=1")    # a replayed window: live and a whole window deep, moved by distance
        elif _is_vod:
            _marks.append("vod=1")
        if _win_open and _REPLAY["stitch"]:
            _marks.append("ts=1")    # its segments are MPEG-TS, so the receiver need not read one to tell
        if _guard_q:
            _marks.append("guard=1") # the receiver takes media commands from this sender alone
        _path = ("/window.m3u8" if _win_open
                 else (f"/live.{_container}" if _kind in ("file", "dash") else "/live.m3u8"))
        hls_url = f"http://{ip}:{args.port}{_path}" + ("?" + "&".join(_marks) if _marks else "")
        log(f"{_kind} proxy at {hls_url} -> cast ({'VOD/seekable' if _is_vod else 'live'}) to {args.cast_name or args.tv}")

    if not _tcp_open(args.tv, args.cast_port):
        log(f"cast: {args.tv}:{args.cast_port} not reachable. Is the TV on (not in standby)?")
        if httpd:
            httpd.shutdown()
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
    try:
        cc = _cast_connect(args.tv, args.cast_port, args.cast_uuid, args.cast_model, args.cast_name)
    except Exception as e:
        log(f"cast connect failed: {type(e).__name__}: {str(e)[:80]}")
        if httpd:
            httpd.shutdown()
        _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)
    if not getattr(args, "no_awake", False):
        _held = _keep_awake(f"Casting to {args.cast_name or args.tv}")
        log(f"cast: keeping the computer awake ({_held})" if _held
            else "cast: could not ask the system to stay awake; it may sleep during the cast")

    class _SlcChannel(BaseController):
        """Private receiver channel: sends play/stop, receives {type:'status'} pushes."""
        def __init__(self):
            super().__init__("urn:x-cast:slc")
            self.last = {}
            self.last_at = 0.0

        def receive_message(self, _message, data):
            if isinstance(data, dict) and data.get("type") == "status":
                self.last = data
                self.last_at = time.time()
                return True
            if isinstance(data, dict) and data.get("type") == "tjump":
                # receiver-detected backward playhead jump (its media element watches itself at
                # ~250ms, so this catches what the 2s status samples slide past)
                log(f"cast: playhead jumped back {data.get('from')}s -> {data.get('to')}s")
                return True
            return False

    slc = _SlcChannel()
    try:
        cc.register_handler(slc)
    except AttributeError:
        cc.socket_client.register_handler(slc)

    def _quit():
        try:
            if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
                try:
                    slc.send_message({"type": "stop"})
                except Exception:
                    pass
                cc.quit_app()
        except Exception:
            pass
        try:
            cc.disconnect()
        except Exception:
            pass
    atexit.register(_quit)

    # Fetch the stream's OWN title (streamlink metadata) in the background while the receiver app
    # launches below, so it reaches the LOAD with no added latency. Falls back to the sender's tab
    # title when streamlink has no title for the source (e.g. a raw HLS URL).
    _stitle = {"t": ""}
    _title_src = args.url or source_url
    _title_thr = None
    if _title_src:
        _title_thr = threading.Thread(
            target=lambda: _stitle.__setitem__("t", fetch_stream_title(_title_src) or ""), daemon=True)
        _title_thr.start()

    # launch the branded receiver and wait for it to come to the foreground
    if getattr(cc, "app_id", None) != _CAST_RECEIVER_APP:
        try:
            cc.start_app(_CAST_RECEIVER_APP)
        except Exception as e:
            # a slow cold launch can outlast the ~10s start_app timeout; the app is still coming up,
            # so wait for it below
            log(f"cast: start_app slow ({type(e).__name__}); waiting for the receiver to foreground")
    for _ in range(40):
        if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
            break
        time.sleep(0.5)
    if getattr(cc, "app_id", None) != _CAST_RECEIVER_APP:
        log("cast: receiver app did not launch")
        httpd.shutdown(); _safe_unlink(PIDFILE); clear_cast_state(); os._exit(1)

    # title for the receiver's native UI: the stream's own title (fetched above) if streamlink found
    # one, else the sender's tab title, else a generic label (never the raw CDN host)
    if _title_thr:
        _title_thr.join(timeout=4)   # usually already finished (it overlapped the app launch above)
    _title = _stitle["t"] or (getattr(args, "title", "") or "").strip() or "En vivo"
    # Standard CAF media LOAD -> the receiver's native player (Shaka) plays the proxied HLS, so the
    # native UI + TV-remote/phone controls + BACK/exit all work. The receiver's shakaConfig keeps
    # playback tolerant of segment gaps and stalls (retries / stall-skip / gap-jump / deep buffer).
    # A cast asked to start inside the recording opens there instead of on the live edge. Opening the
    # edge first suits a cast that is live and gets rewound later; once the broadcast is over there is
    # no edge to open, so that first load fails and the recording is never reached.
    _dvr_base = f"http://{ip}:{args.port}/dvr.m3u8?vod=1" if (httpd and getattr(args, "dvr_media", "")) else ""
    _start_in_dvr = getattr(args, "dvr_start", -1) >= 0 and bool(_dvr_base)
    _first = ((_dvr_base, "application/x-mpegurl", "BUFFERED") if _start_in_dvr
              else (hls_url, _ct_load, _stream_type))
    # A source carrying its own full timeline opens where the viewer's page was sitting: the LOAD
    # names the offset and the receiver starts there. A replayed window counts from its oldest
    # segment, so it takes an offset too; a plain live edge has no earlier point to open at.
    _sa = getattr(args, "start_at", -1)
    _open_at = (max(0.0, args.dvr_start) if _start_in_dvr
                else (max(0.0, _sa) if _sa >= 0 and (_first[2] == "BUFFERED" or _REPLAY["anchor"] or _win_open)
                      else None))
    if _start_in_dvr:
        log(f"cast: opening the recording at t={int(args.dvr_start)}s (not the live edge)")
    elif _open_at is not None:
        log(f"cast: opening at t={int(_open_at)}s")
    mc = cc.media_controller
    # Every load carries the same card, when the cast was asked to show one: what the receiver
    # and the cast controls on the other devices of the network display for it.
    _card = _cast_card(_page or source_url, _title, getattr(args, "thumb", "")) if getattr(args, "meta", False) else None
    if _card:
        log(f"cast: card: {_card.get('title', '')[:60]!r}" + (f" / {_card['subtitle'][:40]}" if _card.get("subtitle") else "")
            + (" with image" if _card.get("images") else ""))

    # Every device on the network can read from the session whatever a load tells the TV about the
    # cast. So without the card, a load names the cast after the add-on alone and leaves the stream's
    # title out. Unless the cast lets other devices control it, every load's url tells the receiver to
    # take media commands from this sender alone, whichever source the load opens.
    _guard_load = not getattr(args, "others", False)

    subtitle_url = ""
    if args.captions and httpd:
        with open(CAPTIONS, "rb") as file:
            vtt = file.read(SUBTITLE_BODY_LIMIT)
        _safe_unlink(CAPTIONS)
        path = "/captions-" + secrets.token_hex(8) + ".vtt"
        httpd.RequestHandlerClass = _cast_subtitle_handler(httpd.RequestHandlerClass, args.tv, path, vtt)
        subtitle_url = f"http://{ip}:{args.port}{path}"

    def _play(url, ct, **kw):
        if subtitle_url:
            kw.update(subtitles=subtitle_url, subtitles_lang="und")
        if _card:
            kw.setdefault("metadata", _card)
            kw["title"] = _card["title"]      # the card's title names the broadcast; the author is its subtitle
        else:
            kw["title"] = "Streaming LAN Cast"
        if _guard_load and "guard=1" not in url:
            url += ("&" if "?" in url else "?") + "guard=1"
        mc.play_media(url, ct, **kw)
    _open_kw = {"current_time": _open_at} if _open_at is not None else {}
    try:
        _play(_first[0], _first[1], title=_title, stream_type=_first[2], **_open_kw)
        try:
            mc.block_until_active(timeout=10)
        except Exception:
            pass
        log("cast: LOAD sent (native Shaka player, tolerant config)")
    except Exception as e:
        log(f"cast: LOAD failed: {type(e).__name__}: {str(e)[:80]}")

    # ---- steady state, DLNA-simple: the receiver self-heals (reconnect loop); we only tear down
    # when the user leaves (app change / stop) or the control connection is truly gone. ----
    POLL = 1.5
    played = False
    # A YouTube remux plays with a live-style window while ffmpeg is still writing; once ffmpeg
    # finishes, index.m3u8 gains #EXT-X-ENDLIST and becomes a finite, fully seekable VOD. Track
    # whether that hand-off still needs to reach the receiver (True = nothing to do: not a remux,
    # or the remux already finished before the LOAD so the first LOAD saw the finite playlist).
    _yt_vod_reloaded = (_yt_ff is None) or (_yt_ff.poll() is not None)
    _yt_switch_at = 0.0        # when the cast was reloaded onto the downloaded file (0 = not switched)
    _yt_pos_at_switch = 0.0
    _yt_file_failed = False    # the switched file didn't play on this TV -> stay on the HLS remux
    lost_at = 0.0                  # when the control connection to the TV dropped, 0 while it holds
    lost_log_at = 0.0
    relaunches = 0                 # receiver relaunches after the TV's cast runtime came back without it
    RECONNECT_FOR = 90             # how long to wait for a dropped control connection: the library
                                   # reconnects on its own every few seconds, and a TV whose cast
                                   # runtime restarts takes up to a minute to answer again
    MAX_RELAUNCHES = 2
    ended_idle_since = 0.0         # since when the receiver has had nothing to play after the broadcast ended
    tele = 0                       # telemetry heartbeat (log latency/buffer every ~10s)
    last_stalls = 0
    last_err = None
    load_attempts = 1              # the initial play_media above is attempt 1
    last_load_at = time.monotonic()
    last_progress_at = last_load_at   # when the receiver's buffer last grew under the current LOAD
    deepest_buf = -1.0                # deepest buffer it has reported under the current LOAD
    gave_up = False
    mid_reloads = 0                # mid-play recoveries used (see the watchdog in the loop)
    MAX_MID_RELOADS = 3
    playing_since = 0.0            # start of the current uninterrupted playing stretch
    err_changed_at = 0.0           # when the receiver's error report last changed
    seen_t = (0.0, "")             # last playhead the receiver reported under a playing load, and its source
    seen_bk = 0.0                  # how far behind its live edge that playhead was, for a replayed window
    # Rewind support: the switch between the live edge and the recording is one player LOAD inside
    # this running cast. sw=1 tells the receiver to keep the screen as is instead of showing the
    # loading logo, so the swap reads as a brief gap, not a restart.
    _sw_sep = "&" if "?" in hls_url else "?"
    hls_url_sw = hls_url + _sw_sep + "sw=1"
    dvr_url_sw = (_dvr_base + "&sw=1") if _dvr_base else ""
    cur_src = "win" if _win_open else ("dvr" if _start_in_dvr else "live")   # which source the receiver is on
    _win_sw = (_win_url + "&sw=1") if _win_url else ""

    def _reload_target():
        """What to load to carry on with the source the cast is on, and where: the recording, the
        window or the live edge, with the position the receiver last reported playing. A cast watching
        the recording is not helped by being dropped at the live edge, hours from where the viewer
        was; a failed recording with no edge to keep falls back to the live edge."""
        nonlocal cur_src
        _on_dvr = cur_src == "dvr" and dvr_url_sw
        _on_win = cur_src == "win" and _win_sw
        _re_url = dvr_url_sw if _on_dvr else (_win_sw if _on_win else hls_url_sw)
        _re_ct = "application/x-mpegurl" if _on_dvr else _ct_load
        _re_type = "BUFFERED" if _on_dvr else ("LIVE" if _on_win else _stream_type)
        pos = 0.0
        if _re_type == "BUFFERED":
            try:
                mc.update_status()
                time.sleep(0.3)
                pos = float(mc.status.current_time or 0)
            except Exception:
                pos = 0.0
        if not pos and _yt_dash is not None and seen_t[1] == cur_src:
            # an errored load reports no position of its own; resume the video where the
            # receiver last reported playing it
            pos = seen_t[0]
        if not pos and _on_win and seen_t[1] == "win":
            pos = seen_t[0]       # the window counts from the start of the broadcast, as the position does
        if not pos and _REPLAY["anchor"] and not _on_dvr and seen_bk > 30:
            # a replayed window reopens as far behind its edge as it was playing
            _dur = _REPLAY["anchor"]["dur"]
            _span = max(1, int(round(_REPLAY["window"] / _dur)))
            pos = max(0.0, _span * _dur - seen_bk)
        if not _on_dvr and not _on_win:
            cur_src = "live"       # a failed recording with no edge to keep falls back to one
        _what = ("recording" if _on_dvr else ("window" if (_REPLAY["anchor"] or _on_win)
                 else ("video" if _is_vod else "live edge")))
        return _re_url, _re_ct, _re_type, pos, _what

    def _window_move(t=None, behind=None):
        """Move the window already playing, to t seconds from the start of the broadcast or to a
        distance behind its edge. A receiver from 1.36 on takes the distance and seeks against the
        range it holds, so nothing reloads; an older one gets the window loaded again at the point.
        The span last served converts one into the other; until a listing has been served, a point
        is asked for as a load."""
        _span = float(_REPLAY["rec_dur"] or 0)
        _new = _ver_at_least((slc.last or {}).get("ver"), (1, 36))
        if _new and (behind is not None or _span > 0):
            slc.send_message({"type": "behind", "s": behind if behind is not None else max(0.0, _span - t)})
        else:
            _at = t if t is not None else max(0.0, _span - behind)
            _play(_win_sw, _ct_load, title=_title, stream_type="LIVE", current_time=max(0.0, _at))
    _safe_unlink(PROXY_CTL_FILE)   # a stale switch request from an earlier cast must not fire here
    _ctl_seen = 0.0
    MAX_LOAD_ATTEMPTS = 5          # if the receiver reports a load error before playback starts, the
                                   # session just sits idle; re-send the LOAD ourselves up to this many
                                   # times (a source that's slow to start often succeeds on a later try)
    LOAD_RETRY_AFTER = 12          # a LOAD reaches playback anywhere from ~4s to ~25s in, so hold a
                                   # re-send until well past the usual start, else a source that is
                                   # merely slow never gets to finish starting
    LOAD_STUCK_AFTER = 6           # ...and only once the buffer has stopped growing for this long: a
                                   # LOAD still filling its buffer is working, however long it takes
    while True:
        time.sleep(POLL)
        try:
            connected = bool(cc.socket_client and cc.socket_client.is_connected)
        except Exception:
            connected = True
        if not connected:
            # The library reconnects on its own, every few seconds. The proxy keeps serving
            # meanwhile, so a TV that only lost the control connection plays on, and a TV whose
            # cast runtime restarted is given the time it takes to answer again.
            _now = time.monotonic()
            if lost_at == 0.0:
                lost_at = lost_log_at = _now
                log("cast: control connection to the TV dropped; waiting for it to come back")
            elif _now - lost_at > RECONNECT_FOR:
                log(f"cast: control connection lost for {RECONNECT_FOR}s; shutting down")
                break
            elif _now - lost_log_at > 20:
                lost_log_at = _now
                log(f"cast: still waiting for the TV ({int(_now - lost_at)}s)")
            continue
        _came_back = lost_at != 0.0
        if _came_back:
            log(f"cast: control connection back after {int(time.monotonic() - lost_at)}s")
            lost_at = 0.0
            # The receiver's status follows the reconnect by a moment; judge the app on it.
            for _ in range(10):
                if getattr(cc, "app_id", None) is not None:
                    break
                time.sleep(0.5)
        app = getattr(cc, "app_id", None)
        if app != _CAST_RECEIVER_APP:
            # A TV whose cast runtime restarted comes back on its home screen: launch the
            # receiver again and carry on where the viewer was. A receiver that went away on its
            # own (the viewer left it, or it crashed twice) ends the cast.
            if _came_back and relaunches < MAX_RELAUNCHES and played:
                relaunches += 1
                log(f"cast: the TV came back without the receiver; launching it again ({relaunches}/{MAX_RELAUNCHES})")
                try:
                    cc.start_app(_CAST_RECEIVER_APP)
                except Exception as e:
                    log(f"cast: start_app slow ({type(e).__name__}); waiting for the receiver to foreground")
                for _ in range(40):
                    if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
                        break
                    time.sleep(0.5)
                if getattr(cc, "app_id", None) != _CAST_RECEIVER_APP:
                    log("cast: receiver app did not launch again; shutting down")
                    break
                _re_url, _re_ct, _re_type, pos, _what = _reload_target()
                log(f"cast: reloading the {_what}" + (f" at t={int(pos)}s" if pos else ""))
                try:
                    if pos:
                        _play(_re_url, _re_ct, title=_title, stream_type=_re_type,
                                      current_time=max(0.0, pos - 2))
                    else:
                        _play(_re_url, _re_ct, title=_title, stream_type=_re_type)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: reload after relaunch failed: {type(e).__name__}: {str(e)[:60]}")
                continue
            log(f"cast: receiver no longer active on the TV (app={app}); shutting down")
            break
        st = slc.last.get("state") if slc.last else None
        # A broadcast that ended leaves the receiver with nothing more to play; two minutes of that
        # and the cast closes, which takes the session off every device's cast controls.
        if _WIN["ended_at"] and st in (None, "idle", "buffering", "paused"):
            if ended_idle_since == 0.0:
                ended_idle_since = time.monotonic()
            elif time.monotonic() - ended_idle_since > 120:
                log("cast: the broadcast ended and the receiver has nothing left to play; closing the cast")
                break
        else:
            ended_idle_since = 0.0
        if st == "playing" and not played:
            played = True
            log(f"cast: playing (receiver rx={slc.last.get('ver')})")
        if st == "playing":
            if playing_since == 0.0:
                playing_since = time.monotonic()
            elif mid_reloads and (time.monotonic() - playing_since) > 300:
                mid_reloads = 0        # a long stable stretch earns the recoveries back
        else:
            playing_since = 0.0
        if played and st in ("playing", "buffering", "paused"):
            try:
                _t = float(slc.last.get("t") or 0)
            except (TypeError, ValueError):
                _t = 0.0
            if _t > 0:
                seen_t = (_t, cur_src)
                try:
                    with open(PROXY_STATE_FILE, "w", encoding="utf-8") as file:
                        json.dump({"pid": os.getpid(), "pos": _t, "ts": time.time()}, file)
                except OSError:
                    pass
                _lr = slc.last.get("lsr")
                if isinstance(_lr, list) and len(_lr) >= 2:
                    try:
                        seen_bk = max(0.0, float(_lr[1]) - _t)
                    except (TypeError, ValueError):
                        pass
        # Full-seek hand-off: the parallel download landing a complete local .mp4 (served with byte
        # ranges), or the remux finishing (#EXT-X-ENDLIST -> finite HLS), turns the cast into a real
        # VOD. Re-send the LOAD resuming at the current position so the receiver shows the total
        # duration and seeks freely. The receiver telemetry's t is always 0 (shadow-DOM), so the
        # resume position comes from the MEDIA-namespace status instead.
        if not _yt_vod_reloaded and _tc_dur is None:
            _file_ready = (not _yt_file_failed and _yt_dl is not None and _yt_dl.poll() == 0
                           and os.path.exists(os.path.join(_yt_dir, _yt_fname)))
            _hls_done = _yt_ff is not None and _yt_ff.poll() == 0
            if _file_ready or _hls_done:
                _yt_vod_reloaded = True
                pos = 0.0
                try:
                    mc.update_status()
                    time.sleep(0.3)
                    pos = float(mc.status.current_time or 0)
                except Exception:
                    pass
                _nurl = f"http://{ip}:{args.port}/{_yt_fname}?vod=1" if _file_ready else hls_url
                _nct = (("video/webm" if _yt_fname.endswith(".webm") else "video/mp4")
                        if _file_ready else "application/x-mpegurl")
                try:
                    _play(_nurl, _nct, title=_title, stream_type="BUFFERED",
                                  current_time=max(0.0, pos - 1))
                    last_load_at = time.monotonic()
                    log(f"cast: {'full file landed' if _file_ready else 'remux finished'} -> "
                        f"reloading seekable at t={int(pos)}s")
                    if _file_ready:
                        # keep the streaming remux alive until the file confirms below: it is the
                        # fallback if this TV can't decode the downloaded rendition
                        _yt_switch_at = time.monotonic()
                        _yt_pos_at_switch = pos
                except Exception as e:
                    log(f"cast: seekable reload failed: {type(e).__name__}: {str(e)[:60]}")
        # Confirm the file switch: an error after it (e.g. a codec this TV can't decode) falls back
        # to the still-running HLS remux at the same position; a clean stretch confirms the file and
        # stops the throttled stream. Errors in the first seconds are the old pre-switch report still
        # riding the 2s telemetry, so they don't count.
        if _yt_switch_at and not _yt_file_failed:
            _e = slc.last.get("err") if slc.last else None
            _dt = time.monotonic() - _yt_switch_at
            _bad = (_e and _e.startswith("shaka/") and _dt > 4) or (st == "idle" and _dt > 12)
            if _bad:
                _yt_file_failed = True
                _yt_dl = None            # the file path is out; the finite-HLS hand-off can still come
                _yt_vod_reloaded = False
                _yt_switch_at = 0.0
                try:
                    _play(hls_url, "application/x-mpegurl", title=_title,
                                  stream_type="BUFFERED", current_time=max(0.0, _yt_pos_at_switch - 1))
                    last_load_at = time.monotonic()
                    log(f"cast: the downloaded file failed on this TV ({_e or st}); back to the stream remux")
                except Exception as e:
                    log(f"cast: fallback reload failed: {type(e).__name__}: {str(e)[:60]}")
            elif _dt > 25:
                _yt_switch_at = 0.0
                if _yt_ff is not None and _yt_ff.poll() is None:
                    _yt_ff.terminate()   # file confirmed; the throttled stream is superseded
                log("cast: seekable file confirmed")
        # surface the receiver's err/state changes in the log as they happen
        err = slc.last.get("err") if slc.last else None
        if err and err != last_err:
            log(f"cast: receiver err -> {err}")
            last_err = err
            err_changed_at = time.monotonic()
        # Auto-retry a failed initial LOAD: if the receiver reports a load error before playback starts,
        # re-send the LOAD. It hits the same warm proxy for a fresh live playlist, so a source that's
        # slow to start usually catches on a later attempt. Bounded and cooled down so a lingering error
        # (or a genuinely dead source) can't storm.
        #
        # A re-send aborts the LOAD in flight, and the receiver reports that abort as a load error in
        # turn, so retrying on the error alone feeds itself: each attempt restarts buffering from zero
        # and the source never gets a full start out of any of them. Track buffer growth and only
        # re-send a LOAD that has both aged out and stopped making progress.
        if not played:
            buf_now = 0.0
            # buf measures from the playhead to the end of the buffer, so it only reads as a depth
            # while the playhead is inside the buffer. A playhead sitting outside the media reports
            # the distance to it instead, thousands of seconds that never grow, which reads exactly
            # like a load that has stopped.
            if slc.last and slc.last.get("cov"):
                try:
                    buf_now = float(slc.last.get("buf") or 0)
                except (TypeError, ValueError):
                    buf_now = 0.0
            if buf_now > deepest_buf:
                deepest_buf = buf_now
                last_progress_at = time.monotonic()
            # Segments still leaving the proxy are progress whatever the receiver reports, and a
            # recording's are large enough that a few seconds apart is normal.
            if _SEG_SERVED["at"] > last_progress_at:
                last_progress_at = _SEG_SERVED["at"]
        # A load that never reaches playback is a failed start whether or not an error is still being
        # reported: the receiver names the url it is loading in the same field, so the error that
        # started this is gone the moment the next load begins. Waiting for one to still be there
        # leaves the cast that quietly never starts with nothing to arm this at all, and nothing to
        # end it either. The buffer guard above is what separates that from a source merely slow to
        # begin, which keeps filling while it gets there.
        if not played:
            now = time.monotonic()
            if (load_attempts < MAX_LOAD_ATTEMPTS and (now - last_load_at) > LOAD_RETRY_AFTER
                    and (now - last_progress_at) > LOAD_STUCK_AFTER):
                load_attempts += 1
                log(f"cast: load never started ({err or 'nothing reported'}); "
                    f"auto-retry {load_attempts}/{MAX_LOAD_ATTEMPTS}")
                try:
                    # Re-send what this cast opened with. A cast that opened inside a recording, or at
                    # a position, is not the live edge, and a retry aimed there lands somewhere the
                    # viewer never asked for. Nothing has played yet here, so the opening load is
                    # still what the cast is meant to be showing.
                    _play(_first[0], _first[1], title=_title, stream_type=_first[2], **_open_kw)
                    last_load_at = last_progress_at = time.monotonic()
                    deepest_buf = -1.0      # the new LOAD buffers from zero
                except Exception as e:
                    log(f"cast: auto-retry LOAD send failed: {type(e).__name__}: {str(e)[:60]}")
            elif load_attempts >= MAX_LOAD_ATTEMPTS and not gave_up:
                gave_up = True
                log(f"cast: still failing after {MAX_LOAD_ATTEMPTS} loads ({err or 'nothing reported'}); "
                    f"source may be down "
                    f"or too slow to start; re-cast to retry")
        # A stream that errors out MID-play parks the session idle even though the source usually
        # recovers: a live playlist can advertise a segment its CDN never serves, which kills playback
        # with plenty still buffered, while a fresh LOAD re-anchors past the hole at the live edge (a
        # VOD resumes at its position). Fire only on a fresh fatal error, so a stream that simply
        # finished (idle with a long-stale error report) is left alone; bounded, so one dying over and
        # over ends up parked instead of looping.
        if (played and st == "idle" and err and err.startswith("shaka/")
                and err_changed_at and (time.monotonic() - err_changed_at) < 30
                and mid_reloads < MAX_MID_RELOADS):
            mid_reloads += 1
            # Recover the source the cast is ON (see _reload_target). Whether the position can be
            # read depends on the load in the player rather than on the source the cast was
            # built from.
            _re_url, _re_ct, _re_type, pos, _what = _reload_target()
            log(f"cast: stream errored mid-play ({err.split(' ')[0]}); reloading the {_what} "
                f"({mid_reloads}/{MAX_MID_RELOADS})"
                + (f" at t={int(pos)}s" if pos else ""))
            try:
                if pos:
                    _play(_re_url, _re_ct, title=_title, stream_type=_re_type,
                                  current_time=max(0.0, pos - 2))
                else:
                    _play(_re_url, _re_ct, title=_title, stream_type=_re_type)
                last_load_at = time.monotonic()
            except Exception as e:
                log(f"cast: mid-play reload failed: {type(e).__name__}: {str(e)[:60]}")
            err_changed_at = 0.0       # armed again only by the next error transition
        # A rewind request from the popup, relayed by the control server through the ctl file: swap
        # the LOAD between the live edge and the recording within this same cast.
        try:
            _cmt = os.path.getmtime(PROXY_CTL_FILE)
        except OSError:
            _cmt = 0.0
        if _cmt and _cmt != _ctl_seen:
            _ctl_seen = _cmt
            try:
                with open(PROXY_CTL_FILE, encoding="utf-8") as _cf:
                    _creq = json.load(_cf)
            except Exception:
                _creq = {}
            if _creq.get("go") in ("dvr", "seek") and _win_sw and (cur_src == "win" or _creq.get("go") == "dvr"):
                # A point of the window over the recording: a seek of it once it is playing, and
                # otherwise the load that moves the cast into it.
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                try:
                    if cur_src == "win":
                        log(f"cast: moving to t={int(_t)}s within the window")
                        _window_move(t=_t)
                    else:
                        cur_src = "win"
                        try:
                            with open(PROXY_SEEK_FILE, "w", encoding="utf-8") as _sf:
                                _sf.write("replay")
                        except OSError:
                            pass
                        log(f"cast: moving into the window over the recording at t={int(_t)}s")
                        _play(_win_sw, _ct_load, title=_title, stream_type="LIVE", current_time=_t)
                        last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "dvr" and dvr_url_sw:
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                cur_src = "dvr"
                log(f"cast: rewinding onto the recording at t={int(_t)}s")
                try:
                    _play(dvr_url_sw, "application/x-mpegurl", title=_title,
                                  stream_type="BUFFERED", current_time=_t)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: rewind load failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "behind" and cur_src == "win" and _win_sw:
                # A distance from the edge of the window over the recording; 0 is its edge.
                try:
                    _bk = max(0.0, float(_creq.get("behind") or 0))
                except (TypeError, ValueError):
                    _bk = 0.0
                log(f"cast: moving to {_bk / 3600:.1f}h behind the window's edge")
                try:
                    _window_move(behind=_bk)
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "behind" and _REPLAY["anchor"]:
                # A point in the window on offer, named by its distance from the edge. The window
                # travels with the broadcast, so the same distance means a later moment each time it
                # is asked for, which is what a viewer watching an hour back expects to stay at.
                try:
                    _bk = max(0.0, float(_creq.get("behind") or 0))
                except (TypeError, ValueError):
                    _bk = 0.0
                log(f"cast: moving to {_bk / 3600:.1f}h behind the edge")
                if _ver_at_least((slc.last or {}).get("ver"), (1, 36)):
                    # The receiver turns the distance into a position against the live range it
                    # holds and seeks the load it is playing, so nothing reloads.
                    try:
                        slc.send_message({"type": "behind", "s": _bk})
                    except Exception as e:
                        log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
                else:
                    # An older receiver gets the window loaded again, opening that far from its edge.
                    _dur = _REPLAY["anchor"]["dur"]
                    _span = max(1, int(round(_REPLAY["window"] / _dur)))
                    _kw = {"current_time": max(0.0, _span * _dur - _bk)} if _bk > 0 else {}
                    try:
                        _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type,
                                      **_kw)
                        last_load_at = time.monotonic()
                    except Exception as e:
                        log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "seek":
                try:
                    _t = max(0.0, float(_creq.get("t") or 0))
                except (TypeError, ValueError):
                    _t = 0.0
                _sk_url = dvr_url_sw if (cur_src == "dvr" and dvr_url_sw) else hls_url_sw
                _sk_ct = "application/x-mpegurl" if (cur_src == "dvr" and dvr_url_sw) else _ct_load
                log(f"cast: moving to t={int(_t)}s within this cast")
                try:
                    _play(_sk_url, _sk_ct, title=_title, stream_type="BUFFERED",
                                  current_time=_t)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: move failed: {type(e).__name__}: {str(e)[:60]}")
            elif _creq.get("go") == "live":
                if cur_src == "win" and not _win_open:
                    _safe_unlink(PROXY_SEEK_FILE)    # the low-latency live has no window to move through
                cur_src = "live"
                log("cast: back to the live edge")
                try:
                    _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type)
                    last_load_at = time.monotonic()
                except Exception as e:
                    log(f"cast: live load failed: {type(e).__name__}: {str(e)[:60]}")
        # A rewound cast that reaches the end of its snapshot has caught up with the broadcast, so
        # carry on at the edge. The watchdog above handles the failing case; this one is a clean finish,
        # meaning idle with no fresh fatal error.
        if (cur_src == "dvr" and st == "idle" and not _start_in_dvr
                and (time.monotonic() - last_load_at) > 15
                and not (err and err.startswith("shaka/") and err_changed_at
                         and (time.monotonic() - err_changed_at) < 30)):
            cur_src = "live"
            log("cast: recording caught up; back to the live edge")
            try:
                _play(hls_url_sw, _ct_load, title=_title, stream_type=_stream_type)
                last_load_at = time.monotonic()
            except Exception as e:
                log(f"cast: live load failed: {type(e).__name__}: {str(e)[:60]}")
        if slc.last:
            stalls = int(slc.last.get("stalls") or 0)
            if stalls > last_stalls:
                log(f"cast: receiver stall (#{stalls}, state {st})")
                last_stalls = stalls
            tele += 1
            if tele >= 7:          # ~ every 10s
                tele = 0
                log(f"cast: telemetry rx={slc.last.get('ver')} state={st} buf={slc.last.get('buf')}s "
                    f"t={slc.last.get('t')} cov={slc.last.get('cov')} b0={slc.last.get('b0')} "
                    f"pa={slc.last.get('pa')} rs={slc.last.get('rs')} nl={slc.last.get('nl')} ip={slc.last.get('ip')} want={slc.last.get('want')} lsr={slc.last.get('lsr')} "
                    f"stalls={stalls} err={slc.last.get('err')}"
                    + "".join(f" {k}={slc.last.get(k)}" for k in ("fs", "ae", "keys", "pr", "cmds", "gd", "rej", "sh") if slc.last.get(k) is not None))

    _quit()
    if httpd:
        httpd.shutdown()
    if _yt_ff:
        try:
            _yt_ff.terminate()
        except Exception:
            pass
    if _tc_state and _tc_state.get("proc") is not None:
        try:
            _tc_state["proc"].terminate()   # the seek-restarted encoder, when one replaced _yt_ff
        except Exception:
            pass
    if _yt_dl:
        try:
            _yt_dl.terminate()
        except Exception:
            pass
    if _yt_dir:
        shutil.rmtree(_yt_dir, ignore_errors=True)
    _safe_unlink(PIDFILE)
    clear_cast_state()
    os._exit(0)

def run_proxy(args):
    event("proxy-start")
    control_url = _dlna_control_for(args.tv, getattr(args, "dlna_control", ""))
    if not control_url:
        event("device-unavailable")
        # Nothing to drive: the set is off, on another network, or serves its description somewhere
        # discovery did not find. The cast ends here with an error the popup picks up.
        log(f"dlna: {args.tv} serves no device description discovery can reach; is the TV on and on this network?")
        try:
            with open(PROXY_ERR_FILE, "w", encoding="utf-8") as _ef:
                json.dump({"code": 503, "ts": time.time()}, _ef)
        except OSError:
            pass
        _safe_unlink(PIDFILE)
        clear_cast_state()
        os._exit(1)
    log(f"TV AVTransport: {control_url}")

    if not args.managed:
        kill_previous_proxy()  # standalone re-run resyncs to live edge (control server does this itself)
    _arm_pidfile_cleanup()
    ip = lan_ip(args.tv)
    global _caption
    if args.captions:
        try:
            with open(CAPTIONS, "rb") as file:
                _caption = file.read(SUBTITLE_BODY_LIMIT)
        except OSError:
            event("caption-read-failed")
        _safe_unlink(CAPTIONS)
    local_url = f"http://{ip}:{args.port}/live.ts"
    sl_flags = ["--hls-live-edge", str(args.live_edge),
                "--hls-segment-stream-data",
                "--stream-segment-threads", str(args.threads),
                "--hls-playlist-reload-time", "live-edge",
                "--ringbuffer-size", args.ringbuffer]
    # a sniffed direct media URL (from the extension) takes precedence over resolving the page;
    # prefix the protocol plugin so streamlink uses it regardless of the URL's extension/query.
    src_kind = getattr(args, "src_kind", "")
    src_vod = bool(getattr(args, "src_vod", False))
    target = _proto_target(args.media_url, src_kind) if args.media_url else args.url
    extra_sl = []
    # replay headers arrive via env (SLC_HEADERS, set by the control server) or --add-header
    # (standalone CLI). Route them through a private 0600 --config file so a Cookie never
    # sits in this process's or streamlink's argv (/proc/<pid>/cmdline is world-readable).
    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(args.add_header or [])
    cfg = _write_header_config(hdrs)
    if cfg:
        extra_sl += ["--config", cfg]
        atexit.register(lambda p=cfg: _safe_unlink(p))
    if args.insecure:
        extra_sl += ["--http-no-ssl-verify"]
    # For sniffed HLS VODs or disguised-extension HLS playlists (e.g. .jpg/.png + fMP4),
    # pull directly with ffmpeg and remux to MPEG-TS so DLNA TVs can decode them cleanly
    # and support pause + time-based seeking (TimeSeekRange.dlna.org).
    event("source-check")
    _ff = _ffmpeg_bin()
    direct_cmd_fn = None
    burn = getattr(args, "burn_subtitles", None)
    vod_dur = 0.0
    if _ff and args.media_url and src_kind == "hls" and (src_vod or ".m3u8" not in args.media_url.lower()):
        encoder = _dash_encoder(_ff) if burn else None
        direct_cmd_fn = lambda seek_s=0.0: _ffmpeg_hls_cmd(
            _ff, args.media_url, hdrs, seek_s, burn=burn, encoder=encoder, quality=args.quality)
        if src_vod:
            vod_dur = float(_hls_duration(args.media_url, _parse_hdr_pairs(hdrs)) or 0.0)
    elif _ff and target.startswith("dash://") and args.media_url:
        manifest = _fetch_playlist(args.media_url, _parse_hdr_pairs(hdrs))
        vod_dur = _dash_duration(manifest)
        if vod_dur:
            src_vod = True
            src_kind = "dash"
            tracks = _dash_tracks(manifest, args.quality)
            src_height = _dash_selected_height(manifest, tracks[0])
            encoder = _dash_encoder(_ff) if burn or tracks[2] else None
            event("dash-encoder", hardware=encoder in ("h264_vaapi", "h264_qsv"), transcode=bool(encoder))
            dash_cfg = {"url": args.media_url, "tracks": tracks, "encoder": encoder, "fast_probe": True}
            direct_cmd_fn = lambda seek_s=0.0: _ffmpeg_hls_cmd(
                _ff, dash_cfg["url"], hdrs, seek_s, dash=True,
                tracks=dash_cfg["tracks"], encoder=dash_cfg["encoder"],
                quality=args.quality, src_height=src_height, fast_probe=dash_cfg["fast_probe"], burn=burn)
            event("dash-vod", duration=vod_dur)
    # YouTube's live segments carry no PCR clock, and a television's demuxer may not play such a
    # stream for long; rewritten through ffmpeg on the way, the stream gets a clock and regular
    # tables with the same codecs.
    _remux = _ff if (not direct_cmd_fn and any(h in (args.url or "") for h in ("youtube.com", "youtu.be"))) else None
    httpd = ThreadingHTTPServer((ip, args.port), make_handler(target, args.quality, sl_flags, extra_sl, tv=args.tv,
                                                              remux=_remux or "", direct_cmd_fn=direct_cmd_fn,
                                                              is_vod=src_vod, duration=vod_dur))
    httpd.caption_base = local_url
    httpd.dash_buffer = None
    httpd.manifest_server = None
    if src_kind == "dash" and direct_cmd_fn:
        httpd.dash_lock = threading.Lock()
        httpd.prepared = None
        httpd.dash_seek = 0
        # Always serve the already-fetched MPD locally with Content-Length (pruned to the selected
        # video + audio tracks when safe), avoiding FFmpeg's chunked-MPD exit 251 and multi-track probes.
        httpd.manifest_server, dash_cfg["url"] = _serve_dash_manifest(
            manifest, args.media_url, track_indices=(tracks[0], tracks[1]))
        if getattr(httpd.manifest_server, "pruned", False):
            dash_cfg["tracks"] = (0, 0, tracks[2], tracks[3])
            event("dash-manifest-pruned")
        httpd.dash_buffer = _DashBuffer(direct_cmd_fn(), start_sec=0.0)
        ready = httpd.dash_buffer.prime()
        if not ready:
            httpd.dash_buffer.close()
            event("dash-manifest-retry")
            # Fallback #1: unpruned fixed-length MPD + full probe (and alternate encoder if VAAPI failed).
            if httpd.manifest_server:
                try:
                    httpd.manifest_server.shutdown()
                    httpd.manifest_server.server_close()
                except Exception:
                    pass
            httpd.manifest_server, dash_cfg["url"] = _serve_dash_manifest(manifest, args.media_url)
            dash_cfg["tracks"] = tracks
            dash_cfg["fast_probe"] = False
            if dash_cfg["encoder"] == "h264_vaapi":
                alt_enc = _dash_encoder(_ff, skip=("h264_vaapi",))
                if alt_enc:
                    dash_cfg["encoder"] = alt_enc
            httpd.dash_buffer = _DashBuffer(direct_cmd_fn(), start_sec=0.0)
            ready = httpd.dash_buffer.prime()
        if not ready:
            httpd.dash_buffer.close()
            if httpd.manifest_server:
                try:
                    httpd.manifest_server.shutdown()
                    httpd.manifest_server.server_close()
                except Exception:
                    pass
            event("dash-start-failed")
            httpd.server_close()
            return
        # Don't let a recovered startup retry flag later playback as a source fault.
        _PUSH["failed"] = False
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    log(f"live HTTP server at {local_url} (live-edge={args.live_edge}, quality={args.quality}"
        + (f", ffmpeg {src_kind}->mpegts VOD dur={vod_dur:.0f}s" if (direct_cmd_fn and vod_dur > 0)
           else (", ffmpeg HLS->mpegts" if direct_cmd_fn else (", remuxed with a clock" if _remux else ""))) + ")")
    _safe_unlink(PROXY_CTL_FILE)
    _safe_unlink(PROXY_STATE_FILE)
    if direct_cmd_fn and vod_dur > 0:
        try:
            with open(PROXY_SEEK_FILE, "w", encoding="utf-8") as _sf:
                _sf.write("dash" if src_kind == "dash" else "vod")
        except OSError:
            pass

    def _publish_tv_state(st_val, pos_val, dur_val):
        try:
            tmp = PROXY_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "state": st_val, "pos": pos_val, "dur": dur_val, "ts": time.time()}, f)
            os.replace(tmp, PROXY_STATE_FILE)
        except OSError:
            pass

    event("tv-connect")
    try:
        set_and_play(control_url, local_url, args.title or f"LIVE: {args.url}", duration=vod_dur)
    except Exception:
        event("device-unavailable")
        if httpd.dash_buffer:
            httpd.dash_buffer.close()
        raise
    log("pushed (live). Ctrl+C stops the server and playback.")
    if not getattr(args, "no_awake", False):
        _held = _keep_awake(f"Casting to {args.tv}")
        log(f"keeping the computer awake ({_held})" if _held
            else "could not ask the system to stay awake; it may sleep during the cast")
    played, gone, retries = False, 0, 0
    last_pos = 0.0
    last_active = ""
    loss = False
    event("cast-start", duration=vod_dur)
    DLNA_MAX_RETRIES = 3
    ctl_mtime = 0.0
    init_start_at = float(args.start_at) if (vod_dur > 0 and getattr(args, "start_at", -1.0) >= 1.0) else None
    pending_seek = init_start_at
    resume_pending = init_start_at is not None

    # Non-blocking async DASH seek coordinator (newest seek wins, cancels previous warmer immediately).
    seek_lock = threading.Lock()
    seek_state = {
        "gen": 0, "target": None, "t0": 0.0, "active_warm": None,
        "ready_gen": 0, "sent_gen": 0, "sent_target": None, "sent_t0": 0.0,
        "resume_retries": 0, "stopped": False,
    }

    def _cancel_active_warm_locked():
        w = seek_state.get("active_warm")
        if w is not None:
            seek_state["active_warm"] = None
            try:
                w.close()
            except Exception:
                pass

    def _launch_dash_seek(target_s, *, is_resume=False, send_when_ready=True):
        """Warm target_s asynchronously (or hit RAM in <1ms) without blocking TV polling."""
        target_i = int(round(target_s))
        t0 = time.monotonic()
        with seek_lock:
            if seek_state["stopped"]:
                return
            seek_state["gen"] += 1
            my_gen = seek_state["gen"]
            seek_state["target"] = target_i
            seek_state["t0"] = t0
            _cancel_active_warm_locked()
        event("seek-queued", gen=my_gen, pos=target_i)

        def _worker():
            # 1. Check PTS/IDR-indexed RAM buffer first -> instant seek (<1ms, zero FFmpeg spawn!)
            ram_hit = None
            with httpd.dash_lock:
                buf = httpd.dash_buffer
                if buf is not None and target_i > 0:
                    ram_hit = buf.find_ram_seek(target_i)
            if ram_hit is not None:
                event("seek-ram-hit", gen=my_gen, pos=target_i, ms=round((time.monotonic() - t0) * 1000, 1))
            else:
                event("seek-warm-start", gen=my_gen, pos=target_i, ms=round((time.monotonic() - t0) * 1000, 1))
                warm = _DashBuffer(direct_cmd_fn(target_i), start_sec=float(target_i))
                with seek_lock:
                    if seek_state["gen"] != my_gen or seek_state["stopped"]:
                        warm.close()
                        return
                    seek_state["active_warm"] = warm
                ok_prime = warm.prime()
                with seek_lock:
                    if seek_state["active_warm"] is warm:
                        seek_state["active_warm"] = None
                    stale = (seek_state["gen"] != my_gen or seek_state["stopped"])
                if stale:
                    warm.close()
                    return
                if not ok_prime:
                    warm.close()
                    event("seek-warm-timeout", gen=my_gen, pos=target_i, ms=round((time.monotonic() - t0) * 1000, 1))
                    event("seek-not-ready", pos=target_i)
                    # Don't silently discard a timed-out initial resume; retry once with full probe.
                    if is_resume:
                        with seek_lock:
                            can_retry = (seek_state["resume_retries"] < 1 and seek_state["gen"] == my_gen
                                         and not seek_state["stopped"])
                            if can_retry:
                                seek_state["resume_retries"] += 1
                        if can_retry:
                            _launch_dash_seek(target_i, is_resume=True, send_when_ready=send_when_ready)
                    return
                event("seek-warm-ready", gen=my_gen, pos=target_i, blocks=warm.end,
                      ms=round((time.monotonic() - t0) * 1000, 1))
                with httpd.dash_lock:
                    if httpd.prepared:
                        httpd.prepared[1].close()
                    httpd.prepared = (target_i, warm)
            with seek_lock:
                if seek_state["gen"] != my_gen or seek_state["stopped"]:
                    return
                seek_state["ready_gen"] = my_gen
            if not send_when_ready:
                return
            if not _same_track(control_url, local_url):
                event("seek-track-mismatch", gen=my_gen, pos=target_i, ms=round((time.monotonic() - t0) * 1000, 1))
                event("seek-not-ready", pos=target_i)
                return
            with seek_lock:
                if seek_state["gen"] != my_gen or seek_state["stopped"]:
                    return
            _hms = f"{target_i // 3600}:{(target_i % 3600) // 60:02d}:{target_i % 60:02d}"
            try:
                soap(control_url, "Seek",
                     f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{_hms}</Target>")
                with seek_lock:
                    seek_state["sent_gen"] = my_gen
                    seek_state["sent_target"] = target_i
                    seek_state["sent_t0"] = t0
                event("seek-sent", gen=my_gen, pos=target_i, ms=round((time.monotonic() - t0) * 1000, 1))
                log(f"dlna: Seek REL_TIME -> {_hms}")
            except Exception as _se:
                log(f"dlna: Seek REL_TIME -> {_hms} failed ({type(_se).__name__}: {_se})")

        threading.Thread(target=_worker, daemon=True).start()

    # Pre-warm start_at in parallel while the TV connects and probes t=0!
    if init_start_at is not None and getattr(httpd, "dash_buffer", None):
        _launch_dash_seek(init_start_at, is_resume=True, send_when_ready=False)

    tick = 0
    POLL_MOD = 20  # 20 * 0.1s = 2.0s TV SOAP poll cadence, with 0.1s seek-command responsiveness
    try:
        while True:
            time.sleep(0.1)
            tick += 1
            # Poll control file for seek requests from Chrome extension (auto-start or [Position] / [Start] button)
            if vod_dur > 0:
                try:
                    _cmt = os.path.getmtime(PROXY_CTL_FILE)
                    if _cmt != ctl_mtime:
                        ctl_mtime = _cmt
                        with open(PROXY_CTL_FILE, encoding="utf-8") as _cf:
                            _req = json.load(_cf)
                        if _req.get("go") == "seek":
                            _target = max(0.0, min(float(_req.get("t", 0.0)), max(0.0, vod_dur - 2.0)))
                            if getattr(httpd, "dash_buffer", None) and played:
                                # Kick off non-blocking warm/RAM-hit immediately without waiting for poll!
                                resume_pending = False
                                pending_seek = None
                                _launch_dash_seek(_target, is_resume=False, send_when_ready=True)
                            else:
                                pending_seek = _target
                except (OSError, ValueError, TypeError):
                    pass
            if tick % POLL_MOD != 0 and pending_seek is None:
                continue
            st = transport_state(control_url)
            if st in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                played, gone = True, 0
                if st != "TRANSITIONING":
                    last_active = st
                    loss = False
                if not vod_dur and tick % POLL_MOD == 0:
                    _publish_tv_state(st, 0.0, 0.0)
                    event(st, sent=_PUSH["sent"], queued=_PUSH["queued"])
                if vod_dur and tick % POLL_MOD == 0:
                    pos = _tv_position_info(control_url)["pos"]
                    _publish_tv_state(st, pos, vod_dur)
                    if 0 < pos <= vod_dur and st != "TRANSITIONING":
                        # Don't overwrite the saved checkpoint with initial t=0 playback while resume is pending.
                        if resume_pending and init_start_at is not None and pos < max(5.0, init_start_at - 10.0):
                            pass
                        else:
                            resume_pending = False
                            last_pos = pos
                            _checkpoint(args.url, pos, vod_dur, st, retries)
                        with seek_lock:
                            if (seek_state["sent_target"] is not None and st == "PLAYING"
                                    and abs(pos - seek_state["sent_target"]) <= 8.0):
                                event("seek-playing", gen=seek_state["sent_gen"], pos=pos,
                                      ms=round((time.monotonic() - seek_state["sent_t0"]) * 1000, 1))
                                seek_state["sent_target"] = None
                    event(st, pos=pos, duration=vod_dur, sent=_PUSH["sent"], queued=_PUSH["queued"],
                          media=round(_PUSH["media"], 1), idle=round(time.monotonic()-_PUSH.get("last",time.monotonic()),1))
            elif tick % POLL_MOD == 0:
                gone += 1
                stopped = st in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT")
                loss |= not stopped
                event("tv-stopped" if stopped else "tv-unreachable", pos=last_pos, polls=gone,
                      idle=round(time.monotonic()-_PUSH.get("last",time.monotonic()),1),
                      queued=_PUSH["queued"], source_error=bool(_PUSH.get("failed")))
                if gone < (3 if played else 10):
                    continue
                if stopped and last_active == "PLAYING" and vod_dur > 30 and last_pos >= vod_dur - 8:
                    event("completed", pos=last_pos)
                    try:
                        with open(PROXY_ENDED_FILE, "w", encoding="utf-8") as f:
                            json.dump({"url": args.url, "ts": time.time(), "dur": vod_dur, "pos": last_pos}, f)
                    except OSError:
                        pass
                    break
                # A stop alone may be the TV remote. Require evidence preceding the close.
                starved = (_PUSH.get("closed", 0) - _PUSH.get("last", 0) > 4
                           and _PUSH["queued"] < 1024 * 1024)
                fault = loss or starved or _PUSH.get("failed")
                if not stopped and gone < 12:
                    # Do not terminate an active stream just because control polling failed.
                    continue
                if (not played or retries >= DLNA_MAX_RETRIES or not _load(PREFS).get("auto", True)
                        or last_active == "PAUSED_PLAYBACK" or not fault):
                    event("session-ended", pos=last_pos, retries=retries, fault=bool(fault), starved=starved, loss=loss)
                    break
                if not stopped:
                    if time.monotonic() - _PUSH.get("last", 0) < 10:
                        continue
                    event("unreachable-timeout")
                    break
                if not _same_track(control_url, local_url):
                    event("unconfirmed-track")
                    break
                retries += 1
                event("reconnecting", attempt=retries, pos=last_pos, starved=starved, loss=loss)
                time.sleep(2 ** (retries-1))
                if (transport_state(control_url) != st or not _same_track(control_url, local_url)
                        or not _load(PREFS).get("auto", True)):
                    break
                gone = 0
                try:
                    set_and_play(control_url, local_url, args.title or "Video", duration=vod_dur)
                    pending_seek = max(0, last_pos - 3) if last_pos > 3 else None
                except Exception:
                    event("reconnect-failed")
                continue
            if pending_seek is not None and played and st in ("PLAYING", "PAUSED_PLAYBACK"):
                _s = int(round(pending_seek))
                _hms = f"{_s // 3600}:{(_s % 3600) // 60:02d}:{_s % 60:02d}"
                if getattr(httpd, "dash_buffer", None):
                    # Check if our parallel pre-warm for this exact target is already ready!
                    with httpd.dash_lock:
                        pre_ready = bool(httpd.prepared and abs(httpd.prepared[0] - _s) < 1.5)
                    with seek_lock:
                        in_flight = (seek_state["active_warm"] is not None and seek_state["target"] == _s)
                    if pre_ready:
                        pending_seek = None
                        if not _same_track(control_url, local_url):
                            event("seek-track-mismatch", pos=_s)
                            event("seek-not-ready", pos=_s)
                            continue
                        try:
                            soap(control_url, "Seek",
                                 f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{_hms}</Target>")
                            with seek_lock:
                                seek_state["sent_gen"] = seek_state["gen"]
                                seek_state["sent_target"] = _s
                                seek_state["sent_t0"] = seek_state["t0"] or time.monotonic()
                            event("seek-sent", gen=seek_state["gen"], pos=_s,
                                  ms=round((time.monotonic() - (seek_state["t0"] or time.monotonic())) * 1000, 1))
                            log(f"dlna: Seek REL_TIME -> {_hms}")
                        except Exception as _se:
                            log(f"dlna: Seek REL_TIME -> {_hms} failed ({type(_se).__name__}: {_se})")
                    elif not in_flight:
                        pending_seek = None
                        _launch_dash_seek(_s, is_resume=resume_pending, send_when_ready=True)
                    # Else: pre-warm still running in background; keep pending_seek until ready!
                else:
                    pending_seek = None
                    try:
                        soap(control_url, "Seek",
                             f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{_hms}</Target>")
                        event("seek-sent", pos=_s)
                        log(f"dlna: Seek REL_TIME -> {_hms}")
                    except Exception as _se:
                        log(f"dlna: Seek REL_TIME -> {_hms} failed ({type(_se).__name__}: {_se})")
    except KeyboardInterrupt:
        try:
            soap(control_url, "Stop", "<InstanceID>0</InstanceID>")
        except Exception:
            pass
    with seek_lock:
        seek_state["stopped"] = True
        _cancel_active_warm_locked()
    if getattr(httpd, "dash_buffer", None):
        httpd.dash_buffer.close()
        if httpd.prepared:
            httpd.prepared[1].close()
    if getattr(httpd, "manifest_server", None):
        try:
            httpd.manifest_server.shutdown()
            httpd.manifest_server.server_close()
        except Exception:
            pass
    httpd.shutdown()
    _safe_unlink(PROXY_SEEK_FILE)
    _safe_unlink(PROXY_CTL_FILE)
    _safe_unlink(PROXY_STATE_FILE)
    try:
        os.remove(PIDFILE)
    except OSError:
        pass
    clear_cast_state()   # clean auto-exit (TV stopped) -> drop the persisted cast so no phantom recovery
    os._exit(0)


def main():
    # frozen build acting as streamlink: `<exe> --__sl <streamlink args...>` -> run the bundled CLI
    if (IS_WIN or FROZEN) and len(sys.argv) > 1 and sys.argv[1] == "--__sl":
        if IS_WIN:
            # Only in the isolated CLI child. Streamlink starts its own console FFmpeg
            # when joining separate audio and video tracks.
            class QuietProcess(subprocess.Popen):
                def __init__(self, *args, **kwargs):
                    kwargs["creationflags"] = kwargs.get("creationflags", 0) | NO_WINDOW
                    super().__init__(*args, **kwargs)
            subprocess.Popen = QuietProcess
        sys.argv = ["streamlink"] + sys.argv[2:]
        from streamlink_cli.main import main as _sl_main
        sys.exit(_sl_main())

    _install_safe_url_opener()   # http(s) only for every urllib fetch (no file://, no ftp://)
    ap = argparse.ArgumentParser()
    ap.add_argument("url", nargs="?", default=DEFAULT_URL, help="stream page URL (any site streamlink supports)")
    ap.add_argument("--tv", default=DEFAULT_TV, help="DLNA renderer IP (the extension sets this per device)")
    ap.add_argument("--dlna-control", default="", help=argparse.SUPPRESS)   # the renderer's AVTransport control url, as discovered
    ap.add_argument("--quality", default="best", help="streamlink quality (best, 720p60, ...)")
    ap.add_argument("--burn-subtitles", choices=("small", "medium", "large"), help=argparse.SUPPRESS)
    ap.add_argument("--captions", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--proxy", action="store_true", help="serve as MPEG-TS via our live HTTP server")
    ap.add_argument("--port", type=int, default=8088, help="local proxy port")
    ap.add_argument("--live-edge", type=int, default=2, help="HLS segments behind live edge (1=lowest latency, default 2)")
    ap.add_argument("--threads", type=int, default=3, help="segment download threads")
    ap.add_argument("--ringbuffer", default="8M", help="streamlink ringbuffer size")
    ap.add_argument("--low-latency", action="store_true", help="aggressive: live-edge 1")
    ap.add_argument("--stop", action="store_true", help="just stop playback on the TV")
    ap.add_argument("--media-url", default="", help="direct media URL (HLS/DASH/file) to cast instead of resolving the page")
    ap.add_argument("--fallback-media", default="", help=argparse.SUPPRESS)  # sniffed sibling playlists (JSON) for the proxy's source recovery
    ap.add_argument("--dvr-start", type=float, default=-1.0, help=argparse.SUPPRESS)  # open the recording here instead of the live edge
    ap.add_argument("--start-at", type=float, default=-1.0, help=argparse.SUPPRESS)   # open a seekable VOD at this offset
    ap.add_argument("--dvr-back", type=float, default=0.0, help=argparse.SUPPRESS)    # replay a live stream from this many seconds behind its edge
    ap.add_argument("--dvr-window", type=float, default=0.0, help=argparse.SUPPRESS)  # how much of it the source itself offers
    ap.add_argument("--dvr-media", default="", help=argparse.SUPPRESS)       # recording of the ongoing broadcast (JSON), served at /dvr.m3u8 for rewinding
    ap.add_argument("--src-kind", default="", help=argparse.SUPPRESS)       # control's source classification (hls) -> skip the proxy re-probe
    ap.add_argument("--src-vod", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src-ll", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--title", default="", help="title to show on the renderer (defaults to the URL)")
    ap.add_argument("--meta", action="store_true", help=argparse.SUPPRESS)    # send title, subtitle and image with the load
    ap.add_argument("--thumb", default="", help=argparse.SUPPRESS)            # the page's own image, for that
    ap.add_argument("--others", action="store_true", help=argparse.SUPPRESS)  # let other senders on the network control the cast
    ap.add_argument("--no-awake", action="store_true", help=argparse.SUPPRESS)  # let the computer sleep during the cast
    ap.add_argument("--add-header", action="append", default=[], metavar="NAME=VALUE",
                    help="extra HTTP header for streamlink, repeatable (e.g. Referer=..., Cookie=...)")
    ap.add_argument("--insecure", action="store_true", help="don't verify TLS for the media fetch")
    ap.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)   # launched by the control server (it owns kill + pidfile)
    ap.add_argument("--kill-pid", default="", help=argparse.SUPPRESS)           # --stop: kill exactly this proxy pid (managed stop)
    ap.add_argument("--cast", action="store_true", help=argparse.SUPPRESS)      # target a Google Cast device (HLS + pychromecast)
    ap.add_argument("--cast-port", type=int, default=8009, help=argparse.SUPPRESS)
    ap.add_argument("--cast-uuid", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-name", default="", help=argparse.SUPPRESS)
    ap.add_argument("--cast-model", default="", help=argparse.SUPPRESS)
    ap.add_argument("--serve", action="store_true", help="run the local control server for the browser extension")
    ap.add_argument("--control-port", type=int, default=9988, help="control server port (localhost)")
    ap.add_argument("--remote-port", type=int, default=None, help="LAN phone remote port (default 9989)")
    ap.add_argument("--no-remote", action="store_true", help="disable the LAN phone remote listener")
    args = ap.parse_args()
    if args.low_latency:
        args.live_edge = 1

    if args.serve:
        rp = -1 if args.no_remote else args.remote_port
        serve_control(args.control_port, remote_port=rp)
    elif args.stop:
        run_stop(args)
    elif args.cast:
        run_cast(args)
    elif args.proxy:
        run_proxy(args)


if __name__ == "__main__":
    main()
