#!/usr/bin/env python3
"""Export realesr_general_x4v3.onnx (SRVGGNetCompact) weights to a flat FP16 binary.

Zero external dependencies beyond stdlib + numpy.
Layout:
  Header (16 bytes): magic="SRVG", u32 version=1, u32 num_convs=34, u32 num_feats=64
  For each conv i = 0..33 (followed by PRelu slope for i < 33):
    weight: HWIO [3, 3, Cin, Cout] float16
    bias:   [Cout] float16
    slope:  [64] float16  (only for i < 33)
"""
import os
import struct
import sys
from pathlib import Path
import numpy as np


def read_varint(buf, pos):
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def parse_fields(buf):
    pos = 0
    n = len(buf)
    out = []
    while pos < n:
        tag, pos = read_varint(buf, pos)
        fn = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, pos = read_varint(buf, pos)
            out.append((fn, wt, v))
        elif wt == 2:
            ln, pos = read_varint(buf, pos)
            out.append((fn, wt, buf[pos : pos + ln]))
            pos += ln
        elif wt == 1:
            out.append((fn, wt, buf[pos : pos + 8]))
            pos += 8
        elif wt == 5:
            out.append((fn, wt, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"Unsupported wire type {wt} at {pos}")
    return out


def parse_tensor(raw_msg):
    dims = []
    dtype = 0
    name = ""
    raw_data = b""
    float_data = []
    for fn, wt, v in parse_fields(raw_msg):
        if fn == 1:
            dims.append(v)
        elif fn == 2:
            dtype = v
        elif fn == 4:
            if wt == 2:
                float_data.extend(struct.unpack(f"<{len(v)//4}f", v))
            elif wt == 5:
                float_data.append(struct.unpack("<f", v)[0])
        elif fn == 8:
            name = v.decode("utf-8")
        elif fn == 9:
            raw_data = v
    if dtype != 1:
        raise ValueError(f"Tensor {name} expected FP32 (dtype=1), got {dtype}")
    if raw_data:
        arr = np.frombuffer(raw_data, dtype=np.float32).copy()
    else:
        arr = np.array(float_data, dtype=np.float32)
    return name, arr.reshape(dims)


def main():
    in_path = (
        sys.argv[1]
        if len(sys.argv) >= 2
        else str(Path(__file__).resolve().parent / "models" / "realesr_general_x4v3.onnx")
    )
    out_path = (
        sys.argv[2]
        if len(sys.argv) >= 3
        else str(Path(__file__).resolve().parent / "models" / "realesr_general_x4v3.fp16.bin")
    )

    data = open(in_path, "rb").read()
    model_fields = parse_fields(data)
    graph = [v for fn, _, v in model_fields if fn == 7][0]
    gfields = parse_fields(graph)

    inits = {}
    for fn, _, v in gfields:
        if fn == 5:
            nm, arr = parse_tensor(v)
            inits[nm] = arr

    nodes = []
    for fn, _, v in gfields:
        if fn == 1:
            nf = parse_fields(v)
            op = [x.decode() for f, _, x in nf if f == 4][0]
            nm = [x.decode() for f, _, x in nf if f == 3]
            inps = [x.decode() for f, _, x in nf if f == 1]
            nodes.append((op, nm[0] if nm else "", inps))

    conv_nodes = [nd for nd in nodes if nd[0] == "Conv"]
    prelu_nodes = [nd for nd in nodes if nd[0] == "PRelu"]
    assert len(conv_nodes) == 34, f"Expected 34 Conv nodes, got {len(conv_nodes)}"
    assert len(prelu_nodes) == 33, f"Expected 33 PRelu nodes, got {len(prelu_nodes)}"

    buf = bytearray()
    num_convs = len(conv_nodes)
    num_feats = 64
    buf.extend(struct.pack("<4sIII", b"SRVG", 1, num_convs, num_feats))

    total_elems = 0
    for i, (_, cname, cinps) in enumerate(conv_nodes):
        w_oihw = inits[cinps[1]]
        b = inits[cinps[2]]
        expected_cin = 3 if i == 0 else num_feats
        expected_cout = 48 if i == num_convs - 1 else num_feats
        assert w_oihw.shape == (expected_cout, expected_cin, 3, 3), f"{cname}: {w_oihw.shape}"
        assert b.shape == (expected_cout,), f"{cname} bias: {b.shape}"

        w_hwio = np.ascontiguousarray(np.transpose(w_oihw, (2, 3, 1, 0)), dtype=np.float16)
        b_fp16 = np.ascontiguousarray(b, dtype=np.float16)
        buf.extend(w_hwio.tobytes())
        buf.extend(b_fp16.tobytes())
        total_elems += w_hwio.size + b_fp16.size

        if i < num_convs - 1:
            _, pname, pinps = prelu_nodes[i]
            slope = inits[pinps[1]].reshape(num_feats)
            s_fp16 = np.ascontiguousarray(slope, dtype=np.float16)
            buf.extend(s_fp16.tobytes())
            total_elems += s_fp16.size

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(buf)

    print(f"Exported {out_path}: {len(buf)} bytes ({total_elems} FP16 params, {num_convs} convs, {len(prelu_nodes)} prelus)")


if __name__ == "__main__":
    main()
