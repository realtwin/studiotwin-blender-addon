"""Local, Blender-independent image-sequence validation and USTAR packaging."""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct
import tarfile
import uuid
import zlib

MAX_ARCHIVE_BYTES = 2 * 1024**3  # Current downstream LTX worker limit.
MAX_ENTRIES = 100_000
BLOCK = 512


def _json(path, limit):
    if path.stat().st_size > limit:
        raise ValueError(f"{path.name} exceeds {limit} bytes")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(path.read_bytes().decode('utf-8'), object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(
                          ValueError(f"Invalid JSON number: {value}")))


def _positive(value):
    return type(value) is int and 0 < value <= 2**53 - 1


def _signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _file(root, name):
    parts = name.split('/')
    if (not name or '\\' in name or ':' in name
            or any(p in ('', '.', '..') for p in parts)
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError(f"Unsafe member name: {name!r}")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Linked paths are unsupported: {name}")
    if not path.is_file() or not path.resolve().is_relative_to(root):
        raise ValueError(f"Missing or unsafe file: {name}")
    return path


def validate_png(path, width, height, *, depth=False):
    """Check every CRC and decode the complete bounded PNG scanline stream.

    Blender outputs non-interlaced RGBA8 and grayscale16. No pixel conversion
    is needed: all five PNG row filters are reversible for arbitrary bytes.
    """
    row_bytes = width * (2 if depth else 4)
    row_size = row_bytes + 1
    expected = height * row_size
    decoded = 0
    decoder = zlib.decompressobj()
    ihdr = False
    idat = False
    ended_idat = False
    with path.open('rb') as stream:
        if stream.read(8) != b'\x89PNG\r\n\x1a\n':
            raise ValueError(f"Invalid PNG signature: {path}")
        while True:
            header = stream.read(8)
            if len(header) != 8:
                raise ValueError(f"Truncated PNG: {path}")
            length, kind = struct.unpack('>I4s', header)
            if not ihdr and (kind != b'IHDR' or length != 13):
                raise ValueError('PNG must start with IHDR')
            if length > path.stat().st_size - stream.tell() - 4:
                raise ValueError('Truncated PNG chunk')
            if kind == b'IHDR' and ihdr:
                raise ValueError('Duplicate IHDR')
            if kind == b'IDAT':
                if ended_idat:
                    raise ValueError('Noncontiguous PNG IDAT')
                idat = True
            elif idat:
                ended_idat = True
            if kind not in (b'IHDR', b'IDAT', b'IEND') and not kind[0] & 32:
                raise ValueError(f"Unsupported critical PNG chunk: {kind!r}")
            checksum = zlib.crc32(kind)
            remaining = length
            payload = b''
            while remaining:
                data = stream.read(min(remaining, 65536))
                if not data:
                    raise ValueError('Truncated PNG payload')
                remaining -= len(data)
                checksum = zlib.crc32(data, checksum)
                if kind == b'IHDR':
                    payload += data
                if kind == b'IDAT':
                    while data:
                        raw = decoder.decompress(data, min(65536, expected - decoded + 1))
                        data = decoder.unconsumed_tail
                        for pos in range((-decoded) % row_size, len(raw), row_size):
                            if raw[pos] > 4:
                                raise ValueError('Invalid PNG row filter')
                        decoded += len(raw)
                        if decoded > expected or decoder.unused_data:
                            raise ValueError('Excess PNG image data')
            crc = stream.read(4)
            if len(crc) != 4 or struct.unpack('>I', crc)[0] != checksum & 0xffffffff:
                raise ValueError(f"PNG CRC mismatch: {path}")
            if kind == b'IHDR':
                actual = struct.unpack('>IIBBBBB', payload)
                if actual != (width, height, 16 if depth else 8, 0 if depth else 6, 0, 0, 0):
                    raise ValueError(f"PNG dimensions/format mismatch: {path}")
                ihdr = True
            if kind == b'IEND':
                if length or stream.read(1) or not idat or not decoder.eof or decoded != expected:
                    raise ValueError('Incomplete or trailing PNG data')
                return


def _sources(root):
    signatures = {'capture.json': _signature(_file(root, 'capture.json'))}
    record = _json(_file(root, 'capture.json'), 1024 * 1024)
    if not isinstance(record, dict) or record.get('state') != 'complete':
        raise ValueError('CAPTURE_INCOMPLETE: capture.json must report complete')
    signatures['metadata.json'] = _signature(_file(root, 'metadata.json'))
    meta = _json(_file(root, 'metadata.json'), 65536)
    if not isinstance(meta, dict) or type(meta.get('schemaVersion')) is not int or meta.get('schemaVersion') != 1 or meta.get('type') != 'image_sequence':
        raise ValueError('Unsupported metadata schema')
    if not isinstance(meta.get('name'), str) or not meta['name'].strip():
        raise ValueError('Metadata name must be nonempty')
    count, width, height = (meta.get(k) for k in ('frameCount', 'width', 'height'))
    if not all(_positive(v) for v in (count, width, height)):
        raise ValueError('Invalid frame count or dimensions')
    rate = meta.get('frameRate')
    if not isinstance(rate, dict) or not all(_positive(rate.get(k)) for k in ('numerator', 'denominator')):
        raise ValueError('Invalid frameRate')
    if 'value' in rate and (type(rate['value']) not in (int, float)
            or not math.isclose(rate['value'], rate['numerator'] / rate['denominator'], rel_tol=1e-12)):
        raise ValueError('Inconsistent frameRate value')
    passes = ['rgb'] + (['depth'] if 'depthSequence' in meta else [])
    if count > 1_000_000 or 1 + count * len(passes) + ('cameraData' in meta) > MAX_ENTRIES:
        raise ValueError('Archive member count exceeds backend limit')
    for key, expected in [('totalFrames', count), ('completedFrames', count),
                          ('width', width), ('height', height), ('frameRate', rate), ('passes', passes)]:
        if record.get(key) != expected:
            raise ValueError(f"Capture record disagrees with metadata: {key}")
    if 'depth' in passes and record.get('normalizedFrames') != count:
        raise ValueError('Depth normalization is incomplete')
    capture_id = record.get('captureId')
    if not isinstance(capture_id, str) or not capture_id:
        raise ValueError('Missing captureId')
    if meta.get('provenance', {}).get('captureId', capture_id) != capture_id:
        raise ValueError('Capture ID mismatch')
    names = ['metadata.json']
    for folder, key in [('rgb', 'colorSequence'), ('depth', 'depthSequence')]:
        if folder not in passes:
            continue
        seq = meta.get(key)
        if not isinstance(seq, dict) or seq.get('folder') != folder or seq.get('nameTemplate') != 'frame_######.png':
            raise ValueError(f"Unsupported {key} folder/template")
        if folder == 'depth':
            if seq.get('bitDepth') != 16 or seq.get('normalization') != 'capture_min_max':
                raise ValueError('Depth requires grayscale16 and capture_min_max normalization')
            for key, expected_value in (('nearValue', 1), ('farValue', 65535)):
                if type(seq.get(key)) not in (int, float) or seq[key] != expected_value:
                    raise ValueError(f'Depth {key} must be {expected_value}; legacy encoding is unsupported')
            low, high = (seq.get(key) for key in ('minDepthWorldUnits', 'maxDepthWorldUnits'))
            if (any(type(value) not in (int, float) or not math.isfinite(value)
                    for value in (low, high)) or low < 0 or high < low):
                raise ValueError('Depth bounds must be finite, nonnegative and ordered')
        expected = {f'frame_{i:06d}.png' for i in range(count)}
        directory = root / folder
        if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
            raise ValueError(f"Missing or linked {folder} directory")
        if {p.name for p in directory.iterdir()} != expected:
            raise ValueError(f"Missing, extra or duplicate {folder} frames")
        for name in sorted(expected):
            relative = f'{folder}/{name}'
            signatures[relative] = _signature(_file(root, relative))
            validate_png(_file(root, relative), width, height, depth=folder == 'depth')
            names.append(relative)
    if 'cameraData' in meta:
        camera = meta['cameraData']
        if not isinstance(camera, dict) or camera.get('filename') != 'camera.json':
            raise ValueError('Unsupported cameraData filename')
        signatures['camera.json'] = _signature(_file(root, 'camera.json'))
        data = _json(_file(root, 'camera.json'), 8 * 1024**2)
        frames = data.get('frames') if isinstance(data, dict) else data
        if not isinstance(frames, list) or len(frames) != count or not all(isinstance(f, dict) for f in frames):
            raise ValueError('Camera record count/shape mismatch')
        names.append('camera.json')
    return record, meta, names, signatures


def validate_bundle(archive, offsets, sources):
    """Independently read TAR headers/payloads and compare exact source bytes."""
    index = _json(offsets, 32 * 1024**2)
    if not isinstance(index, dict) or set(index) != {'entries'} or not isinstance(index['entries'], list):
        raise ValueError('Invalid TAR index')
    with tarfile.open(archive, 'r:') as reader, archive.open('rb') as raw:
        members = reader.getmembers()
        if [m.name for m in members] != list(sources) or len(members) != len(index['entries']):
            raise ValueError('TAR member/index mismatch')
        end = 0
        for member, entry in zip(members, index['entries']):
            if (not member.isfile() or member.pax_headers or member.offset != end
                    or member.offset_data != member.offset + BLOCK
                    or entry != {'name': member.name, 'offset': member.offset, 'size': member.size}
                    or any(type(entry[k]) is not int for k in ('offset', 'size'))):
                raise ValueError('Invalid TAR offset/type/size')
            raw.seek(member.offset + 257)
            if raw.read(6) != b'ustar\0':
                raise ValueError('Archive must be USTAR')
            with reader.extractfile(member) as payload, sources[member.name].open('rb') as source:
                while True:
                    chunk = payload.read(65536)
                    if chunk != source.read(65536):
                        raise ValueError(f"Archived content mismatch: {member.name}")
                    if not chunk:
                        break
            end = member.offset_data + ((member.size + 511) // 512) * 512
            raw.seek(member.offset_data + member.size)
            if any(raw.read(end - member.offset_data - member.size)):
                raise ValueError('Nonzero TAR member padding')
        raw.seek(end)
        tail = raw.read()
        if not 1024 <= len(tail) <= 20480 or any(tail):
            raise ValueError('Invalid TAR zero termination')


def prepare_image_sequence(capture_directory):
    """Validate and package an existing capture; never render or access cloud.

    Every attempt gets a unique output directory. Ready archives are immutable
    across subsequent calls, including while another process uploads them.
    """
    result = {'status': 'error', 'warnings': []}
    try:
        root = Path(capture_directory)
        if not root.is_absolute():
            raise ValueError('capture_directory must be absolute')
        root = root.resolve(strict=True)
        record, meta, names, signatures = _sources(root)
        result['captureId'] = record['captureId']
        sources = {name: _file(root, name) for name in names}
        sizes = {name: path.stat().st_size for name, path in sources.items()}
        size = sum(512 + ((n + 511) // 512) * 512 for n in sizes.values()) + 1024
        size = ((size + tarfile.RECORDSIZE - 1) // tarfile.RECORDSIZE) * tarfile.RECORDSIZE
        if size > MAX_ARCHIVE_BYTES or any(n > 0o77777777777 for n in sizes.values()):
            raise ValueError('Archive exceeds the 2 GiB worker limit or USTAR size range')
        packages = root / 'packages'
        if packages.is_symlink() or packages.is_junction():
            raise ValueError('Linked packages directory is unsupported')
        output = packages / str(uuid.uuid4())
        output.mkdir(parents=True, exist_ok=False)
        archive = output / 'capture.tar.partial'
        offsets = output / 'tar-offsets.json.partial'
        entries = []
        with tarfile.open(archive, 'w', format=tarfile.USTAR_FORMAT) as writer:
            for name, path in sources.items():
                info = tarfile.TarInfo(name)
                info.size = sizes[name]
                info.mode = 0o644
                entries.append({'name': name, 'offset': writer.fileobj.tell(), 'size': info.size})
                with path.open('rb') as source:
                    writer.addfile(info, source)
        offsets.write_text(json.dumps({'entries': entries}, allow_nan=False), encoding='utf-8')
        validate_bundle(archive, offsets, sources)
        if any(_signature(_file(root, name)) != signature for name, signature in signatures.items()):
            raise ValueError('Capture files changed during packaging; retry with stable inputs')
        if archive.stat().st_size != size:
            raise ValueError('Archive size changed unexpectedly')
        final_archive = archive.with_suffix('')
        final_offsets = offsets.with_suffix('')
        archive.replace(final_archive)
        offsets.replace(final_offsets)
        result.update(status='ready', archivePath=str(final_archive), offsetsPath=str(final_offsets),
                      metadataPath=str(root / 'metadata.json'), archiveBytes=size,
                      frameCount=meta['frameCount'], frameRate=meta['frameRate'],
                      width=meta['width'], height=meta['height'],
                      passes=record['passes'], warnings=record.get('warnings', []), error=None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, tarfile.TarError, zlib.error) as exc:
        result['error'] = {'code': 'CAPTURE_INCOMPLETE' if 'CAPTURE_INCOMPLETE' in str(exc)
                           else 'IO_ERROR' if isinstance(exc, OSError) else 'VALIDATION_FAILED',
                           'message': str(exc), 'retryable': isinstance(exc, OSError)}
    return result
