// ScreenCaptureKit helper for IS01 Echo-Muse extended display monitor.
// Modes:
//   --list
//   --display-uuid <UUID> [--width <W>] [--fps <FPS>] [--quality <Q>]
// Emits length-prefixed JPEG frames (4-byte big-endian uint32 length + JPEG bytes) to stdout.
import AppKit
import CoreGraphics
import CoreMedia
import CoreVideo
import Darwin
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

enum CapError: Error {
    case invalidArgs
    case missingDisplay
    case denied
    case captureFailed
}

func opt(_ name: String) -> String? {
    let args = CommandLine.arguments
    guard let idx = args.firstIndex(of: name), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

func displayUUID(_ id: CGDirectDisplayID) -> String {
    guard let cf = CGDisplayCreateUUIDFromDisplayID(id)?.takeRetainedValue() else { return "" }
    return CFUUIDCreateString(nil, cf) as String
}

func displayName(_ id: CGDirectDisplayID) -> String {
    for screen in NSScreen.screens {
        if let num = screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber {
            if num.uint32Value == id {
                return screen.localizedName
            }
        }
    }
    return "Display \(id)"
}

func isDeniedError(_ err: Error) -> Bool {
    let ns = err as NSError
    if ns.domain == SCStreamErrorDomain && ns.code == SCStreamError.userDeclined.rawValue {
        return true
    }
    let msg = ns.localizedDescription.lowercased()
    return msg.contains("declined") || msg.contains("permission") || msg.contains("not authorized") || msg.contains("tcc")
}

func writeAllFD(_ fd: Int32, _ data: Data) -> Bool {
    var sent = 0
    let total = data.count
    var ok = true
    data.withUnsafeBytes { raw in
        guard let base = raw.baseAddress else { ok = false; return }
        while sent < total {
            let r = Darwin.write(fd, base.advanced(by: sent), total - sent)
            if r > 0 {
                sent += r
            } else if r < 0 && errno == EINTR {
                continue
            } else {
                ok = false
                break
            }
        }
    }
    return ok
}

let writeLock = NSLock()

func emitJPEG(_ image: CGImage, quality: CGFloat) -> Bool {
    var ok = false
    autoreleasepool {
        let out = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil) else {
            return
        }
        let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: quality]
        CGImageDestinationAddImage(dest, image, opts as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return }
        let jpg = out as Data
        var beLen = UInt32(jpg.count).bigEndian
        let hdr = withUnsafeBytes(of: &beLen) { Data($0) }
        writeLock.lock()
        ok = writeAllFD(STDOUT_FILENO, hdr) && writeAllFD(STDOUT_FILENO, jpg)
        writeLock.unlock()
    }
    return ok
}

func cgImageFromSampleBuffer(_ sb: CMSampleBuffer) -> CGImage? {
    guard let pb = CMSampleBufferGetImageBuffer(sb) else { return nil }
    CVPixelBufferLockBaseAddress(pb, .readOnly)
    defer { CVPixelBufferUnlockBaseAddress(pb, .readOnly) }
    guard let base = CVPixelBufferGetBaseAddress(pb) else { return nil }
    let w = CVPixelBufferGetWidth(pb)
    let h = CVPixelBufferGetHeight(pb)
    let bpr = CVPixelBufferGetBytesPerRow(pb)
    let size = bpr * h
    let data = Data(bytes: base, count: size)
    guard let provider = CGDataProvider(data: data as CFData) else { return nil }
    let cs = CGColorSpaceCreateDeviceRGB()
    let info = CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)
    return CGImage(
        width: w,
        height: h,
        bitsPerComponent: 8,
        bitsPerPixel: 32,
        bytesPerRow: bpr,
        space: cs,
        bitmapInfo: info,
        provider: provider,
        decode: nil,
        shouldInterpolate: false,
        intent: .defaultIntent
    )
}

final class StreamOutputHandler: NSObject, SCStreamOutput, SCStreamDelegate {
    let quality: CGFloat
    var lastEmit: CFAbsoluteTime = 0
    let minInterval: CFAbsoluteTime
    var onStop: () -> Void

    init(quality: CGFloat, fps: Int, onStop: @escaping () -> Void) {
        self.quality = quality
        self.minInterval = 1.0 / Double(max(1, fps))
        self.onStop = onStop
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen else { return }
        guard let attachments = CMSampleBufferGetSampleAttachmentsArray(sb, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
              let statusRaw = attachments.first?[.status] as? Int,
              let status = SCFrameStatus(rawValue: statusRaw),
              status == .complete else {
            return
        }
        let now = CFAbsoluteTimeGetCurrent()
        if lastEmit > 0 && (now - lastEmit) < (minInterval * 0.85) {
            return
        }
        guard let img = cgImageFromSampleBuffer(sb) else { return }
        lastEmit = now
        if !emitJPEG(img, quality: quality) {
            onStop()
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        FileHandle.standardError.write(Data("STREAM_STOPPED \(error.localizedDescription)\n".utf8))
        onStop()
    }
}

@main
struct IS01ScreenCapture {
    static func main() async {
        signal(SIGPIPE, SIG_IGN)
        let args = CommandLine.arguments

        if args.contains("--list") {
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
                var items: [[String: Any]] = []
                for d in content.displays {
                    let id = d.displayID
                    let isMain = CGDisplayIsMain(id) != 0
                    let item: [String: Any] = [
                        "uuid": displayUUID(id),
                        "displayID": Int(id),
                        "width": d.width,
                        "height": d.height,
                        "main": isMain,
                        "name": displayName(id),
                    ]
                    items.append(item)
                }
                let jsonData = try JSONSerialization.data(withJSONObject: items, options: [])
                FileHandle.standardOutput.write(jsonData)
                FileHandle.standardOutput.write(Data("\n".utf8))
                exit(0)
            } catch {
                if isDeniedError(error) {
                    FileHandle.standardError.write(Data("SCREEN_RECORDING_DENIED\n".utf8))
                    exit(2)
                }
                FileHandle.standardError.write(Data("LIST_FAILED \(error.localizedDescription)\n".utf8))
                exit(1)
            }
        }

        guard let requested = opt("--display-uuid"), UUID(uuidString: requested) != nil else {
            FileHandle.standardError.write(Data("INVALID_ARGS\n".utf8))
            exit(1)
        }
        let targetW = Int(opt("--width") ?? "960") ?? 960
        let fps = max(1, min(30, Int(opt("--fps") ?? "8") ?? 8))
        let quality = CGFloat(max(0.2, min(0.95, Double(opt("--quality") ?? "0.72") ?? 0.72)))

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let display = content.displays.first(where: {
                displayUUID($0.displayID).caseInsensitiveCompare(requested) == .orderedSame
            }) else {
                FileHandle.standardError.write(Data("DISPLAY_NOT_FOUND\n".utf8))
                exit(3)
            }

            let outW = max(64, (targetW / 2) * 2)
            let rawH = Int((Double(outW) * Double(display.height) / Double(max(1, display.width))).rounded())
            let outH = max(64, (rawH / 2) * 2)

            let filter = SCContentFilter(display: display, excludingWindows: [])
            let cfg = SCStreamConfiguration()
            cfg.width = outW
            cfg.height = outH
            cfg.showsCursor = true
            cfg.capturesAudio = false
            cfg.pixelFormat = kCVPixelFormatType_32BGRA
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
            cfg.queueDepth = 2

            // Emit initial screenshot immediately so static extended displays render right away.
            if let initial = try? await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg) {
                if !emitJPEG(initial, quality: quality) {
                    exit(0)
                }
            }
            if args.contains("--once") {
                exit(0)
            }

            let handler = StreamOutputHandler(quality: quality, fps: fps, onStop: {})
            let stream = SCStream(filter: filter, configuration: cfg, delegate: handler)
            let q = DispatchQueue(label: "is01.screen.capture", qos: .userInitiated)
            try stream.addStreamOutput(handler, type: .screen, sampleHandlerQueue: q)
            try await stream.startCapture()

            // Keep alive until SIGPIPE/EOF/error/SIGTERM
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                let stopLock = NSLock()
                var resumed = false
                let resumeOnce: () -> Void = {
                    stopLock.lock()
                    if !resumed {
                        resumed = true
                        cont.resume()
                    }
                    stopLock.unlock()
                }
                handler.onStop = resumeOnce
            }
            try? await stream.stopCapture()
            exit(0)
        } catch {
            if isDeniedError(error) {
                FileHandle.standardError.write(Data("SCREEN_RECORDING_DENIED\n".utf8))
                exit(2)
            }
            FileHandle.standardError.write(Data("CAPTURE_FAILED \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }
}
