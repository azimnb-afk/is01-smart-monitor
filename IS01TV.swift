import Cocoa
import CoreImage
import Darwin
import Foundation
import ImageIO
import Metal
import MetalFX
import MetalPerformanceShaders
import MetalPerformanceShadersGraph
import QuartzCore
import UniformTypeIdentifiers

// Darwin FIONREAD ioctl constant on macOS (_IOR('f', 127, int))
private let kFIONREAD: UInt = 0x4004667f

enum QualityMode: String, CaseIterable {
    case fast = "fast"
    case metalfx = "metalfx"
    case ai = "ai"
    case raw = "raw"

    var label: String {
        switch self {
        case .fast:    return "軽量（超低遅延）"
        case .metalfx: return "標準高画質（MetalFX）"
        case .ai:      return "AI超解像（Real-ESRGAN 4× 720p）"
        case .raw:     return "補正なし（原画）"
        }
    }

    var shortLabel: String {
        switch self {
        case .fast:    return "軽量"
        case .metalfx: return "MetalFX"
        case .ai:      return "AI 720p"
        case .raw:     return "原画"
        }
    }

    var titleBadge: String {
        switch self {
        case .fast:    return " [軽量]"
        case .metalfx: return ""
        case .ai:      return " [AI 720p]"
        case .raw:     return " [原画]"
        }
    }

    static func parse(_ s: String) -> QualityMode? {
        switch s.lowercased() {
        case "fast", "low", "lite": return .fast
        case "metalfx", "fx", "std", "standard": return .metalfx
        case "ai", "sr", "esrgan", "realesrgan": return .ai
        case "raw", "none", "off": return .raw
        default: return nil
        }
    }
}

struct Config {
    var port: Int = 15555
    var ctrlPort: Int = 0
    var audioPort: Int = 0
    var initChannel: Int = 27
    var inWidth: Int = 320
    var inHeight: Int = 180
    var renderWidth: Int = 960
    var renderHeight: Int = 540
    var initScalePercent: Double = 50.0
    var initWidth: Int? = nil
    var initHeight: Int? = nil
    var fullMode: Bool = false
    var quality: QualityMode = .metalfx
    var aiModelPath: String = ""
    var lanEnabled: Bool = false
    var lanPort: Int = 8088
    var headless: Bool = false
    var serial: String = ProcessInfo.processInfo.environment["IS01_SERIAL"] ?? ""
    var title: String = "IS01 ワンセグTV"
}

func parseSize(_ s: String) -> (Int, Int)? {
    let parts = s.lowercased().split(separator: "x")
    guard parts.count == 2,
          let w = Int(parts[0]),
          let h = Int(parts[1]),
          w >= 16, h >= 16 else {
        return nil
    }
    return (w, h)
}

func defaultAIModelPath() -> String {
    let exeURL = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    return exeURL.deletingLastPathComponent()
        .appendingPathComponent("models")
        .appendingPathComponent("realesr_general_x4v3.fp16.bin")
        .path
}

func parseArgs() -> Config {
    var cfg = Config()
    cfg.aiModelPath = defaultAIModelPath()
    let args = CommandLine.arguments
    var i = 1
    while i < args.count {
        let a = args[i]
        switch a {
        case "--port":
            if i + 1 < args.count, let v = Int(args[i + 1]) { cfg.port = v; i += 1 }
        case "--ctrl-port":
            if i + 1 < args.count, let v = Int(args[i + 1]) { cfg.ctrlPort = v; i += 1 }
        case "--audio-port":
            if i + 1 < args.count, let v = Int(args[i + 1]) { cfg.audioPort = v; i += 1 }
        case "--ch":
            if i + 1 < args.count, let v = Int(args[i + 1]), v >= 13, v <= 62 { cfg.initChannel = v; i += 1 }
        case "--in-size":
            if i + 1 < args.count, let sz = parseSize(args[i + 1]) {
                cfg.inWidth = sz.0; cfg.inHeight = sz.1; i += 1
            }
        case "--render-size":
            if i + 1 < args.count, let sz = parseSize(args[i + 1]) {
                cfg.renderWidth = sz.0; cfg.renderHeight = sz.1; i += 1
            }
        case "--init-size":
            if i + 1 < args.count, let sz = parseSize(args[i + 1]) {
                cfg.initWidth = sz.0; cfg.initHeight = sz.1; i += 1
            }
        case "--scale":
            if i + 1 < args.count, let v = Double(args[i + 1].replacingOccurrences(of: "%", with: "")), v > 0 {
                cfg.initScalePercent = v <= 2.0 ? v * 100.0 : v
                i += 1
            }
        case "--full":
            cfg.fullMode = true
        case "--quality":
            if i + 1 < args.count, let q = QualityMode.parse(args[i + 1]) { cfg.quality = q; i += 1 }
        case "--fast":
            cfg.quality = .fast
        case "--ai":
            cfg.quality = .ai
        case "--raw":
            cfg.quality = .raw
        case "--ai-model":
            if i + 1 < args.count { cfg.aiModelPath = args[i + 1]; i += 1 }
        case "--lan":
            cfg.lanEnabled = true
        case "--lan-port":
            if i + 1 < args.count, let v = Int(args[i + 1]), v > 0, v < 65536 { cfg.lanPort = v; i += 1 }
        case "--headless":
            cfg.headless = true
            cfg.lanEnabled = true
        case "--serial":
            if i + 1 < args.count { cfg.serial = args[i + 1]; i += 1 }
        case "--title":
            if i + 1 < args.count { cfg.title = args[i + 1]; i += 1 }
        default:
            break
        }
        i += 1
    }
    return cfg
}

func findExecutable(_ candidates: [String]) -> String {
    let fm = FileManager.default
    for c in candidates {
        if fm.isExecutableFile(atPath: c) {
            return c
        }
    }
    return candidates.last!
}

func detectLANAddresses() -> (primary: String, others: [String]) {
    var ifaddrPtr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddrPtr) == 0, let first = ifaddrPtr else {
        return ("127.0.0.1", [])
    }
    defer { freeifaddrs(ifaddrPtr) }

    var lanList: [(iface: String, ip: String)] = []
    var otherList: [String] = []

    var ptr: UnsafeMutablePointer<ifaddrs>? = first
    while let cur = ptr {
        let iface = String(cString: cur.pointee.ifa_name)
        let flags = Int32(cur.pointee.ifa_flags)
        let isUp = (flags & IFF_UP) != 0
        let isLoopback = (flags & IFF_LOOPBACK) != 0
        if isUp && !isLoopback, let sa = cur.pointee.ifa_addr, sa.pointee.sa_family == UInt8(AF_INET) {
            var hostBuf = [CChar](repeating: 0, count: Int(NI_MAXHOST))
            if getnameinfo(sa, socklen_t(sa.pointee.sa_len), &hostBuf, socklen_t(hostBuf.count), nil, 0, NI_NUMERICHOST) == 0 {
                let ip = String(cString: hostBuf)
                if ip.hasPrefix("192.168.") || ip.hasPrefix("10.") || ip.hasPrefix("172.") {
                    lanList.append((iface, ip))
                } else if ip != "127.0.0.1" && !ip.hasPrefix("169.254.") {
                    otherList.append(ip)
                }
            }
        }
        ptr = cur.pointee.ifa_next
    }

    // Prefer en0 / en1 private LAN IP
    let preferred = lanList.first(where: { $0.iface == "en0" })
        ?? lanList.first(where: { $0.iface == "en1" })
        ?? lanList.first
    if let p = preferred {
        let rest = lanList.map(\.ip).filter { $0 != p.ip } + otherList
        return (p.ip, rest)
    }
    if let o = otherList.first {
        return (o, Array(otherList.dropFirst()))
    }
    return ("127.0.0.1", [])
}

func jsonEscape(_ s: String) -> String {
    var out = ""
    for ch in s {
        switch ch {
        case "\\": out += "\\\\"
        case "\"": out += "\\\""
        case "\n": out += "\\n"
        case "\r": out += "\\r"
        default: out.append(ch)
        }
    }
    return out
}

// MARK: - Embedded Metal Shaders

private let kMetalShaderSource = """
#include <metal_stdlib>
using namespace metal;

struct YUVParams {
    uint  inW;
    uint  inH;
    uint  deblock;
    uint  enhance;
};

struct CASParams {
    uint  width;
    uint  height;
    float sharpness;
    float pad;
};

struct BlitUniforms {
    float2 scale;
    float2 pad;
};

static inline float sampleY(texture2d<float, access::read> yTex, int x, int y, int w, int h) {
    int cx = clamp(x, 0, w - 1);
    int cy = clamp(y, 0, h - 1);
    return yTex.read(uint2(cx, cy)).r;
}

static inline float3 yuvToRgbBT601(float yVal, float uVal, float vVal) {
    float y = (yVal - (16.0 / 255.0)) * 1.16438356;
    float u = uVal - 0.5;
    float v = vVal - 0.5;
    float r = y + 1.59602679 * v;
    float g = y - 0.39176229 * u - 0.81296765 * v;
    float b = y + 2.01723214 * u;
    return clamp(float3(r, g, b), 0.0, 1.0);
}

kernel void yuv_to_rgb_deblock(
    texture2d<float, access::read>  yTex [[texture(0)]],
    texture2d<float, access::read>  uTex [[texture(1)]],
    texture2d<float, access::read>  vTex [[texture(2)]],
    texture2d<float, access::write> outTex [[texture(3)]],
    constant YUVParams &p [[buffer(0)]],
    uint2 gid [[thread_position_in_grid]])
{
    if (gid.x >= p.inW || gid.y >= p.inH) return;
    int x = int(gid.x);
    int y = int(gid.y);
    int w = int(p.inW);
    int h = int(p.inH);

    float yVal = sampleY(yTex, x, y, w, h);

    if (p.deblock != 0u) {
        uint bx = gid.x & 7u;
        uint by = gid.y & 7u;
        if (bx == 0u || bx == 7u) {
            float yl = sampleY(yTex, x - 1, y, w, h);
            float yr = sampleY(yTex, x + 1, y, w, h);
            float avg = (yl + yr) * 0.5;
            float diff = fabs(yr - yl);
            if (diff < 0.085 && fabs(yVal - avg) < 0.075) {
                yVal = mix(yVal, (yVal * 2.0 + yl + yr) * 0.25, 0.75);
            }
        }
        if (by == 0u || by == 7u) {
            float yt = sampleY(yTex, x, y - 1, w, h);
            float yb = sampleY(yTex, x, y + 1, w, h);
            float avg = (yt + yb) * 0.5;
            float diff = fabs(yb - yt);
            if (diff < 0.085 && fabs(yVal - avg) < 0.075) {
                yVal = mix(yVal, (yVal * 2.0 + yt + yb) * 0.25, 0.75);
            }
        }
    }

    uint2 uv = uint2(gid.x >> 1, gid.y >> 1);
    float uVal = uTex.read(uv).r;
    float vVal = vTex.read(uv).r;

    float3 rgb = yuvToRgbBT601(yVal, uVal, vVal);
    if (p.enhance != 0u) {
        rgb = (rgb - 0.5) * 1.04 + 0.5;
        float luma = dot(rgb, float3(0.299, 0.587, 0.114));
        rgb = mix(float3(luma), rgb, 1.08);
        rgb = clamp(rgb, 0.0, 1.0);
    }
    outTex.write(float4(rgb, 1.0), gid);
}

kernel void yuv_to_nhwc_fp16(
    texture2d<float, access::read> yTex [[texture(0)]],
    texture2d<float, access::read> uTex [[texture(1)]],
    texture2d<float, access::read> vTex [[texture(2)]],
    device half *outBuf [[buffer(0)]],
    constant YUVParams &p [[buffer(1)]],
    uint2 gid [[thread_position_in_grid]])
{
    if (gid.x >= p.inW || gid.y >= p.inH) return;
    float yVal = yTex.read(gid).r;
    uint2 uv = uint2(gid.x >> 1, gid.y >> 1);
    float uVal = uTex.read(uv).r;
    float vVal = vTex.read(uv).r;
    float3 rgb = yuvToRgbBT601(yVal, uVal, vVal);
    uint idx = (gid.y * p.inW + gid.x) * 3u;
    outBuf[idx + 0u] = half(rgb.r);
    outBuf[idx + 1u] = half(rgb.g);
    outBuf[idx + 2u] = half(rgb.b);
}

kernel void nhwc_fp16_to_tex(
    device const half *inBuf [[buffer(0)]],
    texture2d<float, access::write> outTex [[texture(0)]],
    constant uint2 &dims [[buffer(1)]],
    uint2 gid [[thread_position_in_grid]])
{
    if (gid.x >= dims.x || gid.y >= dims.y) return;
    uint idx = (gid.y * dims.x + gid.x) * 3u;
    float r = clamp(float(inBuf[idx + 0u]), 0.0, 1.0);
    float g = clamp(float(inBuf[idx + 1u]), 0.0, 1.0);
    float b = clamp(float(inBuf[idx + 2u]), 0.0, 1.0);
    outTex.write(float4(r, g, b, 1.0), gid);
}

kernel void cas_sharpen(
    texture2d<float, access::read>  inTex [[texture(0)]],
    texture2d<float, access::write> outTex [[texture(1)]],
    constant CASParams &p [[buffer(0)]],
    uint2 gid [[thread_position_in_grid]])
{
    if (gid.x >= p.width || gid.y >= p.height) return;
    int x = int(gid.x);
    int y = int(gid.y);
    int w = int(p.width) - 1;
    int h = int(p.height) - 1;

    float3 a = inTex.read(uint2(max(x - 1, 0), max(y - 1, 0))).rgb;
    float3 b = inTex.read(uint2(x,             max(y - 1, 0))).rgb;
    float3 c = inTex.read(uint2(min(x + 1, w), max(y - 1, 0))).rgb;
    float3 d = inTex.read(uint2(max(x - 1, 0), y            )).rgb;
    float3 e = inTex.read(uint2(x,             y            )).rgb;
    float3 f = inTex.read(uint2(min(x + 1, w), y            )).rgb;
    float3 g = inTex.read(uint2(max(x - 1, 0), min(y + 1, h))).rgb;
    float3 hCol = inTex.read(uint2(x,          min(y + 1, h))).rgb;
    float3 i = inTex.read(uint2(min(x + 1, w), min(y + 1, h))).rgb;

    float3 mnRGB = min(min(min(d, e), min(f, b)), hCol);
    float3 mnRGB2 = min(mnRGB, min(min(a, c), min(g, i)));
    mnRGB += mnRGB2;

    float3 mxRGB = max(max(max(d, e), max(f, b)), hCol);
    float3 mxRGB2 = max(mxRGB, max(max(a, c), max(g, i)));
    mxRGB += mxRGB2;

    float3 rcpMRGB = 1.0 / max(mxRGB, float3(1e-5));
    float3 ampRGB = sqrt(clamp(min(mnRGB, 2.0 - mxRGB) * rcpMRGB, 0.0, 1.0));

    float peak = -1.0 / mix(8.0, 5.0, clamp(p.sharpness, 0.0, 1.0));
    float3 wRGB = ampRGB * peak;
    float3 rcpWeightRGB = 1.0 / (1.0 + 4.0 * wRGB);

    float3 outRGB = clamp(((b + d + f + hCol) * wRGB + e) * rcpWeightRGB, 0.0, 1.0);
    outTex.write(float4(outRGB, 1.0), gid);
}

struct VOut {
    float4 pos [[position]];
    float2 uv;
};

vertex VOut blit_vertex(uint vid [[vertex_id]], constant BlitUniforms &u [[buffer(0)]]) {
    const float2 corners[4] = {
        float2(-1.0, -1.0),
        float2( 1.0, -1.0),
        float2(-1.0,  1.0),
        float2( 1.0,  1.0)
    };
    const float2 uvs[4] = {
        float2(0.0, 1.0),
        float2(1.0, 1.0),
        float2(0.0, 0.0),
        float2(1.0, 0.0)
    };
    VOut o;
    o.pos = float4(corners[vid] * u.scale, 0.0, 1.0);
    o.uv = uvs[vid];
    return o;
}

fragment float4 blit_fragment(VOut in [[stage_in]], texture2d<float> tex [[texture(0)]]) {
    constexpr sampler s(mag_filter::linear, min_filter::linear, address::clamp_to_edge);
    return tex.sample(s, in.uv);
}
"""

// MARK: - MPSGraph Real-ESRGAN 4x Engine

final class RealESRGANEngine {
    let device: MTLDevice
    let inW: Int
    let inH: Int
    let outW: Int
    let outH: Int
    let inBuf: MTLBuffer
    let outBuf: MTLBuffer
    private let inData: MPSGraphTensorData
    private let outData: MPSGraphTensorData
    private let executable: MPSGraphExecutable
    private let execDesc: MPSGraphExecutableExecutionDescriptor

    init(device: MTLDevice, modelPath: String, inW: Int, inH: Int) throws {
        self.device = device
        self.inW = inW
        self.inH = inH
        self.outW = inW * 4
        self.outH = inH * 4

        let modelData = try Data(contentsOf: URL(fileURLWithPath: modelPath))
        guard modelData.count > 16 else {
            throw NSError(domain: "IS01TV", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid SR model size"])
        }
        let magic = String(decoding: modelData[0..<4], as: UTF8.self)
        guard magic == "SRVG" else {
            throw NSError(domain: "IS01TV", code: 2, userInfo: [NSLocalizedDescriptionKey: "Bad SR model magic: \(magic)"])
        }

        var offset = 4
        func readU32() -> UInt32 {
            let v = modelData.withUnsafeBytes { $0.load(fromByteOffset: offset, as: UInt32.self) }
            offset += 4
            return v
        }
        let ver = readU32()
        let numConvs = Int(readU32())
        let numFeats = Int(readU32())
        guard ver == 1, numConvs >= 2, numFeats >= 16 else {
            throw NSError(domain: "IS01TV", code: 3, userInfo: [NSLocalizedDescriptionKey: "Unsupported SR header"])
        }

        let graph = MPSGraph()
        let inputPH = graph.placeholder(
            shape: [1, NSNumber(value: inH), NSNumber(value: inW), 3],
            dataType: .float16,
            name: "input"
        )
        let convDesc = MPSGraphConvolution2DOpDescriptor(
            strideInX: 1, strideInY: 1,
            dilationRateInX: 1, dilationRateInY: 1,
            groups: 1,
            paddingStyle: .TF_SAME,
            dataLayout: .NHWC,
            weightsLayout: .HWIO
        )!
        let zeroConst = graph.constant(0.0, dataType: .float16)
        let oneConst = graph.constant(1.0, dataType: .float16)

        func takeData(_ elems: Int) throws -> Data {
            let bytes = elems * 2
            guard offset + bytes <= modelData.count else {
                throw NSError(domain: "IS01TV", code: 4, userInfo: [NSLocalizedDescriptionKey: "Truncated SR model"])
            }
            let sub = modelData.subdata(in: offset..<(offset + bytes))
            offset += bytes
            return sub
        }

        var x = inputPH
        for i in 0..<numConvs {
            let cin = (i == 0) ? 3 : numFeats
            let cout = (i == numConvs - 1) ? 48 : numFeats
            let wData = try takeData(3 * 3 * cin * cout)
            let wT = graph.constant(wData, shape: [3, 3, NSNumber(value: cin), NSNumber(value: cout)], dataType: .float16)
            let bData = try takeData(cout)
            let bT = graph.constant(bData, shape: [1, 1, 1, NSNumber(value: cout)], dataType: .float16)

            x = graph.convolution2D(x, weights: wT, descriptor: convDesc, name: "c\(i)")
            x = graph.addition(x, bT, name: "b\(i)")
            if i < numConvs - 1 {
                let sData = try takeData(numFeats)
                let sT = graph.constant(sData, shape: [1, 1, 1, NSNumber(value: numFeats)], dataType: .float16)
                let pos = graph.maximum(x, zeroConst, name: "p\(i)")
                let neg = graph.minimum(x, zeroConst, name: "n\(i)")
                x = graph.addition(pos, graph.multiplication(neg, sT, name: "ns\(i)"), name: "r\(i)")
            }
        }

        var d2s = graph.reshape(x, shape: [1, NSNumber(value: inH), NSNumber(value: inW), 3, 4, 4], name: "d0")
        d2s = graph.transpose(d2s, permutation: [0, 1, 4, 2, 5, 3], name: "d1")
        d2s = graph.reshape(d2s, shape: [1, NSNumber(value: outH), NSNumber(value: outW), 3], name: "d2")

        var up = graph.reshape(inputPH, shape: [1, NSNumber(value: inH), 1, NSNumber(value: inW), 1, 3], name: "u0")
        up = graph.broadcast(up, shape: [1, NSNumber(value: inH), 4, NSNumber(value: inW), 4, 3], name: "u1")
        up = graph.reshape(up, shape: [1, NSNumber(value: outH), NSNumber(value: outW), 3], name: "u2")

        let outTensor = graph.clamp(graph.addition(d2s, up, name: "add"), min: zeroConst, max: oneConst, name: "out")

        let inBytes = inH * inW * 3 * 2
        let outBytes = outH * outW * 3 * 2
        guard let ib = device.makeBuffer(length: inBytes, options: .storageModePrivate),
              let ob = device.makeBuffer(length: outBytes, options: .storageModePrivate) else {
            throw NSError(domain: "IS01TV", code: 5, userInfo: [NSLocalizedDescriptionKey: "MTLBuffer alloc failed"])
        }
        self.inBuf = ib
        self.outBuf = ob
        self.inData = MPSGraphTensorData(ib, shape: [1, NSNumber(value: inH), NSNumber(value: inW), 3], dataType: .float16)
        self.outData = MPSGraphTensorData(ob, shape: [1, NSNumber(value: outH), NSNumber(value: outW), 3], dataType: .float16)
        self.execDesc = MPSGraphExecutableExecutionDescriptor()

        let feeds: [MPSGraphTensor: MPSGraphShapedType] = [
            inputPH: MPSGraphShapedType(shape: [1, NSNumber(value: inH), NSNumber(value: inW), 3], dataType: .float16)
        ]
        let t0 = CFAbsoluteTimeGetCurrent()
        self.executable = graph.compile(
            with: MPSGraphDevice(mtlDevice: device),
            feeds: feeds,
            targetTensors: [outTensor],
            targetOperations: nil,
            compilationDescriptor: nil
        )
        let ms = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
        fputs(String(format: "[IS01TV] MPSGraph Real-ESRGAN ready (%dx%d -> %dx%d, compiled %.1f ms)\n", inW, inH, outW, outH, ms), stderr)
        fflush(stderr)
    }

    func encode(to cb: MPSCommandBuffer) {
        executable.encode(to: cb, inputs: [inData], results: [outData], executionDescriptor: execDesc)
    }
}

// MARK: - Metal Renderer (supports GUI + headless + optional LAN readback)

final class MetalRenderer {
    let device: MTLDevice
    let queue: MTLCommandQueue
    let inW: Int
    let inH: Int
    let renderW: Int
    let renderH: Int
    let aiModelPath: String

    private let yuvPipeline: MTLComputePipelineState
    private let yuvToFp16Pipeline: MTLComputePipelineState
    private let fp16ToTexPipeline: MTLComputePipelineState
    private let casPipeline: MTLComputePipelineState
    private let blitPipeline: MTLRenderPipelineState

    private let yTex: MTLTexture
    private let uTex: MTLTexture
    private let vTex: MTLTexture
    private let rgbInTex: MTLTexture
    private let fxOutTex: MTLTexture
    private let casOutTex: MTLTexture
    private var aiTex: MTLTexture?
    private var lanReadbackTex: MTLTexture?

    private var spatialScaler: MTLFXSpatialScaler?
    private var srEngine: RealESRGANEngine?
    private var srInitFailed: Bool = false

    private struct YUVParams {
        var inW: UInt32
        var inH: UInt32
        var deblock: UInt32
        var enhance: UInt32
    }

    private struct CASParams {
        var width: UInt32
        var height: UInt32
        var sharpness: Float
        var pad: Float
    }

    private struct BlitUniforms {
        var scaleX: Float
        var scaleY: Float
        var pad0: Float
        var pad1: Float
    }

    init(inW: Int, inH: Int, renderW: Int, renderH: Int, aiModelPath: String) {
        guard let dev = MTLCreateSystemDefaultDevice(),
              let q = dev.makeCommandQueue() else {
            fatalError("Metal unavailable")
        }
        self.device = dev
        self.queue = q
        self.inW = inW
        self.inH = inH
        self.renderW = renderW
        self.renderH = renderH
        self.aiModelPath = aiModelPath

        let lib: MTLLibrary
        do {
            lib = try dev.makeLibrary(source: kMetalShaderSource, options: nil)
        } catch {
            fatalError("Metal shader compile failed: \(error)")
        }
        do {
            yuvPipeline = try dev.makeComputePipelineState(function: lib.makeFunction(name: "yuv_to_rgb_deblock")!)
            yuvToFp16Pipeline = try dev.makeComputePipelineState(function: lib.makeFunction(name: "yuv_to_nhwc_fp16")!)
            fp16ToTexPipeline = try dev.makeComputePipelineState(function: lib.makeFunction(name: "nhwc_fp16_to_tex")!)
            casPipeline = try dev.makeComputePipelineState(function: lib.makeFunction(name: "cas_sharpen")!)

            let rpDesc = MTLRenderPipelineDescriptor()
            rpDesc.vertexFunction = lib.makeFunction(name: "blit_vertex")
            rpDesc.fragmentFunction = lib.makeFunction(name: "blit_fragment")
            rpDesc.colorAttachments[0].pixelFormat = .bgra8Unorm
            blitPipeline = try dev.makeRenderPipelineState(descriptor: rpDesc)
        } catch {
            fatalError("Metal pipeline creation failed: \(error)")
        }

        func makeTex(_ fmt: MTLPixelFormat, _ w: Int, _ h: Int, _ usage: MTLTextureUsage) -> MTLTexture {
            let td = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: fmt, width: w, height: h, mipmapped: false)
            td.usage = usage
            td.storageMode = (fmt == .r8Unorm) ? .shared : .private
            return dev.makeTexture(descriptor: td)!
        }

        yTex = makeTex(.r8Unorm, inW, inH, .shaderRead)
        uTex = makeTex(.r8Unorm, inW / 2, inH / 2, .shaderRead)
        vTex = makeTex(.r8Unorm, inW / 2, inH / 2, .shaderRead)
        rgbInTex = makeTex(.bgra8Unorm, inW, inH, [.shaderRead, .shaderWrite])
        fxOutTex = makeTex(.bgra8Unorm, renderW, renderH, [.shaderRead, .shaderWrite, .renderTarget])
        casOutTex = makeTex(.bgra8Unorm, renderW, renderH, [.shaderRead, .shaderWrite])

        let fxDesc = MTLFXSpatialScalerDescriptor()
        fxDesc.inputWidth = inW
        fxDesc.inputHeight = inH
        fxDesc.outputWidth = renderW
        fxDesc.outputHeight = renderH
        fxDesc.colorTextureFormat = .bgra8Unorm
        fxDesc.outputTextureFormat = .bgra8Unorm
        fxDesc.colorProcessingMode = .perceptual
        spatialScaler = fxDesc.makeSpatialScaler(device: dev)
        fputs("[IS01TV] Metal device=\(dev.name), MetalFX=\(spatialScaler != nil ? "ON" : "FALLBACK")\n", stderr)
        fflush(stderr)
    }

    private func ensureAIEngine() -> RealESRGANEngine? {
        if let eng = srEngine { return eng }
        if srInitFailed { return nil }
        do {
            let eng = try RealESRGANEngine(device: device, modelPath: aiModelPath, inW: inW, inH: inH)
            let td = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .bgra8Unorm, width: eng.outW, height: eng.outH, mipmapped: false)
            td.usage = [.shaderRead, .shaderWrite]
            td.storageMode = .private
            aiTex = device.makeTexture(descriptor: td)
            srEngine = eng
            return eng
        } catch {
            srInitFailed = true
            fputs("[IS01TV] Real-ESRGAN init failed, falling back to MetalFX: \(error)\n", stderr)
            fflush(stderr)
            return nil
        }
    }

    private func ensureReadbackTex(w: Int, h: Int) -> MTLTexture {
        if let t = lanReadbackTex, t.width == w, t.height == h {
            return t
        }
        let td = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .bgra8Unorm, width: w, height: h, mipmapped: false)
        td.usage = .shaderRead
        td.storageMode = .shared
        let t = device.makeTexture(descriptor: td)!
        lanReadbackTex = t
        return t
    }

    func releaseAIEngine() {
        srEngine = nil
        aiTex = nil
    }

    private func dispatch2D(_ enc: MTLComputeCommandEncoder, _ w: Int, _ h: Int) {
        let tg = MTLSize(width: 16, height: 16, depth: 1)
        let grid = MTLSize(width: (w + 15) / 16, height: (h + 15) / 16, depth: 1)
        enc.dispatchThreadgroups(grid, threadsPerThreadgroup: tg)
    }

    func renderFrame(yuv: Data, layer: CAMetalLayer?, mode: QualityMode, needReadback: Bool) -> (gpuMs: Double, bgraData: Data?, width: Int, height: Int) {
        let t0 = CFAbsoluteTimeGetCurrent()
        let ySize = inW * inH
        let uvW = inW / 2
        let uvH = inH / 2
        let uvSize = uvW * uvH
        guard yuv.count >= ySize + uvSize * 2 else { return (0, nil, 0, 0) }

        yuv.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            yTex.replace(region: MTLRegionMake2D(0, 0, inW, inH), mipmapLevel: 0, withBytes: base, bytesPerRow: inW)
            uTex.replace(region: MTLRegionMake2D(0, 0, uvW, uvH), mipmapLevel: 0, withBytes: base.advanced(by: ySize), bytesPerRow: uvW)
            vTex.replace(region: MTLRegionMake2D(0, 0, uvW, uvH), mipmapLevel: 0, withBytes: base.advanced(by: ySize + uvSize), bytesPerRow: uvW)
        }

        let effectiveMode: QualityMode
        let activeSR: RealESRGANEngine?
        if mode == .ai {
            activeSR = ensureAIEngine()
            effectiveMode = (activeSR != nil && aiTex != nil) ? .ai : .metalfx
        } else {
            activeSR = nil
            effectiveMode = mode
        }

        let drawable = layer?.nextDrawable()
        if layer != nil && drawable == nil && !needReadback {
            return (0, nil, 0, 0)
        }

        let mpsCB = MPSCommandBuffer(from: queue)

        let displayTex: MTLTexture
        switch effectiveMode {
        case .ai:
            if let sr = activeSR, let outAiTex = aiTex {
                if let enc = mpsCB.makeComputeCommandEncoder() {
                    enc.setComputePipelineState(yuvToFp16Pipeline)
                    enc.setTexture(yTex, index: 0)
                    enc.setTexture(uTex, index: 1)
                    enc.setTexture(vTex, index: 2)
                    enc.setBuffer(sr.inBuf, offset: 0, index: 0)
                    var yp = YUVParams(inW: UInt32(inW), inH: UInt32(inH), deblock: 0, enhance: 0)
                    enc.setBytes(&yp, length: MemoryLayout<YUVParams>.size, index: 1)
                    dispatch2D(enc, inW, inH)
                    enc.endEncoding()
                }
                sr.encode(to: mpsCB)
                if let enc = mpsCB.makeComputeCommandEncoder() {
                    enc.setComputePipelineState(fp16ToTexPipeline)
                    enc.setBuffer(sr.outBuf, offset: 0, index: 0)
                    enc.setTexture(outAiTex, index: 0)
                    var dims = SIMD2<UInt32>(UInt32(sr.outW), UInt32(sr.outH))
                    enc.setBytes(&dims, length: MemoryLayout<SIMD2<UInt32>>.size, index: 1)
                    dispatch2D(enc, sr.outW, sr.outH)
                    enc.endEncoding()
                }
                displayTex = outAiTex
            } else {
                displayTex = rgbInTex
            }

        case .metalfx:
            if let enc = mpsCB.makeComputeCommandEncoder() {
                enc.setComputePipelineState(yuvPipeline)
                enc.setTexture(yTex, index: 0)
                enc.setTexture(uTex, index: 1)
                enc.setTexture(vTex, index: 2)
                enc.setTexture(rgbInTex, index: 3)
                var yp = YUVParams(inW: UInt32(inW), inH: UInt32(inH), deblock: 1, enhance: 1)
                enc.setBytes(&yp, length: MemoryLayout<YUVParams>.size, index: 0)
                dispatch2D(enc, inW, inH)
                enc.endEncoding()
            }
            let srcForCAS: MTLTexture
            if let scaler = spatialScaler {
                scaler.colorTexture = rgbInTex
                scaler.outputTexture = fxOutTex
                scaler.encode(commandBuffer: mpsCB)
                srcForCAS = fxOutTex
            } else {
                srcForCAS = rgbInTex
            }
            if let enc = mpsCB.makeComputeCommandEncoder() {
                let cw = srcForCAS.width
                let ch = srcForCAS.height
                enc.setComputePipelineState(casPipeline)
                enc.setTexture(srcForCAS, index: 0)
                enc.setTexture(casOutTex, index: 1)
                var cp = CASParams(width: UInt32(cw), height: UInt32(ch), sharpness: 0.55, pad: 0)
                enc.setBytes(&cp, length: MemoryLayout<CASParams>.size, index: 0)
                dispatch2D(enc, cw, ch)
                enc.endEncoding()
            }
            displayTex = casOutTex

        case .fast, .raw:
            if let enc = mpsCB.makeComputeCommandEncoder() {
                enc.setComputePipelineState(yuvPipeline)
                enc.setTexture(yTex, index: 0)
                enc.setTexture(uTex, index: 1)
                enc.setTexture(vTex, index: 2)
                enc.setTexture(rgbInTex, index: 3)
                let enh: UInt32 = (effectiveMode == .fast) ? 1 : 0
                var yp = YUVParams(inW: UInt32(inW), inH: UInt32(inH), deblock: 0, enhance: enh)
                enc.setBytes(&yp, length: MemoryLayout<YUVParams>.size, index: 0)
                dispatch2D(enc, inW, inH)
                enc.endEncoding()
            }
            displayTex = rgbInTex
        }

        // Optional GPU -> shared readback for LAN MJPEG stream (only when clients > 0)
        var rbTex: MTLTexture? = nil
        if needReadback {
            let t = ensureReadbackTex(w: displayTex.width, h: displayTex.height)
            if let benc = mpsCB.makeBlitCommandEncoder() {
                benc.copy(
                    from: displayTex, sourceSlice: 0, sourceLevel: 0,
                    sourceOrigin: MTLOrigin(x: 0, y: 0, z: 0),
                    sourceSize: MTLSize(width: displayTex.width, height: displayTex.height, depth: 1),
                    to: t, destinationSlice: 0, destinationLevel: 0,
                    destinationOrigin: MTLOrigin(x: 0, y: 0, z: 0)
                )
                benc.endEncoding()
            }
            rbTex = t
        }

        // Aspect-preserving blit to drawable (GUI mode only)
        if let drw = drawable {
            let dw = Float(drw.texture.width)
            let dh = Float(drw.texture.height)
            let targetAspect = Float(renderW) / Float(renderH)
            let viewAspect = dw / max(dh, 1.0)
            var u = BlitUniforms(scaleX: 1.0, scaleY: 1.0, pad0: 0, pad1: 0)
            if viewAspect > targetAspect {
                u.scaleX = targetAspect / viewAspect
            } else {
                u.scaleY = viewAspect / targetAspect
            }

            let rpd = MTLRenderPassDescriptor()
            rpd.colorAttachments[0].texture = drw.texture
            rpd.colorAttachments[0].loadAction = .clear
            rpd.colorAttachments[0].storeAction = .store
            rpd.colorAttachments[0].clearColor = MTLClearColor(red: 0, green: 0, blue: 0, alpha: 1)

            if let renc = mpsCB.makeRenderCommandEncoder(descriptor: rpd) {
                renc.setRenderPipelineState(blitPipeline)
                renc.setVertexBytes(&u, length: MemoryLayout<BlitUniforms>.size, index: 0)
                renc.setFragmentTexture(displayTex, index: 0)
                renc.drawPrimitives(type: .triangleStrip, vertexStart: 0, vertexCount: 4)
                renc.endEncoding()
            }
            mpsCB.present(drw)
        }

        mpsCB.commit()
        mpsCB.waitUntilCompleted()

        var outBGRA: Data? = nil
        var outW = 0
        var outH = 0
        if let t = rbTex {
            outW = t.width
            outH = t.height
            let bpr = outW * 4
            var data = Data(count: bpr * outH)
            data.withUnsafeMutableBytes { raw in
                if let base = raw.baseAddress {
                    t.getBytes(base, bytesPerRow: bpr, from: MTLRegionMake2D(0, 0, outW, outH), mipmapLevel: 0)
                }
            }
            outBGRA = data
        }

        let ms = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
        return (ms, outBGRA, outW, outH)
    }
}

// MARK: - EPG Manager (bangumi.org Tokyo terrestrial)

private struct EPGProgram {
    let start: String  // yyyyMMddHHmm (JST)
    let end: String    // yyyyMMddHHmm (JST)
    let title: String
    let detail: String
}

private struct EPGChannelMeta {
    let lineIdx: Int
    let ch: Int
    let remote: Int
    let name: String
}

final class EPGManager {
    private let channels: [EPGChannelMeta] = [
        EPGChannelMeta(lineIdx: 1, ch: 27, remote: 1, name: "NHK総合"),
        EPGChannelMeta(lineIdx: 2, ch: 26, remote: 2, name: "NHK Eテレ"),
        EPGChannelMeta(lineIdx: 3, ch: 25, remote: 4, name: "日本テレビ"),
        EPGChannelMeta(lineIdx: 4, ch: 24, remote: 5, name: "テレビ朝日"),
        EPGChannelMeta(lineIdx: 5, ch: 22, remote: 6, name: "TBS"),
        EPGChannelMeta(lineIdx: 6, ch: 23, remote: 7, name: "テレビ東京"),
        EPGChannelMeta(lineIdx: 7, ch: 21, remote: 8, name: "フジテレビ"),
        EPGChannelMeta(lineIdx: 8, ch: 16, remote: 9, name: "TOKYO MX"),
    ]

    private let cacheTTL: TimeInterval = 300.0
    private let lock = NSLock()
    private var cachedPrograms: [Int: [EPGProgram]] = [:]
    private var lastFetchAt: Date?
    private var lastUpdatedText: String = ""

    private let itemRegex: NSRegularExpression? = try? NSRegularExpression(
        pattern: #"<li[^>]*\bs="(\d{12})"\s+e="(\d{12})"[^>]*>.*?<p class="program_title">(.*?)</p>(?:\s*<p class="program_detail">(.*?)</p>)?"#,
        options: [.dotMatchesLineSeparators]
    )
    private let entityRegex: NSRegularExpression? = try? NSRegularExpression(
        pattern: #"&(#x[0-9a-fA-F]+|#\d+|amp|lt|gt|quot|apos|nbsp);"#,
        options: []
    )
    private let jstTimeZone = TimeZone(identifier: "Asia/Tokyo") ?? TimeZone(secondsFromGMT: 9 * 3600)!

    private func makeFormatter(_ format: String) -> DateFormatter {
        let df = DateFormatter()
        df.locale = Locale(identifier: "en_US_POSIX")
        df.timeZone = jstTimeZone
        df.dateFormat = format
        return df
    }

    private func decodeHTML(_ raw: String) -> String {
        var s = raw
        if let re = entityRegex {
            let ns = s as NSString
            let matches = re.matches(in: s, range: NSRange(location: 0, length: ns.length))
            if !matches.isEmpty {
                var out = String()
                var lastEnd = 0
                for m in matches {
                    let full = m.range(at: 0)
                    let keyRange = m.range(at: 1)
                    if full.location > lastEnd {
                        out += ns.substring(with: NSRange(location: lastEnd, length: full.location - lastEnd))
                    }
                    let key = ns.substring(with: keyRange)
                    if key.hasPrefix("#x") || key.hasPrefix("#X"),
                       let code = UInt32(key.dropFirst(2), radix: 16),
                       let scalar = UnicodeScalar(code) {
                        out.append(Character(scalar))
                    } else if key.hasPrefix("#"),
                              let code = UInt32(key.dropFirst(1), radix: 10),
                              let scalar = UnicodeScalar(code) {
                        out.append(Character(scalar))
                    } else {
                        switch key {
                        case "amp": out.append("&")
                        case "lt": out.append("<")
                        case "gt": out.append(">")
                        case "quot": out.append("\"")
                        case "apos": out.append("'")
                        case "nbsp": out.append(" ")
                        default: out += ns.substring(with: full)
                        }
                    }
                    lastEnd = full.location + full.length
                }
                if lastEnd < ns.length {
                    out += ns.substring(with: NSRange(location: lastEnd, length: ns.length - lastEnd))
                }
                s = out
            }
        }
        s = s.replacingOccurrences(of: "\r\n", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
        return s.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func parseHTML(_ html: String) -> [Int: [EPGProgram]] {
        guard let re = itemRegex else { return [:] }
        var result: [Int: [EPGProgram]] = [:]
        for meta in channels {
            let marker = "<ul id=\"program_line_\(meta.lineIdx)\">"
            guard let startRange = html.range(of: marker) else { continue }
            let afterStart = html[startRange.upperBound...]
            guard let endRange = afterStart.range(of: "</ul>") else { continue }
            let ulBody = String(afterStart[..<endRange.lowerBound])
            let ns = ulBody as NSString
            let matches = re.matches(in: ulBody, range: NSRange(location: 0, length: ns.length))
            var list: [EPGProgram] = []
            list.reserveCapacity(matches.count)
            for m in matches {
                let s = ns.substring(with: m.range(at: 1))
                let e = ns.substring(with: m.range(at: 2))
                let t = decodeHTML(ns.substring(with: m.range(at: 3)))
                let dRange = m.range(at: 4)
                let d = dRange.location != NSNotFound ? decodeHTML(ns.substring(with: dRange)) : ""
                if !t.isEmpty {
                    list.append(EPGProgram(start: s, end: e, title: t, detail: d))
                }
            }
            if !list.isEmpty {
                result[meta.ch] = list
            }
        }
        return result
    }

    private func fetchRemoteHTML() -> String? {
        guard let url = URL(string: "https://bangumi.org/epg/td") else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8.0)
        req.setValue("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15", forHTTPHeaderField: "User-Agent")

        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 8.0
        cfg.timeoutIntervalForResource = 8.0
        let session = URLSession(configuration: cfg)
        defer { session.finishTasksAndInvalidate() }

        let sem = DispatchSemaphore(value: 0)
        var fetched: String? = nil
        let task = session.dataTask(with: req) { data, resp, _ in
            defer { sem.signal() }
            if let http = resp as? HTTPURLResponse, http.statusCode != 200 {
                return
            }
            if let data = data {
                fetched = String(data: data, encoding: .utf8)
            }
        }
        task.resume()
        if sem.wait(timeout: .now() + 9.0) == .timedOut {
            task.cancel()
            return nil
        }
        return fetched
    }

    private func formatHHMM(_ ts: String) -> String {
        guard ts.count == 12 else { return ts }
        let sIdx = ts.index(ts.startIndex, offsetBy: 8)
        let mIdx = ts.index(ts.startIndex, offsetBy: 10)
        return "\(ts[sIdx..<mIdx]):\(ts[mIdx...])"
    }

    func epgJSONData(forceRefresh: Bool) -> Data {
        let nowDate = Date()
        let fullFmt = makeFormatter("yyyyMMddHHmm")
        let hhmmFmt = makeFormatter("HH:mm")

        var needFetch = forceRefresh
        var snapshot: [Int: [EPGProgram]] = [:]
        var updatedText = ""

        lock.lock()
        if let last = lastFetchAt, !cachedPrograms.isEmpty, nowDate.timeIntervalSince(last) < cacheTTL {
            snapshot = cachedPrograms
            updatedText = lastUpdatedText
        } else {
            needFetch = true
            snapshot = cachedPrograms
            updatedText = lastUpdatedText
        }
        lock.unlock()

        if needFetch {
            if let html = fetchRemoteHTML() {
                let parsed = parseHTML(html)
                if !parsed.isEmpty {
                    let ts = hhmmFmt.string(from: Date())
                    lock.lock()
                    cachedPrograms = parsed
                    lastFetchAt = Date()
                    lastUpdatedText = ts
                    lock.unlock()
                    snapshot = parsed
                    updatedText = ts
                }
            }
        }

        if snapshot.isEmpty {
            let errObj: [String: Any] = [
                "ok": false,
                "error": "番組表の取得に失敗しました",
                "channels": [],
            ]
            return (try? JSONSerialization.data(withJSONObject: errObj, options: []))
                ?? Data(#"{"ok":false,"error":"番組表の取得に失敗しました","channels":[]}"#.utf8)
        }

        let evalDate = Date()
        let nowStr = fullFmt.string(from: evalDate)
        var channelItems: [[String: Any]] = []
        channelItems.reserveCapacity(channels.count)

        for meta in channels {
            let programs = snapshot[meta.ch] ?? []
            var nowProg: EPGProgram? = nil
            var nextProg: EPGProgram? = nil

            for (i, p) in programs.enumerated() {
                if p.start <= nowStr && nowStr < p.end {
                    nowProg = p
                    if i + 1 < programs.count {
                        nextProg = programs[i + 1]
                    }
                    break
                }
            }
            if let cur = nowProg, nextProg == nil {
                nextProg = programs.first(where: { $0.start >= cur.end })
            } else if nowProg == nil {
                nextProg = programs.first(where: { $0.start > nowStr })
            }

            var chObj: [String: Any] = [
                "ch": meta.ch,
                "remote": meta.remote,
                "name": meta.name,
            ]
            if let cur = nowProg {
                var progress = 0
                if let sDate = fullFmt.date(from: cur.start),
                   let eDate = fullFmt.date(from: cur.end),
                   eDate > sDate {
                    let ratio = evalDate.timeIntervalSince(sDate) / eDate.timeIntervalSince(sDate)
                    progress = max(0, min(100, Int(round(ratio * 100.0))))
                }
                chObj["now"] = [
                    "start": formatHHMM(cur.start),
                    "end": formatHHMM(cur.end),
                    "title": cur.title,
                    "detail": cur.detail,
                    "progress": progress,
                ]
            }
            if let nxt = nextProg {
                chObj["next"] = [
                    "start": formatHHMM(nxt.start),
                    "end": formatHHMM(nxt.end),
                    "title": nxt.title,
                ]
            }
            channelItems.append(chObj)
        }

        let root: [String: Any] = [
            "ok": true,
            "updated": updatedText.isEmpty ? hhmmFmt.string(from: evalDate) : updatedText,
            "source": "番組表.Gガイド (東京)",
            "channels": channelItems,
        ]
        return (try? JSONSerialization.data(withJSONObject: root, options: []))
            ?? Data(#"{"ok":false,"error":"JSON生成に失敗しました","channels":[]}"#.utf8)
    }
}

// MARK: - LAN HTTP / MJPEG Stream Server

private let kMobileWebHTML = """
<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>IS01 ワンセグTV</title>
<style>
  :root{--bg:#0b0f17;--card:#151c29;--line:#263147;--fg:#e8eef9;--muted:#93a4c3;--acc:#2aa7ff;--ok:#2ecc71;}
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
  body{margin:0;background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"Hiragino Sans",sans-serif;}
  .wrap{max-width:760px;margin:0 auto;padding:10px 12px 24px;}
  .stage{position:relative;width:100%;aspect-ratio:16/9;background:#000;border-radius:12px;overflow:hidden;border:1px solid var(--line);}
  .stage img{width:100%;height:100%;object-fit:contain;display:block;}
  .badge{background:var(--card);border:1px solid var(--line);color:var(--muted);font-size:12px;padding:3px 9px;border-radius:999px;white-space:nowrap;}
  .status{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:10px 2px 12px;font-size:13px;color:var(--muted);}
  .status strong{color:var(--fg);font-size:15px;}
  .sec{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px;margin-bottom:10px;}
  .sec h2{margin:0 0 8px;font-size:12px;color:var(--muted);font-weight:600;letter-spacing:.04em;}
  .grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;}
  .grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;}
  .grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;}
  button{appearance:none;border:1px solid var(--line);background:#1d2638;color:var(--fg);border-radius:9px;padding:10px 6px;font-size:14px;font-weight:600;cursor:pointer;}
  button:active{transform:scale(.97);}
  button.active{background:var(--acc);border-color:var(--acc);color:#04121f;}
  button.on{background:#183a2c;border-color:var(--ok);color:#7ef2b2;}
  .sub{display:block;font-size:11px;font-weight:400;opacity:.75;margin-top:2px;}
  .sec-hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px;}
  .sec-hdr h2{margin:0;}
  .epg-ctrl{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--muted);}
  .btn-mini{padding:4px 9px;font-size:11px;font-weight:600;border-radius:7px;}
  .epg-list{display:flex;flex-direction:column;gap:7px;}
  .epg-empty{font-size:12px;color:var(--muted);padding:10px 4px;text-align:center;}
  .epg-item{display:block;width:100%;text-align:left;background:#1a2232;border:1px solid var(--line);border-radius:10px;padding:9px 10px;color:var(--fg);font-weight:400;cursor:pointer;}
  .epg-item:active{transform:scale(.99);}
  .epg-item.active{border-color:var(--acc);background:#14283d;}
  .epg-top{display:flex;justify-content:space-between;align-items:center;gap:8px;font-size:11px;margin-bottom:4px;}
  .epg-ch{display:flex;align-items:center;gap:5px;min-width:0;font-weight:700;color:#cfe2ff;}
  .epg-item.active .epg-ch{color:#fff;}
  .epg-rem{display:inline-flex;align-items:center;justify-content:center;min-width:17px;height:17px;padding:0 4px;border-radius:4px;background:#26344d;color:#cfe2ff;font-size:10px;font-weight:700;}
  .epg-item.active .epg-rem{background:var(--acc);color:#04121f;}
  .epg-phys{font-weight:400;color:var(--muted);font-size:10px;}
  .epg-on{background:var(--acc);color:#04121f;font-size:10px;font-weight:700;padding:1px 6px;border-radius:999px;display:none;}
  .epg-item.active .epg-on{display:inline-block;}
  .epg-time{color:var(--muted);font-variant-numeric:tabular-nums;white-space:nowrap;}
  .epg-title{font-size:13px;font-weight:700;line-height:1.35;color:var(--fg);}
  .epg-bar{height:3px;background:#263147;border-radius:999px;overflow:hidden;margin:6px 0 5px;}
  .epg-bar-fill{height:100%;background:var(--acc);border-radius:999px;}
  .epg-detail{font-size:11px;color:var(--muted);line-height:1.4;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;margin-bottom:4px;}
  .epg-next{font-size:11px;color:#b2c2de;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .epg-next span{color:var(--muted);font-variant-numeric:tabular-nums;margin-right:4px;}
  .epg-link{display:block;text-align:center;margin-top:9px;font-size:12px;color:#7ec8ff;text-decoration:none;padding:4px 0;}
  .audio-row{display:flex;align-items:center;gap:8px;margin-bottom:8px;}
  .audio-row button{flex:0 0 auto;min-width:138px;}
  .audio-meta{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
  .vol-wrap{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted);}
  .vol-wrap input[type=range]{flex:1;accent-color:var(--acc);height:24px;}
  .vol-val{min-width:48px;text-align:right;font-variant-numeric:tabular-nums;color:var(--fg);font-weight:600;}
  .audio-note{font-size:11px;color:var(--muted);margin-top:6px;line-height:1.4;}
  .note{font-size:11px;color:var(--muted);text-align:center;margin-top:8px;line-height:1.5;}
</style>
</head>
<body>
<div class="wrap">
  <div class="stage" id="stage">
    <img id="tv" src="/stream" alt="IS01 OneSeg Stream">
  </div>
  <div class="status">
    <div><strong id="chTitle">IS01 ワンセグTV</strong></div>
    <div class="badge" id="badge">接続中...</div>
  </div>

  <div class="sec">
    <h2>チャンネル直接選局</h2>
    <div class="grid" id="chGrid"></div>
  </div>

  <div class="sec">
    <h2>画質モード（Mac と同期）</h2>
    <div class="grid4" id="qGrid">
      <button data-q="fast">軽量</button>
      <button data-q="metalfx">MetalFX</button>
      <button data-q="ai">AI 720p</button>
      <button data-q="raw">原画</button>
    </div>
  </div>

  <div class="sec">
    <h2>IS01 本体音声</h2>
    <div class="grid3">
      <button id="btnAudio">音声: --</button>
      <button id="btnVolDn">音量 −</button>
      <button id="btnVolUp">音量 ＋</button>
    </div>
  </div>

  <div class="sec" id="lanAudioSec">
    <h2>スマホで音声を聞く（IS01 マイク経由）</h2>
    <div class="audio-row">
      <button id="btnLanAudio">スマホ音声: OFF</button>
      <span class="audio-meta" id="lanAudioMeta">停止中</span>
    </div>
    <div class="vol-wrap">
      <span>増幅</span>
      <input type="range" id="lanVol" min="0" max="3000" step="50" value="1000">
      <span class="vol-val" id="lanVolVal">1000%</span>
    </div>
    <div class="audio-note">※音が小さいときは上の「IS01 音量＋」や増幅スライダーで調整してください（過大音量はリミッタで抑制）</div>
  </div>

  <div class="sec" id="epgSec">
    <div class="sec-hdr">
      <h2>番組表（東京・放送中）</h2>
      <div class="epg-ctrl">
        <span id="epgMeta">--</span>
        <button type="button" class="btn-mini" id="btnEpgRefresh">更新</button>
      </div>
    </div>
    <div class="epg-list" id="epgList"><div class="epg-empty">読み込み中...</div></div>
    <a class="epg-link" href="https://bangumi.org/epg/td" target="_blank" rel="noopener">Gガイドで全時間帯の番組表を見る ↗</a>
  </div>

  <div class="note">映像タップで全画面切替 ／ 音声は IS01 本体（スピーカー・イヤホン等）から出力されます</div>
</div>
<script>
const CHANNELS = [
  [27,"NHK総合"],[26,"NHK Eテレ"],[25,"日本テレビ"],[24,"テレビ朝日"],
  [22,"TBS"],[23,"テレビ東京"],[21,"フジテレビ"],[16,"TOKYO MX"]
];
const QMAP = {fast:"軽量",metalfx:"MetalFX",ai:"AI 720p",raw:"原画"};
function selectChannel(ch) {
  api('/api/ch?ch=' + ch);
  window.scrollTo({top: 0, behavior: 'smooth'});
}
const chGrid = document.getElementById('chGrid');
CHANNELS.forEach(([ch, name]) => {
  const b = document.createElement('button');
  b.dataset.ch = ch;
  b.innerHTML = name + '<span class="sub">' + ch + 'ch</span>';
  b.onclick = () => selectChannel(ch);
  chGrid.appendChild(b);
});
document.querySelectorAll('#qGrid button').forEach(b => {
  b.onclick = () => api('/api/quality?mode=' + b.dataset.q);
});
let curAudio = true;
let curCh = 0;
document.getElementById('btnAudio').onclick = () => api('/api/audio?on=' + (curAudio ? 0 : 1));
document.getElementById('btnVolDn').onclick = () => api('/api/vol?dir=down');
document.getElementById('btnVolUp').onclick = () => api('/api/vol?dir=up');
document.getElementById('btnEpgRefresh').onclick = () => loadEPG(true);
const btnLanAudio = document.getElementById('btnLanAudio');
const lanAudioMeta = document.getElementById('lanAudioMeta');
const lanVol = document.getElementById('lanVol');
const lanVolVal = document.getElementById('lanVolVal');
let lanAudioCtx = null, lanFilter = null, lanGain = null, lanComp = null;
let lanAbort = null, lanAudioOn = false, lanMicAvailable = true;
function setLanAudioUI(on, metaText) {
  lanAudioOn = !!on;
  btnLanAudio.textContent = 'スマホ音声: ' + (lanAudioOn ? 'ON' : 'OFF');
  btnLanAudio.classList.toggle('on', lanAudioOn);
  if (metaText !== undefined) lanAudioMeta.textContent = metaText;
}
lanVol.oninput = () => {
  const pct = Number(lanVol.value) || 0;
  lanVolVal.textContent = pct + '%';
  if (lanGain && lanAudioCtx) {
    lanGain.gain.setValueAtTime(pct / 100.0, lanAudioCtx.currentTime);
  }
};
function stopLanAudio(msg) {
  if (lanAbort) {
    try { lanAbort.abort(); } catch (e) {}
    lanAbort = null;
  }
  setLanAudioUI(false, msg || '停止中');
}
async function startLanAudio() {
  if (!lanMicAvailable) {
    setLanAudioUI(false, '未対応');
    return;
  }
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) {
    setLanAudioUI(false, 'Web Audio非対応');
    return;
  }
  try {
    if (!lanAudioCtx) {
      lanAudioCtx = new AC();
      lanFilter = lanAudioCtx.createBiquadFilter();
      lanFilter.type = 'highpass';
      lanFilter.frequency.value = 120;
      lanGain = lanAudioCtx.createGain();
      lanComp = lanAudioCtx.createDynamicsCompressor();
      lanComp.threshold.value = -18;
      lanComp.knee.value = 12;
      lanComp.ratio.value = 8;
      lanComp.attack.value = 0.005;
      lanComp.release.value = 0.15;
      lanFilter.connect(lanGain);
      lanGain.connect(lanComp);
      lanComp.connect(lanAudioCtx.destination);
    }
    if (lanAudioCtx.state === 'suspended') {
      await lanAudioCtx.resume();
    }
    lanGain.gain.setValueAtTime((Number(lanVol.value) || 0) / 100.0, lanAudioCtx.currentTime);
  } catch (e) {
    setLanAudioUI(false, '音声初期化失敗');
    return;
  }

  const ctrl = new AbortController();
  lanAbort = ctrl;
  setLanAudioUI(true, '接続中...');
  try {
    const res = await fetch('/audio.pcm', {cache:'no-store', signal: ctrl.signal});
    if (!res.ok || !res.body) {
      throw new Error('HTTP ' + res.status);
    }
    const reader = res.body.getReader();
    let headerBuf = new Uint8Array(0);
    let sampleRate = 24000, channels = 1, gotHeader = false;
    let carry = null;
    let nextPlayTime = 0;

    while (!ctrl.signal.aborted) {
      const {value, done} = await reader.read();
      if (done) break;
      if (!value || value.length === 0) continue;

      let chunk = value;
      if (!gotHeader) {
        const merged = new Uint8Array(headerBuf.length + chunk.length);
        merged.set(headerBuf, 0);
        merged.set(chunk, headerBuf.length);
        if (merged.length < 12) {
          headerBuf = merged;
          continue;
        }
        const m0 = String.fromCharCode(merged[0], merged[1], merged[2], merged[3]);
        if (m0 !== 'PCM1') throw new Error('Bad header');
        const dv = new DataView(merged.buffer, merged.byteOffset, 12);
        sampleRate = dv.getUint32(4, true) || 24000;
        channels = dv.getUint32(8, true) || 1;
        gotHeader = true;
        setLanAudioUI(true, '再生中 ' + Math.round(sampleRate / 1000) + 'kHz');
        chunk = merged.subarray(12);
        if (chunk.length === 0) continue;
      }

      let bytes = chunk;
      if (carry !== null) {
        const joined = new Uint8Array(carry.length + chunk.length);
        joined.set(carry);
        joined.set(chunk, carry.length);
        bytes = joined;
        carry = null;
      }
      const frameBytes = channels * 2;
      const rem = bytes.length % frameBytes;
      if (rem !== 0) {
        const frameEnd = bytes.length - rem;
        carry = bytes.slice(frameEnd);
        bytes = bytes.subarray(0, frameEnd);
      }
      if (bytes.length === 0) continue;

      const now = lanAudioCtx.currentTime;
      if (nextPlayTime < now + 0.02) {
        nextPlayTime = now + 0.12;
      } else if (nextPlayTime > now + 0.45) {
        continue;
      }

      const frames = Math.floor(bytes.length / frameBytes);
      const buf = lanAudioCtx.createBuffer(channels, frames, sampleRate);
      const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
      for (let ch = 0; ch < channels; ch++) {
        const out = buf.getChannelData(ch);
        for (let i = 0; i < frames; i++) {
          const s16 = dv.getInt16((i * channels + ch) * 2, true);
          out[i] = s16 / 32768.0;
        }
      }
      const src = lanAudioCtx.createBufferSource();
      src.buffer = buf;
      src.connect(lanFilter);
      src.start(nextPlayTime);
      nextPlayTime += buf.duration;
    }
    if (lanAbort === ctrl) stopLanAudio('停止しました');
  } catch (e) {
    if (lanAbort === ctrl) {
      if (ctrl.signal.aborted) stopLanAudio('停止中');
      else stopLanAudio('接続エラー');
    }
  }
}
btnLanAudio.onclick = () => {
  if (lanAudioOn) stopLanAudio('停止中');
  else startLanAudio();
};
document.getElementById('stage').onclick = () => {
  const el = document.getElementById('stage');
  if (!document.fullscreenElement) {
    (el.requestFullscreen || el.webkitRequestFullscreen || (() => {})).call(el);
  } else {
    (document.exitFullscreen || document.webkitExitFullscreen || (() => {})).call(document);
  }
};
const tv = document.getElementById('tv');
let retryTimer = null;
tv.onerror = () => {
  document.getElementById('badge').textContent = '再接続中...';
  clearTimeout(retryTimer);
  retryTimer = setTimeout(() => { tv.src = '/stream?t=' + Date.now(); }, 1000);
};
function escHtml(str) {
  return String(str == null ? '' : str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
function updateEPGActive() {
  document.querySelectorAll('#epgList .epg-item').forEach(el => {
    el.classList.toggle('active', Number(el.dataset.ch) === curCh);
  });
}
function renderEPG(data) {
  const list = document.getElementById('epgList');
  const meta = document.getElementById('epgMeta');
  if (!data || !data.ok || !Array.isArray(data.channels) || data.channels.length === 0) {
    meta.textContent = '取得エラー';
    list.innerHTML = '<div class="epg-empty">' + escHtml((data && data.error) || '番組表を取得できませんでした') + '</div>';
    return;
  }
  meta.textContent = data.updated ? (data.updated + ' 更新') : '';
  list.innerHTML = '';
  data.channels.forEach(c => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'epg-item' + (Number(c.ch) === curCh ? ' active' : '');
    btn.dataset.ch = c.ch;
    btn.onclick = () => selectChannel(c.ch);
    const now = c.now;
    const nxt = c.next;
    let html = '<div class="epg-top">'
      + '<div class="epg-ch"><span class="epg-rem">' + escHtml(c.remote) + '</span>'
      + '<span>' + escHtml(c.name) + '</span>'
      + '<span class="epg-phys">' + escHtml(c.ch) + 'ch</span>'
      + '<span class="epg-on">視聴中</span></div>'
      + '<div class="epg-time">' + (now ? escHtml(now.start + '〜' + now.end) : '') + '</div>'
      + '</div>';
    if (now) {
      const pct = Math.max(0, Math.min(100, Number(now.progress) || 0));
      html += '<div class="epg-title">' + escHtml(now.title) + '</div>'
        + '<div class="epg-bar"><div class="epg-bar-fill" style="width:' + pct + '%"></div></div>';
      if (now.detail) {
        html += '<div class="epg-detail">' + escHtml(now.detail) + '</div>';
      }
    } else {
      html += '<div class="epg-title" style="color:var(--muted);font-weight:400;">放送情報なし</div>';
    }
    if (nxt) {
      html += '<div class="epg-next"><span>次 ' + escHtml(nxt.start) + '〜</span>' + escHtml(nxt.title) + '</div>';
    }
    btn.innerHTML = html;
    list.appendChild(btn);
  });
}
async function loadEPG(force) {
  const btn = document.getElementById('btnEpgRefresh');
  const meta = document.getElementById('epgMeta');
  if (force) {
    btn.disabled = true;
    meta.textContent = '更新中...';
  }
  try {
    const r = await fetch('/api/epg' + (force ? '?refresh=1' : ''), {cache:'no-store'});
    if (r.ok) renderEPG(await r.json());
  } catch (e) {
    if (force) meta.textContent = '通信エラー';
  } finally {
    btn.disabled = false;
  }
}
async function api(url) {
  try {
    const r = await fetch(url, {method:'POST'});
    const s = await r.json();
    renderStatus(s);
  } catch (e) {}
}
function renderStatus(s) {
  if (!s) return;
  curAudio = !!s.audio;
  curCh = Number(s.ch);
  document.getElementById('chTitle').textContent = (s.chName || (s.ch + 'ch')) + ' (' + s.ch + 'ch)';
  document.getElementById('badge').textContent = (QMAP[s.quality] || s.quality) + ' · ' + s.clients + '台視聴';
  document.querySelectorAll('#chGrid button').forEach(b => {
    b.classList.toggle('active', Number(b.dataset.ch) === curCh);
  });
  document.querySelectorAll('#qGrid button').forEach(b => {
    b.classList.toggle('active', b.dataset.q === s.quality);
  });
  updateEPGActive();
  const ba = document.getElementById('btnAudio');
  ba.textContent = '音声: ' + (curAudio ? 'ON' : 'OFF');
  ba.classList.toggle('on', curAudio);
  if (typeof s.micAudio === 'boolean') {
    lanMicAvailable = s.micAudio;
    btnLanAudio.disabled = !lanMicAvailable;
    if (!lanMicAvailable && !lanAudioOn) {
      lanAudioMeta.textContent = '未有効';
    } else if (lanMicAvailable && !lanAudioOn && lanAudioMeta.textContent === '未有効') {
      lanAudioMeta.textContent = '停止中';
    }
  }
}
async function poll() {
  try {
    const r = await fetch('/api/status', {cache:'no-store'});
    if (r.ok) renderStatus(await r.json());
  } catch (e) {}
}
poll();
loadEPG(false);
setInterval(poll, 2000);
setInterval(() => loadEPG(false), 60000);
</script>
</body>
</html>
"""

final class AudioSubscriber {
    let id: UInt64
    private let cond = NSCondition()
    private var chunks: [Data] = []
    private var closed: Bool = false
    private let maxChunks: Int = 12

    init(id: UInt64) {
        self.id = id
    }

    func push(_ data: Data) {
        cond.lock()
        if !closed {
            if chunks.count >= maxChunks {
                chunks.removeFirst(chunks.count - maxChunks + 1)
            }
            chunks.append(data)
            cond.signal()
        }
        cond.unlock()
    }

    func nextChunk(timeout: TimeInterval) -> Data? {
        cond.lock()
        let deadline = Date(timeIntervalSinceNow: timeout)
        while chunks.isEmpty && !closed {
            if !cond.wait(until: deadline) {
                break
            }
        }
        if !chunks.isEmpty {
            let d = chunks.removeFirst()
            cond.unlock()
            return d
        }
        cond.unlock()
        return nil
    }

    var isClosed: Bool {
        cond.lock()
        defer { cond.unlock() }
        return closed
    }

    func close() {
        cond.lock()
        closed = true
        cond.broadcast()
        cond.unlock()
    }
}

final class MicAudioHub {
    let port: Int

    private let lock = NSLock()
    private let hdrCond = NSCondition()
    private var nextID: UInt64 = 1
    private var subscribers: [UInt64: AudioSubscriber] = [:]
    private var running: Bool = false
    private var activeFD: Int32 = -1
    private var headerData: Data?
    private var sessionFailed: Bool = false

    var clientCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return subscribers.count
    }

    init(port: Int) {
        self.port = port
    }

    func subscribe() -> AudioSubscriber {
        lock.lock()
        let id = nextID
        nextID &+= 1
        let sub = AudioSubscriber(id: id)
        let shouldStart = subscribers.isEmpty && !running && port > 0
        subscribers[id] = sub
        if shouldStart {
            running = true
            lock.unlock()
            hdrCond.lock()
            headerData = nil
            sessionFailed = false
            hdrCond.unlock()
            DispatchQueue.global(qos: .userInteractive).async { [weak self] in
                self?.upstreamLoop()
            }
        } else {
            lock.unlock()
        }
        return sub
    }

    func waitForHeader(sub: AudioSubscriber, timeout: TimeInterval) -> Data? {
        let deadline = Date(timeIntervalSinceNow: timeout)
        hdrCond.lock()
        while headerData == nil && !sessionFailed && !sub.isClosed {
            if !hdrCond.wait(until: deadline) {
                break
            }
        }
        let h = headerData
        hdrCond.unlock()
        return h
    }

    func unsubscribe(_ sub: AudioSubscriber) {
        sub.close()
        var fdToClose: Int32 = -1
        lock.lock()
        subscribers.removeValue(forKey: sub.id)
        if subscribers.isEmpty {
            fdToClose = activeFD
            activeFD = -1
        }
        lock.unlock()
        if fdToClose >= 0 {
            Darwin.shutdown(fdToClose, SHUT_RDWR)
            Darwin.close(fdToClose)
        }
    }

    func stopAll() {
        lock.lock()
        let subs = Array(subscribers.values)
        subscribers.removeAll()
        let fdToClose = activeFD
        activeFD = -1
        lock.unlock()
        for s in subs { s.close() }
        if fdToClose >= 0 {
            Darwin.shutdown(fdToClose, SHUT_RDWR)
            Darwin.close(fdToClose)
        }
        hdrCond.lock()
        sessionFailed = true
        hdrCond.broadcast()
        hdrCond.unlock()
    }

    private func readExact(fd: Int32, count: Int) -> Data? {
        var data = Data(count: count)
        var offset = 0
        var ok = true
        data.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { ok = false; return }
            while offset < count {
                let r = Darwin.read(fd, base.advanced(by: offset), count - offset)
                if r > 0 {
                    offset += r
                } else if r < 0 && errno == EINTR {
                    continue
                } else {
                    ok = false
                    break
                }
            }
        }
        return ok ? data : nil
    }

    private func upstreamLoop() {
        defer {
            var fdToClose: Int32 = -1
            lock.lock()
            running = false
            fdToClose = activeFD
            activeFD = -1
            let remaining = Array(subscribers.values)
            lock.unlock()
            if fdToClose >= 0 {
                Darwin.shutdown(fdToClose, SHUT_RDWR)
                Darwin.close(fdToClose)
            }
            hdrCond.lock()
            if headerData == nil {
                sessionFailed = true
            }
            headerData = nil
            hdrCond.broadcast()
            hdrCond.unlock()
            for s in remaining { s.close() }
            fputs("[IS01TV] MicAudioHub stopped\n", stderr)
            fflush(stderr)
        }

        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return }

        var one: Int32 = 1
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
        var tv = timeval(tv_sec: 4, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = UInt16(port).bigEndian
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

        let cr = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { saPtr in
                Darwin.connect(fd, saPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard cr == 0 else {
            Darwin.close(fd)
            return
        }

        lock.lock()
        if subscribers.isEmpty {
            lock.unlock()
            Darwin.close(fd)
            return
        }
        activeFD = fd
        lock.unlock()

        guard let hdr = readExact(fd: fd, count: 12),
              hdr[0] == UInt8(ascii: "P"),
              hdr[1] == UInt8(ascii: "C"),
              hdr[2] == UInt8(ascii: "M"),
              hdr[3] == UInt8(ascii: "1") else {
            return
        }

        hdrCond.lock()
        headerData = hdr
        hdrCond.broadcast()
        hdrCond.unlock()
        fputs("[IS01TV] MicAudioHub streaming from port \(port)\n", stderr)
        fflush(stderr)

        var buf = [UInt8](repeating: 0, count: 4096)
        while true {
            lock.lock()
            let empty = subscribers.isEmpty
            lock.unlock()
            if empty { break }

            let r = Darwin.read(fd, &buf, buf.count)
            if r > 0 {
                let chunk = Data(bytes: buf, count: r)
                lock.lock()
                let subs = Array(subscribers.values)
                lock.unlock()
                for s in subs {
                    s.push(chunk)
                }
            } else if r < 0 && errno == EINTR {
                continue
            } else {
                break
            }
        }
    }
}

final class LANStreamServer {
    let port: Int
    weak var controller: AppController?

    private let lock = NSLock()
    private let epgManager = EPGManager()
    private let audioHub: MicAudioHub
    private var serverFD: Int32 = -1
    private var running: Bool = false
    private var streamClients: Int = 0
    private var fsStreamClients: Int = 0
    private let fsTargetW: Int = 560
    private let fsTargetH: Int = 315
    // Keep Real-ESRGAN on the Mac and reduce JPEG decode work on the IS01.
    private let aiFsTargetW = 416
    private let aiFsTargetH = 234

    private let jpegCond = NSCondition()
    private var latestJPEG: Data?
    private var jpegSeq: UInt64 = 0
    private var latestSmallJPEG: Data?
    private var smallJpegSeq: UInt64 = 0
    private var lastSnapshotReqAt: CFAbsoluteTime = 0
    private var latestFsJPEG: Data?
    private var fsJpegSeq: UInt64 = 0
    private var lastFsReqAt: CFAbsoluteTime = 0

    private let encQueue = DispatchQueue(label: "is01tv.lan.jpeg", qos: .userInitiated)
    private var encInFlight: Bool = false
    private let colorSpace = CGColorSpaceCreateDeviceRGB()
    private let bitmapInfo = CGBitmapInfo(
        rawValue: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue
    )

    var hasClients: Bool {
        lock.lock()
        defer { lock.unlock() }
        let now = CFAbsoluteTimeGetCurrent()
        return streamClients > 0 || fsStreamClients > 0 || (now - lastSnapshotReqAt) < 4.0 || (now - lastFsReqAt) < 4.0
    }

    var clientCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return streamClients + fsStreamClients
    }

    var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return running
    }

    init(port: Int, audioPort: Int, controller: AppController) {
        self.port = port
        self.audioHub = MicAudioHub(port: audioPort)
        self.controller = controller
    }

    func start() -> Bool {
        lock.lock()
        if running { lock.unlock(); return true }
        lock.unlock()

        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }

        var one: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = UInt16(port).bigEndian
        addr.sin_addr = in_addr(s_addr: INADDR_ANY)

        let br = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { saPtr in
                Darwin.bind(fd, saPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard br == 0, Darwin.listen(fd, 16) == 0 else {
            Darwin.close(fd)
            return false
        }

        lock.lock()
        serverFD = fd
        running = true
        lock.unlock()

        let addrs = detectLANAddresses()
        fputs("[IS01TV] LAN stream ready: http://\(addrs.primary):\(port)/\n", stderr)
        for o in addrs.others {
            fputs("[IS01TV] LAN stream alt:   http://\(o):\(port)/\n", stderr)
        }
        fflush(stderr)

        DispatchQueue.global(qos: .utility).async { [weak self] in
            self?.acceptLoop(fd: fd)
        }
        return true
    }

    func stop() {
        lock.lock()
        if !running { lock.unlock(); return }
        running = false
        let fd = serverFD
        serverFD = -1
        lock.unlock()

        if fd >= 0 {
            Darwin.shutdown(fd, SHUT_RDWR)
            Darwin.close(fd)
        }
        jpegCond.lock()
        jpegCond.broadcast()
        jpegCond.unlock()
        audioHub.stopAll()
        fputs("[IS01TV] LAN stream stopped\n", stderr)
        fflush(stderr)
    }

    func submitFrame(bgra: Data, width: Int, height: Int, quality: QualityMode) {
        lock.lock()
        let now = CFAbsoluteTimeGetCurrent()
        let wantFull = streamClients > 0
        let wantSmall = (now - lastSnapshotReqAt) < 4.0
        let wantFs = fsStreamClients > 0 || (now - lastFsReqAt) < 4.0
        if !running || (!wantFull && !wantSmall && !wantFs) || encInFlight {
            lock.unlock()
            return
        }
        encInFlight = true
        lock.unlock()

        encQueue.async { [weak self] in
            guard let self = self else { return }
            let fullJpg = wantFull ? self.encodeJPEG(bgra: bgra, width: width, height: height, quality: 0.78) : nil
            let smallJpg = wantSmall ? self.encodeResizedJPEG(bgra: bgra, width: width, height: height, targetW: 384, targetH: 216, quality: 0.65) : nil
            let fsWidth = quality == .ai ? self.aiFsTargetW : self.fsTargetW
            let fsHeight = quality == .ai ? self.aiFsTargetH : self.fsTargetH
            let fsJpg = wantFs ? self.encodeResizedJPEG(bgra: bgra, width: width, height: height, targetW: fsWidth, targetH: fsHeight, quality: 0.65) : nil
            if fullJpg != nil || smallJpg != nil || fsJpg != nil {
                self.jpegCond.lock()
                if let fj = fullJpg {
                    self.latestJPEG = fj
                    self.jpegSeq &+= 1
                }
                if let sj = smallJpg {
                    self.latestSmallJPEG = sj
                    self.smallJpegSeq &+= 1
                }
                if let fsj = fsJpg {
                    self.latestFsJPEG = fsj
                    self.fsJpegSeq &+= 1
                }
                self.jpegCond.broadcast()
                self.jpegCond.unlock()
            }
            self.lock.lock()
            self.encInFlight = false
            self.lock.unlock()
        }
    }

    private func encodeJPEG(bgra: Data, width: Int, height: Int, quality: CGFloat) -> Data? {
        guard width > 0, height > 0, bgra.count >= width * height * 4 else { return nil }
        guard let provider = CGDataProvider(data: bgra as CFData),
              let image = CGImage(
                  width: width,
                  height: height,
                  bitsPerComponent: 8,
                  bitsPerPixel: 32,
                  bytesPerRow: width * 4,
                  space: colorSpace,
                  bitmapInfo: bitmapInfo,
                  provider: provider,
                  decode: nil,
                  shouldInterpolate: false,
                  intent: .defaultIntent
              ) else {
            return nil
        }
        return encodeCGImageJPEG(image, quality: quality)
    }

    private func encodeResizedJPEG(bgra: Data, width: Int, height: Int, targetW: Int, targetH: Int, quality: CGFloat) -> Data? {
        guard width > 0, height > 0, targetW > 0, targetH > 0, bgra.count >= width * height * 4 else { return nil }
        if width <= targetW && height <= targetH {
            return encodeJPEG(bgra: bgra, width: width, height: height, quality: quality)
        }
        guard let provider = CGDataProvider(data: bgra as CFData),
              let srcImage = CGImage(
                  width: width,
                  height: height,
                  bitsPerComponent: 8,
                  bitsPerPixel: 32,
                  bytesPerRow: width * 4,
                  space: colorSpace,
                  bitmapInfo: bitmapInfo,
                  provider: provider,
                  decode: nil,
                  shouldInterpolate: true,
                  intent: .defaultIntent
              ) else {
            return nil
        }
        guard let ctx = CGContext(
            data: nil,
            width: targetW,
            height: targetH,
            bitsPerComponent: 8,
            bytesPerRow: targetW * 4,
            space: colorSpace,
            bitmapInfo: bitmapInfo.rawValue
        ) else {
            return nil
        }
        ctx.interpolationQuality = .high
        ctx.draw(srcImage, in: CGRect(x: 0, y: 0, width: targetW, height: targetH))
        guard let resized = ctx.makeImage() else { return nil }
        return encodeCGImageJPEG(resized, quality: quality)
    }

    private func encodeCGImageJPEG(_ image: CGImage, quality: CGFloat) -> Data? {
        let out = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(out, UTType.jpeg.identifier as CFString, 1, nil) else {
            return nil
        }
        let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: quality]
        CGImageDestinationAddImage(dest, image, opts as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return out as Data
    }

    private func acceptLoop(fd: Int32) {
        while isRunning {
            let cfd = Darwin.accept(fd, nil, nil)
            if cfd < 0 {
                if errno == EINTR { continue }
                break
            }
            var one: Int32 = 1
            setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            setsockopt(cfd, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                self?.handleClient(cfd)
            }
        }
    }

    private func sendAll(_ fd: Int32, _ data: Data) -> Bool {
        var sent = 0
        let total = data.count
        var ok = true
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { ok = false; return }
            while sent < total {
                let r = Darwin.send(fd, base.advanced(by: sent), total - sent, 0)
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

    private func sendHTTP(_ fd: Int32, status: String, contentType: String, body: Data) {
        let header = "HTTP/1.1 \(status)\r\nContent-Type: \(contentType)\r\nContent-Length: \(body.count)\r\nCache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
        _ = sendAll(fd, Data(header.utf8))
        if !body.isEmpty {
            _ = sendAll(fd, body)
        }
    }

    private func parseQuery(_ query: String) -> [String: String] {
        var res: [String: String] = [:]
        for pair in query.split(separator: "&") {
            let kv = pair.split(separator: "=", maxSplits: 1)
            if kv.count == 2 {
                res[String(kv[0])] = String(kv[1]).removingPercentEncoding ?? String(kv[1])
            }
        }
        return res
    }

    private func handleClient(_ fd: Int32) {
        var closedByStream = false
        defer {
            if !closedByStream { Darwin.close(fd) }
        }

        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var buf = [UInt8](repeating: 0, count: 4096)
        let rn = Darwin.recv(fd, &buf, buf.count - 1, 0)
        guard rn > 0 else { return }
        let reqText = String(decoding: buf[0..<rn], as: UTF8.self)
        guard let firstLine = reqText.split(separator: "\r\n", maxSplits: 1).first else { return }
        let parts = firstLine.split(separator: " ")
        guard parts.count >= 2 else { return }
        let fullTarget = String(parts[1])
        let targetParts = fullTarget.split(separator: "?", maxSplits: 1)
        let path = String(targetParts[0])
        let query = targetParts.count > 1 ? parseQuery(String(targetParts[1])) : [:]

        switch path {
        case "/", "/index.html":
            sendHTTP(fd, status: "200 OK", contentType: "text/html; charset=utf-8", body: Data(kMobileWebHTML.utf8))

        case "/stream":
            closedByStream = true
            serveMJPEG(fd)

        case "/stream_fs":
            closedByStream = true
            serveBinaryFsStream(fd)

        case "/frame.jpg":
            serveSnapshotJPEG(fd, query: query)

        case "/audio.pcm":
            closedByStream = true
            serveAudioPCM(fd)

        case "/api/status":
            let json = controller?.statusJSON(clients: clientCount, audioClients: audioHub.clientCount) ?? "{}"
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: Data(json.utf8))

        case "/api/ch":
            if let chStr = query["ch"], let ch = Int(chStr), ch >= 13, ch <= 62 {
                controller?.selectDirectChannel(ch)
            }
            let json = controller?.statusJSON(clients: clientCount, audioClients: audioHub.clientCount) ?? "{}"
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: Data(json.utf8))

        case "/api/quality":
            if let m = query["mode"], let q = QualityMode.parse(m) {
                controller?.setQuality(q)
            }
            let json = controller?.statusJSON(clients: clientCount, audioClients: audioHub.clientCount) ?? "{}"
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: Data(json.utf8))

        case "/api/audio":
            if let onStr = query["on"] {
                let on = (onStr == "1" || onStr.lowercased() == "true" || onStr.lowercased() == "on")
                controller?.setAudio(on)
            }
            let json = controller?.statusJSON(clients: clientCount, audioClients: audioHub.clientCount) ?? "{}"
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: Data(json.utf8))

        case "/api/vol":
            if let dir = query["dir"] {
                if dir == "up" { controller?.volumeUp() }
                else if dir == "down" { controller?.volumeDown() }
            }
            let json = controller?.statusJSON(clients: clientCount, audioClients: audioHub.clientCount) ?? "{}"
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: Data(json.utf8))

        case "/api/epg":
            let force = (query["refresh"] == "1")
            let body = epgManager.epgJSONData(forceRefresh: force)
            sendHTTP(fd, status: "200 OK", contentType: "application/json; charset=utf-8", body: body)

        default:
            sendHTTP(fd, status: "404 Not Found", contentType: "text/plain", body: Data("Not found".utf8))
        }
    }

    private func serveSnapshotJPEG(_ fd: Int32, query: [String: String]) {
        let isFs = (query["fs"] == "1")
        lock.lock()
        if isFs {
            lastFsReqAt = CFAbsoluteTimeGetCurrent()
        } else {
            lastSnapshotReqAt = CFAbsoluteTimeGetCurrent()
        }
        lock.unlock()

        let afterSeq = UInt64(query["after"] ?? "") ?? 0
        jpegCond.lock()
        if isFs {
            if latestFsJPEG == nil {
                let deadline = Date(timeIntervalSinceNow: 1.5)
                while isRunning && latestFsJPEG == nil {
                    if !jpegCond.wait(until: deadline) { break }
                }
            } else if afterSeq > 0 && fsJpegSeq == afterSeq {
                let deadline = Date(timeIntervalSinceNow: 0.35)
                while isRunning && fsJpegSeq == afterSeq {
                    if !jpegCond.wait(until: deadline) { break }
                }
            }
        } else {
            if latestSmallJPEG == nil {
                let deadline = Date(timeIntervalSinceNow: 1.5)
                while isRunning && latestSmallJPEG == nil {
                    if !jpegCond.wait(until: deadline) { break }
                }
            } else if afterSeq > 0 && smallJpegSeq == afterSeq {
                let deadline = Date(timeIntervalSinceNow: 0.35)
                while isRunning && smallJpegSeq == afterSeq {
                    if !jpegCond.wait(until: deadline) { break }
                }
            }
        }
        let jpg = isFs ? latestFsJPEG : latestSmallJPEG
        let seq = isFs ? fsJpegSeq : smallJpegSeq
        jpegCond.unlock()

        guard let frameData = jpg else {
            sendHTTP(fd, status: "503 Service Unavailable", contentType: "text/plain", body: Data("No frame yet".utf8))
            return
        }
        let header = "HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: \(frameData.count)\r\nX-Frame-Seq: \(seq)\r\nCache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
        _ = sendAll(fd, Data(header.utf8))
        _ = sendAll(fd, frameData)
    }

    private func serveBinaryFsStream(_ fd: Int32) {
        defer {
            lock.lock()
            fsStreamClients = max(0, fsStreamClients - 1)
            let left = fsStreamClients
            lock.unlock()
            Darwin.close(fd)
            fputs("[IS01TV] Native FS client disconnected (fsClients=\(left))\n", stderr)
            fflush(stderr)
        }

        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        let hdr = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nCache-Control: no-store\r\nPragma: no-cache\r\nConnection: close\r\n\r\n"
        guard sendAll(fd, Data(hdr.utf8)) else { return }

        lock.lock()
        fsStreamClients += 1
        let nowClients = fsStreamClients
        lock.unlock()
        fputs("[IS01TV] Native FS client connected (fsClients=\(nowClients))\n", stderr)
        fflush(stderr)

        var lastSeq: UInt64 = 0
        var zeroLen: UInt32 = 0
        let keepalive = withUnsafeBytes(of: &zeroLen) { Data($0) }

        while isRunning {
            jpegCond.lock()
            let deadline = Date(timeIntervalSinceNow: 1.0)
            while isRunning && fsJpegSeq == lastSeq {
                if !jpegCond.wait(until: deadline) { break }
            }
            let stillRunning = isRunning
            let jpg = latestFsJPEG
            let curSeq = fsJpegSeq
            jpegCond.unlock()

            if !stillRunning { break }
            if curSeq == lastSeq || jpg == nil {
                if !sendAll(fd, keepalive) { break }
                continue
            }
            guard let frameData = jpg else { continue }
            lastSeq = curSeq

            var beLen = UInt32(frameData.count).bigEndian
            let lenBytes = withUnsafeBytes(of: &beLen) { Data($0) }
            if !sendAll(fd, lenBytes) { break }
            if !sendAll(fd, frameData) { break }
        }
    }

    private func serveMJPEG(_ fd: Int32) {
        defer {
            lock.lock()
            streamClients = max(0, streamClients - 1)
            let left = streamClients
            lock.unlock()
            Darwin.close(fd)
            fputs("[IS01TV] LAN client disconnected (clients=\(left))\n", stderr)
            fflush(stderr)
        }

        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        let hdr = "HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-store, no-cache, must-revalidate\r\nPragma: no-cache\r\nConnection: close\r\n\r\n"
        guard sendAll(fd, Data(hdr.utf8)) else { return }

        lock.lock()
        streamClients += 1
        let nowClients = streamClients
        lock.unlock()
        fputs("[IS01TV] LAN client connected (clients=\(nowClients))\n", stderr)
        fflush(stderr)

        var lastSeq: UInt64 = 0
        while isRunning {
            jpegCond.lock()
            while isRunning && jpegSeq == lastSeq {
                _ = jpegCond.wait(until: Date(timeIntervalSinceNow: 1.0))
            }
            let stillRunning = isRunning
            let jpg = latestJPEG
            let curSeq = jpegSeq
            jpegCond.unlock()

            if !stillRunning { break }
            guard curSeq != lastSeq, let frameData = jpg else { continue }
            lastSeq = curSeq

            let partHdr = "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: \(frameData.count)\r\n\r\n"
            if !sendAll(fd, Data(partHdr.utf8)) { break }
            if !sendAll(fd, frameData) { break }
            if !sendAll(fd, Data("\r\n".utf8)) { break }
        }
    }

    private func serveAudioPCM(_ fd: Int32) {
        if audioHub.port <= 0 {
            sendHTTP(fd, status: "404 Not Found", contentType: "text/plain", body: Data("Audio stream disabled".utf8))
            Darwin.close(fd)
            return
        }

        let sub = audioHub.subscribe()
        defer {
            audioHub.unsubscribe(sub)
            Darwin.close(fd)
            fputs("[IS01TV] Audio client disconnected (audioClients=\(audioHub.clientCount))\n", stderr)
            fflush(stderr)
        }

        guard let pcmHdr = audioHub.waitForHeader(sub: sub, timeout: 3.5) else {
            sendHTTP(fd, status: "503 Service Unavailable", contentType: "text/plain", body: Data("Audio unavailable".utf8))
            return
        }

        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        let hdr = "HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nCache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
        guard sendAll(fd, Data(hdr.utf8)) else { return }
        guard sendAll(fd, pcmHdr) else { return }

        fputs("[IS01TV] Audio client connected (audioClients=\(audioHub.clientCount))\n", stderr)
        fflush(stderr)

        while isRunning && !sub.isClosed {
            if let chunk = sub.nextChunk(timeout: 1.0) {
                if !sendAll(fd, chunk) { break }
            }
        }
    }
}

// MARK: - VideoView (CAMetalLayer backed)

final class VideoView: NSView {
    weak var controller: AppController?
    let metalLayer = CAMetalLayer()

    override var acceptsFirstResponder: Bool { true }
    override var mouseDownCanMoveWindow: Bool { true }

    override func makeBackingLayer() -> CALayer {
        metalLayer.pixelFormat = .bgra8Unorm
        metalLayer.framebufferOnly = true
        metalLayer.isOpaque = true
        metalLayer.backgroundColor = NSColor.black.cgColor
        metalLayer.displaySyncEnabled = false
        return metalLayer
    }

    func updateDrawableSize() {
        let scale = window?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2.0
        metalLayer.contentsScale = scale
        let w = max(1, Int(round(bounds.width * scale)))
        let h = max(1, Int(round(bounds.height * scale)))
        metalLayer.drawableSize = CGSize(width: w, height: h)
    }

    override func setFrameSize(_ newSize: NSSize) {
        super.setFrameSize(newSize)
        updateDrawableSize()
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        updateDrawableSize()
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        return controller?.buildContextMenu()
    }

    override func rightMouseDown(with event: NSEvent) {
        if let menu = controller?.buildContextMenu() {
            NSMenu.popUpContextMenu(menu, with: event, for: self)
        } else {
            super.rightMouseDown(with: event)
        }
    }

    override func keyDown(with event: NSEvent) {
        guard let controller = controller else {
            super.keyDown(with: event)
            return
        }
        if !controller.handleKeyEvent(event) {
            super.keyDown(with: event)
        }
    }
}

// MARK: - AppController

final class AppController: NSObject, NSApplicationDelegate, NSWindowDelegate {
    var cfg: Config
    var window: NSWindow?
    var videoView: VideoView?
    var qrWindow: NSWindow?
    var renderer: MetalRenderer!
    var lanServer: LANStreamServer?

    var currentScalePercent: Double = 50.0
    var alwaysOnTop: Bool = false
    var borderless: Bool = false
    var currentQuality: QualityMode = .metalfx
    var currentChannel: Int = 27
    var audioEnabled: Bool = true

    private let frameLock = NSLock()
    private var shuttingDown: Bool = false
    private var latestYUV: Data?
    private var renderScheduled: Bool = false
    private var activeSockFD: Int32 = -1
    private var frameCount: Int = 0
    private var droppedCount: Int = 0
    private var gpuMsSum: Double = 0.0
    private var gpuMsCount: Int = 0

    private let renderQueue = DispatchQueue(label: "is01tv.metal.render", qos: .userInteractive)
    private let adbPath: String
    private var sigIntSrc: DispatchSourceSignal?
    private var sigTermSrc: DispatchSourceSignal?

    private let scalePresets: [Int] = [150, 100, 75, 50, 35]
    private let channelPresets: [(ch: Int, name: String)] = [
        (27, "NHK総合"),
        (26, "NHK Eテレ"),
        (25, "日本テレビ"),
        (24, "テレビ朝日"),
        (22, "TBS"),
        (23, "テレビ東京"),
        (21, "フジテレビ"),
        (16, "TOKYO MX"),
    ]

    init(cfg: Config) {
        self.cfg = cfg
        self.currentQuality = cfg.quality
        self.currentScalePercent = cfg.initScalePercent
        self.currentChannel = cfg.initChannel
        self.adbPath = findExecutable(["/opt/homebrew/bin/adb", "/usr/local/bin/adb", "/usr/bin/adb"])
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupSignalHandlers()

        renderer = MetalRenderer(
            inW: cfg.inWidth,
            inH: cfg.inHeight,
            renderW: cfg.renderWidth,
            renderH: cfg.renderHeight,
            aiModelPath: cfg.aiModelPath
        )

        lanServer = LANStreamServer(port: cfg.lanPort, audioPort: cfg.audioPort, controller: self)

        if cfg.headless {
            NSApp.setActivationPolicy(.prohibited)
            _ = lanServer?.start()
            fputs("[IS01TV] Started HEADLESS LAN server on port \(cfg.lanPort), inPort=\(cfg.port), ctrlPort=\(cfg.ctrlPort), ch=\(currentChannel), mode=\(currentQuality.rawValue)\n", stderr)
            fflush(stderr)
            startReceiver()
            return
        }

        let initW: CGFloat
        let initH: CGFloat
        if let iw = cfg.initWidth, let ih = cfg.initHeight {
            initW = CGFloat(iw)
            initH = CGFloat(ih)
            currentScalePercent = (Double(iw) / Double(cfg.renderWidth)) * 100.0
        } else {
            let f = CGFloat(cfg.initScalePercent / 100.0)
            initW = max(160, round(CGFloat(cfg.renderWidth) * f / 2.0) * 2.0)
            initH = max(90, round(CGFloat(cfg.renderHeight) * f / 2.0) * 2.0)
        }

        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]
        let rect = NSRect(x: 100, y: 100, width: initW, height: initH)
        let win = NSWindow(contentRect: rect, styleMask: style, backing: .buffered, defer: false)
        win.title = formattedTitle()
        win.backgroundColor = .black
        win.isOpaque = true
        win.isMovableByWindowBackground = true
        win.contentAspectRatio = NSSize(width: cfg.renderWidth, height: cfg.renderHeight)
        win.minSize = NSSize(width: 240, height: 135)
        win.delegate = self

        let vv = VideoView(frame: NSRect(x: 0, y: 0, width: initW, height: initH))
        vv.controller = self
        vv.wantsLayer = true
        vv.autoresizingMask = [.width, .height]
        vv.metalLayer.device = renderer.device

        win.contentView = vv
        vv.updateDrawableSize()
        win.center()
        win.makeFirstResponder(vv)
        win.makeKeyAndOrderFront(nil)

        self.window = win
        self.videoView = vv

        setupAppMenu()
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)

        if cfg.lanEnabled {
            _ = lanServer?.start()
        }

        fputs("[IS01TV] Started native Metal window \(Int(initW))x\(Int(initH)), port=\(cfg.port), ctrlPort=\(cfg.ctrlPort), ch=\(currentChannel), mode=\(currentQuality.rawValue), lan=\(cfg.lanEnabled ? cfg.lanPort : 0)\n", stderr)
        fflush(stderr)

        startReceiver()
    }

    private func setupSignalHandlers() {
        signal(SIGINT, SIG_IGN)
        signal(SIGTERM, SIG_IGN)
        let s1 = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        s1.setEventHandler { NSApp.terminate(nil) }
        s1.resume()
        let s2 = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        s2.setEventHandler { NSApp.terminate(nil) }
        s2.resume()
        sigIntSrc = s1
        sigTermSrc = s2
    }

    func setupAppMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "終了 (Q)", action: #selector(quitApp), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)
        NSApp.mainMenu = mainMenu
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return !cfg.headless
    }

    func applicationWillTerminate(_ notification: Notification) {
        lanServer?.stop()
        stopReceiver()
    }

    func windowDidResize(_ notification: Notification) {
        if let content = window?.contentView {
            currentScalePercent = (Double(content.bounds.width) / Double(cfg.renderWidth)) * 100.0
            videoView?.updateDrawableSize()
        }
    }

    func windowWillClose(_ notification: Notification) {
        if let closedWin = notification.object as? NSWindow, closedWin === qrWindow {
            qrWindow = nil
        }
    }

    // MARK: - Status JSON for LAN UI

    func statusJSON(clients: Int, audioClients: Int = 0) -> String {
        frameLock.lock()
        let ch = currentChannel
        let q = currentQuality.rawValue
        let aud = audioEnabled
        frameLock.unlock()
        let chName = channelPresets.first(where: { $0.ch == ch })?.name ?? "\(ch)ch"
        return "{\"ch\":\(ch),\"chName\":\"\(jsonEscape(chName))\",\"quality\":\"\(q)\",\"audio\":\(aud ? "true" : "false"),\"clients\":\(clients),\"ctrl\":\(cfg.ctrlPort > 0 ? "true" : "false"),\"micAudio\":\(cfg.audioPort > 0 ? "true" : "false"),\"audioClients\":\(audioClients)}"
    }

    // MARK: - Context Menu

    func buildContextMenu() -> NSMenu {
        let menu = NSMenu(title: "IS01TV")
        let curW = Int(round(videoView?.bounds.width ?? 0))

        for pct in scalePresets {
            let targetW = Int(round(Double(cfg.renderWidth) * Double(pct) / 100.0 / 2.0) * 2.0)
            let targetH = Int(round(Double(cfg.renderHeight) * Double(pct) / 100.0 / 2.0) * 2.0)
            let item = NSMenuItem(
                title: "サイズ: \(pct)% (\(targetW)×\(targetH))",
                action: #selector(onSelectScale(_:)),
                keyEquivalent: ""
            )
            item.target = self
            item.tag = pct
            if abs(curW - targetW) <= 4 {
                item.state = .on
            }
            menu.addItem(item)
        }

        menu.addItem(.separator())

        let qHdr = NSMenuItem(title: "画質モード (Mで切替)", action: nil, keyEquivalent: "")
        qHdr.isEnabled = false
        menu.addItem(qHdr)
        for (idx, q) in QualityMode.allCases.enumerated() {
            let item = NSMenuItem(
                title: q.label,
                action: #selector(onSelectQuality(_:)),
                keyEquivalent: ""
            )
            item.target = self
            item.tag = idx
            if q == currentQuality {
                item.state = .on
            }
            menu.addItem(item)
        }

        menu.addItem(.separator())

        let lanOn = lanServer?.isRunning ?? false
        let lanClients = lanServer?.clientCount ?? 0
        let lanTitle = lanOn ? "LAN 配信（スマホ視聴） (W) [\(lanClients)台]" : "LAN 配信（スマホ視聴） (W)"
        let lanItem = NSMenuItem(title: lanTitle, action: #selector(toggleLANStream), keyEquivalent: "")
        lanItem.target = self
        lanItem.state = lanOn ? .on : .off
        menu.addItem(lanItem)

        let qrItem = NSMenuItem(title: "LAN 視聴 URL / QR を表示", action: #selector(showLANQRWindow), keyEquivalent: "")
        qrItem.target = self
        qrItem.isEnabled = lanOn
        menu.addItem(qrItem)

        menu.addItem(.separator())

        let topItem = NSMenuItem(title: "最前面に固定 (F)", action: #selector(toggleAlwaysOnTop), keyEquivalent: "")
        topItem.target = self
        topItem.state = alwaysOnTop ? .on : .off
        menu.addItem(topItem)

        let bdrItem = NSMenuItem(title: "枠なし（タイトルバー非表示） (B)", action: #selector(toggleBorderless), keyEquivalent: "")
        bdrItem.target = self
        bdrItem.state = borderless ? .on : .off
        menu.addItem(bdrItem)

        menu.addItem(.separator())

        if cfg.ctrlPort > 0 {
            let hdr = NSMenuItem(title: "チャンネル直接選局", action: nil, keyEquivalent: "")
            hdr.isEnabled = false
            menu.addItem(hdr)
            for preset in channelPresets {
                let item = NSMenuItem(
                    title: "\(preset.name) (\(preset.ch)ch)",
                    action: #selector(onSelectChannel(_:)),
                    keyEquivalent: ""
                )
                item.target = self
                item.tag = preset.ch
                if preset.ch == currentChannel {
                    item.state = .on
                }
                menu.addItem(item)
            }
            menu.addItem(.separator())

            let chUp = NSMenuItem(title: "次のチャンネル (R)", action: #selector(channelUp), keyEquivalent: "")
            chUp.target = self
            menu.addItem(chUp)

            let chDown = NSMenuItem(title: "前のチャンネル (L)", action: #selector(channelDown), keyEquivalent: "")
            chDown.target = self
            menu.addItem(chDown)

            menu.addItem(.separator())

            let audItem = NSMenuItem(title: "音声出力（IS01本体） (A)", action: #selector(toggleAudio), keyEquivalent: "")
            audItem.target = self
            audItem.state = audioEnabled ? .on : .off
            menu.addItem(audItem)

            let volUp = NSMenuItem(title: "音量 ＋ (↑)", action: #selector(volumeUp), keyEquivalent: "")
            volUp.target = self
            menu.addItem(volUp)

            let volDown = NSMenuItem(title: "音量 − (↓)", action: #selector(volumeDown), keyEquivalent: "")
            volDown.target = self
            menu.addItem(volDown)

            let guide = NSMenuItem(title: "番組表.Gガイドを開く", action: #selector(openGuide), keyEquivalent: "")
            guide.target = self
            menu.addItem(guide)
        } else {
            let chUp = NSMenuItem(title: "次のチャンネル (R)", action: #selector(channelUp), keyEquivalent: "")
            chUp.target = self
            menu.addItem(chUp)

            let chDown = NSMenuItem(title: "前のチャンネル (L)", action: #selector(channelDown), keyEquivalent: "")
            chDown.target = self
            menu.addItem(chDown)

            let volUp = NSMenuItem(title: "音量 ＋", action: #selector(volumeUp), keyEquivalent: "")
            volUp.target = self
            menu.addItem(volUp)

            let volDown = NSMenuItem(title: "音量 −", action: #selector(volumeDown), keyEquivalent: "")
            volDown.target = self
            menu.addItem(volDown)

            let guide = NSMenuItem(title: "番組表.Gガイドを開く", action: #selector(openGuide), keyEquivalent: "")
            guide.target = self
            menu.addItem(guide)

            let launchTV = NSMenuItem(title: "IS01 ワンセグを起動", action: #selector(launchOneSeg), keyEquivalent: "")
            launchTV.target = self
            menu.addItem(launchTV)
        }

        menu.addItem(.separator())

        let quitItem = NSMenuItem(title: "終了 (Q)", action: #selector(quitApp), keyEquivalent: "")
        quitItem.target = self
        menu.addItem(quitItem)

        return menu
    }

    // MARK: - Actions

    @objc func toggleLANStream() {
        guard let srv = lanServer else { return }
        if srv.isRunning {
            srv.stop()
            qrWindow?.close()
            qrWindow = nil
        } else {
            if srv.start() {
                showLANQRWindow()
            } else {
                let alert = NSAlert()
                alert.messageText = "LAN 配信を開始できませんでした"
                alert.informativeText = "ポート \(cfg.lanPort) が使用中の可能性があります。"
                alert.alertStyle = .warning
                alert.runModal()
            }
        }
    }

    private func makeQRCodeImage(_ text: String, size: CGFloat = 220) -> NSImage? {
        guard let filter = CIFilter(name: "CIQRCodeGenerator") else { return nil }
        filter.setValue(Data(text.utf8), forKey: "inputMessage")
        filter.setValue("M", forKey: "inputCorrectionLevel")
        guard let ciImg = filter.outputImage else { return nil }
        let scale = max(4.0, floor(size / max(ciImg.extent.width, 1.0)))
        let scaled = ciImg.transformed(by: CGAffineTransform(scaleX: scale, y: scale))
        let rep = NSCIImageRep(ciImage: scaled)
        let nsImg = NSImage(size: rep.size)
        nsImg.addRepresentation(rep)
        return nsImg
    }

    @objc func showLANQRWindow() {
        guard let srv = lanServer, srv.isRunning else { return }
        let addrs = detectLANAddresses()
        let urlStr = "http://\(addrs.primary):\(cfg.lanPort)/"
        let altURLs = addrs.others.map { "http://\($0):\(cfg.lanPort)/" }

        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 320, height: 340 + (altURLs.isEmpty ? 0 : 28)),
            styleMask: [.titled, .closable, .utilityWindow],
            backing: .buffered,
            defer: false
        )
        panel.title = "スマホ視聴 (LAN 配信中)"
        panel.level = .floating
        panel.isReleasedWhenClosed = false
        panel.delegate = self

        let content = NSView(frame: panel.contentView!.bounds)
        content.autoresizingMask = [.width, .height]

        let imgView = NSImageView(frame: NSRect(x: 50, y: content.bounds.height - 240, width: 220, height: 220))
        imgView.imageScaling = .scaleProportionallyUpOrDown
        if let qr = makeQRCodeImage(urlStr, size: 220) {
            imgView.image = qr
        }
        content.addSubview(imgView)

        let urlField = NSTextField(labelWithString: urlStr)
        urlField.isSelectable = true
        urlField.alignment = .center
        urlField.font = NSFont.monospacedSystemFont(ofSize: 15, weight: .semibold)
        urlField.frame = NSRect(x: 12, y: content.bounds.height - 274, width: 296, height: 24)
        content.addSubview(urlField)

        if !altURLs.isEmpty {
            let altField = NSTextField(labelWithString: "別経路: " + altURLs.joined(separator: " / "))
            altField.isSelectable = true
            altField.alignment = .center
            altField.textColor = .secondaryLabelColor
            altField.font = NSFont.systemFont(ofSize: 11)
            altField.frame = NSRect(x: 12, y: content.bounds.height - 296, width: 296, height: 18)
            content.addSubview(altField)
        }

        let hint = NSTextField(labelWithString: "同じ Wi-Fi のスマホで QR を読み取るか\nブラウザで上の URL を開いてください")
        hint.alignment = .center
        hint.textColor = .secondaryLabelColor
        hint.font = NSFont.systemFont(ofSize: 12)
        hint.frame = NSRect(x: 16, y: 16, width: 288, height: 36)
        content.addSubview(hint)

        panel.contentView = content
        panel.center()
        qrWindow?.close()
        qrWindow = panel
        panel.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc func onSelectScale(_ sender: NSMenuItem) {
        applyScale(percent: Double(sender.tag))
    }

    @objc func onSelectQuality(_ sender: NSMenuItem) {
        let all = QualityMode.allCases
        if sender.tag >= 0 && sender.tag < all.count {
            setQuality(all[sender.tag])
        }
    }

    func setQuality(_ q: QualityMode) {
        frameLock.lock()
        let prev = currentQuality
        currentQuality = q
        gpuMsSum = 0.0
        gpuMsCount = 0
        frameLock.unlock()

        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.window?.title = self.formattedTitle()
        }
        if prev == .ai && q != .ai {
            renderQueue.async { [weak self] in
                self?.renderer.releaseAIEngine()
            }
        }
        fputs("[IS01TV] Quality -> \(q.rawValue)\n", stderr)
        fflush(stderr)
    }

    func cycleQuality() {
        let all = QualityMode.allCases
        let idx = all.firstIndex(of: currentQuality) ?? 0
        setQuality(all[(idx + 1) % all.count])
    }

    func applyScale(percent: Double) {
        guard let win = window else { return }
        let targetW = max(160.0, round(Double(cfg.renderWidth) * percent / 100.0 / 2.0) * 2.0)
        let targetH = max(90.0, round(Double(cfg.renderHeight) * percent / 100.0 / 2.0) * 2.0)
        let newContentSize = NSSize(width: targetW, height: targetH)

        let oldFrame = win.frame
        let topLeft = NSPoint(x: oldFrame.minX, y: oldFrame.maxY)
        let newFrameSize = win.frameRect(forContentRect: NSRect(origin: .zero, size: newContentSize)).size
        var newFrame = NSRect(
            x: topLeft.x,
            y: topLeft.y - newFrameSize.height,
            width: newFrameSize.width,
            height: newFrameSize.height
        )
        if let screen = win.screen?.visibleFrame {
            if newFrame.maxX > screen.maxX { newFrame.origin.x = max(screen.minX, screen.maxX - newFrame.width) }
            if newFrame.minY < screen.minY { newFrame.origin.y = screen.minY }
        }
        win.setFrame(newFrame, display: true, animate: false)
        videoView?.updateDrawableSize()
        currentScalePercent = percent
        fputs("[IS01TV] Resized to \(Int(percent))% (\(Int(targetW))x\(Int(targetH)))\n", stderr)
        fflush(stderr)
    }

    @objc func toggleAlwaysOnTop() {
        alwaysOnTop.toggle()
        window?.level = alwaysOnTop ? .floating : .normal
    }

    @objc func toggleBorderless() {
        guard let win = window else { return }
        borderless.toggle()
        let contentRectOnScreen = win.contentRect(forFrameRect: win.frame)
        let newStyle: NSWindow.StyleMask = borderless
            ? [.borderless, .resizable]
            : [.titled, .closable, .miniaturizable, .resizable]
        win.styleMask = newStyle
        win.title = formattedTitle()
        win.isMovableByWindowBackground = true
        win.contentAspectRatio = NSSize(width: cfg.renderWidth, height: cfg.renderHeight)
        let newFrame = win.frameRect(forContentRect: contentRectOnScreen)
        win.setFrame(newFrame, display: true)
        videoView?.updateDrawableSize()
        if let vv = videoView { win.makeFirstResponder(vv) }
        win.makeKeyAndOrderFront(nil)
    }

    @objc func channelUp() {
        if cfg.ctrlPort > 0 {
            let idx = channelPresets.firstIndex(where: { $0.ch == currentChannel }) ?? 0
            let nextIdx = (idx + 1) % channelPresets.count
            selectDirectChannel(channelPresets[nextIdx].ch)
        } else {
            sendAdbKey(46)
        }
    }

    @objc func channelDown() {
        if cfg.ctrlPort > 0 {
            let idx = channelPresets.firstIndex(where: { $0.ch == currentChannel }) ?? 0
            let prevIdx = (idx - 1 + channelPresets.count) % channelPresets.count
            selectDirectChannel(channelPresets[prevIdx].ch)
        } else {
            sendAdbKey(40)
        }
    }

    @objc func onSelectChannel(_ sender: NSMenuItem) {
        selectDirectChannel(sender.tag)
    }

    func formattedTitle() -> String {
        let base: String
        if cfg.ctrlPort > 0 {
            if let preset = channelPresets.first(where: { $0.ch == currentChannel }) {
                base = "\(cfg.title) - \(preset.name) (\(currentChannel)ch)"
            } else {
                base = "\(cfg.title) - \(currentChannel)ch"
            }
        } else {
            base = cfg.title
        }
        return base + currentQuality.titleBadge
    }

    func selectDirectChannel(_ ch: Int) {
        guard cfg.ctrlPort > 0, ch >= 13, ch <= 62 else { return }
        frameLock.lock()
        currentChannel = ch
        frameLock.unlock()

        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            self.window?.title = self.formattedTitle()
        }
        fputs("[IS01TV] Direct tuning -> \(ch)ch\n", stderr)
        fflush(stderr)
        let port = cfg.ctrlPort
        DispatchQueue.global(qos: .userInitiated).async {
            let resp = Self.sendControlCommand(port: port, command: "ch \(ch)\n")
            fputs("[IS01TV] Direct tune \(ch)ch resp=\(resp)\n", stderr)
            fflush(stderr)
        }
    }

    func setAudio(_ on: Bool) {
        frameLock.lock()
        audioEnabled = on
        frameLock.unlock()

        fputs("[IS01TV] Audio -> \(on ? "ON" : "OFF")\n", stderr)
        fflush(stderr)
        guard cfg.ctrlPort > 0 else { return }
        let port = cfg.ctrlPort
        DispatchQueue.global(qos: .userInitiated).async {
            let resp = Self.sendControlCommand(port: port, command: "audio \(on ? 1 : 0)\n")
            fputs("[IS01TV] Audio cmd resp=\(resp)\n", stderr)
            fflush(stderr)
        }
    }

    @objc func toggleAudio() {
        frameLock.lock()
        let next = !audioEnabled
        frameLock.unlock()
        setAudio(next)
    }

    static func sendControlCommand(port: Int, command: String) -> String {
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return "ERR_SOCKET" }
        defer { Darwin.close(fd) }

        var tv = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = UInt16(port).bigEndian
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

        let cr = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { saPtr in
                Darwin.connect(fd, saPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard cr == 0 else { return "ERR_CONNECT" }

        let bytes = Array(command.utf8)
        let sent = bytes.withUnsafeBytes { raw in
            Darwin.send(fd, raw.baseAddress, bytes.count, 0)
        }
        guard sent > 0 else { return "ERR_SEND" }

        var rbuf = [UInt8](repeating: 0, count: 64)
        let rn = Darwin.recv(fd, &rbuf, rbuf.count - 1, 0)
        if rn > 0 {
            return String(decoding: rbuf[0..<rn], as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return "ERR_RECV"
    }

    @objc func volumeUp() { sendAdbKey(24) }
    @objc func volumeDown() { sendAdbKey(25) }

    @objc func openGuide() {
        if let url = URL(string: "https://bangumi.org/epg/td") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc func launchOneSeg() {
        DispatchQueue.global(qos: .utility).async { [adbPath = self.adbPath, serial = self.cfg.serial] in
            Self.runCommand(adbPath, (serial.isEmpty ? [] : ["-s", serial]) + ["shell", "input keyevent 82"])
            Self.runCommand(adbPath, (serial.isEmpty ? [] : ["-s", serial]) + ["shell", "am start -n jp.co.fsi.fs1seg.app/.tvapplication.tvplayer.TVPlayer"])
        }
    }

    @objc func quitApp() {
        NSApp.terminate(nil)
    }

    func sendAdbKey(_ keycode: Int) {
        DispatchQueue.global(qos: .utility).async { [adbPath = self.adbPath, serial = self.cfg.serial] in
            Self.runCommand(adbPath, (serial.isEmpty ? [] : ["-s", serial]) + ["shell", "input keyevent \(keycode)"])
        }
    }

    static func runCommand(_ exe: String, _ args: [String]) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        do {
            try p.run()
            p.waitUntilExit()
        } catch {
            fputs("[IS01TV] Command failed: \(exe) \(error)\n", stderr)
            fflush(stderr)
        }
    }

    func handleKeyEvent(_ event: NSEvent) -> Bool {
        switch event.keyCode {
        case 124: channelUp(); return true    // Right Arrow
        case 123: channelDown(); return true  // Left Arrow
        case 126: volumeUp(); return true     // Up Arrow
        case 125: volumeDown(); return true   // Down Arrow
        default: break
        }
        guard let chars = event.charactersIgnoringModifiers?.lowercased() else { return false }
        switch chars {
        case "1": applyScale(percent: 100); return true
        case "2": applyScale(percent: 75); return true
        case "3": applyScale(percent: 50); return true
        case "4": applyScale(percent: 35); return true
        case "5": applyScale(percent: 150); return true
        case "m": cycleQuality(); return true
        case "a": toggleAudio(); return true
        case "w": toggleLANStream(); return true
        case "f": toggleAlwaysOnTop(); return true
        case "b": toggleBorderless(); return true
        case "r": channelUp(); return true
        case "l": channelDown(); return true
        case "q": quitApp(); return true
        default: return false
        }
    }

    // MARK: - Low-latency Direct TCP Receiver

    private func startReceiver() {
        DispatchQueue.global(qos: .userInteractive).async { [weak self] in
            self?.receiveLoop()
        }
    }

    private func stopReceiver() {
        frameLock.lock()
        shuttingDown = true
        let fd = activeSockFD
        activeSockFD = -1
        frameLock.unlock()
        if fd >= 0 {
            Darwin.shutdown(fd, SHUT_RDWR)
            Darwin.close(fd)
        }
    }

    private func isRunning() -> Bool {
        frameLock.lock()
        defer { frameLock.unlock() }
        return !shuttingDown
    }

    private func readExact(fd: Int32, into buf: inout Data, count: Int) -> Bool {
        var offset = 0
        var ok = true
        buf.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { ok = false; return }
            while offset < count {
                let r = Darwin.read(fd, base.advanced(by: offset), count - offset)
                if r > 0 {
                    offset += r
                } else if r == 0 {
                    ok = false
                    break
                } else {
                    if errno == EINTR { continue }
                    ok = false
                    break
                }
            }
        }
        return ok && offset == count
    }

    private func receiveLoop() {
        let frameBytes = cfg.inWidth * cfg.inHeight * 3 / 2
        var curBuf = Data(count: frameBytes)
        var drainBuf = Data(count: frameBytes)

        while isRunning() {
            let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
            if fd < 0 {
                Thread.sleep(forTimeInterval: 0.4)
                continue
            }

            var one: Int32 = 1
            setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
            var tv = timeval(tv_sec: 5, tv_usec: 0)
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

            var addr = sockaddr_in()
            addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            addr.sin_family = sa_family_t(AF_INET)
            addr.sin_port = UInt16(cfg.port).bigEndian
            addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))

            let cr = withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { saPtr in
                    Darwin.connect(fd, saPtr, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            if cr != 0 {
                Darwin.close(fd)
                Thread.sleep(forTimeInterval: 0.4)
                continue
            }

            frameLock.lock()
            if shuttingDown {
                frameLock.unlock()
                Darwin.close(fd)
                break
            }
            activeSockFD = fd
            frameLock.unlock()

            while isRunning() {
                if !readExact(fd: fd, into: &curBuf, count: frameBytes) {
                    break
                }

                var droppedHere = 0
                while isRunning() {
                    var avail: Int32 = 0
                    let ir = Darwin.ioctl(fd, kFIONREAD, &avail)
                    if ir == 0 && Int(avail) >= frameBytes {
                        if !readExact(fd: fd, into: &drainBuf, count: frameBytes) {
                            break
                        }
                        swap(&curBuf, &drainBuf)
                        droppedHere += 1
                    } else {
                        break
                    }
                }

                let frameCopy = curBuf
                var shouldDispatch = false
                frameLock.lock()
                if latestYUV != nil {
                    droppedCount += 1
                }
                droppedCount += droppedHere
                latestYUV = frameCopy
                if !renderScheduled {
                    renderScheduled = true
                    shouldDispatch = true
                }
                frameLock.unlock()

                if shouldDispatch {
                    renderQueue.async { [weak self] in
                        self?.drainRender()
                    }
                }
            }

            frameLock.lock()
            if activeSockFD == fd { activeSockFD = -1 }
            frameLock.unlock()
            Darwin.close(fd)

            if isRunning() {
                Thread.sleep(forTimeInterval: 0.4)
            }
        }
    }

    private func drainRender() {
        while isRunning() {
            frameLock.lock()
            guard let yuv = latestYUV else {
                renderScheduled = false
                frameLock.unlock()
                return
            }
            latestYUV = nil
            let q = currentQuality
            frameLock.unlock()

            let needRB = lanServer?.hasClients ?? false
            // In headless mode, skip GPU work completely when no smartphone is watching.
            if cfg.headless && !needRB {
                frameLock.lock()
                frameCount += 1
                frameLock.unlock()
                continue
            }

            let res = renderer.renderFrame(
                yuv: yuv,
                layer: videoView?.metalLayer,
                mode: q,
                needReadback: needRB
            )
            if let bgra = res.bgraData, res.width > 0, res.height > 0 {
                lanServer?.submitFrame(bgra: bgra, width: res.width, height: res.height, quality: q)
            }

            frameLock.lock()
            frameCount += 1
            let fc = frameCount
            let drops = droppedCount
            if res.gpuMs > 0 {
                gpuMsSum += res.gpuMs
                gpuMsCount += 1
            }
            let avgMs = gpuMsCount > 0 ? gpuMsSum / Double(gpuMsCount) : 0.0
            let logNow = (fc == 1 || fc % 100 == 0)
            if fc % 100 == 0 {
                gpuMsSum = 0.0
                gpuMsCount = 0
            }
            frameLock.unlock()

            if logNow {
                let cli = lanServer?.clientCount ?? 0
                fputs(String(format: "[IS01TV] frame=%d mode=%@ gpu_ms=%.2f dropped=%d lan_clients=%d\n", fc, q.rawValue, avgMs, drops, cli), stderr)
                fflush(stderr)
            }
        }
    }
}

signal(SIGPIPE, SIG_IGN)
let cfg = parseArgs()
let app = NSApplication.shared
let controller = AppController(cfg: cfg)
app.delegate = controller
app.run()
