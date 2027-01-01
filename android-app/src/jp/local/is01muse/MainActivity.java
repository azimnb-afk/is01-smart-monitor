package jp.local.is01muse;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.PixelFormat;
import android.graphics.Rect;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.BatteryManager;
import android.os.Bundle;
import android.os.Handler;
import android.provider.Settings;
import android.util.DisplayMetrics;
import android.util.Log;
import android.view.KeyEvent;
import android.view.Menu;
import android.view.MenuItem;
import android.view.MotionEvent;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.reflect.Method;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URL;
import java.util.Calendar;
import java.util.LinkedList;
import java.util.Locale;

public class MainActivity extends Activity {
    private static final String DEFAULT_URL = "http://192.168.1.100:8098/";
    private static final int MENU_RELOAD = 1;
    private static final int MENU_TOGGLE_FS = 2;
    private static final int MENU_BRIGHTNESS = 3;
    private static final int MENU_QUIT = 4;

    private FrameLayout rootLayout;
    private WebView webView;
    private SurfaceView fsSurfaceView;
    private final Object surfaceLock = new Object();
    private volatile boolean surfaceReady = false;
    private volatile int surfaceW = 0;
    private volatile int surfaceH = 0;
    private volatile boolean nativeTvFsRunning = false;
    private volatile int streamGen = 0;
    private volatile String activeStreamUrl = null;
    private volatile String activeStreamKind = "tv";
    private Thread tvStreamThread = null;
    private Thread tvDrawThread = null;
    private volatile HttpURLConnection activeTvConn = null;
    private volatile ServerSocket activeServerSocket = null;
    private volatile Socket activeUsbSocket = null;
    private final LinkedList<String> usbTouchQueue = new LinkedList<String>();
    private Thread usbTouchThread = null;
    private volatile boolean usbTouchRunning = false;
    private long lastTouchMoveMs = 0L;
    private final Object frameLock = new Object();
    private byte[] slotBuf = new byte[128 * 1024];
    private int slotLen = 0;
    private long frameSeq = 0;
    private long rxFrameTotal = 0;
    private volatile String activeTransportMode = "http";
    private boolean isFullscreen = false;
    private String serverBaseUrl = "http://192.168.1.100:8098";
    private String lastTargetUrl = DEFAULT_URL;
    private Method setFullScreenModeMethod = null;
    private WifiManager.WifiLock wifiLock = null;
    private Handler uiHandler = new Handler();
    private volatile String brightnessMode = "auto";
    private boolean lastLoadErrored = false;
    private volatile boolean audioLoopRunning = false;
    private Thread audioThread = null;
    private volatile AudioTrack activeTrack = null;
    private volatile HttpURLConnection activeAudioConn = null;
    private static final int CAST_AUDIO_PORT = 18101;
    private volatile boolean castAudioRunning = false;
    private Thread castAudioThread = null;
    private volatile ServerSocket activeCastAudioServer = null;
    private volatile Socket activeCastAudioSocket = null;
    private volatile AudioTrack activeCastAudioTrack = null;

    private final Runnable retryLoadRunnable = new Runnable() {
        public void run() {
            if (webView != null && lastTargetUrl != null) {
                Log.i("IS01Muse", "Auto-reconnecting: " + lastTargetUrl);
                lastLoadErrored = false;
                webView.loadUrl(lastTargetUrl);
            }
        }
    };

    private final Runnable brightnessTicker = new Runnable() {
        public void run() {
            applyBrightness();
            uiHandler.postDelayed(this, 60000);
        }
    };

    public class JsBridge {
        public void setFullscreen(final boolean on) {
            runOnUiThread(new Runnable() {
                public void run() {
                    applyFullscreen(on);
                }
            });
        }

        public void setKeepScreenOn(final boolean on) {
            runOnUiThread(new Runnable() {
                public void run() {
                    Window w = getWindow();
                    if (w != null) {
                        if (on) {
                            w.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                        } else {
                            w.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
                        }
                    }
                }
            });
        }

        public void trimCache() {
            runOnUiThread(new Runnable() {
                public void run() {
                    if (webView != null) {
                        webView.clearCache(false);
                    }
                }
            });
        }

        public void reloadPage() {
            runOnUiThread(new Runnable() {
                public void run() {
                    if (webView != null) {
                        webView.reload();
                    }
                }
            });
        }

        public boolean isNativeApp() {
            return true;
        }

        public boolean hasNativeTvFullscreen() {
            return true;
        }

        public void startNativeTvFullscreen() {
            runOnUiThread(new Runnable() {
                public void run() {
                    enterNativeTvFullscreen();
                }
            });
        }

        public void stopNativeTvFullscreen() {
            runOnUiThread(new Runnable() {
                public void run() {
                    exitNativeTvFullscreen(false);
                }
            });
        }

        public void startNativeStreamFullscreen(final String streamUrl, final String kind) {
            runOnUiThread(new Runnable() {
                public void run() {
                    enterNativeStreamFullscreen(streamUrl, kind);
                }
            });
        }

        public void stopNativeStreamFullscreen() {
            runOnUiThread(new Runnable() {
                public void run() {
                    exitNativeTvFullscreen(false);
                }
            });
        }

        public void setBrightnessMode(final String mode) {
            runOnUiThread(new Runnable() {
                public void run() {
                    if ("low".equals(mode) || "mid".equals(mode) || "high".equals(mode) || "auto".equals(mode)) {
                        brightnessMode = mode;
                    } else {
                        brightnessMode = "auto";
                    }
                    applyBrightness();
                    Log.i("IS01Muse", "Brightness mode -> " + brightnessMode);
                }
            });
        }

        public String getBrightnessMode() {
            return brightnessMode;
        }
    }

    private void acquireWifiLock() {
        try {
            if (wifiLock == null) {
                WifiManager wm = (WifiManager) getSystemService(Context.WIFI_SERVICE);
                if (wm != null) {
                    wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL, "IS01MuseWifiLock");
                    wifiLock.setReferenceCounted(false);
                }
            }
            if (wifiLock != null && !wifiLock.isHeld()) {
                wifiLock.acquire();
                Log.i("IS01Muse", "WifiLock acquired (WIFI_MODE_FULL)");
            }
        } catch (Exception e) {
            Log.w("IS01Muse", "WifiLock acquire failed: " + e.toString());
        }
    }

    private void releaseWifiLock() {
        try {
            if (wifiLock != null && wifiLock.isHeld()) {
                wifiLock.release();
                Log.i("IS01Muse", "WifiLock released");
            }
        } catch (Exception e) {
            Log.w("IS01Muse", "WifiLock release failed: " + e.toString());
        }
    }

    private void applyDeviceOptimizations() {
        try {
            Settings.System.putInt(
                getContentResolver(),
                Settings.System.WIFI_SLEEP_POLICY,
                Settings.System.WIFI_SLEEP_POLICY_NEVER
            );
            Log.i("IS01Muse", "WIFI_SLEEP_POLICY -> NEVER");
        } catch (Exception e) {
            Log.w("IS01Muse", "WIFI_SLEEP_POLICY set failed: " + e.toString());
        }
        try {
            Settings.System.putInt(
                getContentResolver(),
                Settings.System.STAY_ON_WHILE_PLUGGED_IN,
                BatteryManager.BATTERY_PLUGGED_AC | BatteryManager.BATTERY_PLUGGED_USB
            );
            Log.i("IS01Muse", "STAY_ON_WHILE_PLUGGED_IN -> AC|USB");
        } catch (Exception e) {
            Log.w("IS01Muse", "STAY_ON_WHILE_PLUGGED_IN set failed: " + e.toString());
        }
        try {
            Settings.System.putInt(getContentResolver(), Settings.System.SCREEN_BRIGHTNESS, 128);
            Log.i("IS01Muse", "System SCREEN_BRIGHTNESS -> 128");
        } catch (Exception e) {
            Log.w("IS01Muse", "SCREEN_BRIGHTNESS set failed: " + e.toString());
        }
        try {
            Object bt = getSystemService("bluetooth");
            if (bt != null) {
                Method isEnabled = bt.getClass().getMethod("isEnabled", new Class<?>[0]);
                Object res = isEnabled.invoke(bt, new Object[0]);
                if (res instanceof Boolean && ((Boolean) res).booleanValue()) {
                    Method disable = bt.getClass().getMethod("disable", new Class<?>[0]);
                    disable.invoke(bt, new Object[0]);
                    Log.i("IS01Muse", "Bluetooth disable() invoked");
                } else {
                    Log.i("IS01Muse", "Bluetooth already disabled");
                }
            } else {
                Log.i("IS01Muse", "Bluetooth service handle null (API 4)");
            }
        } catch (Exception e) {
            Log.w("IS01Muse", "Bluetooth disable failed: " + e.toString());
        }
    }

    private void applyBrightness() {
        float level = 0.50f;
        if ("low".equals(brightnessMode)) {
            level = 0.18f;
        } else if ("mid".equals(brightnessMode)) {
            level = 0.50f;
        } else if ("high".equals(brightnessMode)) {
            level = 0.75f;
        } else {
            if (nativeTvFsRunning) {
                level = 0.65f;
            } else {
                int hour = Calendar.getInstance().get(Calendar.HOUR_OF_DAY);
                if (hour >= 23 || hour < 7) {
                    level = 0.18f;
                } else {
                    level = 0.50f;
                }
            }
        }
        try {
            Window w = getWindow();
            if (w != null) {
                WindowManager.LayoutParams lp = w.getAttributes();
                if (lp != null && Math.abs(lp.screenBrightness - level) > 0.01f) {
                    lp.screenBrightness = level;
                    w.setAttributes(lp);
                }
            }
        } catch (Exception e) {
            Log.w("IS01Muse", "applyBrightness failed: " + e.toString());
        }
    }

    private void cycleBrightnessMode() {
        if ("auto".equals(brightnessMode)) brightnessMode = "low";
        else if ("low".equals(brightnessMode)) brightnessMode = "mid";
        else if ("mid".equals(brightnessMode)) brightnessMode = "high";
        else brightnessMode = "auto";
        applyBrightness();
        Log.i("IS01Muse", "Brightness mode cycled -> " + brightnessMode);
    }

    private void initSoftGuide() {
        try {
            Class<?> sgManager = Class.forName("jp.co.sharp.android.softguide.SoftGuideManager");
            setFullScreenModeMethod = sgManager.getMethod("setFullScreenMode", new Class<?>[] { boolean.class });
            Log.i("IS01Muse", "SoftGuideManager.setFullScreenMode found");
        } catch (Exception e) {
            Log.w("IS01Muse", "SoftGuideManager init failed: " + e.toString());
        }
    }

    private void setSoftGuideHidden(boolean hide) {
        if (setFullScreenModeMethod == null) {
            return;
        }
        try {
            setFullScreenModeMethod.invoke(null, new Object[] { Boolean.valueOf(hide) });
            Log.i("IS01Muse", "SoftGuideManager.setFullScreenMode(" + hide + ") OK");
        } catch (Exception e) {
            Log.w("IS01Muse", "SoftGuideManager.setFullScreenMode(" + hide + ") failed: " + e.toString());
        }
    }

    private void applyFullscreen(boolean on) {
        isFullscreen = on;
        setSoftGuideHidden(true);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
        if (webView != null) {
            webView.requestLayout();
        }
    }

    private String getTvStreamUrl() {
        String host = "192.168.1.100";
        try {
            Uri u = Uri.parse(serverBaseUrl);
            if (u != null && u.getHost() != null && u.getHost().length() > 0) {
                host = u.getHost();
            }
        } catch (Exception ignored) {
        }
        return "http://" + host + ":8088/stream_fs";
    }

    private void enterNativeTvFullscreen() {
        enterNativeStreamFullscreen(getTvStreamUrl(), "tv");
    }

    private void clearFsSurfaceBlack(SurfaceHolder holder) {
        if (holder == null) {
            return;
        }
        boolean ready;
        synchronized (surfaceLock) {
            ready = surfaceReady;
        }
        if (!ready) {
            return;
        }
        for (int i = 0; i < 2; i++) {
            Canvas c = null;
            try {
                c = holder.lockCanvas();
                if (c == null) {
                    break;
                }
                c.drawColor(Color.BLACK);
            } catch (Exception ignored) {
                break;
            } finally {
                if (c != null) {
                    try {
                        holder.unlockCanvasAndPost(c);
                    } catch (Exception ignored) {
                    }
                }
            }
        }
    }

    private void enterNativeStreamFullscreen(String streamUrl, String kind) {
        if (nativeTvFsRunning) {
            stopNativeTvStream();
        }
        activeStreamKind = (kind != null && kind.length() > 0) ? kind : "tv";
        activeStreamUrl = (streamUrl != null && streamUrl.length() > 0) ? streamUrl : getTvStreamUrl();
        isFullscreen = true;
        setSoftGuideHidden(true);
        getWindow().addFlags(
            WindowManager.LayoutParams.FLAG_FULLSCREEN | WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
        );
        if (fsSurfaceView != null) {
            fsSurfaceView.setVisibility(View.VISIBLE);
            fsSurfaceView.bringToFront();
            fsSurfaceView.requestFocus();
            clearFsSurfaceBlack(fsSurfaceView.getHolder());
        }
        startNativeStream(activeStreamUrl);
        applyBrightness();
    }

    private void exitNativeTvFullscreen(boolean notifyJs) {
        String kind = activeStreamKind;
        stopNativeTvStream();
        isFullscreen = false;
        if (fsSurfaceView != null) {
            clearFsSurfaceBlack(fsSurfaceView.getHolder());
            fsSurfaceView.setVisibility(View.GONE);
        }
        if (webView != null) {
            webView.requestFocus();
        }
        if (notifyJs && webView != null) {
            if ("monitor".equals(kind)) {
                webView.loadUrl("javascript:exitMonFullscreen();");
            } else if ("cast".equals(kind)) {
                webView.loadUrl("javascript:exitCastFullscreen();");
            } else if ("carplay".equals(kind)) {
                webView.loadUrl("javascript:exitCarPlayFullscreen(true);");
            } else {
                webView.loadUrl("javascript:exitTvFullscreen();");
            }
        }
        applyBrightness();
    }

    private void enqueueUsbTouch(int id, float nx, float ny, int down) {
        if (nx < 0.0f) nx = 0.0f;
        if (nx > 1.0f) nx = 1.0f;
        if (ny < 0.0f) ny = 0.0f;
        if (ny > 1.0f) ny = 1.0f;
        String line = String.format(Locale.US, "T %d %.4f %.4f %d\n", id, nx, ny, down);
        synchronized (usbTouchQueue) {
            if (usbTouchQueue.size() >= 32) {
                usbTouchQueue.removeFirst();
            }
            usbTouchQueue.addLast(line);
            usbTouchQueue.notifyAll();
        }
    }

    private void startUsbTouchWorker() {
        stopUsbTouchWorker();
        usbTouchRunning = true;
        synchronized (usbTouchQueue) {
            usbTouchQueue.clear();
        }
        usbTouchThread = new Thread(new Runnable() {
            public void run() {
                while (usbTouchRunning) {
                    String line = null;
                    synchronized (usbTouchQueue) {
                        while (usbTouchRunning && usbTouchQueue.isEmpty()) {
                            try {
                                usbTouchQueue.wait(500);
                            } catch (InterruptedException ie) {
                                break;
                            }
                        }
                        if (!usbTouchRunning) {
                            break;
                        }
                        if (!usbTouchQueue.isEmpty()) {
                            line = usbTouchQueue.removeFirst();
                        }
                    }
                    if (line == null) {
                        continue;
                    }
                    Socket sock = activeUsbSocket;
                    if (sock == null) {
                        continue;
                    }
                    try {
                        OutputStream os = sock.getOutputStream();
                        os.write(line.getBytes("US-ASCII"));
                        os.flush();
                    } catch (Exception e) {
                        Log.w("IS01Muse", "USB touch send err: " + e.toString());
                    }
                }
            }
        }, "IS01UsbTouch");
        usbTouchThread.start();
    }

    private void stopUsbTouchWorker() {
        usbTouchRunning = false;
        synchronized (usbTouchQueue) {
            usbTouchQueue.clear();
            usbTouchQueue.notifyAll();
        }
        Thread t = usbTouchThread;
        usbTouchThread = null;
        if (t != null) {
            try {
                t.join(200);
            } catch (Exception ignored) {
            }
        }
    }

    private void startNativeTvStream() {
        startNativeStream(getTvStreamUrl());
    }

    private int parseUsbPort(String url) {
        int port = 18098;
        if (url == null) {
            return port;
        }
        String rest = url;
        if (rest.startsWith("usb://")) {
            rest = rest.substring(6);
        }
        int slash = rest.indexOf('/');
        if (slash >= 0) {
            rest = rest.substring(0, slash);
        }
        int colon = rest.lastIndexOf(':');
        if (colon >= 0) {
            rest = rest.substring(colon + 1);
        }
        try {
            int p = Integer.parseInt(rest.trim());
            if (p > 0 && p < 65536) {
                port = p;
            }
        } catch (Exception ignored) {
        }
        return port;
    }

    private void readStreamFrames(DataInputStream dis, final int myGen, byte[] rxBuf) throws Exception {
        while (nativeTvFsRunning && streamGen == myGen) {
            int len = dis.readInt();
            if (len == 0) {
                continue;
            }
            if (len == -1) {
                Log.i("IS01Muse", "NativeFS EOF signal received (" + activeStreamKind + ")");
                uiHandler.post(new Runnable() {
                    public void run() {
                        if (nativeTvFsRunning && streamGen == myGen) {
                            exitNativeTvFullscreen(true);
                        }
                    }
                });
                return;
            }
            if (len < 0 || len > 512 * 1024) {
                Log.w("IS01Muse", "NativeFS bad len=" + len);
                break;
            }
            if (len > rxBuf.length) {
                rxBuf = new byte[len];
            }
            dis.readFully(rxBuf, 0, len);
            synchronized (frameLock) {
                if (!nativeTvFsRunning || streamGen != myGen) {
                    return;
                }
                byte[] prev = slotBuf;
                slotBuf = rxBuf;
                slotLen = len;
                frameSeq++;
                rxFrameTotal++;
                rxBuf = (prev != null) ? prev : new byte[len];
                frameLock.notifyAll();
            }
        }
    }

    private void startNativeStream(final String streamUrl) {
        if (nativeTvFsRunning) {
            return;
        }
        final int myGen = ++streamGen;
        final boolean isUsb = (streamUrl != null && streamUrl.startsWith("usb://"));
        final boolean isTv = "tv".equals(activeStreamKind);
        final String mode = isUsb ? "usb" : "http";
        activeTransportMode = mode;
        synchronized (frameLock) {
            slotLen = 0;
            frameSeq = 0;
            rxFrameTotal = 0;
        }
        nativeTvFsRunning = true;
        if (isUsb && "carplay".equals(activeStreamKind)) {
            startUsbTouchWorker();
        } else {
            stopUsbTouchWorker();
        }
        Log.i("IS01Muse", "NativeFS starting (" + activeStreamKind + ", mode=" + mode + "): " + streamUrl);

        tvStreamThread = new Thread(new Runnable() {
            public void run() {
                byte[] rxBuf = new byte[128 * 1024];
                if (isUsb) {
                    int port = parseUsbPort(streamUrl);
                    ServerSocket ss = null;
                    try {
                        ss = new ServerSocket(port, 2, InetAddress.getByName("127.0.0.1"));
                        ss.setReuseAddress(true);
                        ss.setSoTimeout(1000);
                        activeServerSocket = ss;
                        Log.i("IS01Muse", "NativeFS USB listening on 127.0.0.1:" + port);
                        while (nativeTvFsRunning && streamGen == myGen) {
                            Socket sock = null;
                            try {
                                sock = ss.accept();
                            } catch (java.net.SocketTimeoutException ste) {
                                continue;
                            }
                            if (sock == null) {
                                continue;
                            }
                            try {
                                if (!nativeTvFsRunning || streamGen != myGen) {
                                    break;
                                }
                                activeUsbSocket = sock;
                                sock.setTcpNoDelay(true);
                                sock.setSoTimeout(4000);
                                sock.setReceiveBufferSize(64 * 1024);
                                Log.i("IS01Muse", "NativeFS USB client accepted");
                                DataInputStream dis = new DataInputStream(new BufferedInputStream(sock.getInputStream(), 32768));
                                readStreamFrames(dis, myGen, rxBuf);
                            } catch (Exception e) {
                                if (nativeTvFsRunning && streamGen == myGen) {
                                    Log.w("IS01Muse", "NativeFS USB err: " + e.toString());
                                }
                            } finally {
                                if (activeUsbSocket == sock) {
                                    activeUsbSocket = null;
                                }
                                if (sock != null) {
                                    try {
                                        sock.close();
                                    } catch (Exception ignored) {
                                    }
                                }
                            }
                        }
                    } catch (Exception e) {
                        if (nativeTvFsRunning && streamGen == myGen) {
                            Log.w("IS01Muse", "NativeFS USB bind err: " + e.toString());
                        }
                    } finally {
                        if (activeServerSocket == ss) {
                            activeServerSocket = null;
                        }
                        if (ss != null) {
                            try {
                                ss.close();
                            } catch (Exception ignored) {
                            }
                        }
                    }
                } else {
                    while (nativeTvFsRunning && streamGen == myGen) {
                        HttpURLConnection conn = null;
                        try {
                            conn = (HttpURLConnection) new URL(streamUrl).openConnection();
                            if (streamGen != myGen || !nativeTvFsRunning) {
                                break;
                            }
                            activeTvConn = conn;
                            conn.setRequestMethod("GET");
                            conn.setConnectTimeout(3000);
                            conn.setReadTimeout(4000);
                            int code = conn.getResponseCode();
                            if (code != 200) {
                                Log.w("IS01Muse", "NativeFS HTTP " + code);
                                Thread.sleep(400);
                                continue;
                            }
                            DataInputStream dis = new DataInputStream(new BufferedInputStream(conn.getInputStream(), 32768));
                            readStreamFrames(dis, myGen, rxBuf);
                        } catch (Exception e) {
                            if (nativeTvFsRunning && streamGen == myGen) {
                                Log.w("IS01Muse", "NativeFS err: " + e.toString());
                                try {
                                    Thread.sleep(400);
                                } catch (InterruptedException ie) {
                                    break;
                                }
                            }
                        } finally {
                            if (activeTvConn == conn) {
                                activeTvConn = null;
                            }
                            if (conn != null) {
                                try {
                                    conn.disconnect();
                                } catch (Exception ignored) {
                                }
                            }
                        }
                    }
                }
                Log.i("IS01Muse", "NativeFS rx stopped (" + mode + ")");
            }
        }, "IS01StreamRx");

        tvDrawThread = new Thread(new Runnable() {
            public void run() {
                byte[] drawBuf = new byte[128 * 1024];
                BitmapFactory.Options opts = new BitmapFactory.Options();
                opts.inPreferredConfig = Bitmap.Config.RGB_565;
                opts.inDither = false;
                // Decode TV JPEGs before locking the LCD drawing surface.
                opts.inPurgeable = !isTv;

                Paint drawPaint = new Paint();
                drawPaint.setFilterBitmap(false);
                drawPaint.setDither(false);

                Rect dstRect = new Rect();
                int lastSW = -1;
                int lastSH = -1;
                int lastBW = -1;
                int lastBH = -1;
                int blackClearsLeft = 3;
                long lastSeq = 0;

                long statStart = System.currentTimeMillis();
                long statRxBase = 0;
                int statFrames = 0;
                long statDecMs = 0;
                long statDrawMs = 0;
                long statBytes = 0;

                while (nativeTvFsRunning && streamGen == myGen) {
                    int len = 0;
                    long curSeq = 0;
                    long curRxTotal = 0;
                    synchronized (frameLock) {
                        while (nativeTvFsRunning && streamGen == myGen && frameSeq == lastSeq) {
                            try {
                                frameLock.wait(500);
                            } catch (InterruptedException ie) {
                                return;
                            }
                        }
                        if (!nativeTvFsRunning || streamGen != myGen) {
                            break;
                        }
                        if (slotLen <= 0 || slotBuf == null) {
                            continue;
                        }
                        byte[] prev = drawBuf;
                        drawBuf = slotBuf;
                        len = slotLen;
                        curSeq = frameSeq;
                        curRxTotal = rxFrameTotal;
                        slotBuf = (prev != null) ? prev : new byte[len];
                        slotLen = 0;
                    }
                    lastSeq = curSeq;

                    long t0 = System.currentTimeMillis();
                    Bitmap bmp = BitmapFactory.decodeByteArray(drawBuf, 0, len, opts);
                    long t1 = System.currentTimeMillis();
                    if (bmp == null) {
                        continue;
                    }
                    try {
                        SurfaceHolder holder = (fsSurfaceView != null) ? fsSurfaceView.getHolder() : null;
                        int sw;
                        int sh;
                        boolean ready;
                        synchronized (surfaceLock) {
                            ready = surfaceReady && nativeTvFsRunning && streamGen == myGen;
                            sw = surfaceW;
                            sh = surfaceH;
                        }
                        if (ready && holder != null && sw > 0 && sh > 0) {
                            int bw = bmp.getWidth();
                            int bh = bmp.getHeight();
                            if (sw != lastSW || sh != lastSH || bw != lastBW || bh != lastBH) {
                                lastSW = sw;
                                lastSH = sh;
                                lastBW = bw;
                                lastBH = bh;
                                blackClearsLeft = 3;
                                if (bw > 0 && bh > 0) {
                                    int dw = sw;
                                    int dh = (sw * bh) / bw;
                                    if (dh > sh) {
                                        dh = sh;
                                        dw = (sh * bw) / bh;
                                    }
                                    int left = (sw - dw) / 2;
                                    int top = (sh - dh) / 2;
                                    dstRect.set(left, top, left + dw, top + dh);
                                } else {
                                    dstRect.set(0, 0, sw, sh);
                                }
                            }
                            Canvas c = holder.lockCanvas();
                            if (c != null) {
                                try {
                                    if (blackClearsLeft > 0) {
                                        c.drawColor(Color.BLACK);
                                        blackClearsLeft--;
                                    }
                                    c.drawBitmap(bmp, null, dstRect, drawPaint);
                                } finally {
                                    holder.unlockCanvasAndPost(c);
                                }
                            }
                            long t2 = System.currentTimeMillis();
                            statFrames++;
                            statDecMs += (t1 - t0);
                            statDrawMs += (t2 - t1);
                            statBytes += len;
                            long now = t2;
                            if (now - statStart >= 3000) {
                                float elapsed = (now - statStart) / 1000.0f;
                                float fps = (elapsed > 0f) ? (statFrames / elapsed) : 0f;
                                long rxFrames = curRxTotal - statRxBase;
                                long dropped = rxFrames - statFrames;
                                if (dropped < 0) dropped = 0;
                                long avgDec = (statFrames > 0) ? (statDecMs / statFrames) : 0;
                                long avgDraw = (statFrames > 0) ? (statDrawMs / statFrames) : 0;
                                long avgKb = (statFrames > 0) ? ((statBytes / statFrames) / 1024) : 0;
                                Log.i("IS01Muse", "NativeFS fps=" + String.format("%.1f", fps)
                                    + " frames=" + statFrames
                                    + " rxFrames=" + rxFrames
                                    + " dropped=" + dropped
                                    + " avgDecMs=" + avgDec
                                    + " avgDrawMs=" + avgDraw
                                    + " avgKB=" + avgKb
                                    + " mode=" + mode
                                    + " src=" + bw + "x" + bh
                                    + " dst=" + dstRect.width() + "x" + dstRect.height());
                                statStart = now;
                                statRxBase = curRxTotal;
                                statFrames = 0;
                                statDecMs = 0;
                                statDrawMs = 0;
                                statBytes = 0;
                            }
                        }
                    } finally {
                        bmp.recycle();
                    }
                }
                Log.i("IS01Muse", "NativeFS draw stopped (" + mode + ")");
            }
        }, "IS01StreamDraw");

        try {
            tvStreamThread.setPriority(Thread.NORM_PRIORITY);
            tvDrawThread.setPriority(Thread.NORM_PRIORITY + 2);
        } catch (Exception ignored) {
        }
        tvDrawThread.start();
        tvStreamThread.start();
    }

    private void stopNativeTvStream() {
        streamGen++;
        nativeTvFsRunning = false;
        stopUsbTouchWorker();
        ServerSocket ss = activeServerSocket;
        activeServerSocket = null;
        if (ss != null) {
            try {
                ss.close();
            } catch (Exception ignored) {
            }
        }
        Socket sock = activeUsbSocket;
        activeUsbSocket = null;
        if (sock != null) {
            try {
                sock.close();
            } catch (Exception ignored) {
            }
        }
        HttpURLConnection c = activeTvConn;
        activeTvConn = null;
        if (c != null) {
            try {
                c.disconnect();
            } catch (Exception ignored) {
            }
        }
        synchronized (frameLock) {
            frameLock.notifyAll();
        }
        Thread rx = tvStreamThread;
        if (rx != null) {
            rx.interrupt();
            tvStreamThread = null;
        }
        Thread dr = tvDrawThread;
        if (dr != null) {
            dr.interrupt();
            tvDrawThread = null;
        }
    }

    private void startCastAudioServer() {
        if (castAudioRunning) {
            return;
        }
        castAudioRunning = true;
        castAudioThread = new Thread(new Runnable() {
            public void run() {
                ServerSocket ss = null;
                try {
                    ss = new ServerSocket(CAST_AUDIO_PORT, 2, InetAddress.getByName("127.0.0.1"));
                    ss.setReuseAddress(true);
                    ss.setSoTimeout(1000);
                    activeCastAudioServer = ss;
                    Log.i("IS01Muse", "CastAudio listening on 127.0.0.1:" + CAST_AUDIO_PORT);
                    while (castAudioRunning) {
                        Socket sock = null;
                        try {
                            sock = ss.accept();
                        } catch (java.net.SocketTimeoutException ste) {
                            continue;
                        }
                        if (sock == null) {
                            continue;
                        }
                        try {
                            if (!castAudioRunning) {
                                break;
                            }
                            activeCastAudioSocket = sock;
                            sock.setTcpNoDelay(true);
                            sock.setSoTimeout(2500);
                            sock.setReceiveBufferSize(32 * 1024);
                            playCastAudioSocket(sock);
                        } catch (Exception e) {
                            if (castAudioRunning) {
                                Log.w("IS01Muse", "CastAudio session err: " + e.toString());
                            }
                        } finally {
                            if (activeCastAudioSocket == sock) {
                                activeCastAudioSocket = null;
                            }
                            try {
                                sock.close();
                            } catch (Exception ignored) {
                            }
                        }
                    }
                } catch (Exception e) {
                    if (castAudioRunning) {
                        Log.w("IS01Muse", "CastAudio bind err: " + e.toString());
                    }
                } finally {
                    if (activeCastAudioServer == ss) {
                        activeCastAudioServer = null;
                    }
                    if (ss != null) {
                        try {
                            ss.close();
                        } catch (Exception ignored) {
                        }
                    }
                    Log.i("IS01Muse", "CastAudio server stopped");
                }
            }
        }, "IS01CastAudio");
        try {
            castAudioThread.setPriority(Thread.NORM_PRIORITY + 1);
        } catch (Exception ignored) {
        }
        castAudioThread.start();
    }

    private void stopCastAudioServer() {
        castAudioRunning = false;
        ServerSocket ss = activeCastAudioServer;
        activeCastAudioServer = null;
        if (ss != null) {
            try {
                ss.close();
            } catch (Exception ignored) {
            }
        }
        Socket sock = activeCastAudioSocket;
        activeCastAudioSocket = null;
        if (sock != null) {
            try {
                sock.close();
            } catch (Exception ignored) {
            }
        }
        AudioTrack t = activeCastAudioTrack;
        activeCastAudioTrack = null;
        if (t != null) {
            try {
                t.stop();
            } catch (Exception ignored) {
            }
        }
        Thread th = castAudioThread;
        if (th != null) {
            th.interrupt();
            castAudioThread = null;
        }
    }

    private void playCastAudioSocket(Socket sock) throws Exception {
        DataInputStream dis = new DataInputStream(new BufferedInputStream(sock.getInputStream(), 16384));
        byte[] hdr = new byte[8];
        dis.readFully(hdr, 0, 8);
        if (hdr[0] != 'P' || hdr[1] != 'C' || hdr[2] != 'M' || hdr[3] != '1') {
            Log.w("IS01Muse", "CastAudio bad header");
            return;
        }
        int sampleRate = ((hdr[4] & 0xFF) << 8) | (hdr[5] & 0xFF);
        if (sampleRate < 8000 || sampleRate > 48000) {
            sampleRate = 44100;
        }
        int channels = hdr[6] & 0xFF;
        if (channels != 1 && channels != 2) {
            channels = 2;
        }
        int frameBytes = channels * 2;
        int chCfg = (channels == 2)
            ? AudioFormat.CHANNEL_CONFIGURATION_STEREO
            : AudioFormat.CHANNEL_CONFIGURATION_MONO;
        int minBuf = AudioTrack.getMinBufferSize(sampleRate, chCfg, AudioFormat.ENCODING_PCM_16BIT);
        int bufSize = (minBuf > 0) ? Math.max(minBuf * 2, 12288) : 12288;

        AudioTrack track = null;
        long totalBytes = 0;
        try {
            try {
                AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
                if (am != null) {
                    int curVol = am.getStreamVolume(AudioManager.STREAM_MUSIC);
                    int maxVol = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC);
                    if (curVol == 0 && maxVol > 0) {
                        int targetVol = Math.max(1, (maxVol * 7) / 10);
                        am.setStreamVolume(AudioManager.STREAM_MUSIC, targetVol, 0);
                        Log.i("IS01Muse", "CastAudio auto-unmute vol=0->" + targetVol + "/" + maxVol);
                    }
                }
            } catch (Exception ve) {
                Log.w("IS01Muse", "CastAudio AudioManager err: " + ve.toString());
            }

            track = new AudioTrack(
                AudioManager.STREAM_MUSIC,
                sampleRate,
                chCfg,
                AudioFormat.ENCODING_PCM_16BIT,
                bufSize,
                AudioTrack.MODE_STREAM
            );
            if (track.getState() != AudioTrack.STATE_INITIALIZED) {
                Log.w("IS01Muse", "CastAudio AudioTrack uninitialized rate=" + sampleRate + " ch=" + channels + " minBuf=" + minBuf);
                return;
            }
            activeCastAudioTrack = track;
            track.play();
            Log.i("IS01Muse", "CastAudio started rate=" + sampleRate + " ch=" + channels + " buf=" + bufSize);

            // Lead-in silence (~50ms) aligned to frameBytes to wake speaker cleanly.
            int leadSamples = sampleRate / 20;
            byte[] leadSilence = new byte[leadSamples * frameBytes];
            track.write(leadSilence, 0, leadSilence.length);

            byte[] buf = new byte[4096];
            byte[] carry = new byte[frameBytes];
            int carryLen = 0;
            long lastLog = System.currentTimeMillis();
            while (castAudioRunning) {
                int n;
                try {
                    n = dis.read(buf);
                } catch (java.net.SocketTimeoutException ste) {
                    break;
                }
                if (n <= 0) {
                    break;
                }
                int pos = 0;
                if (carryLen > 0) {
                    int need = frameBytes - carryLen;
                    if (n < need) {
                        System.arraycopy(buf, 0, carry, carryLen, n);
                        carryLen += n;
                        continue;
                    }
                    System.arraycopy(buf, 0, carry, carryLen, need);
                    track.write(carry, 0, frameBytes);
                    totalBytes += frameBytes;
                    pos = need;
                    carryLen = 0;
                }
                int rem = n - pos;
                int aligned = (rem / frameBytes) * frameBytes;
                if (aligned > 0) {
                    if (pos == 0) {
                        track.write(buf, 0, aligned);
                    } else {
                        byte[] tmp = new byte[aligned];
                        System.arraycopy(buf, pos, tmp, 0, aligned);
                        track.write(tmp, 0, aligned);
                    }
                    totalBytes += aligned;
                    pos += aligned;
                }
                int tail = n - pos;
                if (tail > 0) {
                    System.arraycopy(buf, pos, carry, 0, tail);
                    carryLen = tail;
                }
                long now = System.currentTimeMillis();
                if (now - lastLog >= 3000) {
                    Log.i("IS01Muse", "CastAudio rxKB=" + (totalBytes / 1024) + " rate=" + sampleRate + " ch=" + channels);
                    lastLog = now;
                }
            }
        } finally {
            if (activeCastAudioTrack == track) {
                activeCastAudioTrack = null;
            }
            if (track != null) {
                try {
                    track.stop();
                } catch (Exception ignored) {
                }
                try {
                    track.release();
                } catch (Exception ignored) {
                }
            }
            Log.i("IS01Muse", "CastAudio stopped rxKB=" + (totalBytes / 1024));
        }
    }

    private void startAudioLoop() {
        if (audioLoopRunning) {
            return;
        }
        audioLoopRunning = true;
        audioThread = new Thread(new Runnable() {
            public void run() {
                while (audioLoopRunning) {
                    HttpURLConnection conn = null;
                    String audioId = null;
                    try {
                        String urlStr = serverBaseUrl + "/api/is01audio/next";
                        conn = (HttpURLConnection) new URL(urlStr).openConnection();
                        activeAudioConn = conn;
                        conn.setRequestMethod("GET");
                        conn.setConnectTimeout(3000);
                        conn.setReadTimeout(25000);
                        int code = conn.getResponseCode();
                        if (code == 204) {
                            continue;
                        }
                        if (code == 200) {
                            audioId = conn.getHeaderField("X-Audio-Id");
                            String rateStr = conn.getHeaderField("X-Sample-Rate");
                            int sampleRate = 24000;
                            if (rateStr != null) {
                                try {
                                    sampleRate = Integer.parseInt(rateStr.trim());
                                } catch (NumberFormatException ignored) {
                                    sampleRate = 24000;
                                }
                            }
                            if (sampleRate < 8000 || sampleRate > 48000) {
                                sampleRate = 24000;
                            }
                            playPcmStream(conn.getInputStream(), sampleRate, audioId);
                        } else {
                            Thread.sleep(1000);
                        }
                    } catch (Exception e) {
                        if (audioLoopRunning) {
                            Log.w("IS01Muse", "AudioLoop err: " + e.toString());
                            try {
                                Thread.sleep(1500);
                            } catch (InterruptedException ie) {
                                break;
                            }
                        }
                    } finally {
                        activeAudioConn = null;
                        if (conn != null) {
                            try {
                                conn.disconnect();
                            } catch (Exception ignored) {
                            }
                        }
                        if (audioId != null && audioId.length() > 0) {
                            postAudioDone(audioId);
                        }
                    }
                }
            }
        }, "IS01AudioPlayer");
        audioThread.start();
    }

    private void stopAudioLoop() {
        audioLoopRunning = false;
        HttpURLConnection c = activeAudioConn;
        if (c != null) {
            try {
                c.disconnect();
            } catch (Exception ignored) {
            }
        }
        AudioTrack t = activeTrack;
        if (t != null) {
            try {
                t.stop();
            } catch (Exception ignored) {
            }
        }
        Thread th = audioThread;
        if (th != null) {
            th.interrupt();
            audioThread = null;
        }
    }

    private void playPcmStream(InputStream in, int sampleRate, String audioId) {
        int minBuf = AudioTrack.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_CONFIGURATION_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        );
        int bufSize = (minBuf > 0) ? Math.max(minBuf, 8192) : 8192;
        AudioTrack track = null;
        int totalBytes = 0;
        try {
            try {
                AudioManager am = (AudioManager) getSystemService(Context.AUDIO_SERVICE);
                if (am != null) {
                    int curVol = am.getStreamVolume(AudioManager.STREAM_MUSIC);
                    int maxVol = am.getStreamMaxVolume(AudioManager.STREAM_MUSIC);
                    if (curVol == 0 && maxVol > 0) {
                        int targetVol = Math.max(1, (maxVol * 7) / 10);
                        am.setStreamVolume(AudioManager.STREAM_MUSIC, targetVol, 0);
                        Log.i("IS01Muse", "AudioTrack auto-unmute id=" + audioId + " vol=0->" + targetVol + "/" + maxVol);
                        curVol = targetVol;
                    }
                    Log.i("IS01Muse", "AudioTrack start id=" + audioId + " vol=" + curVol + "/" + maxVol);
                }
            } catch (Exception ve) {
                Log.w("IS01Muse", "AudioManager check err: " + ve.toString());
            }

            track = new AudioTrack(
                AudioManager.STREAM_MUSIC,
                sampleRate,
                AudioFormat.CHANNEL_CONFIGURATION_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufSize,
                AudioTrack.MODE_STREAM
            );
            if (track.getState() != AudioTrack.STATE_INITIALIZED) {
                Log.w("IS01Muse", "AudioTrack uninitialized rate=" + sampleRate + " minBuf=" + minBuf);
                return;
            }
            activeTrack = track;
            track.play();

            // Lead-in silence (~80ms at 24kHz) so MSM72xx speaker wakes from standby before audio starts.
            byte[] leadSilence = new byte[3840];
            track.write(leadSilence, 0, leadSilence.length);

            byte[] buf = new byte[4096];
            byte[] carry = new byte[1];
            boolean hasCarry = false;
            int n;
            while (audioLoopRunning && (n = in.read(buf)) > 0) {
                int start = 0;
                if (hasCarry) {
                    byte[] pair = new byte[2];
                    pair[0] = carry[0];
                    pair[1] = buf[0];
                    track.write(pair, 0, 2);
                    totalBytes += 2;
                    start = 1;
                    hasCarry = false;
                }
                int rem = n - start;
                if ((rem & 1) != 0) {
                    carry[0] = buf[n - 1];
                    hasCarry = true;
                    rem -= 1;
                }
                if (rem > 0) {
                    if (start == 0) {
                        track.write(buf, 0, rem);
                    } else {
                        byte[] aligned = new byte[rem];
                        System.arraycopy(buf, start, aligned, 0, rem);
                        track.write(aligned, 0, rem);
                    }
                    totalBytes += rem;
                }
            }
            if (audioLoopRunning && totalBytes > 0) {
                // Tail silence flushes short chimes/sentences completely out of the AudioTrack buffer.
                int tailBytes = Math.max(bufSize * 2, 16384);
                byte[] tailSilence = new byte[4096];
                int written = 0;
                while (audioLoopRunning && written < tailBytes) {
                    int chunk = Math.min(tailSilence.length, tailBytes - written);
                    track.write(tailSilence, 0, chunk);
                    written += chunk;
                }
                Thread.sleep(250);
            }
            Log.i("IS01Muse", "AudioTrack played id=" + audioId + " bytes=" + totalBytes + " rate=" + sampleRate);
        } catch (Exception e) {
            Log.w("IS01Muse", "AudioTrack play err: " + e.toString());
        } finally {
            activeTrack = null;
            if (track != null) {
                try {
                    track.stop();
                } catch (Exception ignored) {
                }
                try {
                    track.release();
                } catch (Exception ignored) {
                }
            }
        }
    }

    private void postAudioDone(String audioId) {
        HttpURLConnection conn = null;
        try {
            String urlStr = serverBaseUrl + "/api/is01audio/done?id=" + Uri.encode(audioId);
            conn = (HttpURLConnection) new URL(urlStr).openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(2000);
            conn.setReadTimeout(2000);
            conn.setDoOutput(true);
            conn.setFixedLengthStreamingMode(0);
            conn.getResponseCode();
        } catch (Exception ignored) {
        } finally {
            if (conn != null) {
                try {
                    conn.disconnect();
                } catch (Exception ignored) {
                }
            }
        }
    }

    private void stopMonitorAsync() {
        final String stopUrl = serverBaseUrl + "/api/monitor/stop";
        new Thread(new Runnable() {
            public void run() {
                HttpURLConnection conn = null;
                try {
                    conn = (HttpURLConnection) new URL(stopUrl).openConnection();
                    conn.setRequestMethod("POST");
                    conn.setConnectTimeout(1500);
                    conn.setReadTimeout(1500);
                    conn.setDoOutput(true);
                    conn.setFixedLengthStreamingMode(0);
                    conn.getResponseCode();
                } catch (Exception ignored) {
                } finally {
                    if (conn != null) {
                        conn.disconnect();
                    }
                }
            }
        }).start();
    }

    private void stopTvAsync() {
        final String stopUrl = serverBaseUrl + "/api/tv/stop";
        new Thread(new Runnable() {
            public void run() {
                HttpURLConnection conn = null;
                try {
                    conn = (HttpURLConnection) new URL(stopUrl).openConnection();
                    conn.setRequestMethod("POST");
                    conn.setConnectTimeout(1500);
                    conn.setReadTimeout(1500);
                    conn.setDoOutput(true);
                    conn.setFixedLengthStreamingMode(0);
                    conn.getResponseCode();
                } catch (Exception ignored) {
                } finally {
                    if (conn != null) {
                        conn.disconnect();
                    }
                }
            }
        }).start();
    }

    private void loadFromIntent(Intent intent) {
        String target = DEFAULT_URL;
        if (intent != null) {
            Uri data = intent.getData();
            if (data != null) {
                String s = data.toString();
                if (s != null && s.startsWith("http://")) {
                    target = s;
                    String host = data.getHost();
                    if (host != null && host.length() > 0) {
                        int port = data.getPort();
                        serverBaseUrl = data.getScheme() + "://" + host + (port > 0 ? ":" + port : "");
                    }
                }
            }
        }
        lastTargetUrl = target;
        lastLoadErrored = false;
        uiHandler.removeCallbacks(retryLoadRunnable);
        if (webView != null) {
            webView.loadUrl(target);
        }
    }

    public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        requestWindowFeature(Window.FEATURE_NO_TITLE);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
        setVolumeControlStream(AudioManager.STREAM_MUSIC);
        initSoftGuide();
        setSoftGuideHidden(true);
        applyDeviceOptimizations();
        applyBrightness();

        DisplayMetrics dm = new DisplayMetrics();
        getWindowManager().getDefaultDisplay().getMetrics(dm);
        Log.i("IS01Muse", "display " + dm.widthPixels + "x" + dm.heightPixels + " density=" + dm.density + " dpi=" + dm.densityDpi);

        webView = new WebView(this);
        webView.setId(1001);
        webView.setBackgroundColor(0xFF130F21);
        webView.setScrollBarStyle(View.SCROLLBARS_INSIDE_OVERLAY);
        webView.setHorizontalScrollBarEnabled(false);
        webView.setVerticalScrollBarEnabled(false);
        webView.setFocusable(true);
        webView.setFocusableInTouchMode(true);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setUseWideViewPort(true);
        settings.setCacheMode(WebSettings.LOAD_NO_CACHE);
        settings.setUserAgentString(settings.getUserAgentString() + " IS01MuseApp");
        int initScale = dm.density > 0 ? (int) Math.round(100.0 / dm.density) : 100;
        webView.setInitialScale(initScale);
        Log.i("IS01Muse", "initialScale=" + initScale);

        webView.addJavascriptInterface(new JsBridge(), "IS01App");
        webView.setWebViewClient(new WebViewClient() {
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                view.loadUrl(url);
                return true;
            }

            public void onPageFinished(WebView view, String url) {
                if (!lastLoadErrored && url != null && url.startsWith("http://")) {
                    uiHandler.removeCallbacks(retryLoadRunnable);
                }
            }

            public void onReceivedError(WebView view, int errorCode, String description, String failingUrl) {
                String safeUrl = failingUrl != null ? failingUrl : lastTargetUrl;
                lastTargetUrl = safeUrl;
                lastLoadErrored = true;
                uiHandler.removeCallbacks(retryLoadRunnable);
                uiHandler.postDelayed(retryLoadRunnable, 5000);
                String html = "<html><body style='background:#130f21;color:#f0ecf9;font-family:sans-serif;text-align:center;padding-top:95px;'>"
                    + "<h3>再接続待機中（5秒後に自動再試行）</h3>"
                    + "<p style='color:#a99ed1;font-size:12px;'>" + safeUrl + "</p>"
                    + "<p><a href='" + safeUrl + "' style='display:inline-block;padding:8px 22px;background:#7c5cff;color:#fff;text-decoration:none;'>今すぐ再接続</a></p>"
                    + "</body></html>";
                view.loadDataWithBaseURL(safeUrl, html, "text/html", "utf-8", null);
            }
        });

        rootLayout = new FrameLayout(this);
        rootLayout.setBackgroundColor(0xFF000000);
        rootLayout.addView(
            webView,
            new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.FILL_PARENT,
                ViewGroup.LayoutParams.FILL_PARENT
            )
        );

        fsSurfaceView = new SurfaceView(this);
        fsSurfaceView.setVisibility(View.GONE);
        fsSurfaceView.setClickable(true);
        fsSurfaceView.setOnTouchListener(new View.OnTouchListener() {
            public boolean onTouch(View v, MotionEvent event) {
                if (!nativeTvFsRunning || !"carplay".equals(activeStreamKind)) {
                    return false;
                }
                int w = (surfaceW > 0) ? surfaceW : v.getWidth();
                int h = (surfaceH > 0) ? surfaceH : v.getHeight();
                if (w <= 0 || h <= 0) {
                    return true;
                }
                float nx = event.getX() / (float) w;
                float ny = event.getY() / (float) h;
                int act = event.getAction();
                if (act == MotionEvent.ACTION_DOWN) {
                    lastTouchMoveMs = System.currentTimeMillis();
                    enqueueUsbTouch(0, nx, ny, 1);
                } else if (act == MotionEvent.ACTION_MOVE) {
                    long now = System.currentTimeMillis();
                    if (now - lastTouchMoveMs >= 25L) {
                        lastTouchMoveMs = now;
                        enqueueUsbTouch(0, nx, ny, 1);
                    }
                } else if (act == MotionEvent.ACTION_UP || act == MotionEvent.ACTION_CANCEL) {
                    enqueueUsbTouch(0, nx, ny, 0);
                }
                return true;
            }
        });
        fsSurfaceView.setOnClickListener(new View.OnClickListener() {
            public void onClick(View v) {
                if ("carplay".equals(activeStreamKind)) {
                    return;
                }
                exitNativeTvFullscreen(true);
            }
        });
        SurfaceHolder holder = fsSurfaceView.getHolder();
        holder.setFormat(PixelFormat.RGB_565);
        holder.addCallback(new SurfaceHolder.Callback() {
            public void surfaceCreated(SurfaceHolder h) {
                synchronized (surfaceLock) {
                    surfaceReady = true;
                }
                clearFsSurfaceBlack(h);
            }

            public void surfaceChanged(SurfaceHolder h, int format, int width, int height) {
                synchronized (surfaceLock) {
                    surfaceReady = true;
                    surfaceW = width;
                    surfaceH = height;
                }
                Log.i("IS01Muse", "Surface changed " + width + "x" + height);
            }

            public void surfaceDestroyed(SurfaceHolder h) {
                synchronized (surfaceLock) {
                    surfaceReady = false;
                }
            }
        });
        rootLayout.addView(
            fsSurfaceView,
            new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.FILL_PARENT,
                ViewGroup.LayoutParams.FILL_PARENT
            )
        );

        setContentView(rootLayout);
        webView.requestFocus();
        loadFromIntent(getIntent());
    }

    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        loadFromIntent(intent);
    }

    public boolean onKeyDown(int keyCode, KeyEvent event) {
        if (nativeTvFsRunning) {
            if (keyCode == KeyEvent.KEYCODE_BACK
                || keyCode == KeyEvent.KEYCODE_F
                || keyCode == KeyEvent.KEYCODE_ENTER
                || keyCode == KeyEvent.KEYCODE_SPACE
                || keyCode == KeyEvent.KEYCODE_DPAD_CENTER) {
                exitNativeTvFullscreen(true);
                return true;
            }
        }
        if (keyCode == KeyEvent.KEYCODE_BACK && isFullscreen) {
            if (webView != null) {
                webView.loadUrl("javascript:exitTvFullscreen();");
            } else {
                applyFullscreen(false);
            }
            return true;
        }
        if (keyCode == KeyEvent.KEYCODE_F && webView != null) {
            if (isFullscreen) {
                if ("monitor".equals(activeStreamKind)) {
                    webView.loadUrl("javascript:exitMonFullscreen();");
                } else if ("cast".equals(activeStreamKind)) {
                    webView.loadUrl("javascript:exitCastFullscreen();");
                } else if ("carplay".equals(activeStreamKind)) {
                    webView.loadUrl("javascript:exitCarPlayFullscreen(true);");
                } else {
                    webView.loadUrl("javascript:exitTvFullscreen();");
                }
            } else {
                webView.loadUrl("javascript:enterCurrentFullscreen();");
            }
            return true;
        }
        return super.onKeyDown(keyCode, event);
    }

    public boolean onCreateOptionsMenu(Menu menu) {
        menu.add(0, MENU_RELOAD, 0, "再読み込み");
        menu.add(0, MENU_TOGGLE_FS, 1, "フルスクリーン切替");
        menu.add(0, MENU_BRIGHTNESS, 2, "明るさ切替");
        menu.add(0, MENU_QUIT, 3, "終了");
        return true;
    }

    public boolean onOptionsItemSelected(MenuItem item) {
        int id = item.getItemId();
        if (id == MENU_RELOAD) {
            if (webView != null) webView.reload();
            return true;
        } else if (id == MENU_TOGGLE_FS) {
            if (webView != null) {
                if (isFullscreen) {
                    webView.loadUrl("javascript:exitTvFullscreen();");
                } else {
                    webView.loadUrl("javascript:enterTvFullscreen();");
                }
            }
            return true;
        } else if (id == MENU_BRIGHTNESS) {
            cycleBrightnessMode();
            return true;
        } else if (id == MENU_QUIT) {
            finish();
            return true;
        }
        return super.onOptionsItemSelected(item);
    }

    protected void onResume() {
        super.onResume();
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
        setSoftGuideHidden(true);
        acquireWifiLock();
        applyBrightness();
        uiHandler.removeCallbacks(brightnessTicker);
        uiHandler.postDelayed(brightnessTicker, 60000);
        startAudioLoop();
        startCastAudioServer();
    }

    protected void onPause() {
        uiHandler.removeCallbacks(brightnessTicker);
        releaseWifiLock();
        if (nativeTvFsRunning) {
            exitNativeTvFullscreen(true);
        }
        setSoftGuideHidden(false);
        super.onPause();
    }

    protected void onStop() {
        super.onStop();
        stopNativeTvStream();
        stopAudioLoop();
        stopCastAudioServer();
        Window w = getWindow();
        if (w != null) {
            w.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
        stopTvAsync();
        stopMonitorAsync();
    }

    protected void onDestroy() {
        uiHandler.removeCallbacks(retryLoadRunnable);
        uiHandler.removeCallbacks(brightnessTicker);
        releaseWifiLock();
        stopNativeTvStream();
        stopCastAudioServer();
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
