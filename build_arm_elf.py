#!/usr/bin/env python3
"""
Compile fbstream.c with clang (--target=armv7-none-linux-gnueabi) and pack
the relocatable object into a tiny static ARMv7 Linux ELF32 executable.
Fails hard if any undefined symbol or unhandled relocation exists.
"""
import os
import stat
import struct
import subprocess
import sys

DIR = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(DIR, sys.argv[1]) if len(sys.argv) >= 3 else os.path.join(DIR, "fbstream.c")
OBJ = os.path.splitext(SRC)[0] + ".o"
OUT = os.path.join(DIR, sys.argv[2]) if len(sys.argv) >= 3 else os.path.join(DIR, "fbstream")

BASE_VADDR = 0x00010000
HDR_SIZE = 52 + 32  # ELF32 header (52B) + 1 program header (32B)
CODE_OFFSET = 0x100
CODE_VADDR = BASE_VADDR + CODE_OFFSET


def compile_obj():
    cmd = [
        "/usr/bin/clang",
        "--target=armv7-none-linux-gnueabi",
        "-marm",
        "-O2",
        "-Wall",
        "-Wextra",
        "-nostdlib",
        "-fno-builtin",
        "-fno-stack-protector",
        "-fno-asynchronous-unwind-tables",
        "-fno-unwind-tables",
        "-fomit-frame-pointer",
        "-ffunction-sections",
        "-c",
        SRC,
        "-o",
        OBJ,
    ]
    print("Compiling:", " ".join(cmd))
    subprocess.check_call(cmd)


def parse_elf32(data):
    ident = data[:16]
    assert ident[:4] == b"\x7fELF" and ident[4] == 1 and ident[5] == 1, "Not ELF32 LE"
    e_type, e_machine, e_version, e_entry, e_phoff, e_shoff, e_flags, e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(
        "<HHIIIIIHHHHHH", data, 16
    )
    assert e_machine == 40, f"Expected EM_ARM (40), got {e_machine}"
    shstr_sh = struct.unpack_from("<IIIIIIIIII", data, e_shoff + e_shstrndx * e_shentsize)
    shstr_off = shstr_sh[4]

    sections = []
    by_name = {}
    for i in range(e_shnum):
        sh = struct.unpack_from("<IIIIIIIIII", data, e_shoff + i * e_shentsize)
        name_end = data.find(b"\0", shstr_off + sh[0])
        name = data[shstr_off + sh[0]:name_end].decode("latin1")
        sec = {
            "index": i,
            "name": name,
            "type": sh[1],
            "flags": sh[2],
            "addr": sh[3],
            "offset": sh[4],
            "size": sh[5],
            "link": sh[6],
            "info": sh[7],
            "align": sh[8],
            "entsize": sh[9],
            "data": b"" if sh[1] == 8 else data[sh[4]:sh[4] + sh[5]],
        }
        sections.append(sec)
        by_name[name] = sec
    return sections, by_name


def pack_elf():
    with open(OBJ, "rb") as f:
        data = f.read()
    sections, by_name = parse_elf32(data)

    # Check symbols
    symtab = by_name[".symtab"]
    strtab = sections[symtab["link"]]["data"]
    syms = []
    for off in range(0, symtab["size"], symtab["entsize"]):
        st_name, st_value, st_size, st_info, st_other, st_shndx = struct.unpack_from(
            "<IIIBBH", symtab["data"], off
        )
        end = strtab.find(b"\0", st_name)
        name = strtab[st_name:end].decode("latin1")
        syms.append((name, st_value, st_size, st_info, st_shndx))

    # Gather allocatable code/rodata sections, placing .text.entry first.
    alloc_secs = []
    for s in sections:
        if s["flags"] & 2 and s["size"] > 0:  # SHF_ALLOC
            if s["type"] == 8:
                raise RuntimeError(f"Unexpected SHT_NOBITS (.bss) section: {s['name']}")
            if s["name"].startswith(".ARM.exidx") or s["name"].startswith(".ARM.extab"):
                continue
            if not s["name"].startswith(".text"):
                raise RuntimeError(f"Unexpected non-.text alloc section: {s['name']} ({s['size']}B)")
            alloc_secs.append(s)

    alloc_secs.sort(key=lambda s: (0 if s["name"] == ".text.entry" else 1, s["index"]))

    blob = bytearray()
    sec_vaddr = {}
    for s in alloc_secs:
        align = max(4, s["align"])
        while (len(blob) % align) != 0:
            blob.append(0)
        sec_vaddr[s["index"]] = CODE_VADDR + len(blob)
        blob.extend(s["data"])

    print("Placed sections:")
    for s in alloc_secs:
        print(f"  {s['name']:20s} vaddr=0x{sec_vaddr[s['index']]:08x} size={s['size']}")

    def sym_addr(idx):
        name, val, _, _, shndx = syms[idx]
        if shndx == 0 or shndx >= 0xfff0:
            raise RuntimeError(f"Undefined or special symbol referenced: '{name}' (shndx=0x{shndx:x})")
        if shndx not in sec_vaddr:
            raise RuntimeError(f"Symbol '{name}' in unplaced section index {shndx}")
        return sec_vaddr[shndx] + val

    # Check for undefined global symbols (even if unreferenced, report nicely)
    for name, val, _, st_info, shndx in syms:
        if shndx == 0 and name:
            raise RuntimeError(f"Undefined symbol in object: '{name}'")

    # Apply relocations (only ARM branch R_ARM_JUMP24=29 / R_ARM_CALL=28 / R_ARM_PC24=1)
    for s in sections:
        if s["type"] == 9:  # SHT_REL
            target_sec_idx = s["info"]
            if target_sec_idx not in sec_vaddr:
                if sections[target_sec_idx]["name"].startswith(".ARM."):
                    continue
                raise RuntimeError(f"Relocation for unplaced section {sections[target_sec_idx]['name']}")
            target_base = sec_vaddr[target_sec_idx] - CODE_VADDR
            for off in range(0, s["size"], s["entsize"]):
                r_offset, r_info = struct.unpack_from("<II", s["data"], off)
                r_sym = r_info >> 8
                r_type = r_info & 0xff
                P = CODE_VADDR + target_base + r_offset
                S = sym_addr(r_sym)
                sym_name = syms[r_sym][0]
                if r_type in (1, 28, 29):  # R_ARM_PC24, R_ARM_CALL, R_ARM_JUMP24
                    insn = struct.unpack_from("<I", blob, target_base + r_offset)[0]
                    addend = insn & 0x00ffffff
                    if addend & 0x00800000:
                        addend -= 0x01000000
                    addend <<= 2
                    disp = (S + addend - P)
                    if disp & 3:
                        raise RuntimeError(f"Unaligned branch displacement for {sym_name}")
                    imm24 = disp >> 2
                    if not (-0x800000 <= imm24 <= 0x7fffff):
                        raise RuntimeError(f"Branch out of range for {sym_name}")
                    new_insn = (insn & 0xff000000) | (imm24 & 0x00ffffff)
                    struct.pack_into("<I", blob, target_base + r_offset, new_insn)
                else:
                    raise RuntimeError(f"Unsupported relocation type {r_type} for symbol '{sym_name}' at 0x{P:08x}")

    entry_vaddr = None
    for idx, (name, val, _, _, shndx) in enumerate(syms):
        if name == "_start":
            entry_vaddr = sym_addr(idx)
            break
    if entry_vaddr is None:
        raise RuntimeError("_start symbol not found")

    total_size = CODE_OFFSET + len(blob)
    out = bytearray(total_size)

    # ELF32 Header (52 bytes)
    e_ident = b"\x7fELF\x01\x01\x01\x00" + b"\x00" * 8
    e_flags = 0x05000002  # EF_ARM_EABI_VER5 | EF_ARM_HASENTRY
    struct.pack_into(
        "<16sHHIIIIIHHHHHH",
        out,
        0,
        e_ident,
        2,              # ET_EXEC
        40,             # EM_ARM
        1,              # EV_CURRENT
        entry_vaddr,
        52,             # e_phoff
        0,              # e_shoff
        e_flags,
        52,             # e_ehsize
        32,             # e_phentsize
        1,              # e_phnum
        40,             # e_shentsize
        0,              # e_shnum
        0,              # e_shstrndx
    )

    # Single PT_LOAD segment covering header + code (R | X)
    struct.pack_into(
        "<IIIIIIII",
        out,
        52,
        1,              # PT_LOAD
        0,              # p_offset
        BASE_VADDR,     # p_vaddr
        BASE_VADDR,     # p_paddr
        total_size,     # p_filesz
        total_size,     # p_memsz
        5,              # PF_R | PF_X
        0x1000,         # p_align
    )

    out[CODE_OFFSET:CODE_OFFSET + len(blob)] = blob

    with open(OUT, "wb") as f:
        f.write(out)
    os.chmod(OUT, os.stat(OUT).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"Built {OUT}: {len(out)} bytes, entry=0x{entry_vaddr:08x}")


if __name__ == "__main__":
    compile_obj()
    pack_elf()
