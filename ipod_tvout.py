#!/usr/bin/env python3
"""Offline experimental iPod Video TV-out research tool. Never flashes devices."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    sha256: str
    size: int
    osos: int
    osos_size: int
    present: int
    compose: int
    packet: int
    startup: int
    startup_literal: int
    gencmd: int
    photo_mode: int
    photo_dac: int
    marker: int


PROFILES = (
    Profile('5.5G Linka 1.3', 'e7e45a16adfd2b1f194ebfaa41e7fe6106e56a7faff438b19edae3a2916eb145',
            0xd43000, 0x5000, 0x736000, 0x169f44, 0x28bb6c, 0x28bb88,
            0x1b5390, 0x1081e0d4, 0x28c664, 0x1cc7b8, 0x1cc6f0, 0x73a8c0),
    Profile('5G supplied image', '836682d52b994dabe38ccbf411af9c0ab8e04634d5ec6afbe73a479554cbcd95',
            0xd32200, 0x4600, 0x727400, 0x164100, 0x281364, 0x281380,
            0x1ad0a0, 0x1081e0d0, 0x281e5c, 0x1c4370, 0x1c42a8, 0x72b8e8),
)


def word(data, offset):
    return struct.unpack_from('<I', data, offset)[0]


def put(data, offset, value):
    struct.pack_into('<I', data, offset, value)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checksum(data, p):
    return sum(data[p.osos:p.osos + p.osos_size]) & 0xffffffff


def validate(data):
    digest = sha(data)
    p = next((p for p in PROFILES if digest == p.sha256), None)
    require(p is not None, f'Unsupported exact input SHA-256: {digest}. No changes made.')
    require(len(data) == p.size, 'Size mismatch')
    require(data[0x100:0x104] == b']ih[', 'Unexpected container header')
    require(data[0x4200:0x4208] == b'!ATAsoso', 'Unexpected directory entry')
    require(word(data, 0x4210) == p.osos_size, 'Unexpected OSOS length')
    require(word(data, 0x4214) == 0x10000000, 'Unexpected OSOS load address')
    require(word(data, 0x421c) == checksum(data, p), 'OSOS checksum mismatch')
    require(word(data, p.osos) == 0xea00007a, 'Unexpected ARM reset vector')
    require(word(data, p.startup) == 0xe59f1018, 'Unexpected startup hook instruction')
    require(word(data, p.startup + 0x20) == p.startup_literal, 'Unexpected startup literal')
    require(word(data, p.packet) == 0xe58d1028, 'Unexpected display packet instruction')
    require(word(data, p.packet + 4) == 0xe58d202c, 'Unexpected display packet context')
    require(word(data, p.compose + 0x74) == 0xe3a01003, 'Unexpected display opcode')
    require(word(data, p.photo_mode + 0x34) == 0xe3a03002, 'Unexpected TV display ID')
    require(word(data, p.marker) == 0xaa55aa55, 'Unexpected end marker')
    require(not any(data[p.marker+4:p.osos+p.osos_size]), 'Tail is not zero-filled')
    require(b'display_control %d dac=1 encoding=%d\x00' in data[p.osos:p.osos+p.osos_size],
            'Expected TV-control format absent')
    return p


def branch(at, target, link=False, condition=14):
    delta = target - (at + 8)
    require(delta % 4 == 0 and -(1 << 25) <= delta < (1 << 25), 'ARM branch is out of range')
    return (condition << 28) | (0x0b000000 if link else 0x0a000000) | ((delta >> 2) & 0xffffff)


def branch_target(at, inst):
    v = (inst & 0xffffff) << 2
    return at + 8 + (v - 0x4000000 if v & 0x2000000 else v)


def build_dac_stub(p, at, standard):
    """Restore the overwritten LDR, only enable DAC after layer creation succeeded.

    r0 is the new layer index; a negative result skips the command.
    No persistent flag or other image component is touched. ARM state throughout.
    """
    command = f'display_control 2 dac=1 encoding={1 if standard == "pal" else 5}'.encode() + b'\x00'
    # Sequential A32 words. Caller-saved registers and original LR are preserved.
    # The displaced LDR was unconditional; downstream instructions don't consume flags.
    words = [
        0xe92d500f,           # push {r0-r3,r12,lr}
        0xe3500000,           # cmp r0,#0
        branch(at+8, at+40, condition=11), # blt restore
        0xe24dd080,           # sub sp,sp,#128 (response buffer)
        0xe1a0000d,           # mov r0,sp
        0xe3a01080,           # mov r1,#128
        0xe28f2018,           # adr r2,command (at+56)
        0xe3a03000,           # mov r3,#0 (no format arguments)
        branch(at+32, p.gencmd, link=True),
        0xe28dd080,           # add sp,sp,#128
        0xe8bd500f,           # pop {r0-r3,r12,lr}
        0xe59f1000,           # ldr r1,[pc,#0] (original literal at+52)
        branch(at+48, p.startup+4),
        p.startup_literal,
    ]
    return struct.pack('<' + 'I'*len(words), *words) + command


def build_redirect_stub(p, at):
    # Opcode 3 payload first word is the destination. Translate only LCD ID 0.
    # r1 is dead after the original STR until overwritten by the transport opcode.
    return struct.pack('<4I',
                       0xe3510000,      # cmp r1,#0
                       0x03a01002,      # moveq r1,#2
                       0xe58d1028,      # str r1,[sp,#40] (displaced)
                       branch(at+12, p.packet+4))


def patch(data, mode, standard):
    p = validate(data)
    require(mode in ('dac-only', 'redirect'), 'Unknown experiment')
    require(standard in ('pal', 'ntsc'), 'Unknown TV standard')
    out = bytearray(data)
    cave = (p.marker + 4 + 3) & ~3
    dac = build_dac_stub(p, cave, standard)
    redirect = (cave + len(dac) + 3) & ~3
    end = redirect + (16 if mode == 'redirect' else 0)
    require(end <= p.osos+p.osos_size, 'Insufficient image tail')
    require(not any(data[cave:end]), 'Nonempty stub area')
    out[cave:cave+len(dac)] = dac
    put(out, p.startup, branch(p.startup, cave))
    if mode == 'redirect':
        stub = build_redirect_stub(p, redirect)
        out[redirect:redirect+len(stub)] = stub
        put(out, p.packet, branch(p.packet, redirect))
    # This is the verified additive OSOS checksum; no other header is modified.
    put(out, 0x421c, checksum(out, p))
    require(len(out) == len(data), 'Output size changed')
    require(out[p.osos+p.osos_size:] == data[p.osos+p.osos_size:], 'Non-OSOS payload changed')
    require(word(out, 0x421c) == checksum(out, p), 'Output checksum mismatch')
    return bytes(out), {'profile': p.name, 'mode': mode, 'standard': standard,
                        'dac_stub': hex(cave), 'redirect_stub': hex(redirect) if mode == 'redirect' else None,
                        'old_checksum': hex(word(data, 0x421c)), 'new_checksum': hex(word(out, 0x421c)),
                        'sha256': sha(out), 'warning': 'UNTESTED ON HARDWARE; NO FLASHING SUPPORT'}


def inspect(data):
    p = validate(data)
    return {'profile': p.name, 'sha256': p.sha256, 'size': p.size,
            'osos_file_offset': hex(p.osos), 'osos_size': hex(p.osos_size),
            'osos_checksum': hex(checksum(data, p)),
            'addresses': {k: {'file_offset': hex(v), 'osos_offset': hex(v-p.osos),
                              'load_address': hex(0x10000000+v-p.osos)}
                          for k, v in [('present',p.present),('compose',p.compose),('target_word_store',p.packet),
                                       ('post_layer_create',p.startup),('gencmd',p.gencmd),
                                       ('photo_mode',p.photo_mode),('photo_dac',p.photo_dac)]},
            'tail_bytes_after_marker': p.osos+p.osos_size-p.marker-4}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    i = sub.add_parser('inspect', help='Read-only exact profile and checksum verification')
    i.add_argument('input', type=Path)
    m = sub.add_parser('make', help='Generate an UNTESTED experimental copy, never flash')
    m.add_argument('input', type=Path)
    m.add_argument('output', type=Path)
    m.add_argument('--mode', choices=['dac-only','redirect'], required=True)
    m.add_argument('--standard', choices=['pal','ntsc'], default='pal')
    m.add_argument('--acknowledge-untested', action='store_true', required=True)
    a = parser.parse_args()
    try:
        data = a.input.read_bytes()
        if a.operation == 'inspect':
            result = inspect(data)
        else:
            require(a.input.resolve() != a.output.resolve(), 'Output must not be the input')
            require(not a.output.exists(), 'Refusing to overwrite an existing output')
            modified, result = patch(data, a.mode, a.standard)
            with a.output.open('xb') as f:
                f.write(modified)
            result['output'] = str(a.output)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, struct.error) as e:
        print(f'Error: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
