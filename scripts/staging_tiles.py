"""Validate polygon layers in staging Mapbox Vector Tiles (MVT 2)."""
import math
import struct
import zlib
from io import BytesIO

from verify_staging_candidate import require


def integer(stream):
    value = 0
    for shift in range(0, 64, 7):
        byte = stream.read(1)
        require(byte)
        value |= (byte[0] & 127) << shift
        if byte[0] < 128:
            require(value < 2**64 and (not shift or byte[0]))
            return value
    raise ValueError('Invalid tile integer')


def fields(data, allowed):
    stream = BytesIO(data)
    while stream.tell() < len(data):
        tag = integer(stream)
        require(tag in allowed)
        wire = tag & 7
        if wire == 0:
            value = integer(stream)
        else:
            length = integer(stream) if wire == 2 else (8 if wire == 1 else 4)
            require(length <= len(data) - stream.tell())
            value = stream.read(length)
        yield tag, value


def value_type(data):
    (tag, value), = fields(data, {10, 21, 25, 32, 40, 48, 56})
    if tag == 10:
        value.decode('utf-8')
        return 'string'
    if tag == 56:
        require(value in (0, 1))
        return 'boolean'
    if tag in (21, 25):
        require(math.isfinite(struct.unpack('<f' if tag == 21 else '<d', value)[0]))
    return 'number'


def polygon(data):
    stream = BytesIO(data)
    require(data)
    while stream.tell() < len(data):
        require(integer(stream) == 9)
        require(integer(stream) < 2**32 and integer(stream) < 2**32)
        line = integer(stream)
        require(line & 7 == 2 and line >> 3 >= 2)
        for _ in range(2 * (line >> 3)):
            require(integer(stream) < 2**32)
        require(integer(stream) == 15)


def check_tile(data, layers):
    if data.startswith(b'\x1f\x8b'):
        require(data[:4] == b'\x1f\x8b\x08\x00')
        decoder = zlib.decompressobj(31)
        try:
            data = decoder.decompress(data, 16 * 1024 * 1024)
        except zlib.error as error:
            raise ValueError('Invalid tile compression') from error
        require(decoder.eof and not decoder.unused_data)
    seen = set()
    for _, layer in fields(data, {26}):
        parts = {tag: [] for tag in (10, 18, 26, 34, 40, 120)}
        for tag, value in fields(layer, parts):
            parts[tag].append(value)
        require(parts[120] == [2] and len(parts[10]) == 1 and parts[18])
        require(len(parts[40]) == 1 and 0 < parts[40][0] < 2**32)
        name = parts[10][0].decode('utf-8')
        require(name in layers and name not in seen)
        seen.add(name)
        keys = [key.decode('utf-8') for key in parts[26]]
        types = [value_type(value) for value in parts[34]]
        require(len(set(keys)) == len(keys) and set(keys) <= layers[name].keys())
        used = set()
        for feature in parts[18]:
            attributes = list(fields(feature, {8, 18, 24, 34}))
            item = dict(attributes)
            require(len(item) == len(attributes) and item.get(24) == 3)
            polygon(item.get(34))
            packed = item.get(18, b'')
            tags = BytesIO(packed)
            assigned = set()
            while tags.tell() < len(packed):
                key, value = integer(tags), integer(tags)
                require(key < len(keys) and key not in assigned and value < len(types))
                require(types[value] == layers[name][keys[key]])
                assigned.add(key)
                used.add(value)
        require(len(used) == len(types))
    require(seen)
