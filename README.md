# IS01 Smart Monitor（非 root・完全 960×480 ゼロバー）

2010 年発売の **SHARP IS01（Android 1.6 / API Level 4 / 非 root）** と **Mac（Apple Silicon 推奨）** を組み合わせ、1 台の卓上スマートモニターとして活用するためのソースコード一式です。

- **前編記事（note）**: [古いIS01（Android 1.6）をrootなしでMac mini＆スマホ＆Echo Show 8のワンセグチューナーにした話](https://note.com/azimnb/n/n0ae38937f328)
- **後編記事（note）**: [【後編】16年前のIS01を卓上スマートモニターにした話｜echo-muse・ワンセグ・アクティビティモニタ・拡張モニター全部乗せ！](https://note.com/azimnb/n/nc8fdcd424c43)
- **番外編記事（note）**: [【番外編】16年前のIS01をAirPlayキャストモニターにした話｜USB 30fps・iPadミラーリング・YouTube HLSを960×480くっきりで映すまで](https://note.com/azimnb/n/n5bcec0342c77)
- **音声常駐の着想元**: [nuitsjp/echo-muse](https://github.com/nuitsjp/echo-muse)（Android 1.6 には本体そのままを導入できないため、Mac 母艦と連携する構成にしています）

> **注意**: 個人環境固有の情報（ADB シリアル、LAN IP、自宅座標、アバター画像、API キー、署名鍵、モデル重み、他社 APK 等）は含めていません。ご自身の環境に合わせて設定してください。

---

## 4 つのタブと機能

| タブ | キー | 内容 |
| --- | --- | --- |
| **`[1] Muse`** | `1` | 遠目で見やすい 3 カラムダッシュボード（時計・天気・予定・AI 使用量・音声対話 `Hey Muse` 連携）。開くとワンセグを自動停止。 |
| **`[2] ワンセグ`** | `2` | `/dev/binder` 経由で `dtv.server` から直接映像（320×180）を取得し、Mac 側（MetalFX / Real-ESRGAN MPSGraph）で高画質化して配信。ネイティブ `SurfaceView` 全画面対応（実測 約 14〜15 fps）。 |
| **`[3] Mac状況`** | `3` | Mac の CPU / メモリ / ディスク / プロセス監視と、IS01 本体の電池・電圧・温度・空き RAM 表示。 |
| **`[4] モニター`** | `4` | BetterDisplay 仮想ディスプレイ（`960×480`・HiDPI OFF）＋ macOS 標準 `ScreenCaptureKit` 拡張モニター、**`UxPlay` 経由の AirPlay キャスト（画面ミラーリング＋YouTube HLS）**、および **Mac ネイティブ Apple CarPlay レシーバー（USB 接続・非 root・960×480 / 30fps・タッチ逆送・IS01/Mac/OFF 音声切替・無音ゲート）**。USB 高速転送（`adb forward` Push・最大 30fps）対応。AirPlay キャスト開始時は自動で CarPlay を停止する排他連携済み。 |

- **`F` キー / 映像タップ**: 完全 `960×480` ゼロバー全画面表示（`SoftGuideManager.setFullScreenMode(true)` リフレクション使用）
- **`戻る` / 画面タップ**: 全画面解除

### スクリーンショット

![[1] Muse タブ](docs/images/tab1_muse.png)
![[2] ワンセグ タブ（映像モザイク済み）](docs/images/tab2_oneseg.png)
![[3] Mac状況 タブ](docs/images/tab3_mac_status.png)
![[4] モニター タブ](docs/images/tab4_monitor.png)
![拡張モニター 960×480 全画面表示](docs/images/monitor_fullscreen.png)
![IS01実機で動くCarPlayダッシュボード（地図エリアマスク済み）](docs/images/carplay_dashboard.png)

*※公開用に地名・予定名・ユーザー名・テレビ映像はマスク／モザイク処理済みです。*

### 動画再生時の実測値（拡張モニター / Wi-Fi 経由）

| モード | 送信解像度（上限） | 実測 FPS | デコード (`avgDecMs`) | 描画 (`avgDrawMs`) | 平均サイズ (`avgKB`) |
| --- | --- | --- | --- | --- | --- |
| **くっきり** | `960×480`（8 fps） | **約 8.0 fps** | `0〜1 ms` | `48〜52 ms` | `92〜95 KB` |
| **なめらか** | `640×320`（15 fps） | **約 14.9 fps** | `0 ms` | `26〜28 ms` | `34 KB` |

### USB 30fps / AirPlay キャスト実測値（`adb forward` Push 経由）

| モード | 送信解像度 | 音声出力 | 実測 FPS | 備考 |
| --- | --- | --- | --- | --- |
| **USB 映像テスト（シンプル）** | `640×320` | なし | **28.3〜30.0 fps** | 平均 6 KB |
| **USB 映像テスト（実写級）** | `640×320` | なし | **28.0〜29.6 fps** | 平均 31 KB |
| **AirPlay（YouTube HLS・バランス）** | `640×320`（q=58） | IS01 本体（24kHz モノラル） | **17.3〜18.1 fps** | `dropped=0`, 平均描画 `21〜22 ms` |
| **AirPlay（YouTube HLS・標準）** | `960×480`（q=65） | **Mac mini** | **16.4〜19.0 fps** | ドットバイドット, 平均描画 `42〜53 ms` |
| **Apple CarPlay（iPhone USB）** | `960×480` | **IS01 本体（24kHz モノラル＋無音ゲート）** / Mac / OFF | **28〜30 fps** | タッチ操作逆送対応・約 4 時間連続稼働確認済み |

---

## システム構成

```mermaid
flowchart LR
    subgraph IS01["SHARP IS01 (Android 1.6 / 非root)"]
        APK["IS01EchoMuse.apk<br/>(WebView + Native SurfaceView + AudioTrack)"]
        DTV["dtvstream<br/>(ARMv7 静的 ELF)"]
        MIC["micstream<br/>(ARMv7 静的 ELF)"]
    end

    subgraph MAC["Mac (Apple Silicon)"]
        SRV["is01_muse_server.py<br/>(:8098)"]
        TV["IS01TV<br/>(Swift + MetalFX / MPSGraph, :8088)"]
        CAP["is01_screen_capture<br/>(ScreenCaptureKit)"]
        BD["BetterDisplay<br/>(仮想画面 IS01 Desk 960x480)"]
        OPT["(任意) Muse Voice / CodexBar / Glance<br/>(:8093 / :8080 / :8091)"]
    end

    DTV -->|"USB (adb forward)"| TV
    MIC -->|"USB (adb forward)"| SRV
    TV -->|"Wi-Fi (/stream_fs)"| APK
    BD --> CAP --> SRV -->|"Wi-Fi (/api/monitor/stream)"| APK
    SRV <-->|"Wi-Fi (WebUI / 音声返答)"| APK
    OPT -.-> SRV
```

---

## ファイル構成

- `is01_muse_server.py` — 4 タブ統合 Web サーバー（ES3 / CSS2 準拠・Python `aiohttp`）
- `android-app/` — Android 1.6 向け専用ラッパー APK ソース一式（`MainActivity.java`, `BootReceiver.java`, `build_apk.sh`）
- `dtvstream.c` / `micstream.c` / `fbstream.c` — IS01 `/data/local/tmp` 配置用の ARMv7 静的 ELF ソース
- `build_arm_elf.py` — 上記 C ソースを ARMv7 静的 ELF へビルドするスクリプト
- `IS01TV.swift` — ワンセグ受信・MetalFX/MPSGraph 超解像・LAN 配信（Swift）
- `is01_screen_capture.swift` — `ScreenCaptureKit` 拡張モニターキャプチャヘルパー（Swift）
- `export_realesrgan_fp16.py` — Real-ESRGAN ONNX モデルを FP16 バイナリへ変換
- `lan_watch.sh` / `watch.sh` / `start_is01_muse.sh` / `remote.py` — 起動・操作スクリプト
- `patches/uxplay-is01-hls.patch` — [FDH2/UxPlay](https://github.com/FDH2/UxPlay) 向けパッチ（複合 `video-sink` / `UXPLAY_HLS_AUDIO_SINK` / 単一ストリーム固定 `UXPLAY_HLS_SINGLE_STREAM=1` / YouTube HLS 向け `#EXT-X-DISCONTINUITY` 自動挿入 `UXPLAY_HLS_YT_DISCONTINUITY=1`）
- `carplay_manager.py` — Mac ネイティブ Apple CarPlay レシーバー管理（FFmpeg 低遅延 H.264→JPEG 変換、音声受信＆無音ゲート、タッチ逆送、ライフサイクル制御）
- `carplay/usb_carplay_mode.c` — macOS 側で iPhone を CarPlay USB モードへ切り替えるユーティリティ
- `carplay/carkit_bridge.c` — `libimobiledevice` 経由で iPhone の CarKit サービスとローカル TCP を中継するブリッジ
- `carplay/xcertplay-mac/` — DiPlay（`v0.2.23`）コアを macOS JVM 上で動かすランナー＆音声変換（`byteSwapS16` BE→LE 変換・動的出力切替）＋単体テスト

---

## 動作環境・前提ツール

- **IS01 側**: USB デバッグ有効・同一 LAN の Wi-Fi に接続済み（root 不要）
- **Mac 側**:
  - macOS（Apple Silicon 推奨）、Xcode Command Line Tools（`swiftc`）、`adb`
  - Python 3（`aiohttp`, `Pillow`）
  - Android APK ビルド用: JDK 17、`android-sdk`（`build-tools/34.0.0`, `platforms/android-34`）
  - 拡張モニター用: [BetterDisplay](https://github.com/waydabber/BetterDisplay) で `IS01 Desk`（`960×480`・HiDPI OFF）を作成し、画面収録権限を付与
  - 任意: 音声連携（Muse Voice Bridge 等）、使用量取得（CodexBarCLI）、カレンダー連携（`:8091/api/calendar`）

---

## セットアップ概要

1. **環境変数の確認**
   `.env.example` を参考に、必要に応じて以下をシェル環境へ設定します（USB 接続端末が 1 台だけなら `IS01_SERIAL` は空のままでも動作します）。
   ```bash
   export IS01_SERIAL=""            # 例: 複数端末接続時のみ指定
   export WEATHER_PLACE="東京"
   export WEATHER_LAT="35.6812"
   export WEATHER_LON="139.7671"
   ```

2. **Mac 側ネイティブツールのビルド**
   ```bash
   swiftc -O IS01TV.swift -o IS01TV
   swiftc -O is01_screen_capture.swift -o is01_screen_capture
   ```

3. **IS01 用 ARMv7 静的 ELF のビルド**（クロスコンパイラ環境に合わせて実行）
   ```bash
   python3 build_arm_elf.py
   ```
   生成された `dtvstream` / `micstream` を `/data/local/tmp/` へ配置します（`lan_watch.sh` / `is01_muse_server.py` が未配置時に自動 push します）。

4. **Android 1.6 用ラッパー APK のビルド＆導入**
   `android-app/src/jp/local/is01muse/MainActivity.java` の `DEFAULT_URL` / `serverBaseUrl` / `host`（サンプル値 `192.168.1.100`）をご自身の Mac の LAN IP に書き換えてからビルドします。
   ```bash
   export SDK_ROOT=/path/to/.android-sdk
   bash android-app/build_apk.sh
   adb install -r android-app/IS01EchoMuse.apk
   ```

5. **（任意）AirPlay キャスト用 `UxPlay` のビルド**
   iPhone / iPad の画面ミラーリングと YouTube HLS キャストを使う場合のみ、`gstreamer` を導入したうえで `UxPlay` に本リポジトリのパッチを適用してビルドします。
   ```bash
   brew install gstreamer pkgconf
   mkdir -p .tools
   git clone https://github.com/FDH2/UxPlay .tools/UxPlay
   git -C .tools/UxPlay apply ../../patches/uxplay-is01-hls.patch
   cmake -S .tools/UxPlay -B .tools/UxPlay/build && cmake --build .tools/UxPlay/build -j4
   ```

6. **（任意）Apple CarPlay レシーバーのビルド**
   ドングル・追加 Android 端末なしで Apple CarPlay を動かす場合のみ、以下をビルドします。
   > **重要**: 実験用 MFi 証明データ等の機密ファイル（`carplay/.vendor/offline-mfi/`）および外部の [DiPlay](https://shihabal3amri.github.io/DiPlay/) 本家ソースは、本リポジトリには同梱していません。各自でご用意ください。

   ```bash
   brew install libimobiledevice pkgconf openjdk@17 ffmpeg

   # macOS USB モード切替 & CarKit ブリッジ
   clang -Wall -O2 carplay/usb_carplay_mode.c -framework CoreFoundation -framework IOKit -o carplay/usb_carplay_mode
   clang -Wall -O2 carplay/carkit_bridge.c $(pkg-config --cflags --libs libimobiledevice-1.0) -lpthread -o carplay/carkit_bridge

   # DiPlay v0.2.23 のソースを carplay/.vendor/diplay-src/DiPlay-0.2.23/ に配置したうえでビルド
   cd carplay/xcertplay-mac
   JAVA_HOME=/opt/homebrew/opt/openjdk@17 ./gradlew test installDist --no-daemon
   ```
   証明データの配置先は既定で `carplay/.vendor/offline-mfi/`（環境変数 `CARPLAY_MFI_DIR` で変更可能）です。macOS の画面共有接続中はホスト物理スピーカーが強制ミュートされるため、既定の音声出力先は `音: IS01` にしています。

7. **ダッシュボードサーバー起動**
   ```bash
   python3 is01_muse_server.py --port 8098
   # または
   ./start_is01_muse.sh --port 8098
   ```
   アバター画像は `assets/avatar_{idle,working,speaking}.jpg` を自由に差し替えできます。

---

## AI コーディングエージェントで再現するプロンプト例

このリポジトリを clone したうえで、お使いの AI エージェント（Claude Code / Codex / Antigravity など）に以下のように依頼するとスムーズに環境構築できます。

```text
このリポジトリ（is01-smart-monitor）の README とソースコードを読んで、私の環境に合わせてセットアップしてください。

- USB 接続されている私の IS01 の adb シリアルと Mac の LAN IP を自動検出して使ってください
- 天気の地域は「〇〇（緯度・経度）」に設定してください
- まずは必要なツール（adb, swiftc, python3/aiohttp, JDK17, Android SDK）の有無を確認し、足りないものがあれば案内してください
- `MainActivity.java` の IP を私の Mac の LAN IP に書き換えて、Android 1.6（DEX v035 / v1 署名）で APK をビルド・インストールしてください
- まずはワンセグなし（[1] ダッシュボード / [3] Mac状況 / [4] 拡張モニター）から起動確認してください
- 個人環境で変更した鍵・シリアル・IP はコミットしないでください
```

---

## Android 1.6（API Level 4）で気をつけること

- **DEX バージョン**: `d8 --min-api 1` で `dex\n035\0`（`6465780a30333500`）を確認する。
- **APK 署名**: RSA-1024 + SHA1withRSA + `apksigner` **v1 のみ**（v2/v3/v4 無効）。
- **Java API**: `FILL_PARENT` を使用、ラムダや API 5+ メソッドは不可。
- **WebView**: JavaScript は **ES3**（`var` / `function` のみ）、CSS は **CSS2**（`flex` / `grid` / `position: fixed` 不可）。
- **右端ソフトキー非表示**: SHARP 独自 `SoftGuideManager.setFullScreenMode(true)` をリフレクションで呼び出すことで物理 `960×480` をフル活用可能。
- **LaunchAgent 運用時の macOS TCC**: フルディスクアクセス・画面収録の許可は、子バイナリだけでなく親プロセス（`python3` 等）側にも必要になることがあります。

---

## 免責事項・ライセンス

- 本リポジトリは非公式の実験・個人開発コードです。実機での利用・ビルド・設定変更は自己責任で行ってください。
- テレビ番組の映像・音声および各種外部サービスの利用は、それぞれの利用規約・著作権法を守ってご利用ください。
- ライセンス: [MIT License](LICENSE)
