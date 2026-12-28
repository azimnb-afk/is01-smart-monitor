#!/usr/bin/env python3
"""
IS01 OneSeg remote control CLI & lightweight local Web UI.

Verified key events on IS01 (01.00.13) running FS1seg TVPlayer:
  - 40 (KEYCODE_L): channel switch (prev/left)
  - 46 (KEYCODE_R): channel switch (next/right)
  - 24 (KEYCODE_VOLUME_UP): volume up
  - 25 (KEYCODE_VOLUME_DOWN): volume down
  - 82 (KEYCODE_MENU): wake screen

Usage:
  python3 remote.py start
  python3 remote.py ch-up | ch-down | vol-up | vol-down | wake
  python3 remote.py key <keycode>
  python3 remote.py web [port]
"""
import html
import http.server
import json
import subprocess
import sys
import urllib.parse

import os
SERIAL = os.environ.get("IS01_SERIAL", "").strip()
TV_COMPONENT = "jp.co.fsi.fs1seg.app/.tvapplication.tvplayer.TVPlayer"

KEY_MAP = {
    "ch-up": 46,     # KEYCODE_R
    "ch-down": 40,   # KEYCODE_L
    "vol-up": 24,    # KEYCODE_VOLUME_UP
    "vol-down": 25,  # KEYCODE_VOLUME_DOWN
    "wake": 82,      # KEYCODE_MENU
}


def adb_shell(cmd):
    return subprocess.run(
        (["adb", "-s", SERIAL, "shell", cmd] if SERIAL else ["adb", "shell", cmd]),
        capture_output=True,
        text=True,
        timeout=10,
    )


def send_key(code):
    code_int = int(code)
    r = adb_shell(f"input keyevent {code_int}")
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or f"adb exit {r.returncode}")
    return f"Sent keyevent {code_int}"


def start_tv():
    adb_shell("input keyevent 82")
    r = adb_shell(f"am start -n {TV_COMPONENT}")
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or f"adb exit {r.returncode}")
    return (r.stdout.strip() or "Started OneSeg TVPlayer")


def run_action(action, arg=None):
    if action == "start":
        return start_tv()
    if action in KEY_MAP:
        return send_key(KEY_MAP[action])
    if action == "key" and arg is not None:
        return send_key(arg)
    raise ValueError(f"Unknown action: {action}")


WEB_HTML = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>IS01 ワンセグ リモコン</title>
<style>
  :root { color-scheme: dark; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", sans-serif;
    background: #14161a; color: #f0f2f5;
    display: flex; justify-content: center; padding: 24px; margin: 0;
  }
  .card {
    background: #1e2228; border: 1px solid #303640; border-radius: 16px;
    padding: 20px; width: 100%; max-width: 340px; box-shadow: 0 8px 24px rgba(0,0,0,.35);
  }
  h1 { font-size: 18px; margin: 0 0 16px; text-align: center; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 12px; }
  button, a.btn {
    display: flex; align-items: center; justify-content: center;
    padding: 14px 10px; border-radius: 10px; border: 1px solid #3a4250;
    background: #2b313c; color: #f0f2f5; font-size: 15px; font-weight: 600;
    cursor: pointer; text-decoration: none; transition: background .12s;
  }
  button:hover, a.btn:hover { background: #384152; }
  button:active { transform: translateY(1px); }
  .primary { background: #2563eb; border-color: #3b82f6; grid-column: 1 / -1; }
  .primary:hover { background: #1d4ed8; }
  .guide { background: #0f766e; border-color: #14b8a6; width: 100%; box-sizing: border-box; margin-top: 4px; }
  .guide:hover { background: #115e59; }
  #status {
    margin-top: 14px; font-size: 12px; color: #9aa4b2;
    text-align: center; min-height: 1.4em; word-break: break-all;
  }
  .note { margin-top: 10px; font-size: 11px; color: #7d8796; line-height: 1.5; }
</style>
</head>
<body>
  <div class="card">
    <h1>IS01 ワンセグ リモコン</h1>
    <div class="grid">
      <button class="primary" onclick="act('start')">画面点灯 &amp; ワンセグ起動</button>
      <button onclick="act('ch-down')">CH − (L)</button>
      <button onclick="act('ch-up')">CH ＋ (R)</button>
      <button onclick="act('vol-down')">音量 −</button>
      <button onclick="act('vol-up')">音量 ＋</button>
    </div>
    <a class="btn guide" href="https://bangumi.org/epg/td" target="_blank" rel="noopener">番組表.Gガイド を開く ↗</a>
    <div id="status">待機中</div>
    <div class="note">※ 映像はターミナルで <code>./watch.sh</code> を実行してください。<br>※ <code>ch-down/ch-up</code> は IS01 の L/R キーで選局します。</div>
  </div>
<script>
async function act(name) {
  const st = document.getElementById('status');
  st.textContent = '送信中: ' + name + '...';
  try {
    const res = await fetch('/api/' + encodeURIComponent(name), { method: 'POST' });
    const data = await res.json();
    st.textContent = data.ok ? data.message : ('エラー: ' + data.error);
  } catch (e) {
    st.textContent = '通信エラー: ' + e;
  }
}
</script>
</body>
</html>
"""


class RemoteHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[remote] " + (fmt % args) + "\n")

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/" or path == "/index.html":
            body = WEB_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/health":
            self._send_json(200, {"ok": True, "serial": SERIAL})
        else:
            self.send_error(404, html.escape(path))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/api/"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return
        action = path[len("/api/"):]
        try:
            msg = run_action(action)
            self._send_json(200, {"ok": True, "message": msg})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})


def serve_web(port=8765):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), RemoteHandler)
    print(f"IS01 Web リモコンを起動しました: http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n終了します。")
    finally:
        server.server_close()


def main():
    if len(sys.argv) < 2:
        print(__doc__.strip())
        sys.exit(1)
    cmd = sys.argv[1]
    if cmd == "web":
        port = int(sys.argv[2]) if len(sys.argv) >= 3 else 8765
        serve_web(port)
        return
    if cmd == "key":
        if len(sys.argv) < 3:
            print("Usage: python3 remote.py key <keycode>", file=sys.stderr)
            sys.exit(1)
        print(run_action("key", sys.argv[2]))
        return
    print(run_action(cmd))


if __name__ == "__main__":
    main()
