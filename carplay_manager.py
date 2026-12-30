import array
import asyncio
import collections
import logging
import os
import re
import struct
import time

from aiohttp import web


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CARPLAY_DIR = os.path.join(BASE_DIR, "carplay")

USB_MODE_BIN = os.path.join(CARPLAY_DIR, "usb_carplay_mode")
CARKIT_BRIDGE_BIN = os.path.join(CARPLAY_DIR, "carkit_bridge")
XCERTPLAY_BIN = os.path.join(
    CARPLAY_DIR,
    "xcertplay-mac",
    "build",
    "install",
    "xcertplay-mac",
    "bin",
    "xcertplay-mac",
)
MFI_DIR = os.environ.get("CARPLAY_MFI_DIR", os.path.join(CARPLAY_DIR, ".vendor", "offline-mfi"))
STATE_DIR = os.path.join(CARPLAY_DIR, ".vendor")
JAVA_HOME = os.environ.get("JAVA_HOME", "/opt/homebrew/opt/openjdk@17")

CARKIT_PORT = 18710
TOUCH_PORT = 18711
VIDEO_INGEST_PORT = 18712
AUDIO_INGEST_PORT = 18713
AIRPLAY_PORT = 17000

logger = logging.getLogger(__name__)

# Apple / common NCM ether prefixes seen on CarPlay links.
_APPLE_ETHER_RE = re.compile(r"ether\s+([0-9a-fA-F]{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}):", re.IGNORECASE)
_ETHER_RE = re.compile(r"ether\s+([0-9a-fA-F:]+)", re.IGNORECASE)


def extract_jpeg_frames(buf: bytearray) -> list:
    """Extract complete JPEG frames (FFD8..FFD9) from *buf*.

    Mutates *buf* in place: complete frames are removed, trailing partial
    data starting at an unclosed FFD8 is retained for the next read.
    """
    frames = []
    start = 0
    while True:
        start_idx = buf.find(b"\xff\xd8", start)
        if start_idx < 0:
            break
        end_idx = buf.find(b"\xff\xd9", start_idx + 2)
        if end_idx < 0:
            del buf[:start_idx]
            return frames
        end = end_idx + 2
        frames.append(bytes(buf[start_idx:end]))
        start = end
    if start > 0:
        del buf[:start]
    # Keep at most a trailing 0xFF byte that could start FFD8 on next chunk.
    if len(buf) > 1:
        if buf[-1] == 0xFF:
            del buf[:-1]
        else:
            del buf[:]
    elif len(buf) == 1 and buf[0] != 0xFF:
        del buf[:]
    return frames


def _quality_settings(quality):
    if quality == "smooth":
        return (640, 320, 8)
    # Default / "crisp".
    return (960, 480, 5)


async def _run_capture(args, timeout=5.0):
    """Run *args*, returning (returncode, stdout_text, stderr_text)."""
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + env.get("PATH", "")
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except Exception as exc:  # pragma: no cover - missing binary etc.
        logger.info("[CarPlay] run %r failed: %s", args, exc)
        return (1, "", str(exc))
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = await proc.communicate()
        except Exception:
            stdout, stderr = b"", b""
        return (proc.returncode if proc.returncode is not None else 1,
                stdout.decode("utf-8", "replace"),
                stderr.decode("utf-8", "replace"))
    return (proc.returncode, stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"))


async def _terminate_proc(proc, name="proc", timeout=3.0):
    if proc is None:
        return
    try:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
    except Exception as exc:
        logger.info("[CarPlay] terminate %s failed: %s", name, exc)


async def _drain_stream(stream, proc, name):
    """Drain *stream* continuously without line-length limits or pipe stalls."""
    buf = bytearray()
    max_line_log = 512
    try:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                idx = buf.find(b"\n")
                if idx < 0:
                    if len(buf) > 65536:
                        raw = bytes(buf[:max_line_log])
                        del buf[:]
                        text = raw.decode("utf-8", "replace").rstrip("\r")
                        if text:
                            logger.info("[CarPlay] %s: %s ...(truncated)", name, text)
                    break
                raw = bytes(buf[:idx])
                del buf[:idx + 1]
                truncated = len(raw) > max_line_log
                if truncated:
                    raw = raw[:max_line_log]
                try:
                    text = raw.decode("utf-8", "replace").rstrip("\r")
                except Exception:
                    text = repr(raw)
                if text:
                    if truncated:
                        logger.info("[CarPlay] %s: %s ...(truncated)", name, text)
                    else:
                        logger.info("[CarPlay] %s: %s", name, text)
        if buf:
            raw = bytes(buf[:max_line_log])
            text = raw.decode("utf-8", "replace").rstrip("\r\n")
            if text:
                logger.info("[CarPlay] %s: %s", name, text)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.info("[CarPlay] %s log ended: %s", name, exc)
    finally:
        if proc is not None and proc.returncode is None:
            pass  # Let the caller / watcher reap the process.


class CarPlayManager:
    def __init__(self, usb_pusher=None, usb_audio_pusher=None):
        self.running = False
        self.active = False
        self.audio_active = False
        self.latest_jpeg = None
        self.seq = 0
        self._frame_cond = asyncio.Condition()
        self.session_id = int(time.time()) % 100000
        self.auto_fs = True
        self.fps_in = 0.0
        self.frames = 0
        self.touches = 0
        self.device_udid = ""
        self.device_name = ""
        self.iface = ""
        self.audio_out = "is01"
        self.quality = "crisp"
        self.last_error = ""
        self.state_text = "停止中"
        self.usb_pusher = usb_pusher
        self.usb_audio_pusher = usb_audio_pusher

        self._bridge_proc = None
        self._xcert_proc = None
        self._ffmpeg_proc = None
        self._video_server = None
        self._audio_server = None
        self._video_task = None
        self._watch_task = None
        self._touch_writer = None
        self._touch_lock = asyncio.Lock()
        self._op_lock = asyncio.Lock()
        self._fps_times = collections.deque(maxlen=40)

    # ------------------------------------------------------------------
    # Compatibility helpers
    # ------------------------------------------------------------------
    def status_dict(self):
        return {
            "running": self.running,
            "active": self.active,
            "session_id": self.session_id,
            "auto_fs": self.auto_fs,
            "device_udid": self.device_udid,
            "device_name": self.device_name,
            "iface": self.iface,
            "fps_in": self.fps_in,
            "frames": self.frames,
            "touches": self.touches,
            "audio_out": self.audio_out,
            "quality": self.quality,
            "last_error": self.last_error,
            "state_text": self.state_text,
        }

    def touch_client(self):
        """No-op for compatibility with UsbStreamPusher."""
        return None

    # ------------------------------------------------------------------
    # Detection
    # ------------------------------------------------------------------
    async def detect_iphone(self):
        rc, stdout, _stderr = await _run_capture(["idevice_id", "-l"], timeout=3.0)
        if rc != 0 and not stdout.strip():
            return (None, None)
        udids = [line.strip() for line in stdout.splitlines() if line.strip()]
        if not udids:
            return (None, None)

        fallback = None
        for udid in udids:
            _rc, ptype_out, _ = await _run_capture(
                ["ideviceinfo", "-u", udid, "-k", "ProductType"], timeout=3.0)
            ptype = ptype_out.strip()
            _rc, name_out, _ = await _run_capture(
                ["ideviceinfo", "-u", udid, "-k", "DeviceName"], timeout=3.0)
            name = name_out.strip()
            if ptype.startswith("iPhone"):
                return (udid, name)
            if fallback is None:
                fallback = (udid, name)
        if fallback is not None:
            return fallback
        return (None, None)

    async def ensure_carplay_usb_mode(self):
        _rc, stdout, _stderr = await _run_capture(
            [USB_MODE_BIN, "--inspect"], timeout=5.0)
        if "bConfigurationValue=6" in stdout:
            return True
        _rc, _out, _err = await _run_capture(
            [USB_MODE_BIN, "--switch"], timeout=5.0)
        await asyncio.sleep(2.5)
        _rc, stdout, _stderr = await _run_capture(
            [USB_MODE_BIN, "--inspect"], timeout=5.0)
        if "bConfigurationValue=6" in stdout:
            return True
        self.last_error = "CarPlay USBモード切替失敗 (bConfigurationValue != 6)"
        self.state_text = "USBモード切替失敗"
        return False

    async def detect_ncm_iface(self):
        _rc, stdout, _stderr = await _run_capture(["ifconfig", "-l"], timeout=3.0)
        all_ifaces = stdout.split()
        # Preferred candidates first, then any other en* interface.
        preferred = ["en%d" % i for i in range(9, 21)]
        excluded = {"en0", "en1", "en2", "en3", "en4", "en5",
                    "en6", "en7", "en8"}
        others = [name for name in all_ifaces
                  if name.startswith("en") and name not in excluded
                  and name not in preferred]
        candidates = [name for name in preferred if name in all_ifaces] + others

        best = None
        en11_ok = False
        for iface in candidates:
            _rc, detail, _err = await _run_capture(
                ["ifconfig", iface], timeout=3.0)
            if "status: active" not in detail or "inet6 fe80::" not in detail:
                continue
            has_169 = "169.254." in detail
            ether_match = _ETHER_RE.search(detail)
            has_ether = bool(ether_match)
            if iface == "en11":
                en11_ok = True
            if has_169 or has_ether:
                return iface
            if best is None:
                # Active + link-local only: acceptable fallback candidate.
                best = iface
        if en11_ok:
            return "en11"
        return best

    # ------------------------------------------------------------------
    # ffmpeg / video ingest
    # ------------------------------------------------------------------
    async def _start_ffmpeg(self):
        width, height, q = _quality_settings(self.quality)
        env = dict(os.environ)
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + env.get("PATH", "")
        self._ffmpeg_proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-probesize", "4096", "-analyzeduration", "0",
            "-flags", "low_delay", "-threads", "1",
            "-f", "h264", "-i", "pipe:0",
            "-vf", "scale=%d:%d" % (width, height),
            "-c:v", "mjpeg", "-q:v", str(q),
            "-fps_mode", "passthrough", "-flush_packets", "1",
            "-f", "image2pipe", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        if self._ffmpeg_proc.stderr is not None:
            asyncio.create_task(
                _drain_stream(self._ffmpeg_proc.stderr, self._ffmpeg_proc, "ffmpeg"))

    async def _read_ffmpeg_loop(self):
        proc = self._ffmpeg_proc
        if proc is None or proc.stdout is None:
            return
        buf = bytearray()
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                for jpg in extract_jpeg_frames(buf):
                    if not jpg:
                        continue
                    self.latest_jpeg = jpg
                    self.seq += 1
                    self.frames += 1
                    now = time.monotonic()
                    self._fps_times.append(now)
                    while self._fps_times and now - self._fps_times[0] > 1.0:
                        self._fps_times.popleft()
                    self.fps_in = float(len(self._fps_times))
                    self.active = True
                    self.state_text = "接続中"
                    async with self._frame_cond:
                        self._frame_cond.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("[CarPlay] ffmpeg reader ended: %s", exc)
        finally:
            # Flush any complete frame left in the buffer.
            try:
                for jpg in extract_jpeg_frames(buf):
                    if not jpg:
                        continue
                    self.latest_jpeg = jpg
                    self.seq += 1
                    self.frames += 1
                    self.active = True
                    async with self._frame_cond:
                        self._frame_cond.notify_all()
            except Exception:
                pass

    async def _video_ingest_handler(self, reader, writer):
        proc = self._ffmpeg_proc
        try:
            if proc is None or proc.stdin is None:
                writer.close()
                return
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                try:
                    proc.stdin.write(chunk)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("[CarPlay] video ingest handler ended: %s", exc)
        finally:
            try:
                writer.close()
            except Exception:
                pass
            # Do not close ffmpeg stdin here: a second client may attach;
            # stdin is closed on stop().

    async def _audio_ingest_handler(self, reader, writer):
        logger.info("[CarPlay] audio ingest client connected")
        self.audio_active = True
        buf = bytearray()
        batch_bytes = 1920  # 40ms @ 24kHz 1ch S16LE
        silence_thresh = 64
        silence_hold_sec = 0.8
        last_loud_at = 0.0
        gate_open = False
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                if self.audio_out != "is01" or self.usb_audio_pusher is None:
                    buf.clear()
                    if gate_open:
                        gate_open = False
                    continue
                buf.extend(chunk)
                while len(buf) >= batch_bytes:
                    frame = bytes(buf[:batch_bytes])
                    del buf[:batch_bytes]
                    samples = array.array("h")
                    samples.frombytes(frame)
                    peak = max(abs(min(samples)), abs(max(samples))) if samples else 0
                    now = time.monotonic()
                    if peak > silence_thresh:
                        last_loud_at = now
                        if not gate_open:
                            gate_open = True
                            try:
                                idx0 = next((i for i, v in enumerate(samples) if abs(v) > 500), 0)
                                n = min(200, len(samples) - idx0 - 1)
                                if n > 20:
                                    le_diff = sum(abs(samples[idx0+i+1] - samples[idx0+i]) for i in range(n)) / n
                                    logger.info("[CarPlay] audio gate OPEN (peak=%d le_diff=%.0f)", peak, le_diff)
                                else:
                                    logger.info("[CarPlay] audio gate OPEN (peak=%d)", peak)
                            except Exception:
                                logger.info("[CarPlay] audio gate OPEN (peak=%d)", peak)
                        self.usb_audio_pusher.enqueue_pcm(frame)
                    elif gate_open:
                        if now - last_loud_at <= silence_hold_sec:
                            self.usb_audio_pusher.enqueue_pcm(frame)
                        else:
                            gate_open = False
                            logger.info("[CarPlay] audio gate CLOSED (silence, peak=%d)", peak)
                            try:
                                await self.usb_audio_pusher.close_session()
                            except Exception:
                                pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("[CarPlay] audio ingest handler ended: %s", exc)
        finally:
            self.audio_active = False
            try:
                writer.close()
            except Exception:
                pass

    async def _watch_xcert(self):
        proc = self._xcert_proc
        if proc is None:
            return
        try:
            rc = await proc.wait()
            logger.info("[CarPlay] xcertplay-mac exited rc=%s", rc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("[CarPlay] xcert watcher ended: %s", exc)
        if self.running:
            # Unexpected exit: clean up without taking _op_lock here to
            # avoid deadlock if stop() already holds it.
            self.running = False
            self.active = False
            self.fps_in = 0.0
            self.last_error = "xcertplay-mac が終了しました"
            self.state_text = "停止中"
            await self._cleanup_processes()
            async with self._frame_cond:
                self._frame_cond.notify_all()

    async def _cleanup_processes(self):
        if self._xcert_proc is not None:
            await _terminate_proc(self._xcert_proc, "xcertplay-mac")
            self._xcert_proc = None
        if self._bridge_proc is not None:
            await _terminate_proc(self._bridge_proc, "carkit_bridge")
            self._bridge_proc = None
        if self._video_server is not None:
            try:
                self._video_server.close()
                await asyncio.wait_for(self._video_server.wait_closed(), timeout=1.5)
            except Exception:
                pass
            self._video_server = None
        if self._audio_server is not None:
            try:
                self._audio_server.close()
                await asyncio.wait_for(self._audio_server.wait_closed(), timeout=1.5)
            except Exception:
                pass
            self._audio_server = None
        if self._ffmpeg_proc is not None:
            try:
                if self._ffmpeg_proc.stdin is not None:
                    try:
                        self._ffmpeg_proc.stdin.close()
                    except Exception:
                        pass
            except Exception:
                pass
            await _terminate_proc(self._ffmpeg_proc, "ffmpeg")
            self._ffmpeg_proc = None
        if self._touch_writer is not None:
            try:
                self._touch_writer.close()
            except Exception:
                pass
            self._touch_writer = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self):
        async with self._op_lock:
            if self.running:
                return self.status_dict()

            self.frames = 0
            self.touches = 0
            self.fps_in = 0.0
            self.latest_jpeg = None
            self.active = False
            self.last_error = ""
            self._fps_times.clear()
            self.session_id += 1

            # Step 1: iPhone
            udid, name = await self.detect_iphone()
            if not udid:
                self.last_error = "iPhone USB未接続"
                self.state_text = "iPhone未接続"
                return self.status_dict()
            self.device_udid = udid
            self.device_name = name or ""

            # Step 2: USB mode
            if not await self.ensure_carplay_usb_mode():
                return self.status_dict()

            # Step 3: NCM interface (retry once after 1s)
            iface = await self.detect_ncm_iface()
            if not iface:
                await asyncio.sleep(1.0)
                iface = await self.detect_ncm_iface()
            if not iface:
                self.last_error = "CarPlay NCM (en*) 未検出"
                self.state_text = "NCM未検出"
                return self.status_dict()
            self.iface = iface

            # Step 4: ffmpeg + video ingest TCP server
            try:
                await self._start_ffmpeg()
            except Exception as exc:
                self.last_error = "ffmpeg 起動失敗: %s" % exc
                self.state_text = "ffmpeg失敗"
                await self._cleanup_processes()
                return self.status_dict()
            self._video_task = asyncio.create_task(self._read_ffmpeg_loop())
            try:
                self._video_server = await asyncio.start_server(
                    self._video_ingest_handler, "127.0.0.1", VIDEO_INGEST_PORT)
            except Exception as exc:
                self.last_error = "video ingest 起動失敗: %s" % exc
                self.state_text = "video ingest失敗"
                self._video_task.cancel()
                self._video_task = None
                await self._cleanup_processes()
                return self.status_dict()
            try:
                self._audio_server = await asyncio.start_server(
                    self._audio_ingest_handler, "127.0.0.1", AUDIO_INGEST_PORT)
            except Exception as exc:
                logger.warning("[CarPlay] audio ingest bind failed: %s", exc)

            # Step 5: carkit_bridge
            try:
                self._bridge_proc = await asyncio.create_subprocess_exec(
                    CARKIT_BRIDGE_BIN, "--udid", udid,
                    "--port", str(CARKIT_PORT), "--oneshot",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                if self._bridge_proc.stdout is not None:
                    asyncio.create_task(_drain_stream(
                        self._bridge_proc.stdout, self._bridge_proc, "carkit_bridge"))
                if self._bridge_proc.stderr is not None:
                    asyncio.create_task(_drain_stream(
                        self._bridge_proc.stderr, self._bridge_proc, "carkit_bridge"))
            except Exception as exc:
                self.last_error = "carkit_bridge 起動失敗: %s" % exc
                self.state_text = "bridge失敗"
                await self._cleanup_processes()
                return self.status_dict()
            await asyncio.sleep(0.4)

            # Step 6: xcertplay-mac
            env = dict(os.environ)
            env["JAVA_HOME"] = JAVA_HOME
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + env.get("PATH", "")
            try:
                self._xcert_proc = await asyncio.create_subprocess_exec(
                    XCERTPLAY_BIN,
                    "--iface", iface,
                    "--carkit-port", str(CARKIT_PORT),
                    "--airplay-port", str(AIRPLAY_PORT),
                    "--current-ma", "500",
                    "--width", "960", "--height", "480", "--fps", "30",
                    "--mfi-dir", MFI_DIR,
                    "--state-dir", STATE_DIR,
                    "--video-out", "tcp://127.0.0.1:%d" % VIDEO_INGEST_PORT,
                    "--touch-port", str(TOUCH_PORT),
                    "--audio-out", self.audio_out,
                    "--audio-tcp", "127.0.0.1:%d" % AUDIO_INGEST_PORT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                if self._xcert_proc.stdout is not None:
                    asyncio.create_task(_drain_stream(
                        self._xcert_proc.stdout, self._xcert_proc, "xcertplay-mac"))
                if self._xcert_proc.stderr is not None:
                    asyncio.create_task(_drain_stream(
                        self._xcert_proc.stderr, self._xcert_proc, "xcertplay-mac"))
            except Exception as exc:
                self.last_error = "xcertplay-mac 起動失敗: %s" % exc
                self.state_text = "xcertplay失敗"
                await self._cleanup_processes()
                return self.status_dict()

            self.running = True
            self.state_text = "接続待機中..."
            self._watch_task = asyncio.create_task(self._watch_xcert())
            return self.status_dict()

    async def stop(self):
        async with self._op_lock:
            if self._video_task is not None:
                self._video_task.cancel()
                try:
                    await self._video_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
                self._video_task = None
            if self._watch_task is not None:
                self._watch_task.cancel()
                try:
                    await self._watch_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
                self._watch_task = None
            if self._touch_writer is not None:
                try:
                    self._touch_writer.close()
                except Exception:
                    pass
                self._touch_writer = None
            if self._xcert_proc is not None:
                await _terminate_proc(self._xcert_proc, "xcertplay-mac")
                self._xcert_proc = None
            if self._bridge_proc is not None:
                await _terminate_proc(self._bridge_proc, "carkit_bridge")
                self._bridge_proc = None
            if self._video_server is not None:
                try:
                    self._video_server.close()
                    await asyncio.wait_for(self._video_server.wait_closed(), timeout=1.5)
                except Exception:
                    pass
                self._video_server = None
            if self._ffmpeg_proc is not None:
                try:
                    if self._ffmpeg_proc.stdin is not None:
                        try:
                            self._ffmpeg_proc.stdin.close()
                        except Exception:
                            pass
                except Exception:
                    pass
                await _terminate_proc(self._ffmpeg_proc, "ffmpeg")
                self._ffmpeg_proc = None

            if self._audio_server is not None:
                try:
                    self._audio_server.close()
                    await asyncio.wait_for(self._audio_server.wait_closed(), timeout=1.5)
                except Exception:
                    pass
                self._audio_server = None
            if self.usb_audio_pusher is not None and self.audio_out == "is01":
                try:
                    await self.usb_audio_pusher.close_session()
                except Exception:
                    pass
            if self.usb_pusher is not None:
                try:
                    await self.usb_pusher.stop_push(source_mgr=self, send_eof=True)
                except Exception as exc:
                    logger.info("[CarPlay] usb_pusher.stop_push failed: %s", exc)

            self.running = False
            self.active = False
            self.fps_in = 0.0
            self._fps_times.clear()
            self.state_text = "停止中"
            async with self._frame_cond:
                self._frame_cond.notify_all()
            return self.status_dict()

    async def _send_ctrl_line(self, line: str) -> bool:
        payload = (line.rstrip("\r\n") + "\n").encode("ascii")
        async with self._touch_lock:
            for attempt in range(2):
                try:
                    if self._touch_writer is None:
                        _reader, writer = await asyncio.open_connection(
                            "127.0.0.1", TOUCH_PORT)
                        self._touch_writer = writer
                    self._touch_writer.write(payload)
                    await self._touch_writer.drain()
                    return True
                except (ConnectionResetError, BrokenPipeError, OSError, RuntimeError):
                    self._touch_writer = None
                    if attempt == 1:
                        return False
        return False

    async def set_audio_out(self, target):
        t = str(target or "").strip().lower()
        if t not in ("mac", "is01", "off"):
            t = "is01"
        prev = self.audio_out
        self.audio_out = t
        if prev == "is01" and t != "is01" and self.usb_audio_pusher is not None:
            try:
                await self.usb_audio_pusher.close_session()
            except Exception:
                pass
            self.audio_active = False
        if self.running:
            await self._send_ctrl_line("AUDIO %s" % t)
        return self.status_dict()

    async def set_quality(self, quality):
        if quality not in ("crisp", "smooth"):
            quality = "crisp"
        self.quality = quality
        if self.running:
            await self.stop()
            return await self.start()
        return self.status_dict()

    # ------------------------------------------------------------------
    # Touch forwarding
    # ------------------------------------------------------------------
    async def on_touch(self, touch_id: int, x: float, y: float, down: int) -> bool:
        x = max(0.0, min(1.0, float(x)))
        y = max(0.0, min(1.0, float(y)))
        down = 1 if down else 0
        payload = ("TOUCH %d %.4f %.4f %d\n" % (int(touch_id), x, y, down)).encode("ascii")
        async with self._touch_lock:
            for attempt in range(2):
                try:
                    if self._touch_writer is None:
                        _reader, writer = await asyncio.open_connection(
                            "127.0.0.1", TOUCH_PORT)
                        self._touch_writer = writer
                    self._touch_writer.write(payload)
                    await self._touch_writer.drain()
                    self.touches += 1
                    return True
                except (ConnectionResetError, BrokenPipeError, OSError, RuntimeError):
                    self._touch_writer = None
                    if attempt == 0:
                        try:
                            _reader, writer = await asyncio.open_connection(
                                "127.0.0.1", TOUCH_PORT)
                            self._touch_writer = writer
                            self._touch_writer.write(payload)
                            await self._touch_writer.drain()
                            self.touches += 1
                            return True
                        except Exception:
                            self._touch_writer = None
                            return False
                    return False
        return False

    # ------------------------------------------------------------------
    # Frame access (AirPlayCastManager contract)
    # ------------------------------------------------------------------
    async def wait_frame(self, after_seq=0, timeout_sec=0.8):
        deadline = time.monotonic() + timeout_sec
        async with self._frame_cond:
            while True:
                if self.seq > after_seq and self.latest_jpeg is not None:
                    return (self.latest_jpeg, self.seq)
                if not self.running:
                    return (None, self.seq)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return (None, self.seq)
                try:
                    await asyncio.wait_for(
                        self._frame_cond.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return (None, self.seq)

    async def stream_response(self, request):
        response = web.StreamResponse()
        response.content_type = "application/octet-stream"
        await response.prepare(request)
        last_seq = self.seq
        try:
            while True:
                jpg, seq = await self.wait_frame(after_seq=last_seq, timeout_sec=0.8)
                if jpg is None:
                    if not self.running:
                        break
                    continue
                if seq == last_seq:
                    continue
                last_seq = seq
                try:
                    await response.write(struct.pack(">I", len(jpg)) + jpg)
                except (ConnectionResetError, BrokenPipeError):
                    break
        except (ConnectionResetError, BrokenPipeError):
            pass
        except asyncio.CancelledError:
            pass
        finally:
            try:
                await response.write_eof()
            except Exception:
                pass
        return response
