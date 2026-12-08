import argparse
import struct
from pathlib import Path

# Adapted from NRG-Wardog/sidestore-auto-refresh (MIT).
# License: vendor/dylibify/VALIDATOR-LICENSE

def conversion_commands(data, filetype):
    if len(data) < 32 or data[:4] != b'\xcf\xfa\xed\xfe':
        raise ValueError('dylibify requires thin 64-bit Mach-O')
    cpu, _, observed, count, size = struct.unpack_from('<5I', data, 4)
    if cpu != 0x0100000c or observed != filetype or size > len(data) - 32:
        raise ValueError('unexpected conversion architecture, type, or commands size')
    commands = []
    offset = 32
    for _ in range(count):
        if offset + 8 > 32 + size:
            raise ValueError('truncated load command')
        command, length = struct.unpack_from('<2I', data, offset)
        if length < 8 or length % 8 or offset + length > 32 + size:
            raise ValueError('invalid load command size')
        payload = data[offset:offset + length]
        if command == 0x19:
            if length < 72 or b'\0' not in payload[8:24]:
                raise ValueError('invalid 64-bit segment command')
            vmaddr, vmsize, fileoff, filesize, _, _, nsects, _ = struct.unpack_from('<4Q4I', payload, 24)
            if length != 72 + 80 * nsects or fileoff > len(data) or filesize > len(data) - fileoff:
                raise ValueError('invalid segment sections or file range')
            if filesize > vmsize:
                raise ValueError('segment file range exceeds virtual range')
        if command in (0x22, 0x80000022):
            if length != 48:
                raise ValueError('invalid legacy dyld-info command')
            # Inherited converter does not parse all ULEB/SLEB opcodes or adjust
            # every segment reference. Only its modern chained route is supported.
            if any(struct.unpack_from('<8I', payload, 8)):
                raise ValueError('nonempty legacy dyld-info streams are unsupported')
        commands.append((command, offset, payload))
        offset += length
    if offset != 32 + size:
        raise ValueError('inconsistent load command count')
    return commands


def chained_starts(data, command, segments=None):
    _, _, payload = command
    if len(payload) != 16:
        raise ValueError('invalid chained-fixups command')
    start, size = struct.unpack_from('<2I', payload, 8)
    commands_end = 32 + struct.unpack_from('<I', data, 20)[0]
    if start < commands_end or start > len(data) or size < 28 or size > len(data) - start:
        raise ValueError('invalid chained-fixups data range')
    version, relative, imports, symbols, import_count, import_format, symbol_format = struct.unpack_from('<7I', data, start)
    if version != 0 or symbol_format != 0:
        raise ValueError('unsupported chained-fixups format')
    if relative < 28 or relative + 4 > size:
        raise ValueError('invalid chained starts offset')
    if imports > size or symbols > size:
        raise ValueError('invalid chained imports or symbols offset')
    if import_count:
        width = {1: 4, 2: 8, 3: 16}.get(import_format)
        if width is None or imports < 28 or symbols < imports or import_count > (symbols - imports) // width:
            raise ValueError('invalid chained imports table')
    count = struct.unpack_from('<I', data, start + relative)[0]
    if not count or count > (size - relative - 4) // 4:
        raise ValueError('invalid chained starts table')
    offsets = struct.unpack_from('<' + 'I' * count, data, start + relative + 4)
    starts_end = min([size] + [value for value in (imports, symbols) if value >= relative])
    if relative + 4 + 4 * count > starts_end:
        raise ValueError('chained starts overlap imports or symbols')
    if segments is None:
        filetype = struct.unpack_from('<I', data, 12)[0]
        segments = [c for c in conversion_commands(data, filetype) if c[0] == 0x19]
    linkedit = [c for c in segments if c[2][8:24].split(b'\0')[0] == b'__LINKEDIT']
    if len(linkedit) != 1:
        raise ValueError('chained fixups require one LINKEDIT segment')
    fileoff, filesize = struct.unpack_from('<2Q', linkedit[0][2], 40)
    if start < fileoff or start + size > fileoff + filesize:
        raise ValueError('chained fixups lie outside LINKEDIT')
    if count != len(segments):
        raise ValueError('chained starts count does not match segments')
    bases = [struct.unpack_from('<Q', c[2], 24)[0] for c in segments
             if c[2][8:24].split(b'\0')[0] == b'__TEXT']
    if len(bases) != 1:
        raise ValueError('chained fixups require one TEXT base')
    used = []
    for index, offset in enumerate(offsets):
        if not offset:
            continue
        record = relative + offset
        if offset < 4 + 4 * count or record + 22 > starts_end:
            raise ValueError('invalid chained starts segment offset')
        record_size, page_size, pointer_format, segment_offset, _, pages = struct.unpack_from('<IHHQIH', data, start + record)
        if record_size < 22 + pages * 2 or record_size > starts_end - record:
            raise ValueError('invalid chained starts segment size')
        if page_size not in (0x1000, 0x4000) or pointer_format not in (1, 2, 6, 7, 9, 12):
            raise ValueError('unsupported chained page or pointer format')
        vmaddr, vmsize = struct.unpack_from('<2Q', segments[index][2], 24)
        if vmaddr < bases[0] or segment_offset != vmaddr - bases[0] or pages > (vmsize + page_size - 1) // page_size:
            raise ValueError('chained starts segment mapping differs')
        if any(a < record + record_size and record < b for a, b in used):
            raise ValueError('overlapping chained starts segments')
        used.append((record, record + record_size))
        for page_start in struct.unpack_from('<' + 'H' * pages, data, start + record + 22):
            if page_start != 0xffff and (page_start >= page_size or page_start & 0x8000):
                raise ValueError('invalid or unsupported chained page start')
    return offsets


def dylibify_input(data):
    """Reject unsupported/malformed input before invoking the native converter."""
    commands = conversion_commands(data, 2)
    segments = [c for c in commands if c[0] == 0x19]
    pagezero = [c for c in segments if c[2][8:24].split(b'\0')[0] == b'__PAGEZERO']
    if len(pagezero) != 1 or not segments or segments[0] != pagezero[0] or any(c[0] == 0xd for c in commands):
        raise ValueError('PAGEZERO must be the first and only zero segment, without dylib identity')
    zero = pagezero[0][2]
    vmaddr, vmsize, fileoff, filesize, maxprot, initprot, nsects, _ = struct.unpack_from('<4Q4I', zero, 24)
    if len(zero) != 72 or vmaddr or not vmsize or fileoff or filesize or maxprot or initprot or nsects:
        raise ValueError('unsupported PAGEZERO layout')
    fixups = [c for c in commands if c[0] == 0x80000034]
    if len(fixups) > 1:
        raise ValueError('duplicate chained-fixups commands')
    for command in fixups:
        starts = chained_starts(data, command, segments)
        if len(starts) <= 1 or starts[0] != 0:
            raise ValueError('PAGEZERO has unexpected chained fixups')
    return commands, pagezero[0], fixups


def verify_dylibify(source, output):
    original, converted = source.read_bytes(), output.read_bytes()
    before, pagezero, fixups = dylibify_input(original)
    after = conversion_commands(converted, 6)
    if len(original) != len(converted) or len(before) != len(after):
        raise ValueError('conversion changed Mach-O layout')
    expected = bytearray(original)
    struct.pack_into('<I', expected, 12, 6)
    struct.pack_into('<I', expected, 24, struct.unpack_from('<I', original, 24)[0] | 0x100000)
    name = ('@executable_path/' + output.name).encode() + b'\0'
    identity = struct.pack('<6I', 0xd, 72, 24, 1, 0, 0) + name
    if len(identity) > 72:
        raise ValueError('dylib install name does not fit PAGEZERO command')
    expected[pagezero[1]:pagezero[1] + 72] = identity.ljust(72, b'\0')
    for command in fixups:
        starts = chained_starts(original, command)
        start = struct.unpack_from('<I', command[2], 8)[0]
        relative = struct.unpack_from('<I', original, start + 4)[0]
        new_command = next(c for c in after if c[1] == command[1])
        if chained_starts(converted, new_command) != starts[1:]:
            raise ValueError('chained fixups do not match removed PAGEZERO segment')
        struct.pack_into('<' + 'I' * (len(starts) + 1), expected, start + relative,
                         len(starts) - 1, *starts[1:], 0)
    if bytes(expected) != converted:
        raise ValueError('conversion changed bytes outside the exact header, padded identity, or chained fixups transformation')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Validate supported SideStore Mach-O conversion')
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path, nargs='?')
    args = parser.parse_args()
    if args.output is None:
        dylibify_input(args.source.read_bytes())
    else:
        verify_dylibify(args.source, args.output)
