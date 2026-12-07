"""Real-time Twitch Live Chat Velocity & Emote Burst Tracker (read-only anonymous IRC)."""

from __future__ import annotations

import logging
import random
import re
import socket
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

HYPE_TOKENS = (
    "kekw", "lulw", "omegalul", "pog", "based", "true", "real", "what",
    "insane", "crazy", "clip", "wtf", "bruh", "rip", "deserved", "exposed",
    "???", "!!!", "💀", "😭", "🔥", "🤯",
)

# streamer_id -> deque of (unix_ts, is_hype)
_CHAT_BUFFERS: Dict[str, Deque[Tuple[float, bool]]] = {}
_CHAT_THREADS: Dict[str, threading.Event] = {}
_CHAT_LOCK = threading.Lock()


def _extract_twitch_channel(stream_url: str, streamer_name: str) -> str:
    m = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", stream_url or "")
    if m:
        return m.group(1).lower()
    return re.sub(r"[^a-zA-Z0-9_]", "", (streamer_name or "").lower())


def _irc_worker(streamer_id: str, channel: str, stop_event: threading.Event) -> None:
    nick = f"justinfan{random.randint(10000, 99999)}"
    while not stop_event.is_set():
        sock: Optional[socket.socket] = None
        try:
            sock = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=15)
            sock.settimeout(5.0)
            sock.sendall(f"NICK {nick}\r\nJOIN #{channel}\r\n".encode("utf-8"))
            logger.info("Connected Twitch chat tracker for #%s (%s)", channel, streamer_id[:8])
            buf = ""
            while not stop_event.is_set():
                try:
                    chunk = sock.recv(4096).decode("utf-8", errors="ignore")
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while "\r\n" in buf:
                    line, buf = buf.split("\r\n", 1)
                    if line.startswith("PING "):
                        sock.sendall(f"PONG {line[5:]}\r\n".encode("utf-8"))
                    elif " PRIVMSG #" in line:
                        msg = line.split(" PRIVMSG #", 1)[1]
                        text_part = msg.split(" :", 1)[1].lower() if " :" in msg else ""
                        is_hype = any(tok in text_part for tok in HYPE_TOKENS)
                        now = time.time()
                        with _CHAT_LOCK:
                            dq = _CHAT_BUFFERS.setdefault(streamer_id, deque(maxlen=25000))
                            dq.append((now, is_hype))
        except Exception as e:
            logger.debug("Twitch chat tracker reconnect for #%s: %s", channel, e)
        finally:
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
        if not stop_event.is_set():
            stop_event.wait(5.0)


def start_chat_tracker(streamer_id: str, platform: str, stream_url: str, streamer_name: str) -> None:
    """Start background anonymous Twitch IRC chat tracker if not already running."""
    if (platform or "").lower() != "twitch":
        return
    channel = _extract_twitch_channel(stream_url, streamer_name)
    if not channel:
        return
    with _CHAT_LOCK:
        if streamer_id in _CHAT_THREADS and not _CHAT_THREADS[streamer_id].is_set():
            return
        stop_ev = threading.Event()
        _CHAT_THREADS[streamer_id] = stop_ev
        _CHAT_BUFFERS.setdefault(streamer_id, deque(maxlen=25000))
    t = threading.Thread(target=_irc_worker, args=(streamer_id, channel, stop_ev), daemon=True)
    t.start()


def stop_chat_tracker(streamer_id: str) -> None:
    with _CHAT_LOCK:
        ev = _CHAT_THREADS.pop(streamer_id, None)
        if ev:
            ev.set()


def get_chat_velocity_window(
    streamer_id: str,
    window_start_ts: float,
    window_end_ts: float,
    delay_offset_s: float = 3.0,
) -> Dict[str, Any]:
    """Compute chat velocity, spike ratio, hype density, and peak MM:SS offsets for a stream window."""
    with _CHAT_LOCK:
        events = list(_CHAT_BUFFERS.get(streamer_id, ()))

    if len(events) < 10:
        return {
            "available": False,
            "msgs_per_sec": 0.0,
            "baseline_mps": 0.0,
            "spike_ratio": 1.0,
            "hype_ratio": 0.0,
            "chat_spike_score": 50.0,
            "peak_offsets": [],
        }

    adj_start = window_start_ts + delay_offset_s
    adj_end = window_end_ts + delay_offset_s
    win_dur = max(1.0, adj_end - adj_start)

    win_events = [(ts, h) for ts, h in events if adj_start <= ts <= adj_end]
    base_start = max(events[0][0], adj_end - 900.0)
    base_dur = max(10.0, adj_end - base_start)
    base_events = [e for e in events if base_start <= e[0] <= adj_end]

    mps = len(win_events) / win_dur
    baseline_mps = max(0.15, len(base_events) / base_dur)
    spike_ratio = round(mps / baseline_mps, 2)
    hype_hits = sum(1 for _, h in win_events if h)
    hype_ratio = round(hype_hits / max(1, len(win_events)), 2)

    # 5-second bins to find exact chat explosion peaks
    bins: Dict[int, int] = {}
    for ts, h in win_events:
        b = int((ts - adj_start) // 5) * 5
        bins[b] = bins.get(b, 0) + (2 if h else 1)

    top_bins = sorted(bins.items(), key=lambda x: -x[1])[:3]
    peak_offsets: List[str] = []
    for sec, _ in top_bins:
        m, s = divmod(max(0, sec), 60)
        peak_offsets.append(f"{m:02d}:{s:02d}")

    # Map spike_ratio (1.0 -> 45, 2.0 -> 72, 3.0+ -> 95) + hype_ratio bonus
    raw_score = 40.0 + min(45.0, max(0.0, (spike_ratio - 0.8) * 24.0)) + min(15.0, hype_ratio * 35.0)
    chat_spike_score = round(max(0.0, min(100.0, raw_score)), 1)

    return {
        "available": True,
        "msg_count": len(win_events),
        "msgs_per_sec": round(mps, 2),
        "baseline_mps": round(baseline_mps, 2),
        "spike_ratio": spike_ratio,
        "hype_ratio": hype_ratio,
        "chat_spike_score": chat_spike_score,
        "peak_offsets": peak_offsets,
    }
