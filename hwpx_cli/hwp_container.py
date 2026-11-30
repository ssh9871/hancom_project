"""Read the CFB container and record streams used by HWP 5.x."""

from struct import iter_unpack, unpack_from
from zlib import crc32, decompressobj, error as ZlibError

from .package import MAX_ENTRIES, MAX_ENTRY, HwpxError


END = 0xFFFFFFFE
FREE = 0xFFFFFFFF


class CompoundFile:
    def __init__(self, data):
        if len(data) < 512 or data[:8] != bytes.fromhex("D0CF11E0A1B11AE1"):
            raise HwpxError("Expected a binary HWP 5.x compound file")
        version, order, shift, mini_shift = unpack_from("<4H", data, 26)
        if (version, shift) not in ((3, 9), (4, 12)) or order != 0xFFFE or mini_shift != 6:
            raise HwpxError("Unsupported compound file header")
        self.sector_size = 1 << shift
        self.data = memoryview(data)
        self.sector_count = len(data) // self.sector_size - 1
        directory_count, fat_count, directory, _, cutoff, mini, mini_count, difat, difat_count = unpack_from("<9I", data, 40)
        if cutoff != 4096 or not 0 < fat_count <= self.sector_count or difat_count > self.sector_count:
            raise HwpxError("Invalid compound allocation table header")

        fat_sectors = [n for n, in iter_unpack("<I", self.data[76:512]) if n != FREE]
        visited = set()
        for _ in range(difat_count):
            if difat in visited:
                raise HwpxError("Cyclic compound DIFAT")
            visited.add(difat)
            entries = tuple(n for n, in iter_unpack("<I", self.sector(difat)))
            fat_sectors.extend(n for n in entries[:-1] if n != FREE)
            difat = entries[-1]
            if len(fat_sectors) > fat_count:
                raise HwpxError("Invalid compound FAT sector count")
        # Hancom-written files can use FREESECT in the last DIFAT link.
        if len(fat_sectors) != fat_count or len(set(fat_sectors)) != fat_count or (difat_count and difat not in (END, FREE)):
            raise HwpxError("Invalid compound FAT sector list")
        self.fat = tuple(n for index in fat_sectors for n, in iter_unpack("<I", self.sector(index)))
        if self.sector_count > len(self.fat):
            raise HwpxError("Incomplete compound FAT")
        directory_data = self.chain(directory, self.fat, self.sector, self.sector_size,
                                    directory_count * self.sector_size if version == 4 else None,
                                    limit=MAX_ENTRIES * 128)
        if len(directory_data) < 128 or directory_data[66] != 5:
            raise HwpxError("Missing compound root directory")
        self.mini_fat = tuple(n for n, in iter_unpack("<I", self.chain(
            mini, self.fat, self.sector, self.sector_size, mini_count * self.sector_size))) if mini_count else ()
        self.mini_stream = b""
        if self.mini_fat:
            start = unpack_from("<I", directory_data, 116)[0]
            size = unpack_from("<I" if version == 3 else "<Q", directory_data, 120)[0]
            self.mini_stream = self.chain(start, self.fat, self.sector, self.sector_size, size)

        self.streams = {}
        pending = [(unpack_from("<I", directory_data, 76)[0], ())]
        visited = {0}
        while pending:
            index, parent = pending.pop()
            if index == FREE:
                continue
            offset = index * 128
            if index in visited or offset >= len(directory_data):
                raise HwpxError("Invalid compound directory tree")
            visited.add(index)
            length, kind = unpack_from("<HB", directory_data, offset + 64)
            if kind not in (1, 2) or not 4 <= length <= 64 or length % 2:
                raise HwpxError("Invalid compound directory entry")
            name = directory_data[offset:offset + length - 2].decode("utf-16-le").casefold()
            path = (*parent, name)
            left, right, child = unpack_from("<3I", directory_data, offset + 68)
            pending.extend(((left, parent), (right, parent)))
            if kind == 1:
                if len(path) > 32:
                    raise HwpxError("Compound directory nesting exceeds limit")
                pending.append((child, path))
            else:
                start = unpack_from("<I", directory_data, offset + 116)[0]
                size = unpack_from("<I" if version == 3 else "<Q", directory_data, offset + 120)[0]
                if path in self.streams:
                    raise HwpxError("Duplicate compound stream")
                self.streams[path] = (start, size)

    def sector(self, index):
        if index >= self.sector_count:
            raise HwpxError("Compound sector index out of bounds")
        offset = (index + 1) * self.sector_size
        return self.data[offset:offset + self.sector_size]

    def mini_sector(self, index):
        offset = index * 64
        if offset + 64 > len(self.mini_stream):
            raise HwpxError("Compound mini sector index out of bounds")
        return self.mini_stream[offset:offset + 64]

    @staticmethod
    def chain(index, allocation, sector, unit, size, *, limit=MAX_ENTRY):
        if size is not None and size > limit:
            raise HwpxError("Compound stream exceeds size limit")
        if size == 0:
            return b""
        max_sectors = ((limit if size is None else size) + unit - 1) // unit
        sectors = []
        visited = set()
        while index != END:
            if index >= len(allocation) or index in visited or len(sectors) == max_sectors:
                raise HwpxError("Invalid or overlong compound sector chain")
            visited.add(index)
            sectors.append(sector(index))
            index = allocation[index]
        if size is not None and len(sectors) != max_sectors:
            raise HwpxError("Truncated compound stream")
        return b"".join(sectors)[:size]

    def read(self, *path):
        if path not in self.streams:
            raise HwpxError(f"Missing HWP stream: {'/'.join(path)}")
        start, size = self.streams[path]
        if size < 4096:
            return self.chain(start, self.mini_fat, self.mini_sector, 64, size)
        return self.chain(start, self.fat, self.sector, self.sector_size, size)


def inflate(data):
    try:
        stream = decompressobj(-15)
        result = stream.decompress(data, MAX_ENTRY + 1)
    except ZlibError as exc:
        raise HwpxError("Invalid compressed HWP stream") from exc
    if len(result) > MAX_ENTRY or not stream.eof:
        raise HwpxError("Incomplete or excessive compressed HWP stream")
    if stream.unused_data:
        # Some writers append the little-endian CRC32 and uncompressed size.
        if len(stream.unused_data) != 8 or unpack_from("<II", stream.unused_data) != (crc32(result), len(result)):
            raise HwpxError("Invalid compressed HWP stream trailer")
    return result


def record_tree(data):
    roots = []
    parents = [roots]
    offset = 0
    count = 0
    while offset < len(data):
        count += 1
        if count > 500_000:
            raise HwpxError("HWP record count exceeds limit")
        if len(data) - offset < 4:
            raise HwpxError("Truncated HWP record header")
        header = unpack_from("<I", data, offset)[0]
        tag, level, size = header & 1023, (header >> 10) & 1023, header >> 20
        offset += 4
        if size == 4095:
            if len(data) - offset < 4:
                raise HwpxError("Truncated HWP extended record size")
            size = unpack_from("<I", data, offset)[0]
            offset += 4
        if offset + size > len(data) or level >= len(parents) or level > 64:
            raise HwpxError("Invalid HWP record size or nesting")
        children = []
        parents[level].append((tag, data[offset:offset + size], children))
        parents[level + 1:] = [children]
        offset += size
    return roots
