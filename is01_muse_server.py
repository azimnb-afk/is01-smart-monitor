#!/usr/bin/env python3
"""
Standalone Echo-Muse + OneSeg + Mac Activity Monitor dashboard server
designed specifically for SHARP IS01 (Android 1.6 WebKit, 854x480 landscape,
physical QWERTY keyboard).

Does NOT modify existing local.android-dashboard or ASUS_Z00AD setup.
Run with:
  python3 is01_muse_server.py
"""

import argparse
import asyncio
import audioop
import datetime
import html as htmllib
import io
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs
import wave

import aiohttp
from aiohttp import web, WSMsgType

SCRIPT_DIR = Path(__file__).resolve().parent
ASSETS_DIR = SCRIPT_DIR / "assets"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from carplay_manager import CarPlayManager
IS01_SERIAL = os.environ.get("IS01_SERIAL", "").strip()
WEATHER_LAT = os.environ.get("WEATHER_LAT", "35.6812")
WEATHER_LON = os.environ.get("WEATHER_LON", "139.7671")
WEATHER_PLACE = os.environ.get("WEATHER_PLACE", "東京")
AVATAR_NAME = os.environ.get("AVATAR_NAME", "Muse")

def _adb_cmd(*args):
    return (["adb", "-s", IS01_SERIAL] if IS01_SERIAL else ["adb"]) + list(args)

_android_scripts_env = os.environ.get("MUSE_ANDROID_SCRIPTS", "").strip()
ANDROID_SCRIPTS = Path(_android_scripts_env) if _android_scripts_env else None
if ANDROID_SCRIPTS and ANDROID_SCRIPTS.is_dir() and str(ANDROID_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(ANDROID_SCRIPTS))

# Optional imports from existing Muse stack (graceful fallback if unavailable)
try:
    from muse_connection import paired_session
    from muse_reply import send_text_and_wait
    from muse_tts import VOICES, irodori_wav, load_voice, voicevox_wav
    from muse_mac_audio import MacAudioOutput, make_chime_wav, resolve_audio_devices
    HAS_MUSE_SDK = True
except Exception as exc:
    logging.warning("Muse SDK import skipped: %s", exc)
    HAS_MUSE_SDK = False
    VOICES = {}
    make_chime_wav = None

JST = datetime.timezone(datetime.timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]

WMO_WEATHER = {
    0: "快晴",
    1: "晴れ",
    2: "薄曇り",
    3: "くもり",
    45: "霧",
    48: "濃霧",
    51: "弱い霧雨",
    53: "霧雨",
    55: "強い霧雨",
    61: "小雨",
    63: "雨",
    65: "強い雨",
    71: "小雪",
    73: "雪",
    75: "大雪",
    80: "にわか雨",
    81: "やや強い雨",
    82: "激しい雨",
    95: "雷雨",
}

EPG_CHANNELS = [
    (1, 27, 1, "NHK総合"),
    (2, 26, 2, "NHK Eテレ"),
    (3, 25, 4, "日本テレビ"),
    (4, 24, 5, "テレビ朝日"),
    (5, 22, 6, "TBS"),
    (6, 23, 7, "テレビ東京"),
    (7, 21, 8, "フジテレビ"),
    (8, 16, 9, "TOKYO MX"),
]


def _make_is01_chime_wav(rate=24000):
    import math
    notes = [(880.0, 0.11), (1174.66, 0.15)]
    frames = bytearray()
    for freq, dur in notes:
        total = int(rate * dur)
        fade = max(1, int(rate * 0.012))
        for i in range(total):
            env = 1.0
            if i < fade:
                env = i / float(fade)
            elif i > total - fade:
                env = (total - i) / float(fade)
            val = math.sin(2.0 * math.pi * freq * (i / float(rate))) * 0.65 * env
            sample = max(-32767, min(32767, int(val * 32767.0)))
            frames.extend(struct.pack("<h", sample))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


class TimedCache:
    def __init__(self, ttl):
        self.ttl = ttl
        self.value = None
        self.updated_at = 0.0

    def valid(self):
        return self.value is not None and (time.monotonic() - self.updated_at) < self.ttl

    def set(self, val):
        self.value = val
        self.updated_at = time.monotonic()
        return val


class IS01AudioHub:
    """Routes WAV playback either to IS01 AudioTrack or Mac SONY:SRS-X1."""

    def __init__(self):
        self.output_target = "is01"  # "is01" or "mac"
        self._queue = asyncio.Queue()
        self._pending = {}
        self._next_id = 0
        self._waiters = 0
        self._last_poll_at = 0.0
        self._play_lock = asyncio.Lock()

    def set_target(self, target):
        self.output_target = "mac" if target == "mac" else "is01"
        return self.output_target

    def has_client(self):
        return self._waiters > 0 or (time.monotonic() - self._last_poll_at) < 30.0

    def to_dict(self):
        return {
            "target": self.output_target,
            "client_connected": self.has_client(),
            "waiters": self._waiters,
        }

    def wav_to_pcm_24k(self, wav_bytes):
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            ch = w.getnchannels()
            sw = w.getsampwidth()
            rate = w.getframerate()
            pcm = w.readframes(w.getnframes())
        if sw != 2:
            pcm = audioop.lin2lin(pcm, sw, 2)
        if ch == 2:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        elif ch > 2:
            pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
        if rate != 24000 and rate > 0:
            pcm, _ = audioop.ratecv(pcm, 2, 1, rate, 24000, None)
            rate = 24000
        return pcm, rate

    async def play_on_mac(self, wav_bytes):
        try:
            if HAS_MUSE_SDK:
                info = await asyncio.to_thread(resolve_audio_devices, "SONY:SRS-X1")
                if info and info.get("output_index") is not None:
                    out = MacAudioOutput()
                    await asyncio.to_thread(out.play_wav, wav_bytes, info)
                    return True
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(wav_bytes)
                wav_path = tf.name
            try:
                proc = await asyncio.create_subprocess_exec("afplay", wav_path)
                await proc.wait()
                return proc.returncode == 0
            finally:
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass
        except Exception as exc:
            logging.warning("Mac audio playback failed: %s", exc)
            return False

    async def play_wav(self, wav_bytes, wait_done=True):
        if not wav_bytes:
            return False
        if self.output_target == "is01" and self.has_client():
            try:
                pcm, rate = await asyncio.to_thread(self.wav_to_pcm_24k, wav_bytes)
            except Exception as exc:
                logging.warning("WAV convert failed: %s", exc)
                return await self.play_on_mac(wav_bytes)
            if not pcm:
                return False
            self._next_id += 1
            aid = str(self._next_id)
            ev = asyncio.Event()
            if wait_done:
                self._pending[aid] = ev
            await self._queue.put((aid, pcm, rate))
            if not wait_done:
                return True
            timeout = max(4.0, (len(pcm) / (rate * 2.0)) + 5.0)
            try:
                await asyncio.wait_for(ev.wait(), timeout=timeout)
                return True
            except asyncio.TimeoutError:
                logging.warning("IS01 audio playback timed out id=%s", aid)
                self._pending.pop(aid, None)
                return False
        return await self.play_on_mac(wav_bytes)

    async def next_audio(self, wait_sec=20.0):
        self._waiters += 1
        self._last_poll_at = time.monotonic()
        try:
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=wait_sec)
                self._last_poll_at = time.monotonic()
                return item
            except asyncio.TimeoutError:
                self._last_poll_at = time.monotonic()
                return None
        finally:
            self._waiters = max(0, self._waiters - 1)

    def mark_done(self, aid):
        ev = self._pending.pop(str(aid), None)
        if ev is not None:
            ev.set()


class IS01MicVoiceBridge:
    """Streams IS01 built-in mic (micstream) to ws://127.0.0.1:8093/audio."""

    SERIAL = IS01_SERIAL
    PID_FILE = SCRIPT_DIR / ".is01tv_managed.pid"
    MIC_PORT = 15559
    MIC_BIN_LOCAL = SCRIPT_DIR / "micstream"
    MIC_BIN_REMOTE = "/data/local/tmp/micstream"

    def __init__(self, muse_client, audio_hub):
        self.muse = muse_client
        self.audio_hub = audio_hub
        self.enabled = False
        self.connected = False
        self.state = "off"
        self.transcript = ""
        self.voice = "noa"
        self.last_error = ""
        self.gain = 4.0
        self.level_pct = 0
        self._mute_until = 0.0
        self._chime_wav = None
        try:
            self._chime_wav = _make_is01_chime_wav(rate=24000)
        except Exception:
            self._chime_wav = None
        self._task = None
        self._mic_proc = None
        self._lock = asyncio.Lock()

    def set_gain(self, gain):
        try:
            g = float(gain)
        except (TypeError, ValueError):
            g = 4.0
        if g <= 2.5:
            self.gain = 2.0
        elif g >= 6.0:
            self.gain = 8.0
        else:
            self.gain = 4.0
        return self.gain

    def to_dict(self):
        return {
            "enabled": self.enabled,
            "connected": self.connected,
            "state": self.state,
            "gain": self.gain,
            "level": self.level_pct,
            "error": self.last_error,
        }

    async def set_enabled(self, on):
        async with self._lock:
            on = bool(on)
            if on == self.enabled:
                if on and (self._task is None or self._task.done()):
                    self._task = asyncio.create_task(self._run_loop())
                return self.to_dict()
            self.enabled = on
            if on:
                self.last_error = ""
                self._task = asyncio.create_task(self._run_loop())
            else:
                if self._task and not self._task.done():
                    self._task.cancel()
                    await asyncio.gather(self._task, return_exceptions=True)
                self._task = None
                self.connected = False
                self.state = "off"
                self.level_pct = 0
                await asyncio.to_thread(self._cleanup_mic_sync)
            return self.to_dict()

    def _adb_ok_sync(self):
        try:
            r = subprocess.run(
                _adb_cmd("get-state"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            return r.returncode == 0
        except Exception:
            return False

    def _kill_remote_mic_sync(self):
        try:
            out = subprocess.check_output(
                _adb_cmd("shell", "ps"),
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            for line in out.splitlines():
                if "micstream" in line:
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        subprocess.run(
                            _adb_cmd("shell", "kill " + parts[1]),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3,
                        )
        except Exception:
            pass

    def _ensure_mic_binary_sync(self):
        if not self.MIC_BIN_LOCAL.is_file():
            return False
        local_sz = str(self.MIC_BIN_LOCAL.stat().st_size)
        try:
            ls_out = subprocess.check_output(
                _adb_cmd("shell", "ls -l " + self.MIC_BIN_REMOTE),
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            parts = ls_out.strip().split()
            if len(parts) >= 4 and parts[3] == local_sz:
                return True
        except Exception:
            pass
        try:
            subprocess.check_call(
                _adb_cmd("push", str(self.MIC_BIN_LOCAL), self.MIC_BIN_REMOTE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            subprocess.check_call(
                _adb_cmd("shell", "chmod 755 " + self.MIC_BIN_REMOTE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            return True
        except Exception:
            return False

    def _start_mic_sync(self):
        self._kill_remote_mic_sync()
        if not self._ensure_mic_binary_sync():
            return None, "micstream missing"
        try:
            subprocess.check_call(
                _adb_cmd("forward", "tcp:%d" % self.MIC_PORT, "tcp:%d" % self.MIC_PORT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            proc = subprocess.Popen(
                _adb_cmd("shell", self.MIC_BIN_REMOTE),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return proc, ""
        except Exception as exc:
            return None, str(exc)[:80]

    def _cleanup_mic_sync(self):
        proc = self._mic_proc
        self._mic_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._kill_remote_mic_sync()
        try:
            subprocess.run(
                _adb_cmd("forward", "--remove", "tcp:%d" % self.MIC_PORT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass

    async def _send_pcm_loop(self, reader, ws):
        while self.enabled and not ws.closed:
            pcm = await reader.readexactly(2048)
            avg = audioop.avg(pcm, 2)
            centered = audioop.bias(pcm, 2, -avg) if avg else pcm
            peak = audioop.max(centered, 2)
            eff_gain = min(self.gain, 26000.0 / peak) if peak > 0 else self.gain
            boosted = audioop.mul(centered, 2, eff_gain)
            rms = audioop.rms(boosted, 2)
            self.level_pct = min(100, int(rms / 25.0))
            if self.state in ("waiting", "recording") and time.monotonic() >= self._mute_until:
                await ws.send_bytes(boosted)

    async def _recv_ws_loop(self, ws):
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                etype = data.get("type")
                if etype == "state":
                    new_state = str(data.get("state") or "off")
                    prev = self.state
                    self.state = new_state
                    if new_state == "recording" and prev != "recording" and self._chime_wav:
                        self._mute_until = time.monotonic() + 0.50
                        asyncio.create_task(self.audio_hub.play_wav(self._chime_wav, wait_done=False))
                elif etype == "transcript":
                    txt = str(data.get("text") or "")
                    self.transcript = txt
                    if txt:
                        self.muse.transcript = txt
                elif etype == "voice":
                    self.voice = str(data.get("voice") or self.voice)
                elif etype == "error":
                    self.last_error = str(data.get("code") or "")
            elif msg.type == WSMsgType.BINARY:
                self.state = "speaking"
                try:
                    await self.audio_hub.play_wav(msg.data, wait_done=True)
                except Exception as exc:
                    logging.warning("IS01 reply play failed: %s", exc)
                self._mute_until = time.monotonic() + 0.4
                if not ws.closed:
                    await ws.send_str("played")
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSED):
                break

    async def _run_loop(self):
        url = "ws://127.0.0.1:8093/audio"
        headers = {"Origin": "http://127.0.0.1:8091"}
        while self.enabled:
            writer = None
            try:
                if not await asyncio.to_thread(self._adb_ok_sync):
                    self.last_error = "IS01未接続"
                    await asyncio.sleep(3.0)
                    continue
                proc, err = await asyncio.to_thread(self._start_mic_sync)
                if proc is None:
                    self.last_error = err or "mic_start_failed"
                    await asyncio.sleep(3.0)
                    continue
                self._mic_proc = proc
                await asyncio.sleep(0.45)
                if proc.poll() is not None:
                    self.last_error = "micstream_exited"
                    await asyncio.sleep(3.0)
                    continue

                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.MIC_PORT),
                    timeout=3.0,
                )
                hdr = await asyncio.wait_for(reader.readexactly(12), timeout=3.0)
                magic, rate, ch = struct.unpack("<4sII", hdr)
                if magic != b"PCM1" or rate != 24000 or ch != 1:
                    raise RuntimeError("bad_mic_header")

                timeout = aiohttp.ClientTimeout(total=None, sock_connect=3)
                async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                    async with session.ws_connect(url, headers=headers, max_msg_size=0, heartbeat=20) as ws:
                        self.connected = True
                        self.last_error = ""
                        self.state = "waiting"
                        logging.info("IS01 mic voice bridge connected (24kHz mono -> :8093/audio)")
                        t_send = asyncio.create_task(self._send_pcm_loop(reader, ws))
                        t_recv = asyncio.create_task(self._recv_ws_loop(ws))
                        done, pending = await asyncio.wait(
                            [t_send, t_recv],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                        for d in done:
                            exc = d.exception()
                            if exc is not None and not isinstance(exc, asyncio.CancelledError):
                                logging.info("IS01 mic bridge loop ended: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)[:80]
                logging.info("IS01 mic bridge retry: %s", self.last_error)
            finally:
                self.connected = False
                self.state = "off"
                self.level_pct = 0
                if writer is not None:
                    try:
                        writer.close()
                        await writer.wait_closed()
                    except Exception:
                        pass
                await asyncio.to_thread(self._cleanup_mic_sync)
            if self.enabled:
                await asyncio.sleep(3.0)


class MuseBridgeClient:
    """Subscribes to ws://127.0.0.1:8093/mac-audio for real-time Muse state."""

    def __init__(self, audio_hub=None):
        self.audio_hub = audio_hub
        self.state = "off"
        self.voice = "noa"
        self.device = "SONY:SRS-X1"
        self.device_connected = False
        self.mic_permission = "unknown"
        self.transcript = ""
        self.last_error = ""
        self.bridge_connected = False
        self.local_busy_state = None
        self.chat_history = []
        self._ws = None
        self._task = None
        self._chat_lock = asyncio.Lock()

    def effective_state(self):
        if self.local_busy_state:
            return self.local_busy_state
        return self.state

    def add_chat(self, user_text, reply_text, source="IS01", error=""):
        now = datetime.datetime.now(JST)
        entry = {
            "time": now.strftime("%H:%M"),
            "source": source,
            "user": user_text,
            "reply": reply_text,
            "error": error,
        }
        self.chat_history.insert(0, entry)
        if len(self.chat_history) > 6:
            self.chat_history = self.chat_history[:6]
        return entry

    def to_dict(self):
        return {
            "connected": self.bridge_connected,
            "state": self.effective_state(),
            "bridge_state": self.state,
            "voice": self.voice,
            "device": self.device,
            "device_connected": self.device_connected,
            "mic_permission": self.mic_permission,
            "transcript": self.transcript,
            "last_error": self.last_error,
            "chat_history": self.chat_history,
            "sdk_ready": HAS_MUSE_SDK,
        }

    def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def send_cmd(self, cmd):
        if cmd not in ("start", "stop"):
            return False, "invalid_cmd"
        ws = self._ws
        if ws is None or ws.closed:
            return False, "bridge_disconnected"
        try:
            await ws.send_str(cmd)
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def _apply_event(self, data):
        etype = data.get("type")
        if etype == "snapshot":
            self.state = data.get("state", self.state)
            self.voice = data.get("voice", self.voice)
            self.transcript = data.get("transcript", self.transcript)
            self.device = data.get("device", self.device)
            self.device_connected = bool(data.get("device_connected", False))
            self.mic_permission = data.get("mic_permission", self.mic_permission)
        elif etype == "state":
            self.state = data.get("state", self.state)
        elif etype == "transcript":
            self.transcript = data.get("text", "")
        elif etype == "voice":
            self.voice = data.get("voice", self.voice)
        elif etype == "device":
            self.device = data.get("device", self.device)
            self.device_connected = bool(data.get("device_connected", False))
        elif etype == "error":
            self.last_error = str(data.get("code", ""))

    async def _loop(self):
        url = "ws://127.0.0.1:8093/mac-audio"
        headers = {"Origin": "http://127.0.0.1:8091"}
        while True:
            try:
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=3)
                async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                    async with session.ws_connect(url, headers=headers, heartbeat=20) as ws:
                        self._ws = ws
                        self.bridge_connected = True
                        async for msg in ws:
                            if msg.type == WSMsgType.TEXT:
                                try:
                                    payload = json.loads(msg.data)
                                    self._apply_event(payload)
                                except Exception:
                                    pass
                            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSED):
                                break
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._ws = None
                self.bridge_connected = False
            await asyncio.sleep(3.0)

    async def chat_text(self, text, speak=True):
        if not HAS_MUSE_SDK:
            return {"ok": False, "error": "Muse SDK unavailable"}
        if self._chat_lock.locked():
            return {"ok": False, "error": "処理中です。少し待ってください。"}
        async with self._chat_lock:
            self.transcript = text
            self.last_error = ""
            self.local_busy_state = "thinking"
            try:
                async with paired_session() as (session, _node):
                    result = await send_text_and_wait(session, text, wait=75)
                reply = (result.get("reply") or "").strip()
                if not result.get("ok") or not reply:
                    err = str(result.get("error") or "no_reply")
                    self.add_chat(text, "", source="IS01", error=err)
                    return {"ok": False, "error": err}
                self.add_chat(text, reply, source="IS01")
                spoke = False
                if speak:
                    self.local_busy_state = "speaking"
                    spoke = await self._speak_reply(reply)
                return {"ok": True, "reply": reply, "spoke": spoke, "history": self.chat_history}
            except Exception as exc:
                msg = str(exc)[:120] or "chat_failed"
                self.add_chat(text, "", source="IS01", error=msg)
                return {"ok": False, "error": msg}
            finally:
                self.local_busy_state = None

    async def _speak_reply(self, text):
        try:
            voice = self.voice or load_voice()
            wav_bytes = None
            if voice == "noa" or (voice in VOICES and VOICES[voice].get("engine") == "irodori"):
                try:
                    wav_bytes = await irodori_wav(text, voice)
                except Exception:
                    wav_bytes = None
            if wav_bytes is None and voice in VOICES and VOICES[voice].get("speaker"):
                try:
                    wav_bytes = await voicevox_wav(text, voice)
                except Exception:
                    wav_bytes = None
            if wav_bytes:
                if self.audio_hub is not None:
                    return await self.audio_hub.play_wav(wav_bytes, wait_done=True)
                info = await asyncio.to_thread(resolve_audio_devices, "SONY:SRS-X1")
                if info and info.get("output_index") is not None:
                    out = MacAudioOutput()
                    await asyncio.to_thread(out.play_wav, wav_bytes, info)
                    return True
                # Fallback to afplay
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                    tf.write(wav_bytes)
                    wav_path = tf.name
                try:
                    proc = await asyncio.create_subprocess_exec("afplay", wav_path)
                    await proc.wait()
                    return proc.returncode == 0
                finally:
                    try:
                        os.unlink(wav_path)
                    except OSError:
                        pass
            # Last fallback: macOS say (Kyoko)
            proc = await asyncio.create_subprocess_exec("say", "-v", "Kyoko", text[:300])
            await proc.wait()
            return proc.returncode == 0
        except Exception:
            return False


class TvProcessManager:
    """Starts/stops managed lan_watch.sh --no-home process safely."""

    SERIAL = IS01_SERIAL
    PID_FILE = SCRIPT_DIR / ".is01tv_managed.pid"

    def __init__(self):
        self.proc = None
        self.log_fp = None
        self.lock = asyncio.Lock()
        self.last_client_seen_at = 0.0
        self._watchdog_task = None

    def touch_client(self):
        self.last_client_seen_at = time.monotonic()

    def start_watchdog(self):
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def stop_watchdog(self):
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            await asyncio.gather(self._watchdog_task, return_exceptions=True)
        self._watchdog_task = None

    async def _watchdog_loop(self):
        while True:
            await asyncio.sleep(8.0)
            if not self.is_managed_running():
                continue
            if (time.monotonic() - self.last_client_seen_at) <= 25.0:
                continue
            st = await self.probe_status(0.8)
            if st is None:
                continue
            if int(st.get("clients", 0)) == 0 and int(st.get("audioClients", 0)) == 0:
                logging.info("Watchdog: no active client for >25s; stopping managed IS01TV")
                await self.stop()

    def is_managed_running(self):
        return self.proc is not None and self.proc.poll() is None

    async def probe_status(self, timeout_sec=0.8):
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get("http://127.0.0.1:8088/api/status") as r:
                    if r.status == 200:
                        j = await r.json()
                        j["running"] = True
                        j["managed"] = self.is_managed_running()
                        return j
        except Exception:
            pass
        return None

    async def start(self, ch=25, quality="ai"):
        async with self.lock:
            cur = await self.probe_status(0.8)
            if cur is not None:
                cur["ok"] = True
                cur["already_running"] = True
                return cur

            # Clean stale reference if previously exited
            if self.proc is not None and self.proc.poll() is not None:
                self._close_log()
                self.proc = None

            ch = int(ch)
            if ch < 13 or ch > 62:
                return {"ok": False, "running": False, "error": "invalid_channel"}
            if quality not in ("fast", "metalfx", "ai", "raw"):
                quality = "ai"

            script = SCRIPT_DIR / "lan_watch.sh"
            if not script.is_file():
                return {"ok": False, "running": False, "error": "lan_watch.sh not found"}

            log_path = SCRIPT_DIR / "is01tv_managed.log"
            try:
                self._close_log()
                self.log_fp = open(log_path, "ab")
                self.proc = subprocess.Popen(
                    ["bash", str(script), "--no-home", "--no-mic", "--ch", str(ch), "--quality", quality],
                    cwd=str(SCRIPT_DIR),
                    stdin=subprocess.DEVNULL,
                    stdout=self.log_fp,
                    stderr=self.log_fp,
                    start_new_session=True,
                )
                try:
                    self.PID_FILE.write_text(str(self.proc.pid), encoding="utf-8")
                except Exception:
                    pass
            except Exception as exc:
                self._close_log()
                self.proc = None
                return {"ok": False, "running": False, "error": str(exc)[:120]}

            # Poll :8088 up to 8 seconds
            for _ in range(20):
                await asyncio.sleep(0.4)
                if self.proc.poll() is not None:
                    rc = self.proc.returncode
                    self._close_log()
                    self.proc = None
                    return {"ok": False, "running": False, "error": "IS01TV exited (%s)" % rc}
                st = await self.probe_status(0.8)
                if st is not None:
                    self.touch_client()
                    st["ok"] = True
                    st["managed"] = True
                    return st

            return {"ok": False, "running": False, "error": "IS01TV startup timeout"}

    def _send_dtv_clean_stop(self):
        import socket
        sent_quit = False
        for cmd in (b"audio 0\n", b"quit\n"):
            try:
                with socket.create_connection(("127.0.0.1", 15558), timeout=1.0) as s:
                    s.settimeout(1.0)
                    s.sendall(cmd)
                    try:
                        s.recv(16)
                    except Exception:
                        pass
                    if cmd == b"quit\n":
                        sent_quit = True
            except Exception:
                pass
        return sent_quit

    def _release_dtvserver_sync(self):
        try:
            subprocess.run(
                _adb_cmd("shell", "/data/local/tmp/dtvstream 25 s"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass

    def _remove_pid_file(self):
        try:
            if self.PID_FILE.exists():
                self.PID_FILE.unlink()
        except Exception:
            pass

    def _find_tv_pids_sync(self):
        lan_script = str(SCRIPT_DIR / "lan_watch.sh")
        tv_bin = str(SCRIPT_DIR / "IS01TV")
        my_pid = os.getpid()
        found = []
        try:
            out = subprocess.check_output(
                ["ps", "-ax", "-o", "pid=,pgid=,command="],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            for line in out.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3 or not parts[0].isdigit():
                    continue
                pid = int(parts[0])
                if pid == my_pid:
                    continue
                cmd = parts[2]
                if lan_script in cmd or (tv_bin in cmd and "--headless" in cmd):
                    found.append(pid)
        except Exception:
            pass
        return found

    def _has_external_gui_tv_sync(self):
        watch_script = str(SCRIPT_DIR / "watch.sh")
        tv_bin = str(SCRIPT_DIR / "IS01TV")
        my_pid = os.getpid()
        try:
            out = subprocess.check_output(
                ["ps", "-ax", "-o", "pid=,command="],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            for line in out.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2 or not parts[0].isdigit():
                    continue
                if int(parts[0]) == my_pid:
                    continue
                cmd = parts[1]
                if watch_script in cmd:
                    return True
                if tv_bin in cmd and "--headless" not in cmd:
                    return True
        except Exception:
            pass
        return False

    def _pid_alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def _stop_external_tv_sync(self):
        # 1) Cleanly mute and quit dtvstream first so dtvserver does not leak audio.
        sent_quit = self._send_dtv_clean_stop()
        if sent_quit:
            time.sleep(0.6)

        # 2) Terminate saved managed process group if present.
        try:
            if self.PID_FILE.is_file():
                saved_txt = self.PID_FILE.read_text(encoding="utf-8").strip()
                if saved_txt.isdigit():
                    saved_pid = int(saved_txt)
                    if saved_pid != os.getpid():
                        try:
                            os.killpg(saved_pid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
        except Exception:
            pass

        # 3) Find and cleanly terminate any orphan lan_watch.sh / IS01TV --headless.
        pids = self._find_tv_pids_sync()
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass

        if pids:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if not any(self._pid_alive(p) for p in pids):
                    break
                time.sleep(0.2)
            for pid in pids:
                if self._pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass

        # 4) Safety net: release dtvserver on IS01 and clean PID file.
        self._release_dtvserver_sync()
        self._remove_pid_file()

    async def stop(self):
        async with self.lock:
            if not self.is_managed_running():
                if self.proc is not None:
                    self._close_log()
                    self.proc = None
                st = await self.probe_status(0.6)
                if st is not None or self._find_tv_pids_sync() or self.PID_FILE.is_file():
                    await asyncio.to_thread(self._stop_external_tv_sync)
                    await asyncio.sleep(0.3)
                    rem = await self.probe_status(0.6)
                    if rem is not None:
                        rem["ok"] = False
                        rem["error"] = "stop_failed"
                        return rem
                    return {"ok": True, "running": False, "managed": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0}
                if await asyncio.to_thread(self._has_external_gui_tv_sync):
                    logging.info("Skipping dtvserver release: external GUI IS01TV is running")
                    return {"ok": True, "running": False, "managed": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0}
                await asyncio.to_thread(self._release_dtvserver_sync)
                return {"ok": True, "running": False, "managed": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0}

            proc = self.proc
            # 1) Ask dtvstream to mute audio and quit cleanly before killing processes.
            sent_quit = await asyncio.to_thread(self._send_dtv_clean_stop)
            if sent_quit:
                await asyncio.sleep(0.6)

            # 2) Terminate lan_watch.sh itself first so its cleanup trap can run.
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                pass

            for _ in range(20):
                if proc.poll() is not None:
                    break
                await asyncio.sleep(0.2)

            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except Exception:
                    pass
                for _ in range(10):
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.2)

            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    await asyncio.to_thread(proc.wait, 2)
                except Exception:
                    pass

            # 3) Always run release_sync as a safety net so dtvserver never keeps playing audio.
            await asyncio.to_thread(self._release_dtvserver_sync)
            self._remove_pid_file()

            self._close_log()
            self.proc = None
            return {"ok": True, "running": False, "managed": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0}

    def _close_log(self):
        if self.log_fp is not None:
            try:
                self.log_fp.close()
            except Exception:
                pass
            self.log_fp = None


class UsbStreamPusher:
    """Pushes length-prefixed JPEG frames to IS01 ServerSocket via adb forward."""

    SERIAL = IS01_SERIAL
    HOST_PORT = 18698
    USB_PORT = 18098

    def __init__(self):
        self.prefer_usb = True
        self._available = False
        self._checked_at = 0.0
        self._forwarded = False
        self._task = None
        self._source_mgr = None
        self._writer = None
        self._lock = asyncio.Lock()
        self.pushing = False
        self.active_mode = ""
        self.cast_video_ready_at = 0.0

    def is_usb_available(self):
        return self._available

    def status_dict(self):
        return {
            "available": self._available,
            "prefer_usb": self.prefer_usb,
            "pushing": self.pushing,
            "port": self.USB_PORT,
            "mode": self.active_mode,
        }

    async def check_adb_connected(self, force=False):
        now = time.monotonic()
        if not force and (now - self._checked_at) < 5.0:
            return self._available
        self._checked_at = now
        ok = False
        try:
            proc = await asyncio.create_subprocess_exec(
                *_adb_cmd("get-state"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=2.5)
            ok = (proc.returncode == 0 and out.decode("utf-8", "replace").strip() == "device")
        except Exception:
            ok = False
        if not ok:
            self._forwarded = False
        self._available = ok
        return ok

    async def ensure_forward(self):
        if not await self.check_adb_connected(force=True):
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                *_adb_cmd("forward", "tcp:%d" % self.HOST_PORT, "tcp:%d" % self.USB_PORT),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            if proc.returncode == 0:
                self._forwarded = True
                return True
            logging.warning("USB forward failed: %s", err.decode("utf-8", "replace").strip()[:120])
            self._forwarded = False
            return False
        except Exception as exc:
            logging.warning("USB forward error: %s", exc)
            self._forwarded = False
            return False

    async def start_push(self, source_mgr, mode_name="", send_eof_on_stop=False):
        if not self.prefer_usb:
            return False
        if not await self.ensure_forward():
            return False
        async with self._lock:
            await self._stop_unlocked(send_eof=False)
            self._source_mgr = source_mgr
            self.active_mode = mode_name
            self.cast_video_ready_at = 0.0
            self.pushing = True
            self._task = asyncio.create_task(self._push_loop(source_mgr, mode_name, send_eof_on_stop))
            return True

    async def stop_push(self, source_mgr=None, send_eof=False):
        async with self._lock:
            if source_mgr is not None and self._source_mgr is not source_mgr:
                return
            await self._stop_unlocked(send_eof=send_eof)

    async def _close_writer(self, send_eof=False):
        w = self._writer
        self._writer = None
        if w is None:
            return
        if send_eof:
            try:
                w.write(b"\xff\xff\xff\xff")
                await asyncio.wait_for(w.drain(), timeout=0.6)
            except Exception:
                pass
        try:
            w.close()
            await asyncio.wait_for(w.wait_closed(), timeout=0.6)
        except Exception:
            pass

    async def _stop_unlocked(self, send_eof=False):
        t = self._task
        self._task = None
        self.pushing = False
        self.active_mode = ""
        self.cast_video_ready_at = 0.0
        self._source_mgr = None
        if send_eof:
            await self._close_writer(send_eof=True)
        if t and not t.done():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        await self._close_writer(send_eof=False)

    async def _connect_is01(self):
        deadline = time.monotonic() + 4.5
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.HOST_PORT),
                    timeout=0.8,
                )
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
                    except Exception:
                        pass
                # Probe immediately: adb forward accepts locally even if remote port isn't open yet.
                writer.write(b"\x00\x00\x00\x00")
                await asyncio.wait_for(writer.drain(), timeout=0.5)
                await asyncio.sleep(0.05)
                if reader.at_eof():
                    writer.close()
                    await asyncio.sleep(0.15)
                    continue
                return reader, writer
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.15)
        return None, None

    async def _read_touch_loop(self, reader, source_mgr):
        try:
            while self.pushing and source_mgr.running:
                line = await reader.readline()
                if not line:
                    break
                text = line.decode("ascii", "ignore").strip()
                if not text:
                    continue
                parts = text.split()
                if len(parts) == 5 and parts[0] == "T":
                    try:
                        tid = int(parts[1])
                        tx = float(parts[2])
                        ty = float(parts[3])
                        down = int(parts[4])
                        await source_mgr.on_touch(tid, tx, ty, down)
                    except Exception as exc:
                        logging.debug("UsbStreamPusher touch parse/send err: %s", exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.debug("UsbStreamPusher touch loop ended: %s", exc)

    async def _push_loop(self, source_mgr, mode_name, send_eof_on_stop):
        eof_sent = False
        touch_task = None
        try:
            logging.info("UsbStreamPusher connecting (%s, host_port=%d->%d)...", mode_name, self.HOST_PORT, self.USB_PORT)
            reader, writer = await self._connect_is01()
            if writer is None:
                logging.warning("UsbStreamPusher connect timeout (%s)", mode_name)
                return
            self._writer = writer
            logging.info("UsbStreamPusher connected (%s)", mode_name)
            if hasattr(source_mgr, "on_touch"):
                touch_task = asyncio.create_task(self._read_touch_loop(reader, source_mgr))
            last_seq = 0
            last_send_at = 0.0
            warmup_resends = 3
            keepalive = b"\x00\x00\x00\x00"
            while self.pushing and source_mgr.running:
                if hasattr(source_mgr, "touch_client"):
                    source_mgr.touch_client()
                min_interval = 0.048 if getattr(source_mgr, "audio_active", False) else 0.0
                if min_interval > 0.0 and last_send_at > 0.0:
                    remain = min_interval - (time.monotonic() - last_send_at)
                    if remain > 0.002:
                        await asyncio.sleep(remain)
                        if not self.pushing or not source_mgr.running:
                            break
                jpg = None
                cur_seq = last_seq
                wait_sec = 0.25 if warmup_resends > 0 else 1.0
                async with source_mgr._frame_cond:
                    if source_mgr.seq == last_seq:
                        try:
                            await asyncio.wait_for(
                                source_mgr._frame_cond.wait_for(
                                    lambda: (not source_mgr.running) or (not self.pushing) or (source_mgr.seq != last_seq)
                                ),
                                timeout=wait_sec,
                            )
                        except asyncio.TimeoutError:
                            pass
                    if not source_mgr.running or not self.pushing:
                        break
                    if source_mgr.seq != last_seq and source_mgr.latest_jpeg is not None:
                        jpg = source_mgr.latest_jpeg
                        cur_seq = source_mgr.seq
                    elif warmup_resends > 0 and source_mgr.latest_jpeg is not None:
                        jpg = source_mgr.latest_jpeg
                        warmup_resends -= 1
                if jpg is None:
                    writer.write(keepalive)
                    await asyncio.wait_for(writer.drain(), timeout=1.5)
                    continue
                if reader.at_eof():
                    logging.info("UsbStreamPusher remote EOF (%s)", mode_name)
                    break
                last_seq = cur_seq
                last_send_at = time.monotonic()
                writer.write(struct.pack(">I", len(jpg)) + jpg)
                await asyncio.wait_for(writer.drain(), timeout=2.0)
                if mode_name == "cast" and self.cast_video_ready_at == 0.0:
                    self.cast_video_ready_at = time.monotonic()
                    logging.info("UsbStreamPusher first cast frame delivered")

            if send_eof_on_stop and self._writer is not None:
                eof_sent = True
                await self._close_writer(send_eof=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.info("UsbStreamPusher ended (%s): %s", mode_name, exc)
        finally:
            if touch_task is not None and not touch_task.done():
                touch_task.cancel()
                await asyncio.gather(touch_task, return_exceptions=True)
            if not eof_sent:
                await self._close_writer(send_eof=False)
            if self._source_mgr is source_mgr:
                self.pushing = False
                self.active_mode = ""
                self.cast_video_ready_at = 0.0
                self._source_mgr = None


class MonitorManager:
    """Manages extended display ScreenCaptureKit helper (is01_screen_capture)."""

    CAPTURE_BIN = SCRIPT_DIR / "is01_screen_capture"
    PRESETS = {
        "crisp": {"width": 960, "fps": 8, "quality": 0.72, "label": "くっきり"},
        "smooth": {"width": 640, "fps": 15, "quality": 0.62, "label": "なめらか"},
        "turbo": {"width": 640, "fps": 30, "quality": 0.55, "label": "30fps"},
    }

    def __init__(self, usb_pusher=None):
        self.usb_pusher = usb_pusher
        self.proc = None
        self.reader_task = None
        self.watchdog_task = None
        self.lock = asyncio.Lock()
        self.running = False
        self.display_uuid = ""
        self.display_name = ""
        self.preset = "crisp"
        self.width = 0
        self.height = 0
        self.last_error = ""
        self.latest_jpeg = None
        self.seq = 0
        self._frame_cond = asyncio.Condition()
        self.stream_clients = 0
        self.last_client_seen_at = 0.0
        self._cached_displays = []

    def touch_client(self):
        self.last_client_seen_at = time.monotonic()

    def status_dict(self):
        return {
            "running": self.running,
            "uuid": self.display_uuid,
            "name": self.display_name or ("停止中" if not self.running else ""),
            "preset": self.preset,
            "preset_label": self.PRESETS.get(self.preset, {}).get("label", self.preset),
            "width": self.width,
            "height": self.height,
            "clients": self.stream_clients,
            "seq": self.seq,
            "error": self.last_error,
        }

    def start_watchdog(self):
        if self.watchdog_task is None or self.watchdog_task.done():
            self.watchdog_task = asyncio.create_task(self._watchdog_loop())

    async def stop_watchdog(self):
        if self.watchdog_task and not self.watchdog_task.done():
            self.watchdog_task.cancel()
            await asyncio.gather(self.watchdog_task, return_exceptions=True)
        self.watchdog_task = None

    async def _watchdog_loop(self):
        while True:
            await asyncio.sleep(5.0)
            if not self.running:
                continue
            if self.stream_clients > 0 or (self.usb_pusher is not None and self.usb_pusher.pushing and self.usb_pusher._source_mgr is self):
                self.touch_client()
                continue
            if (time.monotonic() - self.last_client_seen_at) > 15.0:
                logging.info("Monitor watchdog: no active client for >15s; stopping capture")
                await self.stop()

    async def _wake_display(self):
        try:
            p = await asyncio.create_subprocess_exec(
                "caffeinate", "-u", "-t", "2",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.wait(), timeout=4.0)
        except Exception:
            pass

    async def _run_list_once(self):
        if not self.CAPTURE_BIN.is_file():
            return {"ok": False, "error": "is01_screen_capture が見つかりません", "displays": []}
        try:
            proc = await asyncio.create_subprocess_exec(
                str(self.CAPTURE_BIN), "--list",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=6.0)
            if proc.returncode == 2 or b"SCREEN_RECORDING_DENIED" in stderr:
                return {"ok": False, "denied": True, "error": "画面収録の権限が必要です（システム設定 → プライバシーとセキュリティ → 画面収録）", "displays": []}
            if proc.returncode != 0:
                err = stderr.decode("utf-8", "replace").strip()[:120]
                return {"ok": False, "error": err or ("list exit %s" % proc.returncode), "displays": []}
            arr = json.loads(stdout.decode("utf-8", "replace"))
            if not isinstance(arr, list):
                return {"ok": False, "error": "invalid list", "displays": []}
            return {"ok": True, "displays": arr}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:120], "displays": []}

    async def list_displays(self, force=False):
        if self.running and not force and self._cached_displays:
            return {"ok": True, "displays": list(self._cached_displays), "cached": True}
        res = await self._run_list_once()
        if res.get("ok") and not res.get("displays"):
            await self._wake_display()
            await asyncio.sleep(0.8)
            res = await self._run_list_once()
        if not res.get("ok"):
            if self.running and self._cached_displays:
                return {"ok": True, "displays": list(self._cached_displays), "cached": True}
            return res
        ext = []
        for d in res["displays"]:
            if (not d.get("main")) or d.get("name") == "IS01 Desk":
                ext.append(d)
        ext.sort(key=lambda x: (0 if x.get("name") == "IS01 Desk" else 1, str(x.get("name") or "")))
        self._cached_displays = list(ext)
        return {"ok": True, "displays": ext}

    async def _read_frames_loop(self, proc):
        try:
            reader = proc.stdout
            while proc.returncode is None:
                hdr = await reader.readexactly(4)
                flen = struct.unpack(">I", hdr)[0]
                if flen == 0:
                    continue
                if flen > 4 * 1024 * 1024:
                    logging.warning("Monitor bad frame len=%d", flen)
                    break
                jpg = await reader.readexactly(flen)
                async with self._frame_cond:
                    self.latest_jpeg = jpg
                    self.seq += 1
                    self._frame_cond.notify_all()
        except asyncio.CancelledError:
            raise
        except asyncio.IncompleteReadError:
            pass
        except Exception as exc:
            logging.warning("Monitor reader error: %s", exc)
        finally:
            if proc.returncode is None:
                try:
                    stderr_bytes = await asyncio.wait_for(proc.stderr.read(), timeout=0.5)
                    if b"SCREEN_RECORDING_DENIED" in stderr_bytes:
                        self.last_error = "画面収録の権限が必要です"
                except Exception:
                    pass
            if self.proc is proc:
                self.running = False

    async def _stop_unlocked(self):
        t = self.reader_task
        self.reader_task = None
        p = self.proc
        self.proc = None
        self.running = False
        if t and not t.done():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        if p is not None and p.returncode is None:
            try:
                p.terminate()
            except Exception:
                pass
            try:
                await asyncio.wait_for(p.wait(), timeout=2.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(p.wait(), timeout=1.0)
                except Exception:
                    pass
        async with self._frame_cond:
            self._frame_cond.notify_all()

    async def stop(self):
        if self.usb_pusher is not None:
            await self.usb_pusher.stop_push(source_mgr=self, send_eof=False)
        async with self.lock:
            await self._stop_unlocked()
            self.display_uuid = ""
            self.display_name = ""
            self.width = 0
            self.height = 0
            self.last_error = ""
            return self.status_dict()

    async def start(self, uuid=None, preset="crisp"):
        async with self.lock:
            await self._stop_unlocked()
            if preset not in self.PRESETS:
                preset = "crisp"
            cfg = self.PRESETS[preset]
            await self._wake_display()
            await asyncio.sleep(0.3)
            dl = await self.list_displays()
            if not dl.get("ok"):
                self.last_error = str(dl.get("error") or "display_list_failed")
                st = self.status_dict()
                st["ok"] = False
                st["denied"] = bool(dl.get("denied"))
                return st
            displays = dl.get("displays") or []
            if not displays:
                self.last_error = "拡張ディスプレイが見つかりません（BetterDisplayでIS01 Deskを接続してください）"
                st = self.status_dict()
                st["ok"] = False
                return st
            chosen = None
            if uuid:
                for d in displays:
                    if str(d.get("uuid") or "").lower() == uuid.lower():
                        chosen = d
                        break
            if chosen is None:
                chosen = displays[0]

            target_uuid = str(chosen.get("uuid") or "")
            target_name = str(chosen.get("name") or "拡張画面")
            src_w = int(chosen.get("width") or 960)
            src_h = int(chosen.get("height") or 480)
            out_w = cfg["width"]
            out_h = max(64, int(round(out_w * src_h / max(1.0, float(src_w))) / 2.0) * 2)

            try:
                proc = await asyncio.create_subprocess_exec(
                    str(self.CAPTURE_BIN),
                    "--display-uuid", target_uuid,
                    "--width", str(out_w),
                    "--fps", str(cfg["fps"]),
                    "--quality", str(cfg["quality"]),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=4 * 1024 * 1024,
                )
            except Exception as exc:
                self.last_error = str(exc)[:120]
                st = self.status_dict()
                st["ok"] = False
                return st

            self.proc = proc
            self.running = True
            self.display_uuid = target_uuid
            self.display_name = target_name
            self.preset = preset
            self.width = out_w
            self.height = out_h
            self.last_error = ""
            self.latest_jpeg = None
            self.seq = 0
            self.touch_client()
            self.reader_task = asyncio.create_task(self._read_frames_loop(proc))

            # Wait up to 3s for first frame
            start_seq = self.seq
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and self.running:
                if self.seq > start_seq:
                    break
                await asyncio.sleep(0.1)

            if not self.running and self.seq == 0:
                err_txt = ""
                try:
                    if proc.stderr:
                        err_txt = (await asyncio.wait_for(proc.stderr.read(), timeout=0.5)).decode("utf-8", "replace").strip()
                except Exception:
                    pass
                denied = "SCREEN_RECORDING_DENIED" in err_txt
                self.last_error = "画面収録の権限が必要です" if denied else (err_txt[:120] or "capture_failed")
                st = self.status_dict()
                st["ok"] = False
                st["denied"] = denied
                return st

            st = self.status_dict()
            st["ok"] = True
            return st

    async def wait_frame(self, after_seq=0, timeout_sec=0.8):
        self.touch_client()
        async with self._frame_cond:
            if self.latest_jpeg is None or (after_seq > 0 and self.seq == after_seq):
                try:
                    await asyncio.wait_for(
                        self._frame_cond.wait_for(lambda: (not self.running) or (self.latest_jpeg is not None and self.seq != after_seq)),
                        timeout=timeout_sec,
                    )
                except asyncio.TimeoutError:
                    pass
            return self.latest_jpeg, self.seq

    async def stream_response(self, req):
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
            },
        )
        await resp.prepare(req)
        self.stream_clients += 1
        self.touch_client()
        logging.info("Monitor native stream connected (clients=%d)", self.stream_clients)
        last_seq = 0
        warmup_resends = 3
        keepalive = b"\x00\x00\x00\x00"
        try:
            while self.running:
                self.touch_client()
                jpg = None
                cur_seq = last_seq
                wait_sec = 0.35 if warmup_resends > 0 else 1.0
                async with self._frame_cond:
                    if self.seq == last_seq:
                        try:
                            await asyncio.wait_for(
                                self._frame_cond.wait_for(lambda: (not self.running) or self.seq != last_seq),
                                timeout=wait_sec,
                            )
                        except asyncio.TimeoutError:
                            pass
                    if not self.running:
                        break
                    if self.seq != last_seq and self.latest_jpeg is not None:
                        jpg = self.latest_jpeg
                        cur_seq = self.seq
                    elif warmup_resends > 0 and self.latest_jpeg is not None:
                        jpg = self.latest_jpeg
                        warmup_resends -= 1
                if jpg is None:
                    await resp.write(keepalive)
                    continue
                last_seq = cur_seq
                await resp.write(struct.pack(">I", len(jpg)) + jpg)
        except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientConnectionError):
            pass
        except Exception as exc:
            logging.info("Monitor stream ended: %s", exc)
        finally:
            self.stream_clients = max(0, self.stream_clients - 1)
            logging.info("Monitor native stream disconnected (clients=%d)", self.stream_clients)
        return resp


class UsbAudioPusher:
    """Streams S16LE mono PCM audio to IS01 CastAudio ServerSocket via adb forward."""

    SERIAL = IS01_SERIAL
    HOST_AUDIO_PORT = 18701
    AUDIO_PORT = 18101
    SAMPLE_RATE = 24000
    CHANNELS = 1
    MAX_QUEUE_CHUNKS = 12

    def __init__(self):
        self._forwarded = False
        self._queue = asyncio.Queue()
        self._task = None
        self._writer = None
        self._lock = asyncio.Lock()
        self.streaming = False

    async def ensure_forward(self):
        try:
            proc = await asyncio.create_subprocess_exec(
                *_adb_cmd("forward", "tcp:%d" % self.HOST_AUDIO_PORT, "tcp:%d" % self.AUDIO_PORT),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err = await asyncio.wait_for(proc.communicate(), timeout=3.0)
            if proc.returncode == 0:
                self._forwarded = True
                return True
            logging.warning("USB audio forward failed: %s", err.decode("utf-8", "replace").strip()[:120])
            self._forwarded = False
            return False
        except Exception as exc:
            logging.warning("USB audio forward error: %s", exc)
            self._forwarded = False
            return False

    def enqueue_pcm(self, chunk):
        if not chunk:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._sender_loop())
        while self._queue.qsize() >= self.MAX_QUEUE_CHUNKS:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            self._queue.put_nowait(chunk)
        except asyncio.QueueFull:
            pass

    async def close_session(self):
        async with self._lock:
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            t = self._task
            self._task = None
            self.streaming = False
            if t and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
            await self._close_writer()

    async def _close_writer(self):
        w = self._writer
        self._writer = None
        if w is not None:
            try:
                w.close()
                await asyncio.wait_for(w.wait_closed(), timeout=0.5)
            except Exception:
                pass

    async def _connect(self):
        if not await self.ensure_forward():
            return None, None
        for _ in range(4):
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.HOST_AUDIO_PORT),
                    timeout=0.8,
                )
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
                    except Exception:
                        pass
                hdr = b"PCM1" + struct.pack(">HBB", self.SAMPLE_RATE, self.CHANNELS, 0)
                writer.write(hdr)
                await asyncio.wait_for(writer.drain(), timeout=0.6)
                await asyncio.sleep(0.03)
                if reader.at_eof():
                    writer.close()
                    await asyncio.sleep(0.1)
                    continue
                return reader, writer
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.1)
        return None, None

    async def _sender_loop(self):
        try:
            reader, writer = await self._connect()
            if writer is None:
                logging.warning("UsbAudioPusher connect failed")
                return
            self._writer = writer
            self.streaming = True
            logging.info("UsbAudioPusher connected (host_port=%d->%d, %dHz, ch=%d)", self.HOST_AUDIO_PORT, self.AUDIO_PORT, self.SAMPLE_RATE, self.CHANNELS)
            while True:
                try:
                    chunk = await asyncio.wait_for(self._queue.get(), timeout=1.5)
                except asyncio.TimeoutError:
                    break
                if reader.at_eof():
                    break
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), timeout=1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.info("UsbAudioPusher ended: %s", exc)
        finally:
            self.streaming = False
            await self._close_writer()


class AirPlayCastManager:
    """Hosts UxPlay AirPlay receiver named 'IS01' and ingests JPEG video + PCM audio via local TCP."""

    UXPLAY_BIN = Path(os.environ.get("UXPLAY_BIN", str(SCRIPT_DIR / ".tools" / "UxPlay" / "build" / "uxplay")))
    AIRPLAY_NAME = "IS01"
    INGEST_HOST = "127.0.0.1"
    INGEST_PORT = 18699
    AUDIO_INGEST_PORT = 18700
    PRESETS = {
        "smooth": {"width": 640, "height": 320, "quality": 58, "fps": 30, "label": "30fps"},
        "crisp": {"width": 960, "height": 480, "quality": 65, "fps": 30, "label": "くっきり"},
    }

    def __init__(self, usb_pusher=None, usb_audio_pusher=None, is01_mic=None, on_session_start=None):
        self.usb_pusher = usb_pusher
        self.usb_audio_pusher = usb_audio_pusher
        self.is01_mic = is01_mic
        self.on_session_start = on_session_start
        self.enabled = True
        self.auto_fs = True
        self.preset = "crisp"
        self.audio_output = "mac"
        self.audio_active = False
        self.running = False
        self.active = False
        self.session_id = 0
        self.latest_jpeg = None
        self.seq = 0
        self._frame_cond = asyncio.Condition()
        self.stream_clients = 0
        self.last_error = ""
        self.fps_in = 0.0
        self._fps_win_start = time.monotonic()
        self._fps_win_count = 0
        self._server = None
        self._audio_server = None
        self._uxplay_proc = None
        self._sup_task = None
        self._stop_flag = False
        self._active_writer = None
        self._active_audio_writer = None
        self._lock = asyncio.Lock()

    def touch_client(self):
        pass

    def status_dict(self):
        cfg = self.PRESETS.get(self.preset, self.PRESETS["smooth"])
        return {
            "enabled": self.enabled,
            "uxplay_running": (self._uxplay_proc is not None and self._uxplay_proc.returncode is None),
            "active": self.active,
            "running": self.running,
            "session_id": self.session_id,
            "name": self.AIRPLAY_NAME,
            "preset": self.preset,
            "preset_label": cfg["label"],
            "width": cfg["width"],
            "height": cfg["height"],
            "auto_fs": self.auto_fs,
            "audio_output": self.audio_output,
            "audio_active": self.audio_active,
            "seq": self.seq,
            "fps_in": round(self.fps_in, 1),
            "clients": self.stream_clients,
            "usb_available": (self.usb_pusher.is_usb_available() if self.usb_pusher else False),
            "error": self.last_error,
        }

    async def start(self):
        self._stop_flag = False
        if self._server is None:
            try:
                self._server = await asyncio.start_server(
                    self._handle_ingest,
                    self.INGEST_HOST,
                    self.INGEST_PORT,
                    limit=2 * 1024 * 1024,
                )
                logging.info("AirPlay ingest server listening on %s:%d", self.INGEST_HOST, self.INGEST_PORT)
            except Exception as exc:
                self.last_error = "ingest_bind_failed: %s" % str(exc)[:100]
                logging.warning("AirPlay ingest bind failed: %s", exc)
        if self._audio_server is None:
            try:
                self._audio_server = await asyncio.start_server(
                    self._handle_audio_ingest,
                    self.INGEST_HOST,
                    self.AUDIO_INGEST_PORT,
                    limit=256 * 1024,
                )
                logging.info("AirPlay audio ingest server listening on %s:%d", self.INGEST_HOST, self.AUDIO_INGEST_PORT)
            except Exception as exc:
                logging.warning("AirPlay audio ingest bind failed: %s", exc)
        if self._sup_task is None or self._sup_task.done():
            self._sup_task = asyncio.create_task(self._uxplay_supervisor())

    async def stop(self):
        self._stop_flag = True
        t = self._sup_task
        self._sup_task = None
        if t and not t.done():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        await self._stop_uxplay_proc()
        await self.drop_active_session()
        if self.usb_audio_pusher is not None:
            await self.usb_audio_pusher.close_session()
        for attr in ("_server", "_audio_server"):
            srv = getattr(self, attr, None)
            setattr(self, attr, None)
            if srv is not None:
                srv.close()
                try:
                    await asyncio.wait_for(srv.wait_closed(), timeout=1.0)
                except Exception:
                    pass

    async def set_enabled(self, on):
        self.enabled = bool(on)
        if not self.enabled:
            await self._stop_uxplay_proc()
            await self.drop_active_session()
        else:
            self.last_error = ""
            await self._start_uxplay_proc()
        return self.status_dict()

    async def set_preset(self, preset):
        if preset not in self.PRESETS:
            preset = "smooth"
        changed = (preset != self.preset)
        self.preset = preset
        if changed and self.enabled:
            await self._stop_uxplay_proc()
            await asyncio.sleep(0.3)
            await self._start_uxplay_proc()
        return self.status_dict()

    async def drop_active_session(self):
        w = self._active_writer
        self._active_writer = None
        if w is not None:
            try:
                w.close()
                await asyncio.wait_for(w.wait_closed(), timeout=0.5)
            except Exception:
                pass
        was_active = self.active or self.running
        self.active = False
        self.running = False
        self.fps_in = 0.0
        async with self._frame_cond:
            self._frame_cond.notify_all()
        if was_active and self.usb_pusher is not None:
            await self.usb_pusher.stop_push(source_mgr=self, send_eof=True)

    async def set_audio_output(self, target):
        raw = str(target).strip().lower()
        t = raw if raw in ("is01", "mac", "off") else "is01"
        changed = (t != self.audio_output)
        self.audio_output = t
        if changed:
            if t != "is01" and self.usb_audio_pusher is not None:
                await self.usb_audio_pusher.close_session()
                self.audio_active = False
            if self.enabled:
                await self._stop_uxplay_proc()
                await asyncio.sleep(0.3)
                await self._start_uxplay_proc()
        return self.status_dict()

    AUDIO_AFTER_VIDEO_DELAY_SEC = 0.25
    AUDIO_ONLY_FALLBACK_SEC = 4.5
    AUDIO_MAX_WAIT_SEC = 6.5

    def _should_open_audio_gate(self, audio_started_at, now):
        if self.audio_output != "is01" or not self.auto_fs or self.usb_pusher is None:
            return True, "immediate"
        if self.stream_clients > 0:
            return True, "wifi_stream"
        elapsed = max(0.0, now - audio_started_at)
        if not self.usb_pusher.is_usb_available():
            limit = self.AUDIO_MAX_WAIT_SEC if (self.active or self.running) else self.AUDIO_ONLY_FALLBACK_SEC
            if elapsed >= limit:
                return True, "timeout"
            return False, ""
        ready_at = getattr(self.usb_pusher, "cast_video_ready_at", 0.0)
        if (
            self.usb_pusher.active_mode == "cast"
            and ready_at > 0.0
            and (now - ready_at) >= self.AUDIO_AFTER_VIDEO_DELAY_SEC
        ):
            return True, "video_ready"
        if (not self.active and not self.running) and elapsed >= self.AUDIO_ONLY_FALLBACK_SEC:
            return True, "audio_only_timeout"
        if elapsed >= self.AUDIO_MAX_WAIT_SEC:
            return True, "max_wait_timeout"
        return False, ""

    async def _handle_audio_ingest(self, reader, writer):
        logging.info("AirPlay audio ingest client connected")
        started_audio = False
        audio_started_at = 0.0
        audio_gate_open = False
        try:
            while not self._stop_flag:
                try:
                    if started_audio:
                        chunk = await asyncio.wait_for(reader.read(4096), timeout=2.0)
                    else:
                        chunk = await reader.read(4096)
                except asyncio.TimeoutError:
                    if started_audio:
                        logging.info("AirPlay audio paused (keeping TCP open)")
                        started_audio = False
                        audio_started_at = 0.0
                        audio_gate_open = False
                        self.audio_active = False
                        if self.usb_audio_pusher is not None:
                            await self.usb_audio_pusher.close_session()
                    continue
                if not chunk:
                    break
                if not started_audio:
                    started_audio = True
                    audio_started_at = time.monotonic()
                    audio_gate_open = False
                    prev_w = self._active_audio_writer
                    if prev_w is not None and prev_w is not writer:
                        try:
                            prev_w.close()
                        except Exception:
                            pass
                    self._active_audio_writer = writer
                    self.audio_active = True
                    logging.info("AirPlay audio session started (output=%s)", self.audio_output)
                if self.audio_output == "is01" and self.usb_audio_pusher is not None:
                    if not audio_gate_open:
                        now = time.monotonic()
                        opened, reason = self._should_open_audio_gate(audio_started_at, now)
                        if opened:
                            audio_gate_open = True
                            logging.info(
                                "AirPlay audio gate opened (reason=%s, wait=%.2fs)",
                                reason,
                                max(0.0, now - audio_started_at),
                            )
                    if audio_gate_open:
                        self.usb_audio_pusher.enqueue_pcm(chunk)
                        if self.is01_mic is not None:
                            self.is01_mic._mute_until = max(self.is01_mic._mute_until, time.monotonic() + 1.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.info("AirPlay audio ingest err: %s", exc)
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass
            if self._active_audio_writer is writer:
                self._active_audio_writer = None
                self.audio_active = False
                if started_audio:
                    logging.info("AirPlay audio session ended")
                if self.usb_audio_pusher is not None:
                    await self.usb_audio_pusher.close_session()

    async def _start_uxplay_proc(self):
        async with self._lock:
            if not self.enabled or self._stop_flag:
                return
            if self._uxplay_proc is not None and self._uxplay_proc.returncode is None:
                return
            if not self.UXPLAY_BIN.is_file():
                self.last_error = "uxplay が見つかりません"
                return
            cfg = self.PRESETS.get(self.preset, self.PRESETS["smooth"])
            pipeline = (
                "queue ! videoscale add-borders=true "
                "! video/x-raw,width=%d,height=%d,pixel-aspect-ratio=1/1 "
                "! videoconvert ! jpegenc quality=%d "
                "! tcpclientsink host=%s port=%d"
            ) % (cfg["width"], cfg["height"], cfg["quality"], self.INGEST_HOST, self.INGEST_PORT)
            if self.audio_output == "is01":
                audio_sink = (
                    "audioconvert ! audioresample "
                    "! audio/x-raw,format=S16LE,rate=24000,channels=1 "
                    "! tcpclientsink host=%s port=%d"
                ) % (self.INGEST_HOST, self.AUDIO_INGEST_PORT)
            elif self.audio_output == "off":
                audio_sink = "fakesink"
            else:
                audio_sink = "osxaudiosink"
            args = [
                str(self.UXPLAY_BIN),
                "-n", self.AIRPLAY_NAME,
                "-nh",
                "-hls", "2",
                "-custom", "AVC:480,480; HEVC:0; VP9:0; AV1:0",
                "-lang", "ja:en",
                "-s", "1280x720@30",
                "-fps", str(cfg["fps"]),
                "-vsync", "no",
                "-nc", "no",
                "-nohold",
                "-avdec",
                "-vs", pipeline,
                "-as", audio_sink,
            ]
            env = os.environ.copy()
            env["GST_PLUGIN_PATH"] = os.environ.get("GST_PLUGIN_PATH", "/opt/homebrew/lib/gstreamer-1.0")
            env["PATH"] = "/opt/homebrew/bin:" + env.get("PATH", "/usr/bin:/bin")
            env.setdefault("LANG", "ja_JP.UTF-8")
            env.setdefault("LANGUAGE", "ja:en")
            env["UXPLAY_HLS_SINGLE_STREAM"] = "1"
            env["UXPLAY_HLS_YT_DISCONTINUITY"] = "1"
            env["GST_PLUGIN_FEATURE_RANK"] = "vtdec_hw:NONE,vtdec:NONE"
            if self.audio_output == "is01":
                env["UXPLAY_HLS_AUDIO_SINK"] = (
                    "queue ! audioconvert ! audioresample "
                    "! audio/x-raw,format=S16LE,rate=24000,channels=1 "
                    "! tcpclientsink host=%s port=%d sync=true async=false qos=false"
                ) % (self.INGEST_HOST, self.AUDIO_INGEST_PORT)
            elif self.audio_output == "off":
                env["UXPLAY_HLS_AUDIO_SINK"] = "queue ! fakesink sync=true async=false qos=false"
            else:
                env["UXPLAY_HLS_AUDIO_SINK"] = "queue ! audioconvert ! audioresample ! osxaudiosink sync=true async=false"
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                )
                self._uxplay_proc = proc
                self.last_error = ""
                logging.info("UxPlay started (pid=%d, name=%s, preset=%s, audio=%s)", proc.pid, self.AIRPLAY_NAME, self.preset, self.audio_output)
                asyncio.create_task(self._drain_uxplay_log(proc))
            except Exception as exc:
                self.last_error = "uxplay_start_failed: %s" % str(exc)[:100]
                logging.warning("UxPlay start error: %s", exc)

    async def _drain_uxplay_log(self, proc):
        try:
            while proc.stdout and not proc.stdout.at_eof():
                line = await proc.stdout.readline()
                if not line:
                    break
                txt = line.decode("utf-8", "replace").strip()
                if not txt:
                    continue
                if txt.startswith("objc[") or "GLib-GIRepository" in txt or "pygobject initialization failed" in txt:
                    continue
                low = txt.lower()
                if any(k in low for k in ("error", "fail", "started", "register", "mirror", "video", "audio", "connect", "disconnect")):
                    logging.info("UxPlay: %s", txt[:180])
                    if "gst_parse_launch failed" in low or "no element" in low:
                        self.last_error = txt[:100]
        except Exception:
            pass

    async def _stop_uxplay_proc(self):
        async with self._lock:
            p = self._uxplay_proc
            self._uxplay_proc = None
            if p is not None and p.returncode is None:
                try:
                    p.terminate()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(p.wait(), timeout=2.0)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(p.wait(), timeout=1.0)
                    except Exception:
                        pass

    async def _uxplay_supervisor(self):
        while not self._stop_flag:
            if self.enabled:
                if self._uxplay_proc is None or self._uxplay_proc.returncode is not None:
                    await self._start_uxplay_proc()
            await asyncio.sleep(5.0)

    async def _handle_ingest(self, reader, writer):
        logging.info("AirPlay ingest client connected")
        buf = bytearray()
        started_session = False
        self._fps_win_start = time.monotonic()
        self._fps_win_count = 0
        try:
            while not self._stop_flag:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                # Guard against unbounded growth on malformed stream
                if len(buf) > 4 * 1024 * 1024:
                    del buf[:-512 * 1024]

                # Extract complete JPEG frames (SOI 0xFFD8 ... EOI 0xFFD9)
                while True:
                    soi = buf.find(b"\xff\xd8")
                    if soi < 0:
                        if len(buf) > 2:
                            del buf[:-2]
                        break
                    if soi > 0:
                        del buf[:soi]
                    eoi = buf.find(b"\xff\xd9", 2)
                    if eoi < 0:
                        break
                    jpg = bytes(buf[:eoi + 2])
                    del buf[:eoi + 2]
                    if len(jpg) < 512:
                        continue
                    if not started_session:
                        started_session = True
                        prev_writer = self._active_writer
                        if prev_writer is not None and prev_writer is not writer:
                            try:
                                prev_writer.close()
                            except Exception:
                                pass
                        self._active_writer = writer
                        self.session_id += 1
                        self.active = True
                        self.running = True
                        logging.info("AirPlay cast session #%d started (%d bytes)", self.session_id, len(jpg))
                        if self.on_session_start is not None:
                            try:
                                asyncio.create_task(self.on_session_start())
                            except Exception:
                                pass
                    now = time.monotonic()
                    self._fps_win_count += 1
                    dt = now - self._fps_win_start
                    if dt >= 1.0:
                        self.fps_in = self._fps_win_count / dt
                        self._fps_win_start = now
                        self._fps_win_count = 0
                    async with self._frame_cond:
                        self.latest_jpeg = jpg
                        self.seq += 1
                        self._frame_cond.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.info("AirPlay ingest error: %s", exc)
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass
            if self._active_writer is writer:
                self._active_writer = None
                self.active = False
                self.running = False
                self.fps_in = 0.0
                async with self._frame_cond:
                    self._frame_cond.notify_all()
                if started_session:
                    logging.info("AirPlay cast session #%d ended", self.session_id)
                if self.usb_pusher is not None:
                    await self.usb_pusher.stop_push(source_mgr=self, send_eof=True)

    async def wait_frame(self, after_seq=0, timeout_sec=0.8):
        async with self._frame_cond:
            if self.latest_jpeg is None or (after_seq > 0 and self.seq == after_seq):
                try:
                    await asyncio.wait_for(
                        self._frame_cond.wait_for(lambda: (not self.running) or (self.latest_jpeg is not None and self.seq != after_seq)),
                        timeout=timeout_sec,
                    )
                except asyncio.TimeoutError:
                    pass
            return self.latest_jpeg, self.seq

    async def stream_response(self, req):
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
            },
        )
        await resp.prepare(req)
        self.stream_clients += 1
        last_seq = 0
        warmup_resends = 3
        keepalive = b"\x00\x00\x00\x00"
        try:
            while self.running:
                jpg = None
                cur_seq = last_seq
                wait_sec = 0.25 if warmup_resends > 0 else 1.0
                async with self._frame_cond:
                    if self.seq == last_seq:
                        try:
                            await asyncio.wait_for(
                                self._frame_cond.wait_for(lambda: (not self.running) or self.seq != last_seq),
                                timeout=wait_sec,
                            )
                        except asyncio.TimeoutError:
                            pass
                    if not self.running:
                        break
                    if self.seq != last_seq and self.latest_jpeg is not None:
                        jpg = self.latest_jpeg
                        cur_seq = self.seq
                    elif warmup_resends > 0 and self.latest_jpeg is not None:
                        jpg = self.latest_jpeg
                        warmup_resends -= 1
                if jpg is None:
                    await resp.write(keepalive)
                    continue
                last_seq = cur_seq
                await resp.write(struct.pack(">I", len(jpg)) + jpg)
            await resp.write(b"\xff\xff\xff\xff")
        except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientConnectionError):
            pass
        except Exception as exc:
            logging.info("AirPlay stream ended: %s", exc)
        finally:
            self.stream_clients = max(0, self.stream_clients - 1)
        return resp


class DataHub:
    def __init__(self, muse_client):
        self.muse = muse_client
        self.weather_cache = TimedCache(900.0)
        self.calendar_cache = TimedCache(60.0)
        self.usage_cache = TimedCache(60.0)
        self.muse_usage_cache = TimedCache(180.0)
        self._muse_usage_task = None
        self.epg_raw_cache = TimedCache(300.0)
        self.system_cache_cpu = TimedCache(2.0)
        self.system_cache_mem = TimedCache(2.0)
        self.is01_health_cache = TimedCache(15.0)
        self.model_info = self._read_hw_static()

    def _read_hw_static(self):
        info = {"model": "Mac mini", "chip": "Apple Silicon", "ncpu": 12, "mem_total_gb": 48.0}
        try:
            info["ncpu"] = int(subprocess.check_output(["sysctl", "-n", "hw.ncpu"], text=True, timeout=2).strip())
            mem_b = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2).strip())
            info["mem_total_gb"] = round(mem_b / (1024.0 ** 3), 1)
            prof = subprocess.check_output(["system_profiler", "SPHardwareDataType"], text=True, timeout=5)
            for line in prof.splitlines():
                ls = line.strip()
                if ls.startswith("Model Name:"):
                    info["model"] = ls.split(":", 1)[1].strip()
                elif ls.startswith("Chip:"):
                    info["chip"] = ls.split(":", 1)[1].strip()
        except Exception:
            pass
        return info

    async def get_weather(self):
        if self.weather_cache.valid():
            return self.weather_cache.value
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={WEATHER_LAT}&longitude={WEATHER_LON}"
            "&current=temperature_2m,weather_code"
            "&daily=temperature_2m_max,temperature_2m_min"
            "&timezone=Asia%2FTokyo&forecast_days=1"
        )
        try:
            timeout = aiohttp.ClientTimeout(total=4)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get(url) as r:
                    if r.status == 200:
                        j = await r.json()
                        cur = j.get("current") or {}
                        daily = j.get("daily") or {}
                        code = cur.get("weather_code")
                        tmax = (daily.get("temperature_2m_max") or [None])[0]
                        tmin = (daily.get("temperature_2m_min") or [None])[0]
                        res = {
                            "ok": True,
                            "place": WEATHER_PLACE,
                            "temp": round(float(cur["temperature_2m"]), 1) if cur.get("temperature_2m") is not None else None,
                            "label": WMO_WEATHER.get(code, "不明"),
                            "max": round(float(tmax)) if tmax is not None else None,
                            "min": round(float(tmin)) if tmin is not None else None,
                        }
                        return self.weather_cache.set(res)
        except Exception:
            pass
        if self.weather_cache.value is not None:
            return self.weather_cache.value
        return {"ok": False, "place": WEATHER_PLACE, "temp": None, "label": "取得中", "max": None, "min": None}

    async def get_calendar(self):
        if self.calendar_cache.valid():
            return self.calendar_cache.value
        try:
            timeout = aiohttp.ClientTimeout(total=2.5)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get("http://127.0.0.1:8091/api/calendar") as r:
                    if r.status == 200:
                        j = await r.json()
                        events = []
                        for ev in (j.get("events") or [])[:4]:
                            events.append({
                                "title": str(ev.get("title") or ""),
                                "when": str(ev.get("when") or ev.get("day") or ""),
                                "day": str(ev.get("day") or ""),
                                "time": str(ev.get("time") or ""),
                                "allDay": bool(ev.get("allDay", False)),
                            })
                        return self.calendar_cache.set({"status": j.get("status", "connected"), "events": events})
        except Exception:
            pass
        if self.calendar_cache.value is not None:
            return self.calendar_cache.value
        return {"status": "offline", "events": []}

    def prefetch_muse_usage(self):
        if self._muse_usage_task is None or self._muse_usage_task.done():
            self._muse_usage_task = asyncio.create_task(self._fetch_muse_usage_bg())

    async def _fetch_muse_usage_bg(self):
        cli_bin = SCRIPT_DIR / ".tools" / "codexbar" / "CodexBarCLI"
        if not cli_bin.is_file():
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                str(cli_bin), "usage", "--provider", "museai", "--format", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=25.0)
            if proc.returncode != 0:
                logging.warning(
                    "museai usage exit=%s out=%s err=%s",
                    proc.returncode,
                    stdout.decode("utf-8", "replace")[:260],
                    stderr.decode("utf-8", "replace")[:200],
                )
                return
            arr = json.loads(stdout.decode("utf-8", "replace"))
            if not isinstance(arr, list) or not arr:
                return
            item = arr[0]
            if item.get("error"):
                logging.warning("museai usage error: %s", item.get("error"))
                if self.muse_usage_cache.value is None:
                    self.muse_usage_cache.set({
                        "id": "museai",
                        "name": "Muse",
                        "short_left": None,
                        "week_left": None,
                        "sub_label": "週",
                        "sub_left": None,
                        "error": True,
                    })
                return
            u = item.get("usage") or {}
            prim = u.get("primary") or {}
            sec = u.get("secondary") or {}
            short_used = None
            week_used = None
            if sec.get("usedPercent") is not None:
                week_used = float(sec["usedPercent"])
                if prim.get("usedPercent") is not None and (prim.get("windowMinutes") or 0) < 1440:
                    short_used = float(prim["usedPercent"])
            elif prim.get("usedPercent") is not None:
                if (prim.get("windowMinutes") or 0) >= 1440:
                    week_used = float(prim["usedPercent"])
                else:
                    short_used = float(prim["usedPercent"])
            sub_label = "週"
            sub_left = None
            if short_used is None:
                for grp in (u.get("details") or []):
                    for row in (grp.get("rows") or []):
                        prog = row.get("progress") or {}
                        total = prog.get("total")
                        used = prog.get("used")
                        if total is not None and used is not None and float(total) > 0:
                            sub_label = "追加"
                            sub_left = max(0, min(100, round(100.0 * (1.0 - float(used) / float(total)))))
                            break
                    if sub_left is not None:
                        break
            entry = {
                "id": "museai",
                "name": "Muse",
                "short_left": max(0, min(100, round(100.0 - short_used))) if short_used is not None else None,
                "week_left": max(0, min(100, round(100.0 - week_used))) if week_used is not None else None,
                "sub_label": sub_label,
                "sub_left": sub_left,
                "error": False,
            }
            self.muse_usage_cache.set(entry)
            logging.info("museai usage updated: week_left=%s %s=%s", entry["week_left"], sub_label, sub_left)
        except Exception as exc:
            logging.warning("museai usage fetch failed: %s", exc)

    def _merge_muse_usage(self, base_result):
        if not self.muse_usage_cache.valid():
            self.prefetch_muse_usage()
        muse_item = self.muse_usage_cache.value
        if not muse_item:
            return base_result
        provs = [p for p in (base_result.get("providers") or []) if p.get("id") != "museai"]
        provs.append(muse_item)
        return {"ok": bool(base_result.get("ok")) or (not muse_item.get("error")), "providers": provs}

    async def get_usage(self):
        if not self.muse_usage_cache.valid():
            self.prefetch_muse_usage()
        if self.usage_cache.valid():
            return self._merge_muse_usage(self.usage_cache.value)
        name_map = {"codex": "Codex", "claude": "Claude", "antigravity": "Antigravity"}
        try:
            timeout = aiohttp.ClientTimeout(total=3.0)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get("http://127.0.0.1:8080/usage") as r:
                    if r.status == 200:
                        arr = await r.json()
                        out = []
                        for item in arr:
                            pid = item.get("provider", "")
                            u = item.get("usage") or {}
                            short_used = None
                            week_used = None
                            if pid == "antigravity":
                                for e in (u.get("extraRateWindows") or []):
                                    eid = e.get("id")
                                    wp = (e.get("window") or {}).get("usedPercent")
                                    if eid == "antigravity-quota-summary-gemini-5h" and wp is not None:
                                        short_used = float(wp)
                                    elif eid == "antigravity-quota-summary-gemini-weekly" and wp is not None:
                                        week_used = float(wp)
                            else:
                                if (u.get("primary") or {}).get("usedPercent") is not None:
                                    short_used = float(u["primary"]["usedPercent"])
                                if (u.get("secondary") or {}).get("usedPercent") is not None:
                                    week_used = float(u["secondary"]["usedPercent"])
                            out.append({
                                "id": pid,
                                "name": name_map.get(pid, pid),
                                "short_left": max(0, min(100, round(100.0 - short_used))) if short_used is not None else None,
                                "week_left": max(0, min(100, round(100.0 - week_used))) if week_used is not None else None,
                                "error": bool(item.get("error")),
                            })
                        base = self.usage_cache.set({"ok": True, "providers": out})
                        return self._merge_muse_usage(base)
        except Exception:
            pass
        if self.usage_cache.value is not None:
            return self._merge_muse_usage(self.usage_cache.value)
        return self._merge_muse_usage({"ok": False, "providers": []})

    async def get_tv_status(self):
        try:
            timeout = aiohttp.ClientTimeout(total=0.8)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get("http://127.0.0.1:8088/api/status") as r:
                    if r.status == 200:
                        j = await r.json()
                        j["running"] = True
                        return j
        except Exception:
            pass
        return {"running": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0}

    def _parse_bangumi_html(self, text):
        result = {}
        item_re = re.compile(
            r'<li[^>]*\bs="(\d{12})"\s+e="(\d{12})"[^>]*>.*?<p class="program_title">(.*?)</p>(?:\s*<p class="program_detail">(.*?)</p>)?',
            re.S,
        )
        for line_idx, ch, _remote, _name in EPG_CHANNELS:
            marker = '<ul id="program_line_%d">' % line_idx
            pos = text.find(marker)
            if pos < 0:
                continue
            end_pos = text.find("</ul>", pos)
            if end_pos < 0:
                continue
            ul = text[pos:end_pos]
            progs = []
            for m in item_re.finditer(ul):
                st, en, t, d = m.group(1), m.group(2), m.group(3), m.group(4) or ""
                title = htmllib.unescape(t).replace("\n", " ").strip()
                detail = htmllib.unescape(d).replace("\n", " ").strip()
                if title:
                    progs.append((st, en, title, detail))
            if progs:
                result[ch] = progs
        return result

    async def get_epg(self, refresh=False):
        # Prefer IS01TV if running
        if not refresh:
            try:
                timeout = aiohttp.ClientTimeout(total=1.0)
                async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                    async with s.get("http://127.0.0.1:8088/api/epg") as r:
                        if r.status == 200:
                            j = await r.json()
                            if j.get("ok"):
                                return j
            except Exception:
                pass
        # Fallback direct bangumi.org fetch
        if refresh or not self.epg_raw_cache.valid():
            try:
                timeout = aiohttp.ClientTimeout(total=8.0)
                headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"}
                async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                    async with s.get("https://bangumi.org/epg/td", headers=headers) as r:
                        if r.status == 200:
                            raw_html = await r.text(errors="replace")
                            parsed = self._parse_bangumi_html(raw_html)
                            if parsed:
                                now_hhmm = datetime.datetime.now(JST).strftime("%H:%M")
                                self.epg_raw_cache.set({"data": parsed, "updated": now_hhmm})
            except Exception:
                pass
        cached = self.epg_raw_cache.value
        if not cached:
            return {"ok": False, "error": "番組表を取得できませんでした", "channels": []}
        now_dt = datetime.datetime.now(JST)
        now_str = now_dt.strftime("%Y%m%d%H%M")
        channels_out = []
        for _idx, ch, remote, name in EPG_CHANNELS:
            progs = cached["data"].get(ch, [])
            cur = None
            nxt = None
            for i, (st, en, title, detail) in enumerate(progs):
                if st <= now_str < en:
                    cur = (st, en, title, detail)
                    if i + 1 < len(progs):
                        nxt = progs[i + 1]
                    break
            if cur is None:
                for p in progs:
                    if p[0] > now_str:
                        nxt = p
                        break
            item = {"ch": ch, "remote": remote, "name": name}
            if cur:
                item["now"] = {
                    "start": "%s:%s" % (cur[0][8:10], cur[0][10:12]),
                    "end": "%s:%s" % (cur[1][8:10], cur[1][10:12]),
                    "title": cur[2],
                    "detail": cur[3][:80],
                }
            if nxt:
                item["next"] = {
                    "start": "%s:%s" % (nxt[0][8:10], nxt[0][10:12]),
                    "end": "%s:%s" % (nxt[1][8:10], nxt[1][10:12]),
                    "title": nxt[2],
                }
            channels_out.append(item)
        return {"ok": True, "updated": cached["updated"], "source": "番組表.Gガイド (東京)", "channels": channels_out}

    def _collect_system_sync(self, sort_by="cpu"):
        cpu_user = 0.0
        cpu_sys = 0.0
        cpu_idle = 100.0
        load_avg = [0.0, 0.0, 0.0]
        try:
            top_out = subprocess.check_output(["top", "-l", "1", "-n", "0"], text=True, timeout=4)
            for line in top_out.splitlines():
                if "CPU usage:" in line:
                    mu = re.search(r'([\d.]+)%\s*user', line)
                    ms = re.search(r'([\d.]+)%\s*sys', line)
                    mi = re.search(r'([\d.]+)%\s*idle', line)
                    if mu: cpu_user = float(mu.group(1))
                    if ms: cpu_sys = float(ms.group(1))
                    if mi: cpu_idle = float(mi.group(1))
                elif "Load Avg:" in line:
                    vals = re.findall(r'[\d.]+', line)
                    if len(vals) >= 3:
                        load_avg = [round(float(vals[0]), 2), round(float(vals[1]), 2), round(float(vals[2]), 2)]
        except Exception:
            pass
        cpu_total = max(0.0, min(100.0, round(cpu_user + cpu_sys, 1)))

        # Memory via vm_stat
        mem_total_gb = self.model_info["mem_total_gb"]
        mem_used_gb = 0.0
        mem_pct = 0
        mem_wired_gb = 0.0
        mem_comp_gb = 0.0
        swap_used_mb = 0.0
        swap_total_mb = 0.0
        try:
            vs = subprocess.check_output(["vm_stat"], text=True, timeout=2)
            ps_m = re.search(r'page size of (\d+) bytes', vs)
            page_sz = int(ps_m.group(1)) if ps_m else 16384
            pages = {}
            for line in vs.splitlines():
                m = re.match(r'^([^:]+):\s+(\d+)', line)
                if m:
                    pages[m.group(1).strip()] = int(m.group(2))
            active = pages.get("Pages active", 0)
            wired = pages.get("Pages wired down", 0)
            comp = pages.get("Pages occupied by compressor", 0)
            used_bytes = (active + wired + comp) * page_sz
            mem_used_gb = round(used_bytes / (1024.0 ** 3), 1)
            mem_wired_gb = round((wired * page_sz) / (1024.0 ** 3), 1)
            mem_comp_gb = round((comp * page_sz) / (1024.0 ** 3), 1)
            mem_pct = max(0, min(100, round((mem_used_gb / max(mem_total_gb, 1.0)) * 100.0)))
        except Exception:
            pass
        try:
            sw = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True, timeout=2)
            mt = re.search(r'total\s*=\s*([\d.]+)M', sw)
            mu = re.search(r'used\s*=\s*([\d.]+)M', sw)
            if mt: swap_total_mb = round(float(mt.group(1)))
            if mu: swap_used_mb = round(float(mu.group(1)))
        except Exception:
            pass

        # Disk root
        disk_used_gb = 0.0
        disk_total_gb = 0.0
        disk_pct = 0
        try:
            st = os.statvfs("/")
            total = st.f_blocks * st.f_frsize
            avail = st.f_bavail * st.f_frsize
            used = total - avail
            disk_total_gb = round(total / (1024.0 ** 3), 1)
            disk_used_gb = round(used / (1024.0 ** 3), 1)
            disk_pct = max(0, min(100, round((used / max(total, 1)) * 100.0)))
        except Exception:
            pass

        # Uptime
        uptime_text = "--"
        try:
            bt = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True, timeout=2)
            m = re.search(r'sec\s*=\s*(\d+)', bt)
            if m:
                sec = max(0, int(time.time() - int(m.group(1))))
                days = sec // 86400
                hrs = (sec % 86400) // 3600
                mins = (sec % 3600) // 60
                if days > 0:
                    uptime_text = "%d日 %d時間" % (days, hrs)
                else:
                    uptime_text = "%d時間 %d分" % (hrs, mins)
        except Exception:
            pass

        # Top processes
        procs = []
        try:
            ps_out = subprocess.check_output(["ps", "-axo", "pid,pcpu,rss,comm"], text=True, timeout=3)
            for line in ps_out.splitlines()[1:]:
                parts = line.strip().split(None, 3)
                if len(parts) < 4:
                    continue
                try:
                    pid = int(parts[0])
                    pcpu = float(parts[1])
                    rss_mb = round(int(parts[2]) / 1024.0, 1)
                    name = os.path.basename(parts[3])[:26]
                    procs.append({"pid": pid, "name": name, "cpu": round(pcpu, 1), "mem_mb": rss_mb})
                except ValueError:
                    continue
        except Exception:
            pass
        if sort_by == "mem":
            procs.sort(key=lambda x: x["mem_mb"], reverse=True)
        else:
            procs.sort(key=lambda x: x["cpu"], reverse=True)
        top_procs = procs[:8]

        return {
            "model": self.model_info["model"],
            "chip": self.model_info["chip"],
            "ncpu": self.model_info["ncpu"],
            "cpu": {"total": cpu_total, "user": round(cpu_user, 1), "sys": round(cpu_sys, 1), "idle": round(cpu_idle, 1), "load": load_avg},
            "mem": {"used_gb": mem_used_gb, "total_gb": mem_total_gb, "pct": mem_pct, "wired_gb": mem_wired_gb, "comp_gb": mem_comp_gb, "swap_used_mb": swap_used_mb, "swap_total_mb": swap_total_mb},
            "disk": {"used_gb": disk_used_gb, "total_gb": disk_total_gb, "pct": disk_pct},
            "uptime": uptime_text,
            "sort": sort_by,
            "procs": top_procs,
            "updated": datetime.datetime.now(JST).strftime("%H:%M:%S"),
        }

    async def _probe_http(self, url, timeout_sec=0.5):
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get(url) as r:
                    return r.status == 200
        except Exception:
            return False

    def _collect_is01_health_sync(self):
        try:
            out = subprocess.check_output(
                _adb_cmd("shell", "dumpsys battery; cat /proc/meminfo"),
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.5,
            )
        except Exception:
            return {"connected": False}
        level = None
        voltage = None
        temp = None
        usb_pwr = False
        ac_pwr = False
        mem_total = None
        mem_free = None
        mem_cached = 0
        for raw_line in out.splitlines():
            line = raw_line.strip()
            if line.startswith("level:"):
                try: level = int(line.split(":", 1)[1].strip())
                except ValueError: pass
            elif line.startswith("voltage:"):
                try: voltage = int(line.split(":", 1)[1].strip())
                except ValueError: pass
            elif line.startswith("temperature:"):
                try: temp = int(line.split(":", 1)[1].strip())
                except ValueError: pass
            elif line.startswith("USB powered:"):
                usb_pwr = "true" in line.lower()
            elif line.startswith("AC powered:"):
                ac_pwr = "true" in line.lower()
            elif line.startswith("MemTotal:"):
                m = re.search(r'(\d+)', line)
                if m: mem_total = int(m.group(1))
            elif line.startswith("MemFree:"):
                m = re.search(r'(\d+)', line)
                if m: mem_free = int(m.group(1))
            elif line.startswith("Cached:"):
                m = re.search(r'(\d+)', line)
                if m: mem_cached = int(m.group(1))
        if level is None and mem_total is None:
            return {"connected": False}
        powered = "AC" if ac_pwr else ("USB" if usb_pwr else "電池")
        avail_mb = round(((mem_free or 0) + mem_cached) / 1024.0, 1) if mem_free is not None else None
        total_mb = round(mem_total / 1024.0, 1) if mem_total is not None else None
        return {
            "connected": True,
            "level": level,
            "voltage_v": round(voltage / 1000.0, 2) if voltage is not None else None,
            "temp_c": round(temp / 10.0, 1) if temp is not None else None,
            "powered": powered,
            "mem_free_mb": avail_mb,
            "mem_total_mb": total_mb,
        }

    async def get_is01_health(self):
        if self.is01_health_cache.valid():
            return self.is01_health_cache.value
        res = await asyncio.to_thread(self._collect_is01_health_sync)
        return self.is01_health_cache.set(res)

    async def get_system(self, sort_by="cpu"):
        sort_by = "mem" if sort_by == "mem" else "cpu"
        cache = self.system_cache_mem if sort_by == "mem" else self.system_cache_cpu
        if cache.valid():
            return cache.value
        data, muse_ok, irodori_ok, codex_ok, glance_ok, tv_ok, is01_h = await asyncio.gather(
            asyncio.to_thread(self._collect_system_sync, sort_by),
            self._probe_http("http://127.0.0.1:8093/health"),
            self._probe_http("http://127.0.0.1:8094/health"),
            self._probe_http("http://127.0.0.1:8080/health"),
            self._probe_http("http://127.0.0.1:8090/"),
            self._probe_http("http://127.0.0.1:8088/api/status"),
            self.get_is01_health(),
        )
        data["services"] = [
            {"name": "Muse Voice", "port": "8093", "ok": muse_ok},
            {"name": "Irodori TTS", "port": "8094", "ok": irodori_ok},
            {"name": "CodexBar", "port": "8080", "ok": codex_ok},
            {"name": "Glance", "port": "8090", "ok": glance_ok},
            {"name": "IS01TV", "port": "8088", "ok": tv_ok},
            {"name": "SRS-X1", "port": "BT", "ok": bool(self.muse.device_connected)},
        ]
        data["is01"] = is01_h
        return cache.set(data)


# Pure HTML + CSS2 + ES3 JavaScript for SHARP IS01 (Android 1.6 WebKit, 854x480)
# No flexbox, no grid, no CSS variables, no let/const/arrow/fetch/Promise.
IS01_HTML = r"""<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN" "http://www.w3.org/TR/html4/loose.dtd">
<html lang="ja">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8">
<meta name="viewport" content="width=854, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>IS01 Echo-Muse</title>
<style type="text/css">
html, body {
  margin: 0; padding: 0;
  background-color: #130f21;
  color: #f0ecf9;
  font-family: sans-serif;
  font-size: 13px;
}
table { border-collapse: collapse; }
.topbar {
  width: 100%;
  background-color: #1d1733;
  border-bottom: 1px solid #3c3163;
}
.tabcell { padding: 4px 4px; }
.tabbtn {
  display: block;
  padding: 6px 8px;
  background-color: #261f42;
  border: 1px solid #3f3469;
  color: #cfc6f2;
  font-size: 13px;
  font-weight: bold;
  text-decoration: none;
  text-align: center;
  white-space: nowrap;
  cursor: pointer;
}
.tabactive {
  background-color: #7c5cff;
  border-color: #a993ff;
  color: #ffffff;
}
.topstatus {
  text-align: right;
  padding: 4px 10px;
  font-size: 12px;
  color: #c5bce6;
  white-space: nowrap;
}
.dot {
  display: inline-block;
  width: 9px; height: 9px;
  margin-right: 4px;
  background-color: #6b6485;
  vertical-align: middle;
}
.dot-wait { background-color: #2ecc71; }
.dot-busy { background-color: #f5b041; }
.dot-talk { background-color: #38bdf8; }
.page { padding: 6px; }
.card {
  background-color: #1c1630;
  border: 1px solid #352b57;
  padding: 7px 9px;
  margin-bottom: 6px;
}
.card-title {
  font-size: 11px;
  font-weight: bold;
  color: #a99ed1;
  margin-bottom: 4px;
}
.clock-time {
  font-size: 52px;
  font-weight: bold;
  line-height: 54px;
  color: #ffffff;
  letter-spacing: 1px;
}
.clock-date {
  font-size: 14px;
  color: #cbbff5;
  margin-top: 2px;
}
.weather-box {
  font-size: 13px;
  color: #e6e0fa;
  text-align: right;
  vertical-align: middle;
}
.weather-temp { font-size: 26px; font-weight: bold; color: #f6d57a; }
.ev-row {
  padding: 3px 0;
  border-bottom: 1px solid #2a2247;
  font-size: 12px;
  color: #ece8fa;
}
.ev-when { color: #b79eff; font-weight: bold; margin-right: 6px; }
.bar-bg {
  width: 100%;
  height: 9px;
  background-color: #2c2448;
  border: 1px solid #3d3361;
  font-size: 1px;
}
.bar-fill {
  height: 9px;
  background-color: #8f72ff;
  font-size: 1px;
}
.bar-warn { background-color: #f39c12; }
.bar-bad { background-color: #e74c3c; }
.bar-ok { background-color: #2ecc71; }
.usage-name { font-size: 12px; font-weight: bold; color: #e4defa; width: 82px; }
.usage-val { font-size: 12px; color: #d6cff2; text-align: right; width: 42px; }
.state-pill {
  display: inline-block;
  padding: 3px 9px;
  font-size: 12px;
  font-weight: bold;
  background-color: #2c244a;
  border: 1px solid #4d3f7d;
  color: #f0ecf9;
}
.pill-wait { background-color: #163b2b; border-color: #2ecc71; color: #8af5b7; }
.pill-busy { background-color: #423012; border-color: #f5b041; color: #ffd98a; }
.pill-talk { background-color: #12364d; border-color: #38bdf8; color: #9de0ff; }
.btn {
  display: inline-block;
  padding: 6px 10px;
  background-color: #2c244a;
  border: 1px solid #4c3f7a;
  color: #f0ecf9;
  font-size: 12px;
  font-weight: bold;
  text-decoration: none;
  text-align: center;
  cursor: pointer;
}
.btn-acc { background-color: #7c5cff; border-color: #ad96ff; color: #ffffff; }
.btn-on { background-color: #163b2b; border-color: #2ecc71; color: #8af5b7; }
.avatar-img {
  border: 2px solid #4a3b7a;
  background-color: #1b162d;
  display: block;
}
.chat-box {
  background-color: #141024;
  border: 1px solid #302652;
  padding: 5px 7px;
  height: 70px;
  overflow: auto;
  font-size: 12px;
  line-height: 15px;
}
.chat-u { color: #b79eff; font-weight: bold; }
.chat-a { color: #f4f1ff; }
.chat-err { color: #ff8e8e; }
.chat-input {
  width: 96%;
  padding: 6px;
  font-size: 14px;
  background-color: #0e0b19;
  color: #ffffff;
  border: 1px solid #594a8f;
}
.tv-btn {
  display: block;
  width: 96%;
  padding: 5px 2px;
  margin-bottom: 3px;
  background-color: #261f42;
  border: 1px solid #42366e;
  color: #f1eefb;
  font-size: 11px;
  font-weight: bold;
  text-align: center;
  text-decoration: none;
  white-space: nowrap;
}
.tv-active {
  background-color: #2a8dff;
  border-color: #72b6ff;
  color: #041326;
}
.tv-stage {
  width: 448px;
  height: 252px;
  background-color: #000000;
  border: 1px solid #302652;
  text-align: center;
}
.tv-empty {
  width: 448px;
  height: 252px;
  line-height: 252px;
  color: #8f84b8;
  font-size: 13px;
  text-align: center;
}
.btn-stop { background-color: #4a1c27; border-color: #c0392b; color: #ffb3bd; }
.epg-row {
  padding: 5px 6px;
  border-bottom: 1px solid #2b2248;
  font-size: 12px;
  cursor: pointer;
}
.epg-row-act { background-color: #1d3557; }
.svc-pill {
  display: inline-block;
  padding: 4px 8px;
  margin: 0 5px 4px 0;
  font-size: 12px;
  font-weight: bold;
  border: 1px solid #3b3061;
  background-color: #261f3f;
  color: #d6cff2;
}
.svc-on { background-color: #163b2b; border-color: #2ecc71; color: #8af5b7; }
.svc-off { background-color: #3d1c23; border-color: #c0392b; color: #f5a6a6; }
.metric-big { font-size: 26px; font-weight: bold; color: #ffffff; }
.metric-sub { font-size: 11px; color: #b5aad9; margin-top: 2px; }
.proc-tbl { width: 100%; font-size: 12px; }
.proc-tbl th {
  text-align: left;
  color: #a99ed1;
  padding: 4px 5px;
  border-bottom: 1px solid #3f3469;
  font-size: 11px;
}
.proc-tbl td {
  padding: 4px 5px;
  border-bottom: 1px solid #282042;
  color: #ece8fa;
}
.num { text-align: right; }
.muted { color: #9c92bf; font-size: 11px; }
body.native { font-size: 9px; }
body.native .tabcell { padding: 2px 3px; }
body.native .tabbtn { padding: 4px 6px; font-size: 11px; }
body.native .topstatus { padding: 2px 6px; font-size: 10px; }
body.native .page { padding: 4px; }
/* Muse 3-column dashboard (inspired by hub-android-fixed.png, readable from a distance) */
.m-card {
  background-color: #1c1630;
  border: 1px solid #3a2f63;
  padding: 10px 11px;
  height: 392px;
  overflow: hidden;
}
.m-date {
  font-size: 18px;
  font-weight: bold;
  color: #d7ccff;
  line-height: 22px;
}
.m-clock {
  font-size: 66px;
  font-weight: bold;
  line-height: 68px;
  color: #ffffff;
  letter-spacing: 1px;
  margin-top: 2px;
}
.m-wx-row {
  margin-top: 6px;
  padding-bottom: 6px;
}
.m-wx-temp {
  font-size: 34px;
  font-weight: bold;
  color: #f6d57a;
  line-height: 36px;
}
.m-wx-sub {
  font-size: 16px;
  font-weight: bold;
  color: #f0ecf9;
  line-height: 19px;
}
.m-wx-hl {
  font-size: 13px;
  color: #b9aedb;
  line-height: 16px;
  white-space: nowrap;
}
.m-sec-hd {
  font-size: 14px;
  font-weight: bold;
  color: #a99ed1;
  border-top: 1px solid #2e2550;
  padding-top: 7px;
  margin-top: 6px;
  margin-bottom: 3px;
}
.m-ev-item {
  padding: 5px 0;
  border-bottom: 1px solid #282046;
}
.m-ev-time {
  font-size: 15px;
  font-weight: bold;
  color: #c3adff;
  line-height: 18px;
}
.m-ev-title {
  font-size: 16px;
  font-weight: bold;
  color: #ffffff;
  line-height: 20px;
  max-height: 40px;
  overflow: hidden;
}
.m-col-hd {
  font-size: 18px;
  font-weight: bold;
  color: #ece6ff;
  line-height: 22px;
}
.m-col-sub {
  font-size: 13px;
  color: #a99ed1;
}
.m-use-blk {
  padding: 6px 0;
  border-bottom: 1px solid #2a214a;
}
.m-use-last { border-bottom: 0; }
.m-use-name {
  font-size: 16px;
  font-weight: bold;
  color: #e8e2ff;
  line-height: 20px;
}
.m-use-pct {
  font-size: 34px;
  font-weight: bold;
  line-height: 36px;
  color: #ffffff;
}
.pct-ok { color: #ffffff; }
.pct-warn { color: #ffd166; }
.pct-bad { color: #ff7b7b; }
.m-use-cap {
  font-size: 12px;
  color: #a99ed1;
  font-weight: normal;
}
.m-use-5h {
  font-size: 13px;
  font-weight: bold;
  color: #d8d0f5;
  white-space: nowrap;
}
.m-use-bar-bg {
  width: 100%;
  height: 7px;
  background-color: #2d244b;
  border: 1px solid #3f3369;
  font-size: 1px;
}
.m-use-bar {
  height: 7px;
  background-color: #a88bff;
  font-size: 1px;
}
.m-use-bar.bar-warn { background-color: #f39c12; }
.m-use-bar.bar-bad { background-color: #e74c3c; }
.m-avatar-wrap {
  text-align: center;
  padding: 8px 0 4px 0;
}
.m-avatar {
  width: 156px;
  height: 156px;
  border: 2px solid #594696;
  background-color: #1b162d;
}
.m-name {
  font-size: 20px;
  font-weight: bold;
  color: #ffffff;
  text-align: center;
  line-height: 24px;
}
.m-sub {
  font-size: 14px;
  color: #d8d0f5;
  text-align: center;
  line-height: 18px;
  height: 36px;
  overflow: hidden;
  margin-top: 2px;
}
.m-voice-btn {
  display: block;
  padding: 9px 10px;
  background-color: #2c244a;
  border: 1px solid #5b4c8e;
  color: #f4f1ff;
  font-size: 15px;
  font-weight: bold;
  text-decoration: none;
  text-align: center;
  cursor: pointer;
}
.m-voice-btn.btn-on {
  background-color: #163b2b;
  border-color: #2ecc71;
  color: #8af5b7;
}
.m-mini-btn {
  display: block;
  padding: 9px 6px;
  background-color: #2c244a;
  border: 1px solid #4c3f7a;
  color: #ece8fa;
  font-size: 13px;
  font-weight: bold;
  text-decoration: none;
  text-align: center;
  white-space: nowrap;
  cursor: pointer;
}
.m-dev-txt {
  font-size: 13px;
  color: #a99ed1;
  text-align: center;
  margin-top: 4px;
}
.m-panel-chat {
  background-color: #141024;
  border: 1px solid #302652;
  padding: 6px 8px;
  height: 196px;
  overflow: auto;
  font-size: 14px;
  line-height: 18px;
}
.m-panel-label {
  font-size: 13px;
  font-weight: bold;
  color: #b7aad9;
  margin-bottom: 3px;
}
body.native .m-card { padding: 7px 8px; height: 266px; }
body.native .m-date { font-size: 13px; line-height: 16px; }
body.native .m-clock { font-size: 46px; line-height: 48px; margin-top: 1px; }
body.native .m-wx-row { margin-top: 4px; padding-bottom: 3px; }
body.native .m-wx-temp { font-size: 25px; line-height: 27px; }
body.native .m-wx-sub { font-size: 12px; line-height: 14px; }
body.native .m-wx-hl { font-size: 10px; line-height: 12px; }
body.native .m-sec-hd { font-size: 11px; padding-top: 5px; margin-top: 4px; margin-bottom: 2px; }
body.native .m-ev-item { padding: 4px 0; }
body.native .m-ev-time { font-size: 12px; line-height: 14px; }
body.native .m-ev-title { font-size: 12px; line-height: 15px; max-height: 30px; }
body.native .m-col-hd { font-size: 13px; line-height: 16px; }
body.native .m-col-sub { font-size: 9px; }
body.native .m-use-blk { padding: 4px 0; }
body.native .m-use-name { font-size: 12px; line-height: 14px; }
body.native .m-use-pct { font-size: 25px; line-height: 26px; }
body.native .m-use-cap { font-size: 9px; }
body.native .m-use-5h { font-size: 10px; }
body.native .m-use-bar-bg { height: 6px; }
body.native .m-use-bar { height: 6px; }
body.native .m-avatar-wrap { padding: 4px 0 3px 0; }
body.native .m-avatar { width: 106px; height: 106px; }
body.native .m-name { font-size: 14px; line-height: 17px; }
body.native .m-sub { font-size: 10px; line-height: 13px; height: 26px; margin-top: 1px; }
body.native .m-voice-btn { padding: 6px 6px; font-size: 12px; }
body.native .m-mini-btn { padding: 6px 4px; font-size: 10px; }
body.native .m-dev-txt { font-size: 10px; margin-top: 3px; }
body.native .m-panel-chat { height: 136px; font-size: 11px; line-height: 14px; padding: 4px 6px; }
body.native .m-panel-label { font-size: 10px; margin-bottom: 2px; }
body.native .card { padding: 4px 6px; margin-bottom: 4px; }
body.native .card-title { font-size: 9px; margin-bottom: 2px; }
body.native .clock-time { font-size: 34px; line-height: 36px; }
body.native .clock-date { font-size: 10px; }
body.native .weather-box { font-size: 9px; }
body.native .weather-temp { font-size: 18px; }
body.native .ev-row { padding: 2px 0; font-size: 9px; }
body.native .usage-name { font-size: 9px; width: 58px; }
body.native .usage-val { font-size: 9px; width: 28px; }
body.native .state-pill { padding: 2px 6px; font-size: 9px; }
body.native .btn { padding: 3px 5px; font-size: 9px; }
body.native .avatar-img { width: 84px; height: 84px; }
body.native .chat-box { height: 46px; font-size: 9px; line-height: 11px; padding: 3px 5px; }
body.native .chat-input { padding: 3px; font-size: 10px; }
body.native .tv-stage { width: 304px; height: 171px; }
body.native .tv-empty { width: 304px; height: 171px; line-height: 171px; font-size: 10px; }
body.native #tvVideoImg { width: 304px; height: 171px; }
body.native .tv-btn { padding: 3px 1px; margin-bottom: 2px; font-size: 9px; }
body.native .epg-row { padding: 3px 4px; font-size: 9px; }
body.native #epgList { max-height: 196px !important; }
body.native .metric-big { font-size: 18px; }
body.native .metric-sub { font-size: 8px; }
body.native .muted { font-size: 8px; }
body.native .svc-pill { padding: 2px 5px; font-size: 9px; margin: 0 3px 2px 0; }
body.native .proc-tbl { font-size: 9px; }
body.native .proc-tbl th { font-size: 8px; padding: 2px 3px; }
body.native .proc-tbl td { padding: 2px 3px; }
.mon-stage {
  width: 560px;
  height: 280px;
  background-color: #000000;
  border: 1px solid #302652;
  text-align: center;
}
.mon-empty {
  width: 560px;
  height: 280px;
  line-height: 280px;
  color: #8f84b8;
  font-size: 13px;
  text-align: center;
}
body.native .mon-stage { width: 416px; height: 158px; }
body.native .mon-empty { width: 416px; height: 158px; line-height: 158px; font-size: 10px; }
body.native #monVideoImg { width: 316px; height: 158px; }
.mon-disp-row {
  padding: 5px 6px;
  margin-bottom: 4px;
  background-color: #261f42;
  border: 1px solid #42366e;
  color: #f1eefb;
  font-size: 12px;
  cursor: pointer;
}
.mon-disp-act {
  background-color: #2a8dff;
  border-color: #72b6ff;
  color: #041326;
  font-weight: bold;
}
body.native .mon-disp-row { padding: 4px 5px; font-size: 10px; margin-bottom: 3px; }
</style>
</head>
<body>

<table id="topBar" class="topbar" width="100%">
  <tr>
    <td class="tabcell" width="108"><a href="javascript:void(0)" onclick="showTab('muse')" id="tab-muse" class="tabbtn tabactive">[1] Muse</a></td>
    <td class="tabcell" width="132"><a href="javascript:void(0)" onclick="showTab('tv')" id="tab-tv" class="tabbtn">[2] ワンセグ</a></td>
    <td class="tabcell" width="132"><a href="javascript:void(0)" onclick="showTab('sys')" id="tab-sys" class="tabbtn">[3] Mac状況</a></td>
    <td class="tabcell" width="132"><a href="javascript:void(0)" onclick="showTab('mon')" id="tab-mon" class="tabbtn">[4] モニター</a></td>
    <td class="topstatus">
      <span id="topDot" class="dot"></span><span id="topMuse">接続中...</span>
      &nbsp;|&nbsp;<span id="topTime">--:--</span>
    </td>
  </tr>
</table>

<!-- PAGE 1: MUSE -->
<div id="page-muse" class="page">
  <div id="museDashView">
    <table width="100%" cellspacing="0" cellpadding="0">
      <tr valign="top">
        <td width="35%" style="padding-right:5px;">
          <div class="m-card">
            <div id="clockDate" class="m-date">----/--/--</div>
            <div id="clockTime" class="m-clock">--:--</div>
            <table width="100%" cellspacing="0" cellpadding="0" class="m-wx-row">
              <tr valign="middle">
                <td width="34%" style="padding-right:4px; white-space:nowrap;">
                  <div id="wxTemp" class="m-wx-temp">--°</div>
                </td>
                <td>
                  <div id="wxLabel" class="m-wx-sub">--</div>
                  <div id="wxHL" class="m-wx-hl">-- / --</div>
                </td>
              </tr>
            </table>
            <div class="m-sec-hd">次の予定</div>
            <div id="calList" class="muted">読み込み中...</div>
          </div>
        </td>

        <td width="34%" style="padding-right:5px;">
          <div class="m-card">
            <table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:2px;">
              <tr>
                <td class="m-col-hd">使用量</td>
                <td align="right" class="m-col-sub"><span id="usageUpdated">--:--</span> 更新</td>
              </tr>
            </table>
            <div id="usageList" class="muted">読み込み中...</div>
          </div>
        </td>

        <td width="31%">
          <div class="m-card">
            <table width="100%" cellspacing="0" cellpadding="0">
              <tr>
                <td class="m-col-hd">Muse</td>
                <td align="right"><span id="musePill" class="state-pill">接続中</span></td>
              </tr>
            </table>
            <div class="m-avatar-wrap">
              <img id="murasakiImg" src="/assets/murasaki_idle.jpg" class="m-avatar" alt="Murasaki">
            </div>
            <div class="m-name">Muse</div>
            <div id="museTranscript" class="m-sub">Hey Muse で呼びかけ待ち</div>
            <div class="bar-bg" style="height:4px; margin:3px 0 5px 0;"><div id="micLevelBar" class="bar-fill bar-ok" style="height:4px; width:0%;"></div></div>
            <table width="100%" cellspacing="0" cellpadding="0">
              <tr>
                <td width="62%" style="padding-right:3px;"><a href="javascript:void(0)" onclick="toggleIs01Mic()" id="btnIs01Mic" class="m-voice-btn">音声: --</a></td>
                <td width="38%"><a href="javascript:void(0)" onclick="toggleMusePanel(true)" id="btnOpenPanel" class="m-mini-btn">会話/設定</a></td>
              </tr>
            </table>
            <div id="museDevice" class="m-dev-txt">出力: --</div>
          </div>
        </td>
      </tr>
    </table>
  </div>

  <div id="musePanelView" style="display:none;">
    <table width="100%" cellspacing="0" cellpadding="0">
      <tr valign="top">
        <td width="42%" style="padding-right:5px;">
          <div class="m-card">
            <div style="margin-bottom:4px;">
              <a href="javascript:void(0)" onclick="toggleMusePanel(false)" class="btn btn-acc" style="display:block; padding:5px 8px; font-size:11px;">← ダッシュボードへ戻る</a>
            </div>
            <div class="m-panel-label">IS01 マイク / 感度</div>
            <div style="margin-bottom:4px; white-space:nowrap;">
              <a href="javascript:void(0)" onclick="toggleIs01Mic()" id="btnIs01Mic2" class="btn" style="padding:4px 6px; font-size:10px;">IS01マイク: --</a>
              <a href="javascript:void(0)" onclick="setMicGain(2)" id="mg-2" class="btn" style="padding:4px 6px; font-size:10px;">弱</a>
              <a href="javascript:void(0)" onclick="setMicGain(4)" id="mg-4" class="btn" style="padding:4px 6px; font-size:10px;">標準</a>
              <a href="javascript:void(0)" onclick="setMicGain(8)" id="mg-8" class="btn" style="padding:4px 6px; font-size:10px;">高</a>
            </div>
            <div class="m-panel-label">画面輝度</div>
            <div style="margin-bottom:4px; white-space:nowrap;">
              <a href="javascript:void(0)" onclick="setBrightness('auto')" id="br-auto" class="btn btn-acc" style="padding:4px 6px; font-size:10px;">自動</a>
              <a href="javascript:void(0)" onclick="setBrightness('low')" id="br-low" class="btn" style="padding:4px 6px; font-size:10px;">暗め</a>
              <a href="javascript:void(0)" onclick="setBrightness('mid')" id="br-mid" class="btn" style="padding:4px 6px; font-size:10px;">標準</a>
              <a href="javascript:void(0)" onclick="setBrightness('high')" id="br-high" class="btn" style="padding:4px 6px; font-size:10px;">明るめ</a>
            </div>
            <div class="m-panel-label">音声出力</div>
            <div style="margin-bottom:4px; white-space:nowrap;">
              <a href="javascript:void(0)" onclick="toggleAudioOutput()" id="btnAudioOut" class="btn" style="padding:4px 7px; font-size:10px;">出力: IS01本体</a>
              <a href="javascript:void(0)" onclick="testAudioOutput()" id="btnAudioTest" class="btn" style="padding:4px 7px; font-size:10px;">テスト音</a>
            </div>
            <div class="m-panel-label">直近の認識</div>
            <div id="museTranscript2" style="font-size:10px; color:#e6e0fa; line-height:13px; max-height:42px; overflow:hidden;">Hey Muse で呼びかけ待ち</div>
          </div>
        </td>
        <td width="58%">
          <div class="m-card">
            <div class="m-col-hd" style="margin-bottom:4px;">キーボード会話</div>
            <div id="chatLog" class="m-panel-chat"><div class="muted">物理キーボードで入力してEnterで送信できます。</div></div>
            <form onsubmit="return sendChat();" style="margin:6px 0 0 0;">
              <table width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td><input type="text" id="chatInput" class="chat-input" style="font-size:12px; padding:5px;" value=""></td>
                  <td width="58" style="padding-left:4px;"><input type="submit" value="送信" id="chatSend" class="btn btn-acc" style="width:100%; padding:6px 4px; font-size:11px;"></td>
                </tr>
                <tr>
                  <td colspan="2" style="padding-top:4px; font-size:11px; color:#c8bfe8;">
                    <input type="checkbox" id="chatSpeak" checked="checked"> <label for="chatSpeak">返答を読み上げる</label>
                    &nbsp;&nbsp;<span id="chatStatus" class="muted"></span>
                  </td>
                </tr>
              </table>
            </form>
          </div>
        </td>
      </tr>
    </table>
  </div>
</div>

<!-- PAGE 2: ONESEG -->
<div id="page-tv" class="page" style="display:none;">
  <div class="card" style="padding:4px 7px; margin-bottom:5px;">
    <table width="100%">
      <tr>
        <td width="76" style="padding-right:6px;">
          <a href="javascript:void(0)" onclick="tvTogglePower()" id="tvPowerBtn" class="btn btn-acc" style="display:block; padding:4px 6px; font-size:11px; white-space:nowrap;">受信開始</a>
        </td>
        <td style="font-size:12px; font-weight:bold; white-space:nowrap; overflow:hidden;" id="tvStatusText">ワンセグ状況を確認中...</td>
        <td align="right" width="318" style="white-space:nowrap;">
          <a href="javascript:void(0)" onclick="tvQuality('fast')" id="tq-fast" class="btn" style="padding:3px 6px; font-size:11px;">軽量</a>
          <a href="javascript:void(0)" onclick="tvQuality('metalfx')" id="tq-metalfx" class="btn" style="padding:3px 6px; font-size:11px;">MetalFX</a>
          <a href="javascript:void(0)" onclick="tvQuality('ai')" id="tq-ai" class="btn" style="padding:3px 6px; font-size:11px;">AI</a>
          <a href="javascript:void(0)" onclick="tvQuality('raw')" id="tq-raw" class="btn" style="padding:3px 6px; font-size:11px;">原画</a>
          &nbsp;<a href="javascript:void(0)" onclick="tvToggleVideo()" id="tvVidBtn" class="btn btn-on" style="padding:3px 6px; font-size:11px;">映像: ON</a>
        </td>
      </tr>
    </table>
  </div>

  <table width="100%" cellspacing="0" cellpadding="0">
    <tr valign="top">
      <td width="466" style="padding-right:6px;">
        <div class="card" style="padding:4px; margin-bottom:5px;">
          <div class="tv-stage" onclick="if(curTvRunning && tvVideoEnabled) enterTvFullscreen();" style="cursor:pointer;">
            <img id="tvVideoImg" width="448" height="252" style="display:none; background-color:#000000; border:0; cursor:pointer;" alt="OneSeg">
            <div id="tvVideoEmpty" class="tv-empty">停止中（「受信開始」でAI超解像を表示）</div>
          </div>
        </div>
        <div class="card" style="padding:4px 5px; margin-bottom:0;">
          <table width="100%" cellspacing="0" cellpadding="0">
            <tr valign="top">
              <td id="tvChGrid"></td>
              <td width="86" style="padding-left:5px;">
                <a href="javascript:void(0)" onclick="tvAudioToggle()" id="tvAudioBtn" class="btn" style="display:block; padding:4px 2px; font-size:11px; margin-bottom:3px;">音声: --</a>
                <table width="100%" cellspacing="0" cellpadding="0">
                  <tr>
                    <td width="50%" style="padding-right:1px;"><a href="javascript:void(0)" onclick="tvVol('down')" class="btn" style="display:block; padding:4px 2px; font-size:11px;">−</a></td>
                    <td width="50%" style="padding-left:1px;"><a href="javascript:void(0)" onclick="tvVol('up')" class="btn" style="display:block; padding:4px 2px; font-size:11px;">＋</a></td>
                  </tr>
                </table>
              </td>
            </tr>
          </table>
        </div>
      </td>
      <td>
        <div class="card" style="padding:6px 7px; margin-bottom:0;">
          <table width="100%" style="margin-bottom:4px;">
            <tr>
              <td class="card-title" style="margin:0;">番組表（タップで選局）</td>
              <td align="right"><span id="epgMeta" class="muted">--</span> &nbsp;<a href="javascript:void(0)" onclick="loadEpg(true)" class="btn" style="padding:2px 7px; font-size:11px;">更新</a></td>
            </tr>
          </table>
          <div id="epgList" style="max-height:292px; overflow:auto;"><div class="muted">読み込み中...</div></div>
        </div>
      </td>
    </tr>
  </table>
</div>

<!-- PAGE 3: MAC SYSTEM MONITOR -->
<div id="page-sys" class="page" style="display:none;">
  <table width="100%">
    <tr valign="top">
      <td width="33%" style="padding-right:5px;">
        <div class="card">
          <div class="card-title">CPU 使用率</div>
          <div id="sysCpuVal" class="metric-big">--%</div>
          <div class="bar-bg" style="margin:4px 0;"><div id="sysCpuBar" class="bar-fill" style="width:0%;"></div></div>
          <div id="sysCpuSub" class="metric-sub">user -- / sys --</div>
        </div>
      </td>
      <td width="34%" style="padding-right:5px;">
        <div class="card">
          <div class="card-title">メモリ</div>
          <div id="sysMemVal" class="metric-big">--%</div>
          <div class="bar-bg" style="margin:4px 0;"><div id="sysMemBar" class="bar-fill" style="width:0%;"></div></div>
          <div id="sysMemSub" class="metric-sub">-- / -- GB</div>
        </div>
      </td>
      <td width="33%">
        <div class="card">
          <div class="card-title">ディスク / 稼働時間</div>
          <div id="sysDiskVal" class="metric-big">--%</div>
          <div class="bar-bg" style="margin:4px 0;"><div id="sysDiskBar" class="bar-fill" style="width:0%;"></div></div>
          <div id="sysDiskSub" class="metric-sub">-- / -- GB</div>
        </div>
      </td>
    </tr>
  </table>

  <div class="card">
    <div class="card-title">常駐サービス状況 <span id="sysHwInfo" class="muted" style="font-weight:normal;"></span></div>
    <div id="sysServices" class="muted">読み込み中...</div>
    <div id="is01HealthRow" class="muted" style="margin-top:3px;">IS01本体: 取得中...</div>
  </div>

  <div class="card">
    <table width="100%" style="margin-bottom:4px;">
      <tr>
        <td class="card-title" style="margin:0;">プロセス上位（<span id="sysUpdated">--:--:--</span> 更新）</td>
        <td align="right">
          <a href="javascript:void(0)" onclick="setSysSort('cpu')" id="sort-cpu" class="btn btn-acc" style="padding:2px 8px; font-size:11px;">CPU順</a>
          <a href="javascript:void(0)" onclick="setSysSort('mem')" id="sort-mem" class="btn" style="padding:2px 8px; font-size:11px;">メモリ順</a>
        </td>
      </tr>
    </table>
    <table class="proc-tbl" id="procTable">
      <tr><th width="55">PID</th><th>プロセス名</th><th class="num" width="70">CPU%</th><th class="num" width="90">メモリ</th></tr>
      <tr><td colspan="4" class="muted">読み込み中...</td></tr>
    </table>
  </div>
</div>

<!-- PAGE 4: EXTENDED MONITOR -->
<div id="page-mon" class="page" style="display:none;">
  <div class="card" style="padding:4px 7px; margin-bottom:5px;">
    <table width="100%">
      <tr>
        <td width="76" style="padding-right:6px;">
          <a href="javascript:void(0)" onclick="monTogglePower()" id="monPowerBtn" class="btn btn-acc" style="display:block; padding:4px 6px; font-size:11px; white-space:nowrap;">開始</a>
        </td>
        <td style="font-size:12px; font-weight:bold; white-space:nowrap; overflow:hidden;" id="monStatusText">拡張モニター停止中</td>
        <td align="right" width="340" style="white-space:nowrap;">
          <a href="javascript:void(0)" onclick="monSetPreset('crisp')" id="mp-crisp" class="btn btn-acc" style="padding:3px 6px; font-size:11px;">くっきり</a>
          <a href="javascript:void(0)" onclick="monSetPreset('smooth')" id="mp-smooth" class="btn" style="padding:3px 6px; font-size:11px;">なめらか</a>
          <a href="javascript:void(0)" onclick="monSetPreset('turbo')" id="mp-turbo" class="btn" style="padding:3px 6px; font-size:11px;">30fps</a>
          <a href="javascript:void(0)" onclick="enterMonFullscreen()" id="monFsBtn" class="btn" style="padding:3px 6px; font-size:11px;">全画面</a>
          <a href="javascript:void(0)" onclick="monLoadDisplays(true)" class="btn" style="padding:3px 6px; font-size:11px;">再検出</a>
        </td>
      </tr>
    </table>
  </div>

  <table width="100%" cellspacing="0" cellpadding="0">
    <tr valign="top">
      <td width="68%" style="padding-right:6px;">
        <div class="card" style="padding:4px; margin-bottom:4px;">
          <div class="mon-stage" onclick="if(curMonRunning) enterMonFullscreen();" style="cursor:pointer;">
            <img id="monVideoImg" width="560" height="280" style="display:none; background-color:#000000; border:0; cursor:pointer;" alt="Extended Monitor">
            <div id="monVideoEmpty" class="mon-empty">停止中（「開始」で拡張画面を表示）</div>
          </div>
        </div>
        <div class="card" style="padding:4px 7px; margin-bottom:0;">
          <table width="100%" cellspacing="0" cellpadding="0">
            <tr>
              <td style="padding-right:6px; white-space:nowrap;">
                <span class="card-title" style="display:inline; margin-right:6px;">CarPlay (iPhone USB)</span>
                <span id="cpStatusLine" class="muted">状態: 停止中</span>
              </td>
              <td align="right" width="236" style="white-space:nowrap;">
                <a href="javascript:void(0)" onclick="carplayToggleAudioOut()" id="cpAudioBtn" class="btn btn-on" style="padding:3px 6px; font-size:10px; white-space:nowrap; margin-right:3px;">音: IS01</a>
                <a href="javascript:void(0)" onclick="carplayToggle()" id="cpToggleBtn" class="btn btn-acc" style="padding:3px 6px; font-size:10px; white-space:nowrap; margin-right:3px;">CarPlay開始</a>
                <a href="javascript:void(0)" onclick="enterCarPlayFullscreen()" id="cpFsBtn" class="btn" style="padding:3px 6px; font-size:10px; white-space:nowrap;">全画面操作</a>
              </td>
            </tr>
          </table>
        </div>
      </td>
      <td width="32%">
        <div class="card" style="padding:4px 6px; margin-bottom:4px;">
          <div class="card-title">拡張ディスプレイ</div>
          <div id="monDisplayList" class="muted">読み込み中...</div>
        </div>
        <div class="card" style="padding:4px 6px; margin-bottom:0;">
          <div class="card-title">AirPlayキャスト (IS01)</div>
          <div id="castStatusLine" class="muted" style="margin-bottom:3px;">状態: 初期化中...</div>
          <table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:2px;">
            <tr>
              <td width="50%" style="padding-right:2px; padding-bottom:2px;">
                <a href="javascript:void(0)" onclick="castToggleEnabled()" id="castToggleBtn" class="btn btn-on" style="display:block; padding:3px 2px; font-size:9px; white-space:nowrap;">待機: ON</a>
              </td>
              <td width="50%" style="padding-bottom:2px;">
                <a href="javascript:void(0)" onclick="enterCastFullscreen()" id="castFsBtn" class="btn" style="display:block; padding:3px 2px; font-size:9px; white-space:nowrap;">全画面</a>
              </td>
            </tr>
            <tr>
              <td width="50%" style="padding-right:2px;">
                <a href="javascript:void(0)" onclick="castTogglePreset()" id="castPresetBtn" class="btn btn-on" style="display:block; padding:3px 2px; font-size:9px; white-space:nowrap;">画質: くっきり</a>
              </td>
              <td width="50%">
                <a href="javascript:void(0)" onclick="castToggleAudioOut()" id="castAudioBtn" class="btn btn-on" style="display:block; padding:3px 2px; font-size:9px; white-space:nowrap;">音: Mac</a>
              </td>
            </tr>
          </table>
          <div id="usbModeLine" class="muted" style="font-size:9px; line-height:11px;">転送: 確認中 / f:全画面</div>
        </div>
      </td>
    </tr>
  </table>
</div>

<!-- FULLSCREEN ONESEG VIEW -->
<div id="tvFsPage" onclick="exitTvFullscreen()" style="display:none; width:854px; height:416px; background-color:#000000; text-align:center; padding-top:0; cursor:pointer;">
  <img id="tvFsImg" width="736" height="414" style="display:inline; border:0; background-color:#000000; vertical-align:middle;" alt="">
</div>

<script type="text/javascript">
var curTab = 'muse';
var curMuseState = 'off';
var curTvCh = 0;
var curTvAudio = false;
var curTvRunning = false;
var curTvQuality = 'ai';
var is01MicEnabled = false;
var curAudioTarget = 'is01';
var tvPowerBusy = false;
var tvVideoEnabled = true;
var tvFullscreen = false;
var tvFrameTimer = null;
var tvFrameLoading = false;
var tvFrameSeq = 0;
var tvTrimCount = 0;
var tvImgLoader = null;
var curSysSort = 'cpu';
var chatBusy = false;
var musePanelOpen = false;
var museInitChecked = false;
var curMonRunning = false;
var curMonUuid = '';
var curMonName = '';
var curMonPreset = 'crisp';
var monPowerBusy = false;
var monFullscreen = false;
var monFrameTimer = null;
var monFrameLoading = false;
var monFrameSeq = 0;
var monImgLoader = null;
var monTrimCount = 0;
var monDisplays = [];
var curCastEnabled = true;
var curCastActive = false;
var curCastSessionId = 0;
var castFullscreen = false;
var castDismissedSession = 0;
var castBusy = false;
var curUsbAvailable = false;
var curCastAudioOut = 'mac';
var curCastPreset = 'crisp';
var curCpRunning = false;
var curCpAudioOut = 'is01';
var curCpActive = false;
var curCpSessionId = 0;
var cpFullscreen = false;
var cpDismissedSession = 0;
var cpBusy = false;

var CHANNELS = [
  [27, "NHK"], [26, "Eテレ"], [25, "日テレ"], [24, "テレ朝"],
  [22, "TBS"], [23, "テレ東"], [21, "フジ"], [16, "MX"]
];

var STATE_LABELS = {
  "off": "停止中",
  "waiting": "待機中",
  "recording": "聞き取り中",
  "transcribing": "認識中",
  "thinking": "思考中",
  "speaking": "発話中"
};

function esc(s) {
  if (s === null || s === undefined) return '';
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function xhrGet(url, cb) {
  var x = new XMLHttpRequest();
  x.open('GET', url, true);
  x.onreadystatechange = function() {
    if (x.readyState === 4) {
      if (x.status === 200) {
        try {
          var d = eval('(' + x.responseText + ')');
          cb(null, d);
        } catch (e) {
          cb(e, null);
        }
      } else {
        cb(new Error('HTTP ' + x.status), null);
      }
    }
  };
  try { x.send(null); } catch (e) { cb(e, null); }
}

function xhrPost(url, bodyStr, cb) {
  var x = new XMLHttpRequest();
  x.open('POST', url, true);
  x.setRequestHeader('Content-Type', 'application/x-www-form-urlencoded; charset=utf-8');
  x.onreadystatechange = function() {
    if (x.readyState === 4) {
      if (x.status === 200) {
        try {
          var d = eval('(' + x.responseText + ')');
          cb(null, d);
        } catch (e) {
          cb(e, null);
        }
      } else {
        cb(new Error('HTTP ' + x.status), null);
      }
    }
  };
  try { x.send(bodyStr || ''); } catch (e) { cb(e, null); }
}

function tvAutoStopForMuse() {
  if (!curTvRunning || tvPowerBusy) return;
  tvPowerBusy = true;
  stopTvVideoLoop();
  xhrPost('/api/tv/stop', '', function(err, d) {
    tvPowerBusy = false;
    if (!err && d) {
      renderTvStatus(d);
    } else {
      loadState();
    }
  });
}

function showTab(name) {
  if (tvFullscreen) exitTvFullscreen();
  if (monFullscreen) exitMonFullscreen();
  if (castFullscreen) exitCastFullscreen(true);
  curTab = name;
  var names = ['muse', 'tv', 'sys', 'mon'];
  var i, n;
  for (i = 0; i < names.length; i++) {
    n = names[i];
    document.getElementById('page-' + n).style.display = (n === name) ? 'block' : 'none';
    document.getElementById('tab-' + n).className = (n === name) ? 'tabbtn tabactive' : 'tabbtn';
  }
  if (name === 'tv') {
    monStopPreviewLoop();
    loadEpg(false);
    updateTvVideoState();
  } else if (name === 'mon') {
    stopTvVideoLoop();
    monLoadDisplays();
    monUpdatePreviewState();
  } else {
    stopTvVideoLoop();
    monStopPreviewLoop();
    if (name === 'muse') {
      tvAutoStopForMuse();
    } else if (name === 'sys') {
      loadSystem();
    }
  }
}

function barClass(pct, isRemaining) {
  if (isRemaining) {
    if (pct <= 15) return 'bar-fill bar-bad';
    if (pct <= 35) return 'bar-fill bar-warn';
    return 'bar-fill bar-ok';
  }
  if (pct >= 85) return 'bar-fill bar-bad';
  if (pct >= 65) return 'bar-fill bar-warn';
  return 'bar-fill';
}

function renderMuseAvatar(state) {
  var img = document.getElementById('murasakiImg');
  var src = '/assets/murasaki_idle.jpg';
  if (state === 'thinking' || state === 'transcribing' || state === 'recording') {
    src = '/assets/murasaki_working.jpg';
  } else if (state === 'speaking') {
    src = '/assets/murasaki_speaking.jpg';
  }
  if (img.getAttribute('src') !== src) {
    img.setAttribute('src', src);
  }
}

function renderChatHistory(list) {
  var box = document.getElementById('chatLog');
  if (!list || list.length === 0) {
    return;
  }
  var html = '';
  var i, it;
  for (i = 0; i < list.length; i++) {
    it = list[i];
    html += '<div style="margin-bottom:5px; padding-bottom:4px; border-bottom:1px solid #261e40;">';
    html += '<div class="chat-u">[' + esc(it.time) + '] あなた: ' + esc(it.user) + '</div>';
    if (it.error) {
      html += '<div class="chat-err">エラー: ' + esc(it.error) + '</div>';
    } else if (it.reply) {
      html += '<div class="chat-a">Muse: ' + esc(it.reply) + '</div>';
    }
    html += '</div>';
  }
  box.innerHTML = html;
}

function toggleMusePanel(on) {
  musePanelOpen = !!on;
  var dv = document.getElementById('museDashView');
  var pv = document.getElementById('musePanelView');
  if (dv) dv.style.display = musePanelOpen ? 'none' : 'block';
  if (pv) pv.style.display = musePanelOpen ? 'block' : 'none';
  if (musePanelOpen) {
    var inp = document.getElementById('chatInput');
    if (inp) {
      try { inp.focus(); } catch (e) {}
    }
  }
}

function renderState(d) {
  if (!d) return;
  document.getElementById('topTime').innerHTML = esc(d.time || '--:--');
  document.getElementById('clockTime').innerHTML = esc(d.time || '--:--');
  document.getElementById('clockDate').innerHTML = esc(d.date_short || d.date || '');

  // Weather
  if (d.weather) {
    var w = d.weather;
    var wPlace = w.place || '';
    var wLabel = w.label || '';
    document.getElementById('wxTemp').innerHTML = (w.temp !== null && w.temp !== undefined) ? (esc(w.temp) + '°') : '--°';
    document.getElementById('wxLabel').innerHTML = esc(wPlace && wLabel ? (wPlace + '・' + wLabel) : (wPlace + wLabel));
    document.getElementById('wxHL').innerHTML = '最高 ' + (w.max !== null ? esc(w.max) + '°' : '--') + ' / 最低 ' + (w.min !== null ? esc(w.min) + '°' : '--');
  }

  // Calendar
  var calEl = document.getElementById('calList');
  if (d.calendar && d.calendar.events && d.calendar.events.length > 0) {
    var ch = '';
    var i, ev;
    for (i = 0; i < d.calendar.events.length && i < 3; i++) {
      ev = d.calendar.events[i];
      ch += '<div class="m-ev-item">';
      ch += '<div class="m-ev-time">' + esc(ev.when) + '</div>';
      ch += '<div class="m-ev-title">' + esc(ev.title) + '</div>';
      ch += '</div>';
    }
    calEl.innerHTML = ch;
  } else {
    calEl.innerHTML = '<div class="m-ev-item"><div class="m-ev-title" style="color:#9c92bf;">予定なし</div></div>';
  }

  // AI usage
  var uu = document.getElementById('usageUpdated');
  if (uu) uu.innerHTML = esc(d.updated || d.time || '--:--');
  var usEl = document.getElementById('usageList');
  if (d.usage && d.usage.providers && d.usage.providers.length > 0) {
    var uh = '';
    var j, p, hasW, wl, hasS, sl, barLabel, hasBar, barPct, pctCls, barCls, lastCls;
    for (j = 0; j < d.usage.providers.length; j++) {
      p = d.usage.providers[j];
      hasW = (p.week_left !== null && p.week_left !== undefined);
      wl = hasW ? p.week_left : 0;
      hasS = (p.short_left !== null && p.short_left !== undefined);
      sl = hasS ? p.short_left : 0;
      if (hasS) {
        barLabel = '5h';
        hasBar = true;
        barPct = sl;
      } else if (p.sub_left !== null && p.sub_left !== undefined) {
        barLabel = p.sub_label || '追加';
        hasBar = true;
        barPct = p.sub_left;
      } else {
        barLabel = p.sub_label || '週';
        hasBar = hasW;
        barPct = hasW ? wl : 0;
      }
      if (hasW && wl <= 15) pctCls = 'm-use-pct pct-bad';
      else if (hasW && wl <= 35) pctCls = 'm-use-pct pct-warn';
      else pctCls = 'm-use-pct pct-ok';
      if (barPct <= 15) barCls = 'm-use-bar bar-bad';
      else if (barPct <= 35) barCls = 'm-use-bar bar-warn';
      else barCls = 'm-use-bar';
      lastCls = (j === d.usage.providers.length - 1) ? 'm-use-blk m-use-last' : 'm-use-blk';
      uh += '<div class="' + lastCls + '">';
      uh += '<table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:2px;"><tr valign="bottom">';
      uh += '<td class="m-use-name">' + esc(p.name) + ' <span class="m-use-cap">週間</span></td>';
      uh += '<td align="right" class="' + pctCls + '">' + (hasW ? (wl + '%') : '--') + '</td>';
      uh += '</tr></table>';
      uh += '<table width="100%" cellspacing="0" cellpadding="0"><tr>';
      uh += '<td width="28" class="m-use-5h">' + esc(barLabel) + '</td>';
      uh += '<td style="padding-right:5px;"><div class="m-use-bar-bg"><div class="' + barCls + '" style="width:' + barPct + '%;"></div></div></td>';
      uh += '<td width="34" align="right" class="m-use-5h">' + (hasBar ? (barPct + '%') : '--') + '</td>';
      uh += '</tr></table>';
      uh += '</div>';
    }
    usEl.innerHTML = uh;
  }

  // Muse state
  if (d.muse) {
    var m = d.muse;
    var st = m.state || 'off';
    curMuseState = st;
    var label = STATE_LABELS[st] || st;
    var dot = document.getElementById('topDot');
    var pill = document.getElementById('musePill');
    if (st === 'waiting') {
      dot.className = 'dot dot-wait';
      pill.className = 'state-pill pill-wait';
    } else if (st === 'speaking') {
      dot.className = 'dot dot-talk';
      pill.className = 'state-pill pill-talk';
    } else if (st === 'recording' || st === 'transcribing' || st === 'thinking') {
      dot.className = 'dot dot-busy';
      pill.className = 'state-pill pill-busy';
    } else {
      dot.className = 'dot';
      pill.className = 'state-pill';
    }
    document.getElementById('topMuse').innerHTML = 'Muse: ' + esc(label);
    pill.innerHTML = esc(label);
    var micInfo = m.is01_mic || {};
    is01MicEnabled = !!micInfo.enabled;
    var aoInfo = m.audio_output_info || {};
    curAudioTarget = aoInfo.target || m.audio_output || 'is01';
    var outLabel = (curAudioTarget === 'is01') ? 'IS01本体' : (m.device || 'SRS-X1');
    document.getElementById('museDevice').innerHTML = '出力: ' + esc(outLabel);

    var bm = document.getElementById('btnIs01Mic');
    if (bm) {
      if (is01MicEnabled) {
        bm.innerHTML = micInfo.connected ? '音声: ON' : '音声: 接続中';
        bm.className = micInfo.connected ? 'm-voice-btn btn-on' : 'm-voice-btn';
      } else {
        bm.innerHTML = '音声: OFF';
        bm.className = 'm-voice-btn';
      }
    }
    var bm2 = document.getElementById('btnIs01Mic2');
    if (bm2) {
      if (is01MicEnabled) {
        bm2.innerHTML = micInfo.connected ? 'IS01マイク: ON' : 'IS01マイク: 接続中';
        bm2.className = micInfo.connected ? 'btn btn-on' : 'btn';
      } else {
        bm2.innerHTML = 'IS01マイク: OFF';
        bm2.className = 'btn';
      }
    }
    var gval = micInfo.gain || 4;
    var gids = [2, 4, 8];
    var gi, gel;
    for (gi = 0; gi < gids.length; gi++) {
      gel = document.getElementById('mg-' + gids[gi]);
      if (gel) {
        gel.className = (Math.round(gval) === gids[gi]) ? 'btn btn-acc' : 'btn';
      }
    }
    var bao = document.getElementById('btnAudioOut');
    if (bao) {
      bao.innerHTML = '出力: ' + ((curAudioTarget === 'is01') ? 'IS01本体' : 'SRS-X1');
      bao.className = (curAudioTarget === 'is01') ? 'btn btn-on' : 'btn';
    }
    var lv = document.getElementById('micLevelBar');
    if (lv) {
      lv.style.width = (micInfo.level || 0) + '%';
    }
    var trTxt = m.transcript || 'Hey Muse で呼びかけ待ち';
    var tEl = document.getElementById('museTranscript');
    if (tEl) {
      tEl.innerHTML = esc(trTxt);
    }
    var tEl2 = document.getElementById('museTranscript2');
    if (tEl2) {
      tEl2.innerHTML = esc(trTxt);
    }
    if (window.IS01App && window.IS01App.setKeepScreenOn) {
      try { window.IS01App.setKeepScreenOn(curTvRunning || is01MicEnabled); } catch (e) {}
    }
    renderMuseAvatar(st);
    if (m.chat_history && m.chat_history.length > 0) {
      renderChatHistory(m.chat_history);
    }
  }

  // TV status
  if (d.tv) {
    renderTvStatus(d.tv);
    if (!museInitChecked) {
      museInitChecked = true;
      if (curTab === 'muse' && curTvRunning) {
        tvAutoStopForMuse();
      }
    }
  }

  // Extended monitor status
  if (d.monitor) {
    renderMonStatus(d.monitor);
  }

  // USB transport status
  if (d.usb) {
    curUsbAvailable = !!d.usb.available;
  }

  // AirPlay cast status
  if (d.cast) {
    renderCastStatus(d.cast);
  }

  // CarPlay status
  if (d.carplay) {
    renderCarPlayStatus(d.carplay);
  }
}

function stopTvVideoLoop() {
  if (tvFrameTimer !== null) {
    clearTimeout(tvFrameTimer);
    tvFrameTimer = null;
  }
  tvFrameLoading = false;
  tvImgLoader = null;
}

function showTvPlaceholder(msg) {
  var img = document.getElementById('tvVideoImg');
  var emp = document.getElementById('tvVideoEmpty');
  if (img) img.style.display = 'none';
  if (emp) {
    emp.innerHTML = esc(msg);
    emp.style.display = 'block';
  }
}

function isNativeApp() {
  return !!(window.IS01App && window.IS01App.setFullscreen);
}

function hasNativeTvFs() {
  return !!(window.IS01App && window.IS01App.startNativeTvFullscreen);
}

function enterTvFullscreen() {
  if (tvFullscreen) return;
  if (!curTvRunning || !tvVideoEnabled || curTab !== 'tv') return;
  tvFullscreen = true;
  if (hasNativeTvFs()) {
    stopTvVideoLoop();
    try { window.IS01App.startNativeTvFullscreen(); } catch (e) {}
    return;
  }
  var fsPage = document.getElementById('tvFsPage');
  var fimg = document.getElementById('tvFsImg');
  if (isNativeApp()) {
    window.IS01App.setFullscreen(true);
    if (fsPage) { fsPage.style.width = '640px'; fsPage.style.height = '320px'; }
    if (fimg) { fimg.width = 569; fimg.height = 320; }
  } else {
    if (fsPage) { fsPage.style.width = '854px'; fsPage.style.height = '416px'; }
    if (fimg) { fimg.width = 736; fimg.height = 414; }
  }
  document.getElementById('topBar').style.display = 'none';
  document.getElementById('page-tv').style.display = 'none';
  document.body.style.backgroundColor = '#000000';
  var vimg = document.getElementById('tvVideoImg');
  if (vimg && fimg && vimg.src) fimg.src = vimg.src;
  if (fsPage) fsPage.style.display = 'block';
  window.scrollTo(0, 0);
  if (tvFrameTimer !== null) {
    clearTimeout(tvFrameTimer);
    tvFrameTimer = null;
  }
  tvFrameLoading = false;
  tvImgLoader = null;
  requestNextTvFrame();
}

function exitTvFullscreen() {
  if (!tvFullscreen) return;
  tvFullscreen = false;
  if (hasNativeTvFs()) {
    try { window.IS01App.stopNativeTvFullscreen(); } catch (e) {}
    if (curTab === 'tv' && curTvRunning && tvVideoEnabled) {
      startTvVideoLoop();
    }
    return;
  }
  if (isNativeApp()) {
    window.IS01App.setFullscreen(false);
  }
  document.getElementById('tvFsPage').style.display = 'none';
  document.body.style.backgroundColor = '#130f21';
  document.getElementById('topBar').style.display = '';
  document.getElementById('page-' + curTab).style.display = 'block';
  var vimg = document.getElementById('tvVideoImg');
  var fimg = document.getElementById('tvFsImg');
  if (vimg && fimg && fimg.src && curTab === 'tv') {
    vimg.src = fimg.src;
    vimg.style.display = 'block';
  }
  window.scrollTo(0, 0);
}

function requestNextTvFrame() {
  tvFrameTimer = null;
  if (curTab !== 'tv' || !curTvRunning || !tvVideoEnabled) {
    stopTvVideoLoop();
    return;
  }
  if (tvFrameLoading) return;
  tvFrameLoading = true;
  var seq = ++tvFrameSeq;
  var isFs = tvFullscreen;
  var url = '/api/tv/frame.jpg?' + (isFs ? 'fs=1&' : '') + 't=' + (new Date().getTime()) + '&n=' + seq;
  var loader = new Image();
  tvImgLoader = loader;
  loader.onload = function() {
    if (tvImgLoader !== loader) return;
    tvFrameLoading = false;
    if (tvFullscreen) {
      var fimg = document.getElementById('tvFsImg');
      if (fimg) fimg.src = url;
    } else {
      var img = document.getElementById('tvVideoImg');
      var emp = document.getElementById('tvVideoEmpty');
      if (img) {
        img.src = url;
        img.style.display = 'block';
      }
      if (emp) emp.style.display = 'none';
    }
    loader.onload = null;
    loader.onerror = null;
    tvTrimCount++;
    if (tvTrimCount >= 50) {
      tvTrimCount = 0;
      if (window.IS01App && window.IS01App.trimCache) {
        try { window.IS01App.trimCache(); } catch (e) {}
      }
    }
    if (curTab === 'tv' && curTvRunning && tvVideoEnabled) {
      tvFrameTimer = setTimeout(requestNextTvFrame, 240);
    }
  };
  loader.onerror = function() {
    if (tvImgLoader !== loader) return;
    tvFrameLoading = false;
    loader.onload = null;
    loader.onerror = null;
    if (curTab === 'tv' && curTvRunning && tvVideoEnabled) {
      tvFrameTimer = setTimeout(requestNextTvFrame, 800);
    }
  };
  loader.src = url;
}

function startTvVideoLoop() {
  if (curTab !== 'tv' || !curTvRunning || !tvVideoEnabled) return;
  if (tvFrameLoading || tvFrameTimer !== null) return;
  requestNextTvFrame();
}

function updateTvVideoState() {
  var vb = document.getElementById('tvVidBtn');
  if (vb) {
    vb.innerHTML = '映像: ' + (tvVideoEnabled ? 'ON' : 'OFF');
    vb.className = tvVideoEnabled ? 'btn btn-on' : 'btn';
    vb.style.padding = isNativeApp() ? '2px 4px' : '3px 6px';
    vb.style.fontSize = isNativeApp() ? '9px' : '11px';
  }
  if (!curTvRunning) {
    if (tvFullscreen) exitTvFullscreen();
    stopTvVideoLoop();
    showTvPlaceholder('停止中（「受信開始」でAI超解像を表示）');
    return;
  }
  if (!tvVideoEnabled) {
    if (tvFullscreen) exitTvFullscreen();
    stopTvVideoLoop();
    showTvPlaceholder('映像表示 OFF（「映像: ON」で再開）');
    return;
  }
  if (curTab === 'tv') {
    var vimg = document.getElementById('tvVideoImg');
    if (vimg && vimg.style.display === 'none') {
      showTvPlaceholder('受信中・映像待機中...（電波確認中）');
    }
    startTvVideoLoop();
  }
}

function tvToggleVideo() {
  tvVideoEnabled = !tvVideoEnabled;
  updateTvVideoState();
}

function tvTogglePower() {
  if (tvPowerBusy) return;
  tvPowerBusy = true;
  var pb = document.getElementById('tvPowerBtn');
  if (!curTvRunning) {
    if (pb) {
      pb.innerHTML = '起動中...';
      pb.className = 'btn';
    }
    showTvPlaceholder('IS01TV 起動中...');
    var startCh = (curTvCh >= 13 && curTvCh <= 62) ? curTvCh : 25;
    var startQ = curTvQuality || 'ai';
    xhrPost('/api/tv/start', 'ch=' + encodeURIComponent(startCh) + '&quality=' + encodeURIComponent(startQ), function(err, d) {
      tvPowerBusy = false;
      if (err || !d || !d.running) {
        if (pb) {
          pb.innerHTML = '受信開始';
          pb.className = 'btn btn-acc';
        }
        showTvPlaceholder('起動失敗: ' + ((d && d.error) || '通信エラー'));
        return;
      }
      renderTvStatus(d);
    });
  } else {
    if (pb) {
      pb.innerHTML = '停止中...';
      pb.className = 'btn';
    }
    stopTvVideoLoop();
    xhrPost('/api/tv/stop', '', function(err, d) {
      tvPowerBusy = false;
      if (!err && d) {
        renderTvStatus(d);
      } else {
        loadState();
      }
    });
  }
}

function renderTvStatus(tv) {
  curTvRunning = !!tv.running;
  curTvCh = tv.ch || 0;
  curTvAudio = !!tv.audio;
  if (tv.quality) curTvQuality = tv.quality;
  var txt = document.getElementById('tvStatusText');
  var pb = document.getElementById('tvPowerBtn');
  if (curTvRunning) {
    txt.innerHTML = esc(tv.chName || (curTvCh + 'ch')) + ' (' + esc(curTvCh) + 'ch) / ' + esc(tv.quality || '');
    if (pb && !tvPowerBusy) {
      pb.innerHTML = '停止';
      pb.className = 'btn btn-stop';
    }
  } else {
    txt.innerHTML = '停止中（番組表のみ）';
    if (pb && !tvPowerBusy) {
      pb.innerHTML = '受信開始';
      pb.className = 'btn btn-acc';
    }
  }
  var qlist = ['fast', 'metalfx', 'ai', 'raw'];
  var i, q, el;
  for (i = 0; i < qlist.length; i++) {
    q = qlist[i];
    el = document.getElementById('tq-' + q);
    if (el) {
      el.className = (curTvRunning && tv.quality === q) ? 'btn btn-acc' : 'btn';
      el.style.padding = isNativeApp() ? '2px 4px' : '3px 6px';
      el.style.fontSize = isNativeApp() ? '9px' : '11px';
    }
  }
  var ab = document.getElementById('tvAudioBtn');
  ab.innerHTML = '音声: ' + (curTvAudio ? 'ON' : 'OFF');
  ab.className = curTvAudio ? 'btn btn-on' : 'btn';
  ab.style.padding = isNativeApp() ? '3px 1px' : '4px 2px';
  ab.style.fontSize = isNativeApp() ? '9px' : '11px';
  ab.style.marginBottom = isNativeApp() ? '2px' : '3px';
  if (window.IS01App && window.IS01App.setKeepScreenOn) {
    try { window.IS01App.setKeepScreenOn(curTvRunning); } catch (e) {}
  }
  renderTvGrid();
  updateTvVideoState();
}

function renderTvGrid() {
  var html = '<table width="100%" cellspacing="0" cellpadding="0">';
  var i, c, cls;
  for (i = 0; i < CHANNELS.length; i++) {
    if (i % 4 === 0) html += '<tr>';
    c = CHANNELS[i];
    cls = (curTvRunning && curTvCh === c[0]) ? 'tv-btn tv-active' : 'tv-btn';
    html += '<td width="25%" style="padding:0 2px;"><a href="javascript:void(0)" onclick="tvTune(' + c[0] + ')" class="' + cls + '">' + esc(c[1]) + '</a></td>';
    if (i % 4 === 3) html += '</tr>';
  }
  html += '</table>';
  document.getElementById('tvChGrid').innerHTML = html;
}

function tvTune(ch) {
  xhrPost('/api/tv/ch', 'ch=' + encodeURIComponent(ch), function(err, d) {
    if (!err && d) renderTvStatus(d);
    if (curTab === 'tv') loadEpg(false);
  });
}

function tvQuality(mode) {
  xhrPost('/api/tv/quality', 'mode=' + encodeURIComponent(mode), function(err, d) {
    if (!err && d) renderTvStatus(d);
  });
}

function tvAudioToggle() {
  var next = curTvAudio ? 0 : 1;
  xhrPost('/api/tv/audio', 'on=' + next, function(err, d) {
    if (!err && d) renderTvStatus(d);
  });
}

function tvVol(dir) {
  xhrPost('/api/tv/vol', 'dir=' + encodeURIComponent(dir), function() {});
}

function loadEpg(force) {
  var meta = document.getElementById('epgMeta');
  if (force) meta.innerHTML = '更新中...';
  xhrGet('/api/tv/epg' + (force ? '?refresh=1' : ''), function(err, d) {
    if (err || !d || !d.ok) {
      meta.innerHTML = '取得エラー';
      return;
    }
    meta.innerHTML = esc(d.updated || '') + ' 更新';
    var html = '';
    var list = d.channels || [];
    var i, c, cls, nowTxt, nxtTxt;
    for (i = 0; i < list.length; i++) {
      c = list[i];
      cls = (curTvRunning && curTvCh === c.ch) ? 'epg-row epg-row-act' : 'epg-row';
      nowTxt = c.now ? (esc(c.now.start + '-' + c.now.end) + ' <b>' + esc(c.now.title) + '</b>') : '放送情報なし';
      nxtTxt = c.next ? ('<div class="muted">次 ' + esc(c.next.start) + '〜 ' + esc(c.next.title) + '</div>') : '';
      html += '<div class="' + cls + '" onclick="tvTune(' + c.ch + ')">';
      html += '<span style="color:#a993ff;font-weight:bold;">' + esc(c.remote + ' ' + c.name) + '</span> <span class="muted">' + c.ch + 'ch</span><br>';
      html += nowTxt + nxtTxt + '</div>';
    }
    document.getElementById('epgList').innerHTML = html;
  });
}

function toggleIs01Mic() {
  var next = is01MicEnabled ? '0' : '1';
  xhrPost('/api/is01mic/toggle', 'on=' + next, function() {
    loadState();
  });
}

function setBrightness(mode) {
  if (window.IS01App && window.IS01App.setBrightnessMode) {
    try { window.IS01App.setBrightnessMode(mode); } catch (e) {}
  }
  var modes = ['auto', 'low', 'mid', 'high'];
  var i, el;
  for (i = 0; i < modes.length; i++) {
    el = document.getElementById('br-' + modes[i]);
    if (el) {
      el.className = (modes[i] === mode) ? 'btn btn-acc' : 'btn';
    }
  }
}

function setMicGain(g) {
  xhrPost('/api/is01mic/gain', 'gain=' + encodeURIComponent(g), function() {
    loadState();
  });
}

function toggleAudioOutput() {
  var next = (curAudioTarget === 'is01') ? 'mac' : 'is01';
  xhrPost('/api/is01audio/output', 'target=' + next, function() {
    loadState();
  });
}

function testAudioOutput() {
  xhrPost('/api/is01audio/test', '', function() {});
}

function toggleMuseVoice() {
  var cmd = (curMuseState === 'off') ? 'start' : 'stop';
  xhrPost('/api/muse/cmd', 'cmd=' + cmd, function() {
    loadState();
  });
}

function sendChat() {
  var inp = document.getElementById('chatInput');
  var status = document.getElementById('chatStatus');
  var txt = inp.value.replace(/^\s+|\s+$/g, '');
  if (!txt || chatBusy) return false;
  var speak = document.getElementById('chatSpeak').checked ? '1' : '0';
  chatBusy = true;
  status.innerHTML = 'Museに送信中...';
  document.getElementById('chatSend').disabled = true;
  inp.value = '';
  renderMuseAvatar('thinking');
  xhrPost('/api/chat', 'text=' + encodeURIComponent(txt) + '&speak=' + speak, function(err, d) {
    chatBusy = false;
    document.getElementById('chatSend').disabled = false;
    if (err || !d || !d.ok) {
      status.innerHTML = '失敗: ' + esc((d && d.error) || '通信エラー');
    } else {
      status.innerHTML = d.spoke ? '返答・読上げ完了' : '返答完了';
      if (d.history) renderChatHistory(d.history);
    }
    loadState();
  });
  return false;
}

function setSysSort(mode) {
  curSysSort = mode;
  document.getElementById('sort-cpu').className = (mode === 'cpu') ? 'btn btn-acc' : 'btn';
  document.getElementById('sort-mem').className = (mode === 'mem') ? 'btn btn-acc' : 'btn';
  loadSystem();
}

function loadSystem() {
  xhrGet('/api/system?sort=' + curSysSort, function(err, d) {
    if (err || !d) return;
    document.getElementById('sysCpuVal').innerHTML = esc(d.cpu.total) + '%';
    document.getElementById('sysCpuBar').className = barClass(d.cpu.total, false);
    document.getElementById('sysCpuBar').style.width = Math.min(100, d.cpu.total) + '%';
    document.getElementById('sysCpuSub').innerHTML = 'user ' + esc(d.cpu.user) + '% / sys ' + esc(d.cpu.sys) + '% / Load ' + esc(d.cpu.load[0]);

    document.getElementById('sysMemVal').innerHTML = esc(d.mem.pct) + '%';
    document.getElementById('sysMemBar').className = barClass(d.mem.pct, false);
    document.getElementById('sysMemBar').style.width = Math.min(100, d.mem.pct) + '%';
    document.getElementById('sysMemSub').innerHTML = esc(d.mem.used_gb) + ' / ' + esc(d.mem.total_gb) + ' GB (Swap ' + esc(d.mem.swap_used_mb) + 'M)';

    document.getElementById('sysDiskVal').innerHTML = esc(d.disk.pct) + '%';
    document.getElementById('sysDiskBar').className = barClass(d.disk.pct, false);
    document.getElementById('sysDiskBar').style.width = Math.min(100, d.disk.pct) + '%';
    document.getElementById('sysDiskSub').innerHTML = esc(d.disk.used_gb) + ' / ' + esc(d.disk.total_gb) + ' GB / 稼働 ' + esc(d.uptime);

    document.getElementById('sysHwInfo').innerHTML = '(' + esc(d.model + ' / ' + d.chip + ' / ' + d.ncpu + 'コア') + ')';
    document.getElementById('sysUpdated').innerHTML = esc(d.updated);

    var sh = '';
    var svcs = d.services || [];
    var i, s;
    for (i = 0; i < svcs.length; i++) {
      s = svcs[i];
      sh += '<span class="svc-pill ' + (s.ok ? 'svc-on' : 'svc-off') + '">' + esc(s.name) + ' ' + (s.ok ? 'ON' : 'OFF') + '</span>';
    }
    document.getElementById('sysServices').innerHTML = sh;

    var i01El = document.getElementById('is01HealthRow');
    if (i01El) {
      var ih = d.is01;
      if (ih && ih.connected) {
        i01El.innerHTML = 'IS01本体: 電池 ' + esc(ih.level) + '% (' + esc(ih.voltage_v) + 'V / ' + esc(ih.temp_c) + '℃ / ' + esc(ih.powered) + ') / 利用可能RAM ' + esc(ih.mem_free_mb) + 'MB';
      } else {
        i01El.innerHTML = 'IS01本体: USB未接続または取得不可';
      }
    }

    var th = '<tr><th width="55">PID</th><th>プロセス名</th><th class="num" width="70">CPU%</th><th class="num" width="90">メモリ</th></tr>';
    var procs = d.procs || [];
    var p;
    for (i = 0; i < procs.length; i++) {
      p = procs[i];
      th += '<tr><td class="muted">' + esc(p.pid) + '</td><td>' + esc(p.name) + '</td><td class="num">' + esc(p.cpu) + '%</td><td class="num">' + esc(p.mem_mb) + ' MB</td></tr>';
    }
    document.getElementById('procTable').innerHTML = th;
  });
}

function loadState() {
  xhrGet('/api/state', function(err, d) {
    if (!err && d) renderState(d);
  });
}

function monStopPreviewLoop() {
  if (monFrameTimer !== null) {
    clearTimeout(monFrameTimer);
    monFrameTimer = null;
  }
  monFrameLoading = false;
  monImgLoader = null;
}

function monShowPlaceholder(msg) {
  var img = document.getElementById('monVideoImg');
  var emp = document.getElementById('monVideoEmpty');
  if (img) img.style.display = 'none';
  if (emp) {
    emp.innerHTML = esc(msg);
    emp.style.display = 'block';
  }
}

function monRequestNextFrame() {
  monFrameTimer = null;
  if (curTab !== 'mon' || !curMonRunning || monFullscreen) {
    monStopPreviewLoop();
    return;
  }
  if (monFrameLoading) return;
  monFrameLoading = true;
  var seq = ++monFrameSeq;
  var url = '/api/monitor/frame.jpg?t=' + (new Date().getTime()) + '&n=' + seq;
  var loader = new Image();
  monImgLoader = loader;
  loader.onload = function() {
    if (monImgLoader !== loader) return;
    monFrameLoading = false;
    var img = document.getElementById('monVideoImg');
    var emp = document.getElementById('monVideoEmpty');
    if (img) {
      img.src = url;
      img.style.display = 'block';
    }
    if (emp) emp.style.display = 'none';
    loader.onload = null;
    loader.onerror = null;
    monTrimCount++;
    if (monTrimCount >= 50) {
      monTrimCount = 0;
      if (window.IS01App && window.IS01App.trimCache) {
        try { window.IS01App.trimCache(); } catch (e) {}
      }
    }
    if (curTab === 'mon' && curMonRunning && !monFullscreen) {
      monFrameTimer = setTimeout(monRequestNextFrame, 300);
    }
  };
  loader.onerror = function() {
    if (monImgLoader !== loader) return;
    monFrameLoading = false;
    loader.onload = null;
    loader.onerror = null;
    if (curTab === 'mon' && curMonRunning && !monFullscreen) {
      monFrameTimer = setTimeout(monRequestNextFrame, 800);
    }
  };
  loader.src = url;
}

function monUpdatePreviewState() {
  if (!curMonRunning) {
    if (monFullscreen) exitMonFullscreen();
    monStopPreviewLoop();
    monShowPlaceholder('停止中（「開始」で拡張画面を表示）');
    return;
  }
  if (curTab === 'mon' && !monFullscreen) {
    var img = document.getElementById('monVideoImg');
    if (img && img.style.display === 'none') {
      monShowPlaceholder('キャプチャ待機中...');
    }
    if (!monFrameLoading && monFrameTimer === null) {
      monRequestNextFrame();
    }
  }
}

function renderMonDisplayList() {
  var box = document.getElementById('monDisplayList');
  if (!box) return;
  if (!monDisplays || monDisplays.length === 0) {
    box.innerHTML = '<div class="muted">拡張画面なし（BetterDisplay起動確認）</div>';
    return;
  }
  var html = '';
  var i, d, cls;
  for (i = 0; i < monDisplays.length; i++) {
    d = monDisplays[i];
    cls = (curMonUuid && curMonUuid === d.uuid) ? 'mon-disp-row mon-disp-act' : 'mon-disp-row';
    html += '<div class="' + cls + '" onclick="monSelectDisplay(\'' + esc(d.uuid) + '\')">';
    html += esc(d.name || '拡張画面') + '<br><span style="font-size:9px;opacity:0.85;">' + esc(d.width) + 'x' + esc(d.height) + '</span>';
    html += '</div>';
  }
  box.innerHTML = html;
}

function monLoadDisplays(force) {
  var q = force ? '?refresh=1' : '';
  xhrGet('/api/monitor/displays' + q, function(err, d) {
    var box = document.getElementById('monDisplayList');
    if (err || !d || !d.ok) {
      if (box) box.innerHTML = '<div class="muted">' + esc((d && d.error) || '取得エラー') + '</div>';
      return;
    }
    monDisplays = d.displays || [];
    if (!curMonUuid && monDisplays.length > 0) {
      curMonUuid = monDisplays[0].uuid;
    }
    renderMonDisplayList();
  });
}

function monSelectDisplay(uuid) {
  curMonUuid = uuid;
  renderMonDisplayList();
  if (curMonRunning) {
    monStartWith(uuid, curMonPreset);
  }
}

function monSetPreset(preset) {
  if (preset === 'turbo') curMonPreset = 'turbo';
  else if (preset === 'smooth') curMonPreset = 'smooth';
  else curMonPreset = 'crisp';
  var pc = document.getElementById('mp-crisp');
  var ps = document.getElementById('mp-smooth');
  var pt = document.getElementById('mp-turbo');
  if (pc) pc.className = (curMonPreset === 'crisp') ? 'btn btn-acc' : 'btn';
  if (ps) ps.className = (curMonPreset === 'smooth') ? 'btn btn-acc' : 'btn';
  if (pt) pt.className = (curMonPreset === 'turbo') ? 'btn btn-acc' : 'btn';
  if (curMonRunning) {
    monStartWith(curMonUuid, curMonPreset);
  }
}

function monStartWith(uuid, preset) {
  if (monPowerBusy) return;
  monPowerBusy = true;
  var pb = document.getElementById('monPowerBtn');
  if (pb) {
    pb.innerHTML = '起動中...';
    pb.className = 'btn';
  }
  monShowPlaceholder('拡張モニター起動中...');
  var body = 'preset=' + encodeURIComponent(preset || curMonPreset);
  if (uuid) body += '&uuid=' + encodeURIComponent(uuid);
  xhrPost('/api/monitor/start', body, function(err, d) {
    monPowerBusy = false;
    if (err || !d || !d.ok) {
      if (pb) {
        pb.innerHTML = '開始';
        pb.className = 'btn btn-acc';
      }
      monShowPlaceholder('起動失敗: ' + ((d && d.error) || '通信エラー'));
      return;
    }
    renderMonStatus(d);
    if (curTab === 'mon' && !monFullscreen) {
      monRequestNextFrame();
    }
  });
}

function monTogglePower() {
  if (monPowerBusy) return;
  if (!curMonRunning) {
    monStartWith(curMonUuid, curMonPreset);
  } else {
    monPowerBusy = true;
    var pb = document.getElementById('monPowerBtn');
    if (pb) {
      pb.innerHTML = '停止中...';
      pb.className = 'btn';
    }
    monStopPreviewLoop();
    xhrPost('/api/monitor/stop', '', function(err, d) {
      monPowerBusy = false;
      if (!err && d) renderMonStatus(d);
      else loadState();
    });
  }
}

function renderMonStatus(st) {
  if (!st) return;
  curMonRunning = !!st.running;
  if (st.uuid) curMonUuid = st.uuid;
  if (st.name) curMonName = st.name;
  if (st.preset) curMonPreset = st.preset;
  var txt = document.getElementById('monStatusText');
  var pb = document.getElementById('monPowerBtn');
  if (txt) {
    if (curMonRunning) {
      txt.innerHTML = esc(curMonName) + ' (' + esc(st.width) + 'x' + esc(st.height) + ' / ' + esc(st.preset_label || st.preset) + ')';
    } else if (st.error) {
      txt.innerHTML = '停止中: ' + esc(st.error);
    } else {
      txt.innerHTML = '拡張モニター停止中';
    }
  }
  if (pb && !monPowerBusy) {
    pb.innerHTML = curMonRunning ? '停止' : '開始';
    pb.className = curMonRunning ? 'btn btn-stop' : 'btn btn-acc';
  }
  var pc = document.getElementById('mp-crisp');
  var ps = document.getElementById('mp-smooth');
  var pt = document.getElementById('mp-turbo');
  if (pc) pc.className = (curMonPreset === 'crisp') ? 'btn btn-acc' : 'btn';
  if (ps) ps.className = (curMonPreset === 'smooth') ? 'btn btn-acc' : 'btn';
  if (pt) pt.className = (curMonPreset === 'turbo') ? 'btn btn-acc' : 'btn';
  renderMonDisplayList();
  monUpdatePreviewState();
}

function renderCastStatus(c) {
  if (!c) return;
  curCastEnabled = !!c.enabled;
  curCastActive = !!c.active;
  if (c.session_id) curCastSessionId = c.session_id;
  if (c.usb_available !== undefined) curUsbAvailable = !!c.usb_available;

  var sl = document.getElementById('castStatusLine');
  if (sl) {
    if (curCastActive) {
      sl.innerHTML = '<span style="color:#6ee7b7;font-weight:bold;">受信中</span> ' + esc(c.fps_in || 0) + 'fps';
    } else if (curCastEnabled && c.uxplay_running) {
      sl.innerHTML = '待機中（iPhoneでIS01選択）';
    } else if (curCastEnabled && c.error) {
      sl.innerHTML = 'エラー: ' + esc(c.error);
    } else if (curCastEnabled) {
      sl.innerHTML = '起動中...';
    } else {
      sl.innerHTML = '待機OFF';
    }
  }
  var tb = document.getElementById('castToggleBtn');
  if (tb) {
    tb.innerHTML = curCastEnabled ? '待機: ON' : '待機: OFF';
    tb.className = curCastEnabled ? 'btn btn-on' : 'btn';
  }
  if (c.preset) curCastPreset = c.preset;
  var pb = document.getElementById('castPresetBtn');
  if (pb) {
    pb.innerHTML = (curCastPreset === 'crisp') ? '画質: くっきり' : '画質: 30fps';
    pb.className = (curCastPreset === 'crisp') ? 'btn btn-on' : 'btn';
  }
  if (c.audio_output) curCastAudioOut = c.audio_output;
  var ab = document.getElementById('castAudioBtn');
  if (ab) {
    ab.innerHTML = (curCastAudioOut === 'is01') ? '音: IS01' : ((curCastAudioOut === 'off') ? '音: OFF' : '音: Mac');
    ab.className = (curCastAudioOut === 'off') ? 'btn' : 'btn btn-on';
  }
  var fb = document.getElementById('castFsBtn');
  if (fb) {
    fb.className = curCastActive ? 'btn btn-acc' : 'btn';
  }
  var ul = document.getElementById('usbModeLine');
  if (ul) {
    ul.innerHTML = '転送: ' + (curUsbAvailable ? '<span style="color:#6ee7b7;">USB高速</span>' : 'Wi-Fi') + ' / f:全画面';
  }

  // Auto enter/exit fullscreen on AirPlay cast start/end (native app only)
  if (window.IS01App && window.IS01App.startNativeStreamFullscreen) {
    if (curCastActive && c.auto_fs !== false && !castFullscreen && curCastSessionId !== castDismissedSession) {
      enterCastFullscreen();
    } else if (!curCastActive && castFullscreen) {
      exitCastFullscreen(false);
    }
  }
}

function castToggleEnabled() {
  if (castBusy) return;
  castBusy = true;
  var next = curCastEnabled ? '0' : '1';
  xhrPost('/api/cast/toggle', 'on=' + next, function(err, d) {
    castBusy = false;
    if (!err && d) renderCastStatus(d);
    else loadState();
  });
}

function castTogglePreset() {
  if (castBusy) return;
  castBusy = true;
  var next = (curCastPreset === 'crisp') ? 'smooth' : 'crisp';
  xhrPost('/api/cast/preset', 'preset=' + next, function(err, d) {
    castBusy = false;
    if (!err && d) renderCastStatus(d);
    else loadState();
  });
}

function castToggleAudioOut() {
  if (castBusy) return;
  castBusy = true;
  var next = (curCastAudioOut === 'mac') ? 'is01' : ((curCastAudioOut === 'is01') ? 'off' : 'mac');
  xhrPost('/api/cast/audio_output', 'target=' + next, function(err, d) {
    castBusy = false;
    if (!err && d) renderCastStatus(d);
    else loadState();
  });
}

function enterCastFullscreen() {
  if (castFullscreen) return;
  if (!curCastActive) return;
  if (tvFullscreen) exitTvFullscreen();
  if (monFullscreen) exitMonFullscreen();
  castFullscreen = true;
  castDismissedSession = 0;
  if (window.IS01App && window.IS01App.startNativeStreamFullscreen) {
    xhrPost('/api/cast/attach', '', function(err, d) {
      if (!castFullscreen) return;
      var url = window.location.protocol + '//' + window.location.host + '/api/cast/stream';
      if (!err && d && d.url) {
        if (d.url.indexOf('usb://') === 0) url = d.url;
        else url = window.location.protocol + '//' + window.location.host + d.url;
      }
      try { window.IS01App.startNativeStreamFullscreen(url, 'cast'); } catch (e) {}
    });
    return;
  }
  window.open('/api/cast/frame.jpg?t=' + (new Date().getTime()), '_blank');
}

function exitCastFullscreen(userDismiss) {
  if (!castFullscreen) return;
  castFullscreen = false;
  if (userDismiss && curCastActive && curCastSessionId) {
    castDismissedSession = curCastSessionId;
  }
  if (window.IS01App && window.IS01App.stopNativeStreamFullscreen) {
    try { window.IS01App.stopNativeStreamFullscreen(); } catch (e) {}
  }
  xhrPost('/api/usb/detach', '', function() {});
}

function renderCarPlayStatus(cp) {
  if (!cp) return;
  curCpRunning = !!cp.running;
  curCpActive = !!cp.active;
  curCpSessionId = cp.session_id || 0;
  var st = document.getElementById('cpStatusLine');
  if (st) {
    if (curCpActive) {
      var fpsTxt = cp.fps_in ? (' ' + cp.fps_in.toFixed(1) + 'fps') : '';
      st.innerHTML = '<span style="color:#6ee7b7; font-weight:bold;">CarPlay表示中</span>' + esc(fpsTxt);
    } else if (curCpRunning) {
      st.innerHTML = '<span style="color:#fde68a;">' + esc(cp.state_text || '接続待機中...') + '</span>';
    } else if (cp.last_error) {
      st.innerHTML = '<span style="color:#fca5a5;">' + esc(cp.last_error) + '</span>';
    } else {
      st.innerHTML = '状態: 停止中';
    }
  }
  var tb = document.getElementById('cpToggleBtn');
  if (tb) {
    tb.innerHTML = curCpRunning ? 'CarPlay停止' : 'CarPlay開始';
    tb.className = curCpRunning ? 'btn btn-danger' : 'btn btn-acc';
  }
  var fb = document.getElementById('cpFsBtn');
  if (fb) {
    fb.className = curCpActive ? 'btn btn-on' : 'btn';
  }
  curCpAudioOut = cp.audio_out || 'is01';
  var ab = document.getElementById('cpAudioBtn');
  if (ab) {
    if (curCpAudioOut === 'is01') {
      ab.innerHTML = '音: IS01';
      ab.className = 'btn btn-on';
    } else if (curCpAudioOut === 'off') {
      ab.innerHTML = '音: OFF';
      ab.className = 'btn';
    } else {
      ab.innerHTML = '音: Mac';
      ab.className = 'btn btn-on';
    }
  }
  if (window.IS01App && window.IS01App.startNativeStreamFullscreen) {
    if (curCpActive && cp.auto_fs !== false && !cpFullscreen && curCpSessionId !== cpDismissedSession) {
      enterCarPlayFullscreen();
    } else if (!curCpRunning && cpFullscreen) {
      exitCarPlayFullscreen(false);
    }
  }
}

function carplayToggleAudioOut() {
  var next = (curCpAudioOut === 'is01') ? 'mac' : ((curCpAudioOut === 'mac') ? 'off' : 'is01');
  xhrPost('/api/carplay/audio_output', 'target=' + next, function(err, d) {
    if (!err && d) renderCarPlayStatus(d);
    else loadState();
  });
}

function carplayToggle() {
  if (cpBusy) return;
  cpBusy = true;
  var next = curCpRunning ? '0' : '1';
  var st = document.getElementById('cpStatusLine');
  if (st) st.innerHTML = next === '1' ? '接続開始中...' : '停止中...';
  xhrPost('/api/carplay/toggle', 'on=' + next, function(err, d) {
    cpBusy = false;
    if (!err && d) renderCarPlayStatus(d);
    else loadState();
  });
}

function enterCarPlayFullscreen() {
  if (cpFullscreen) return;
  if (!curCpRunning) return;
  if (tvFullscreen) exitTvFullscreen();
  if (monFullscreen) exitMonFullscreen();
  if (castFullscreen) exitCastFullscreen(true);
  cpFullscreen = true;
  cpDismissedSession = 0;
  if (window.IS01App && window.IS01App.startNativeStreamFullscreen) {
    xhrPost('/api/carplay/attach', '', function(err, d) {
      if (!cpFullscreen) return;
      var url = window.location.protocol + '//' + window.location.host + '/api/carplay/stream';
      if (!err && d && d.url) {
        if (d.url.indexOf('usb://') === 0) url = d.url;
        else url = window.location.protocol + '//' + window.location.host + d.url;
      }
      try { window.IS01App.startNativeStreamFullscreen(url, 'carplay'); } catch (e) {}
    });
    return;
  }
  window.open('/api/carplay/frame.jpg?t=' + (new Date().getTime()), '_blank');
}

function exitCarPlayFullscreen(userDismiss) {
  if (!cpFullscreen) return;
  cpFullscreen = false;
  if (userDismiss && curCpActive && curCpSessionId) {
    cpDismissedSession = curCpSessionId;
  }
  if (window.IS01App && window.IS01App.stopNativeStreamFullscreen) {
    try { window.IS01App.stopNativeStreamFullscreen(); } catch (e) {}
  }
  xhrPost('/api/usb/detach', '', function() {});
}

function enterMonFullscreen() {
  if (monFullscreen) return;
  if (!curMonRunning || curTab !== 'mon') return;
  monFullscreen = true;
  monStopPreviewLoop();
  if (window.IS01App && window.IS01App.startNativeStreamFullscreen) {
    xhrPost('/api/monitor/attach', '', function(err, d) {
      if (!monFullscreen) return;
      var url = window.location.protocol + '//' + window.location.host + '/api/monitor/stream';
      if (!err && d && d.url) {
        if (d.url.indexOf('usb://') === 0) url = d.url;
        else url = window.location.protocol + '//' + window.location.host + d.url;
      }
      try { window.IS01App.startNativeStreamFullscreen(url, 'monitor'); } catch (e) {}
    });
    return;
  }
  // Fallback for plain browser
  window.open('/api/monitor/frame.jpg?t=' + (new Date().getTime()), '_blank');
}

function exitMonFullscreen() {
  if (!monFullscreen) return;
  monFullscreen = false;
  if (window.IS01App && window.IS01App.stopNativeStreamFullscreen) {
    try { window.IS01App.stopNativeStreamFullscreen(); } catch (e) {}
  }
  xhrPost('/api/usb/detach', '', function() {});
  if (curTab === 'mon' && curMonRunning) {
    monRequestNextFrame();
  }
}

function enterCurrentFullscreen() {
  if (curCpActive) enterCarPlayFullscreen();
  else if (curCastActive) enterCastFullscreen();
  else if (curTab === 'tv') enterTvFullscreen();
  else if (curTab === 'mon') enterMonFullscreen();
}

// Physical QWERTY shortcut keys 1/2/3/4 when not typing in chat input
document.onkeydown = function(e) {
  var ev = e || window.event;
  var tgt = ev.target || ev.srcElement;
  if (tgt && (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA')) return true;
  var kc = ev.keyCode || ev.which;
  if (tvFullscreen) {
    if (kc === 27 || kc === 13 || kc === 32 || kc === 70) {
      exitTvFullscreen();
      return false;
    }
    return true;
  }
  if (monFullscreen) {
    if (kc === 27 || kc === 13 || kc === 32 || kc === 70) {
      exitMonFullscreen();
      return false;
    }
    return true;
  }
  if (cpFullscreen) {
    if (kc === 27 || kc === 70) {
      exitCarPlayFullscreen(true);
      return false;
    }
    return true;
  }
  if (castFullscreen) {
    if (kc === 27 || kc === 13 || kc === 32 || kc === 70) {
      exitCastFullscreen(true);
      return false;
    }
    return true;
  }
  if (curTab === 'tv' && kc === 70) {
    enterTvFullscreen();
    return false;
  }
  if (curTab === 'mon' && kc === 70) {
    enterMonFullscreen();
    return false;
  }
  if (curTab === 'muse' && kc === 67) {
    toggleMusePanel(!musePanelOpen);
    return false;
  }
  if (curTab === 'muse' && musePanelOpen && kc === 27) {
    toggleMusePanel(false);
    return false;
  }
  if (kc === 49) { showTab('muse'); return false; }
  if (kc === 50) { showTab('tv'); return false; }
  if (kc === 51) { showTab('sys'); return false; }
  if (kc === 52) { showTab('mon'); return false; }
  return true;
};

// Init tab from query string (?tab=tv, ?tab=sys, ?tab=mon)
(function() {
  var q = window.location.search || '';
  renderTvGrid();
  if (q.indexOf('tab=tv') >= 0) showTab('tv');
  else if (q.indexOf('tab=sys') >= 0) showTab('sys');
  else if (q.indexOf('tab=mon') >= 0) showTab('mon');
  else showTab('muse');
  loadState();
  var stateTickCount = 0;
  setInterval(function() {
    stateTickCount++;
    if ((tvFullscreen || monFullscreen || castFullscreen || cpFullscreen) && (stateTickCount % 3 !== 0)) {
      return;
    }
    loadState();
    if (stateTickCount % 600 === 0 && window.IS01App && window.IS01App.trimCache) {
      try { window.IS01App.trimCache(); } catch (e) {}
    }
  }, 3000);
  setInterval(function() {
    if (curTab === 'sys') loadSystem();
  }, 3000);
  setInterval(function() {
    if (curTab === 'tv') loadEpg(false);
  }, 60000);
})();
</script>
</body>
</html>
"""


def parse_form_or_json(text):
    if not text:
        return {}
    s = text.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    parsed = parse_qs(text, keep_blank_values=True)
    return {k: (v[0] if v else "") for k, v in parsed.items()}


def create_app():
    audio_hub = IS01AudioHub()
    muse = MuseBridgeClient(audio_hub=audio_hub)
    is01_mic = IS01MicVoiceBridge(muse, audio_hub)
    hub = DataHub(muse)
    tv_mgr = TvProcessManager()
    usb_pusher = UsbStreamPusher()
    usb_audio_pusher = UsbAudioPusher()
    mon_mgr = MonitorManager(usb_pusher=usb_pusher)
    carplay_mgr = CarPlayManager(usb_pusher=usb_pusher, usb_audio_pusher=usb_audio_pusher)

    async def on_cast_session_start():
        await asyncio.gather(
            tv_mgr.stop(),
            mon_mgr.stop(),
            carplay_mgr.stop(),
            return_exceptions=True,
        )

    cast_mgr = AirPlayCastManager(
        usb_pusher=usb_pusher,
        usb_audio_pusher=usb_audio_pusher,
        is01_mic=is01_mic,
        on_session_start=on_cast_session_start,
    )
    app = web.Application()
    app["audio_hub"] = audio_hub
    app["muse"] = muse
    app["is01_mic"] = is01_mic
    app["hub"] = hub
    app["tv_mgr"] = tv_mgr
    app["usb_pusher"] = usb_pusher
    app["usb_audio_pusher"] = usb_audio_pusher
    app["mon_mgr"] = mon_mgr
    app["cast_mgr"] = cast_mgr
    app["carplay_mgr"] = carplay_mgr

    async def on_startup(_app):
        muse.start()
        tv_mgr.start_watchdog()
        mon_mgr.start_watchdog()
        await usb_pusher.check_adb_connected(force=True)
        await cast_mgr.start()
        hub.prefetch_muse_usage()
        await is01_mic.set_enabled(True)

    async def on_cleanup(_app):
        await is01_mic.set_enabled(False)
        await carplay_mgr.stop()
        await cast_mgr.stop()
        await mon_mgr.stop_watchdog()
        await mon_mgr.stop()
        await usb_pusher.stop_push(send_eof=False)
        await tv_mgr.stop_watchdog()
        await tv_mgr.stop()
        await muse.stop()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    @web.middleware
    async def no_cache(request, handler):
        resp = await handler(request)
        if not request.path.startswith("/assets/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    app.middlewares.append(no_cache)

    async def index(req):
        html_text = IS01_HTML
        ua = req.headers.get("User-Agent", "")
        if "IS01MuseApp" in ua:
            repls = [
                ('content="width=854, initial-scale=1.0, maximum-scale=1.0, user-scalable=no"',
                 'content="width=640, initial-scale=1.0, maximum-scale=1.0, user-scalable=no"'),
                ('<body>', '<body class="native">'),
                ('width="115"', 'width="76"'),
                ('width="125"', 'width="84"'),
                ('width="130"', 'width="88"'),
                ('width="102"', 'width="66"'),
                ('width="112"', 'width="74"'),
                ('width="114"', 'width="76"'),
                ('width="340" style="white-space:nowrap;"', 'width="232" style="white-space:nowrap;"'),
                ('width="560" height="280"', 'width="416" height="208"'),
                ('width="118"', 'width="80"'),
                ('width="138"', 'width="92"'),
                ('width="76" style="padding-right:6px;"', 'width="54" style="padding-right:4px;"'),
                ('width="318" style="white-space:nowrap;"', 'width="215" style="white-space:nowrap;"'),
                ('width="466" style="padding-right:6px;"', 'width="318" style="padding-right:5px;"'),
                ('width="86" style="padding-left:5px;"', 'width="60" style="padding-left:4px;"'),
                ('width="448" height="252"', 'width="304" height="171"'),
                ('width="128" height="128"', 'width="84" height="84"'),
                ('width="64" style="padding-left:4px;"', 'width="46" style="padding-left:3px;"'),
                ('width="46" align="right"', 'width="34" align="right"'),
                ('width="55"', 'width="38"'),
                ('width="70"', 'width="48"'),
                ('width="90"', 'width="60"'),
                ('font-size:12px; font-weight:bold; white-space:nowrap;', 'font-size:9px; font-weight:bold; white-space:nowrap;'),
                ('padding:4px 6px; font-size:11px;', 'padding:2px 4px; font-size:9px;'),
                ('padding:3px 6px; font-size:11px;', 'padding:2px 4px; font-size:9px;'),
                ('padding:4px 2px; font-size:11px;', 'padding:3px 1px; font-size:9px;'),
                ('padding:2px 7px; font-size:11px;', 'padding:2px 5px; font-size:8px;'),
                ('padding:2px 8px; font-size:11px;', 'padding:2px 5px; font-size:8px;'),
                ('font-size:12px; color:#e6e0fa;', 'font-size:9px; color:#e6e0fa;'),
                ('padding:3px 5px; font-size:10px;', 'padding:2px 4px; font-size:8px;'),
                ('padding:7px 4px;', 'padding:4px 2px;'),
                ('max-height:292px;', 'max-height:196px;'),
            ]
            for old, new in repls:
                html_text = html_text.replace(old, new)
        return web.Response(text=html_text, content_type="text/html", charset="utf-8")

    async def health(_req):
        return web.json_response({"ok": True, "muse_connected": muse.bridge_connected})

    async def asset(req):
        name = req.match_info["name"]
        if not re.fullmatch(r'murasaki_(idle|working|speaking)\.jpg', name):
            raise web.HTTPNotFound()
        path = ASSETS_DIR / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def api_state(_req):
        tv_mgr.touch_client()
        now = datetime.datetime.now(JST)
        wx, cal, usage, tv, usb_ok = await asyncio.gather(
            hub.get_weather(),
            hub.get_calendar(),
            hub.get_usage(),
            hub.get_tv_status(),
            usb_pusher.check_adb_connected(),
        )
        m_dict = muse.to_dict()
        if is01_mic.enabled and not muse.local_busy_state:
            m_dict["state"] = is01_mic.state if is01_mic.connected else "off"
            if is01_mic.transcript:
                m_dict["transcript"] = is01_mic.transcript
        m_dict["mic_source"] = "is01" if is01_mic.enabled else "mac"
        m_dict["is01_mic"] = is01_mic.to_dict()
        m_dict["audio_output"] = audio_hub.output_target
        m_dict["audio_output_info"] = audio_hub.to_dict()
        return web.json_response({
            "time": now.strftime("%H:%M"),
            "date": "%s/%s/%s (%s)" % (now.year, now.month, now.day, WEEKDAYS_JA[now.weekday()]),
            "date_short": "%d月%d日(%s)" % (now.month, now.day, WEEKDAYS_JA[now.weekday()]),
            "updated": now.strftime("%H:%M"),
            "weather": wx,
            "calendar": cal,
            "usage": usage,
            "muse": m_dict,
            "tv": tv,
            "monitor": mon_mgr.status_dict(),
            "cast": cast_mgr.status_dict(),
            "carplay": carplay_mgr.status_dict(),
            "usb": {"available": usb_ok, "prefer_usb": usb_pusher.prefer_usb, "pushing": usb_pusher.pushing},
        })

    async def api_muse_cmd(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        cmd = str(data.get("cmd") or req.query.get("cmd") or "").strip()
        ok, err = await muse.send_cmd(cmd)
        return web.json_response({"ok": ok, "error": err, "muse": muse.to_dict()})

    async def api_chat(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        text = str(data.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty_text"}, status=400)
        speak_raw = str(data.get("speak", "1")).lower()
        speak = speak_raw in ("1", "true", "on", "yes")
        res = await muse.chat_text(text[:500], speak=speak)
        return web.json_response(res)

    async def api_system(req):
        sort_by = req.query.get("sort", "cpu")
        return web.json_response(await hub.get_system(sort_by))

    async def api_tv_epg(req):
        refresh = req.query.get("refresh") == "1"
        return web.json_response(await hub.get_epg(refresh=refresh))

    async def api_tv_frame(req):
        tv_mgr.touch_client()
        after = req.query.get("after", "").strip()
        fs = req.query.get("fs", "").strip()
        params = []
        if fs == "1":
            params.append("fs=1")
        if after and after.isdigit():
            params.append("after=" + after)
        url = "http://127.0.0.1:8088/frame.jpg"
        if params:
            url += "?" + "&".join(params)
        try:
            timeout = aiohttp.ClientTimeout(total=2.5)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.get(url) as r:
                    if r.status != 200:
                        return web.Response(status=503, text="no frame")
                    body = await r.read()
                    headers = {"Cache-Control": "no-store"}
                    fseq = r.headers.get("X-Frame-Seq")
                    if fseq:
                        headers["X-Frame-Seq"] = fseq
                    return web.Response(body=body, content_type="image/jpeg", headers=headers)
        except Exception:
            return web.Response(status=503, text="tv offline")

    async def api_tv_start(req):
        await mon_mgr.stop()
        if cast_mgr.active:
            await cast_mgr.drop_active_session()
        tv_mgr.touch_client()
        raw = await req.text()
        data = parse_form_or_json(raw)
        ch_raw = str(data.get("ch") or req.query.get("ch") or "25").strip()
        try:
            ch = int(ch_raw)
        except ValueError:
            ch = 25
        quality = str(data.get("quality") or req.query.get("quality") or "ai").strip().lower()
        res = await tv_mgr.start(ch=ch, quality=quality)
        return web.json_response(res)

    async def api_tv_stop(_req):
        res = await tv_mgr.stop()
        return web.json_response(res)

    async def proxy_tv(req, endpoint, param_key):
        tv_mgr.touch_client()
        raw = await req.text()
        data = parse_form_or_json(raw)
        val = str(data.get(param_key) or req.query.get(param_key) or "").strip()
        url = "http://127.0.0.1:8088%s?%s=%s" % (endpoint, param_key, val)
        try:
            timeout = aiohttp.ClientTimeout(total=2.0)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as s:
                async with s.post(url) as r:
                    j = await r.json()
                    j["running"] = True
                    return web.json_response(j)
        except Exception:
            return web.json_response({"running": False, "ch": 0, "chName": "停止中", "quality": "", "audio": False, "clients": 0})

    async def api_is01audio_next(_req):
        tv_mgr.touch_client()
        item = await audio_hub.next_audio(20.0)
        if item is None:
            return web.Response(status=204)
        aid, pcm, rate = item
        return web.Response(
            body=pcm,
            content_type="application/octet-stream",
            headers={
                "X-Audio-Id": str(aid),
                "X-Sample-Rate": str(rate),
                "Cache-Control": "no-store",
            },
        )

    async def api_is01audio_done(req):
        aid = req.query.get("id", "").strip()
        if aid:
            audio_hub.mark_done(aid)
        return web.json_response({"ok": True})

    async def api_is01audio_output(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        tgt = str(data.get("target") or req.query.get("target") or "").strip().lower()
        out = audio_hub.set_target(tgt)
        return web.json_response({"ok": True, "target": out, "audio": audio_hub.to_dict()})

    async def api_is01audio_test(_req):
        chime = _make_is01_chime_wav(rate=24000)
        if not chime:
            return web.json_response({"ok": False, "error": "chime_unavailable"})
        played = await audio_hub.play_wav(chime, wait_done=True)
        return web.json_response({"ok": True, "target": audio_hub.output_target, "played": played})

    async def api_is01mic_toggle(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        on_raw = str(data.get("on") if "on" in data else req.query.get("on", "")).strip().lower()
        if on_raw in ("1", "true", "on", "yes"):
            next_on = True
        elif on_raw in ("0", "false", "off", "no"):
            next_on = False
        else:
            next_on = not is01_mic.enabled
        st = await is01_mic.set_enabled(next_on)
        return web.json_response({"ok": True, "is01_mic": st})

    async def api_is01mic_gain(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        g_raw = data.get("gain") if "gain" in data else req.query.get("gain", "4")
        g = is01_mic.set_gain(g_raw)
        return web.json_response({"ok": True, "gain": g, "is01_mic": is01_mic.to_dict()})

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/assets/{name}", asset)
    app.router.add_get("/api/state", api_state)
    app.router.add_post("/api/muse/cmd", api_muse_cmd)
    app.router.add_post("/api/chat", api_chat)
    app.router.add_get("/api/system", api_system)
    app.router.add_get("/api/is01audio/next", api_is01audio_next)
    app.router.add_post("/api/is01audio/done", api_is01audio_done)
    app.router.add_post("/api/is01audio/output", api_is01audio_output)
    app.router.add_post("/api/is01audio/test", api_is01audio_test)
    app.router.add_post("/api/is01mic/toggle", api_is01mic_toggle)
    app.router.add_post("/api/is01mic/gain", api_is01mic_gain)
    async def api_monitor_displays(req):
        force = req.query.get("refresh") == "1"
        return web.json_response(await mon_mgr.list_displays(force=force))

    async def api_monitor_start(req):
        await tv_mgr.stop()
        if carplay_mgr.running:
            await carplay_mgr.stop()
        if cast_mgr.active:
            await cast_mgr.drop_active_session()
        raw = await req.text()
        data = parse_form_or_json(raw)
        uuid = str(data.get("uuid") or req.query.get("uuid") or "").strip() or None
        preset = str(data.get("preset") or req.query.get("preset") or "crisp").strip().lower()
        return web.json_response(await mon_mgr.start(uuid=uuid, preset=preset))

    async def api_monitor_attach(_req):
        if not mon_mgr.running:
            return web.json_response({"ok": False, "error": "monitor stopped"}, status=503)
        if await usb_pusher.start_push(mon_mgr, mode_name="monitor", send_eof_on_stop=False):
            return web.json_response({"ok": True, "transport": "usb", "url": "usb://%d" % usb_pusher.USB_PORT})
        return web.json_response({"ok": True, "transport": "http", "url": "/api/monitor/stream"})

    async def api_monitor_stop(_req):
        return web.json_response(await mon_mgr.stop())

    async def api_cast_status(_req):
        await usb_pusher.check_adb_connected()
        return web.json_response(cast_mgr.status_dict())

    async def api_cast_toggle(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        on_raw = str(data.get("on") if "on" in data else req.query.get("on", "")).strip().lower()
        if on_raw in ("1", "true", "on", "yes"):
            next_on = True
        elif on_raw in ("0", "false", "off", "no"):
            next_on = False
        else:
            next_on = not cast_mgr.enabled
        return web.json_response(await cast_mgr.set_enabled(next_on))

    async def api_cast_preset(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        preset = str(data.get("preset") or req.query.get("preset") or "smooth").strip().lower()
        return web.json_response(await cast_mgr.set_preset(preset))

    async def api_cast_audio_output(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        tgt = str(data.get("target") or req.query.get("target") or "").strip().lower()
        if tgt not in ("is01", "mac", "off"):
            if cast_mgr.audio_output == "mac":
                tgt = "is01"
            elif cast_mgr.audio_output == "is01":
                tgt = "off"
            else:
                tgt = "mac"
        return web.json_response(await cast_mgr.set_audio_output(tgt))

    async def api_cast_attach(_req):
        if not cast_mgr.running:
            return web.json_response({"ok": False, "error": "cast not active"}, status=503)
        if await usb_pusher.start_push(cast_mgr, mode_name="cast", send_eof_on_stop=True):
            return web.json_response({"ok": True, "transport": "usb", "url": "usb://%d" % usb_pusher.USB_PORT})
        return web.json_response({"ok": True, "transport": "http", "url": "/api/cast/stream"})

    async def api_cast_frame(req):
        if not cast_mgr.running:
            return web.Response(status=503, text="cast inactive")
        after = req.query.get("after", "").strip()
        after_seq = int(after) if after.isdigit() else 0
        jpg, seq = await cast_mgr.wait_frame(after_seq=after_seq, timeout_sec=0.8)
        if not jpg:
            return web.Response(status=503, text="no frame")
        return web.Response(
            body=jpg,
            content_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Frame-Seq": str(seq)},
        )

    async def api_cast_stream(req):
        if not cast_mgr.running:
            return web.Response(status=503, text="cast inactive")
        return await cast_mgr.stream_response(req)

    async def api_usb_detach(_req):
        await usb_pusher.stop_push(send_eof=False)
        return web.json_response({"ok": True, "usb": usb_pusher.status_dict()})

    async def api_carplay_status(_req):
        await usb_pusher.check_adb_connected()
        return web.json_response(carplay_mgr.status_dict())

    async def api_carplay_toggle(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        on_raw = str(data.get("on") if "on" in data else req.query.get("on", "")).strip().lower()
        if on_raw in ("1", "true", "on", "yes"):
            next_on = True
        elif on_raw in ("0", "false", "off", "no"):
            next_on = False
        else:
            next_on = not carplay_mgr.running
        if next_on:
            await tv_mgr.stop()
            await mon_mgr.stop()
            if cast_mgr.active:
                await cast_mgr.drop_active_session()
            return web.json_response(await carplay_mgr.start())
        return web.json_response(await carplay_mgr.stop())

    async def api_carplay_audio_output(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        tgt = str(data.get("target") or req.query.get("target") or "").strip().lower()
        if tgt not in ("mac", "is01", "off"):
            cur = carplay_mgr.audio_out
            tgt = "mac" if cur == "is01" else ("off" if cur == "mac" else "is01")
        return web.json_response(await carplay_mgr.set_audio_out(tgt))

    async def api_carplay_attach(_req):
        if not carplay_mgr.running:
            return web.json_response({"ok": False, "error": "carplay not running"}, status=503)
        if await usb_pusher.start_push(carplay_mgr, mode_name="carplay", send_eof_on_stop=True):
            return web.json_response({"ok": True, "transport": "usb", "url": "usb://%d" % usb_pusher.USB_PORT})
        return web.json_response({"ok": True, "transport": "http", "url": "/api/carplay/stream"})

    async def api_carplay_touch(req):
        raw = await req.text()
        data = parse_form_or_json(raw)
        tid = int(data.get("id", 0))
        tx = float(data.get("x", 0.5))
        ty = float(data.get("y", 0.5))
        down = int(data.get("down", 1))
        ok = await carplay_mgr.on_touch(tid, tx, ty, down)
        return web.json_response({"ok": ok, "touches": carplay_mgr.touches})

    async def api_carplay_frame(req):
        if not carplay_mgr.running:
            return web.Response(status=503, text="carplay inactive")
        after = req.query.get("after", "").strip()
        after_seq = int(after) if after.isdigit() else 0
        jpg, seq = await carplay_mgr.wait_frame(after_seq=after_seq, timeout_sec=0.8)
        if not jpg:
            return web.Response(status=503, text="no frame")
        return web.Response(
            body=jpg,
            content_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Frame-Seq": str(seq)},
        )

    async def api_carplay_stream(req):
        if not carplay_mgr.running:
            return web.Response(status=503, text="carplay inactive")
        return await carplay_mgr.stream_response(req)

    async def api_monitor_frame(req):
        if not mon_mgr.running:
            return web.Response(status=503, text="monitor stopped")
        after = req.query.get("after", "").strip()
        after_seq = int(after) if after.isdigit() else 0
        jpg, seq = await mon_mgr.wait_frame(after_seq=after_seq, timeout_sec=0.8)
        if not jpg:
            return web.Response(status=503, text="no frame")
        return web.Response(
            body=jpg,
            content_type="image/jpeg",
            headers={"Cache-Control": "no-store", "X-Frame-Seq": str(seq)},
        )

    async def api_monitor_stream(req):
        if not mon_mgr.running:
            return web.Response(status=503, text="monitor stopped")
        return await mon_mgr.stream_response(req)

    app.router.add_get("/api/tv/epg", api_tv_epg)
    app.router.add_get("/api/tv/frame.jpg", api_tv_frame)
    app.router.add_post("/api/tv/start", api_tv_start)
    app.router.add_post("/api/tv/stop", api_tv_stop)
    app.router.add_post("/api/tv/ch", lambda r: proxy_tv(r, "/api/ch", "ch"))
    app.router.add_post("/api/tv/quality", lambda r: proxy_tv(r, "/api/quality", "mode"))
    app.router.add_post("/api/tv/audio", lambda r: proxy_tv(r, "/api/audio", "on"))
    app.router.add_post("/api/tv/vol", lambda r: proxy_tv(r, "/api/vol", "dir"))
    app.router.add_get("/api/monitor/displays", api_monitor_displays)
    app.router.add_post("/api/monitor/start", api_monitor_start)
    app.router.add_post("/api/monitor/attach", api_monitor_attach)
    app.router.add_post("/api/monitor/stop", api_monitor_stop)
    app.router.add_get("/api/monitor/frame.jpg", api_monitor_frame)
    app.router.add_get("/api/monitor/stream", api_monitor_stream)
    app.router.add_get("/api/cast/status", api_cast_status)
    app.router.add_post("/api/cast/toggle", api_cast_toggle)
    app.router.add_post("/api/cast/preset", api_cast_preset)
    app.router.add_post("/api/cast/audio_output", api_cast_audio_output)
    app.router.add_post("/api/cast/attach", api_cast_attach)
    app.router.add_get("/api/cast/frame.jpg", api_cast_frame)
    app.router.add_get("/api/cast/stream", api_cast_stream)
    app.router.add_post("/api/usb/detach", api_usb_detach)
    app.router.add_get("/api/carplay/status", api_carplay_status)
    app.router.add_post("/api/carplay/toggle", api_carplay_toggle)
    app.router.add_post("/api/carplay/audio_output", api_carplay_audio_output)
    app.router.add_post("/api/carplay/attach", api_carplay_attach)
    app.router.add_post("/api/carplay/touch", api_carplay_touch)
    app.router.add_get("/api/carplay/frame.jpg", api_carplay_frame)
    app.router.add_get("/api/carplay/stream", api_carplay_stream)
    return app


def main():
    parser = argparse.ArgumentParser(description="IS01 Echo-Muse + OneSeg + Mac Activity Monitor server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8098)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[IS01Muse] %(message)s")
    app = create_app()
    web.run_app(app, host=args.host, port=args.port, print=lambda s: print("[IS01Muse]", s, flush=True))


if __name__ == "__main__":
    main()
