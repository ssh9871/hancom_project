from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from struct import pack, pack_into
from tempfile import TemporaryDirectory
import unittest
from zlib import compressobj

from hwpx_cli.cli import main
from hwpx_cli.conversion import convert_hwp
from hwpx_cli.hwp_container import CompoundFile
from hwpx_cli.package import HwpxError, Package, q, text_of


FREE, END, FAT = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD


def record(tag, data, level=0):
    size = len(data)
    header = pack("<I", tag | (level << 10) | (min(size, 4095) << 20))
    return header + (pack("<I", size) if size >= 4095 else b"") + data


def paragraph(text, level=0, objects=(), layout=b"", ranges=b""):
    anchors = b"".join(b"\x0b\0" + control + bytes(8) + b"\x0b\0" for control, _ in objects)
    body = anchors + text.encode("utf-16-le") + b"\r\0"
    rendered = (record(66, pack("<IIHBB", len(body) // 2, 0, 0, 0, 0), level)
                + record(67, body, level + 1) + record(68, bytes(8), level + 1))
    if layout:
        rendered += record(69, layout, level + 1)
    if ranges:
        rendered += record(70, ranges, level + 1)
    return rendered + b"".join(payload for _, payload in objects)


def sample_hwp(*, compressed=False, version=3, protected=False):
    """Build a tiny CFB with a mini stream and an ordinary FAT stream."""
    header = bytearray(256)
    header[:18] = b"HWP Document File\0"
    pack_into("<II", header, 32, 0x05000300, int(compressed) | (2 if protected else 0))
    info = record(16, pack("<7H", 2, 1, 1, 1, 1, 1, 1)) + record(17, bytes(60))
    for line in (0, 1):
        info += record(20, bytes(2) + pack("<BBI", line, 0, 0) * 5 + bytes(4))
    coordinates = pack("<HI5HII4hH", 1, 0, 0, 0, 0, 2, 1, 6000, 1000, 0, 0, 0, 0, 0)
    position = pack("<IiiIIi4h", 1 | (4 << 15) | (2 << 18), 0, 0, 6000, 1000, 0, 0, 0, 0, 0)
    layout = pack("<I7iI", 0, 160, 1200, 1000, 800, 200, 0, 5000, 0)
    ranges = pack("<III", 0, 2, 0x0200FFFF)
    table = (record(71, b" lbt" + position, 1)
             + record(77, pack("<I9H", 1, 1, 2, 0, 0, 0, 0, 0, 1, 0), 2)
             + record(72, coordinates, 2) + paragraph("병합 셀", 2, layout=layout, ranges=ranges))
    component = (b"cer$cer$" + pack("<iiHHIIIIIhiiH", 0, 0, 0, 0, 6000, 1000, 6000, 1000, 0, 0, 0, 0, 0)
                 + pack("<6dIiIBI", 1, 0, 0, 0, 1, 0, 0, 75, 1, 0, 0))
    rectangle = (record(71, b" osg" + position, 1) + record(76, component, 2)
                 + record(72, pack("<HI", 1, 0), 3) + paragraph("글상자", 3)
                 + record(79, pack("<B8i", 0, 0, 0, 6000, 0, 6000, 1000, 0, 1000), 3))
    section = (record(71, b"dces" + bytes(24), 1)
               + record(72, pack("<HIHIIBBH", 1, 0, 0, 10000, 12000, 0, 0, 0), 2)
               + paragraph("바탕쪽", 2))
    sections = (paragraph("가나다😀\n마지막", objects=((b"dces", section), (b" lbt", table), (b" osg", rectangle))),
                paragraph("둘째 구역"))
    streams = [bytes(header), info, *sections, bytes(4096)]
    if compressed:
        def deflate(data):
            stream = compressobj(wbits=-15)
            return stream.compress(data) + stream.flush()
        streams[1:4] = [deflate(data) for data in streams[1:4]]

    sector_size = 512 if version == 3 else 4096
    directory = bytearray(max(1024, sector_size))
    mini_stream = bytearray()
    mini_fat = []

    def mini(data):
        first = len(mini_fat)
        units = (len(data) + 63) // 64
        mini_stream.extend(data.ljust(units * 64, b"\0"))
        mini_fat.extend(range(first + 1, first + units))
        mini_fat.append(END)
        return first, len(data)

    def entry(index, name, kind, left=FREE, right=FREE, child=FREE, stream=(END, 0)):
        loc = index * 128
        name = (name + "\0").encode("utf-16-le")
        directory[loc:loc + len(name)] = name
        pack_into("<HBBIII", directory, loc + 64, len(name), kind, 1, left, right, child)
        pack_into("<IQ", directory, loc + 116, *stream)

    directory_count = len(directory) // sector_size
    mini_fat_sector = 1 + directory_count
    mini_stream_sector = mini_fat_sector + 1
    entry(1, "FileHeader", 2, left=2, right=3, stream=mini(streams[0]))
    entry(2, "DocInfo", 2, stream=mini(streams[1]))
    entry(3, "BodyText", 1, left=6, child=4)
    entry(4, "Section0", 2, right=5, stream=mini(streams[2]))
    entry(5, "Section1", 2, stream=mini(streams[3]))
    entry(0, "Root Entry", 5, child=1, stream=(mini_stream_sector, len(mini_stream)))
    mini_stream_count = (len(mini_stream) + sector_size - 1) // sector_size
    ordinary_start = mini_stream_sector + mini_stream_count
    entry(6, "PrvImage", 2, stream=(ordinary_start, len(streams[4])))
    file_header = bytearray(sector_size)
    file_header[:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    pack_into("<5H", file_header, 24, 62, version, 0xFFFE, 9 if version == 3 else 12, 6)
    pack_into("<9I", file_header, 40, directory_count if version == 4 else 0, 1, 1, 0,
              4096, mini_fat_sector, 1, END, 0)
    pack_into("<109I", file_header, 76, 0, *([FREE] * 108))
    allocation = [FAT, *range(2, 1 + directory_count), END, END,
                  *range(mini_stream_sector + 1, ordinary_start), END,
                  *range(ordinary_start + 1, ordinary_start + 4096 // sector_size), END]

    def sectors(values):
        return pack("<" + "I" * (sector_size // 4), *values, *([FREE] * (sector_size // 4 - len(values))))

    return bytes(file_header) + sectors(allocation) + bytes(directory) + sectors(mini_fat) + bytes(mini_stream).ljust(
        mini_stream_count * sector_size, b"\0") + streams[4]


class ConversionTests(unittest.TestCase):
    def test_document_structure_and_editable_text(self):
        for compressed, version in ((False, 3), (True, 4)):
            with self.subTest(compressed=compressed, version=version):
                data, warnings = convert_hwp(sample_hwp(compressed=compressed, version=version))
                package = Package(data)
                self.assertEqual(warnings, [])
                self.assertEqual(package.validate(), {"valid": True, "sections": 2})
                self.assertEqual(package.parts["META-INF/rhwp-hwp5-origin"], b"2:paragraph-utf16")
                self.assertEqual([node.get("id") for node in package.tree("Contents/header.xml").iter(q("hh:borderFill"))],
                                 ["1", "2"])
                section = package.tree(package.sections[0])
                self.assertEqual(text_of(section[0]), "가나다😀\n마지막")
                master = section.find(".//" + q("hp:masterPage"))
                master_tree = package.tree(package.items[master.get("idRef")])
                self.assertEqual(text_of(master_tree.find(".//" + q("hp:p"))), "바탕쪽")
                cell = section.find(".//" + q("hp:tc"))
                self.assertEqual(cell.find(q("hp:cellSpan")).get("colSpan"), "2")
                self.assertEqual(text_of(cell.find(".//" + q("hp:p"))), "병합 셀")
                self.assertEqual(cell.find(".//" + q("hp:lineseg")).get("vertpos"), "160")
                self.assertEqual(cell.find(".//" + q("hp:markpenBegin")).get("color"), "#FFFF00")
                self.assertIsNotNone(cell.find(".//" + q("hp:markpenEnd")))
                rectangle = section.find(".//" + q("hp:rect"))
                self.assertEqual(text_of(rectangle.find(".//" + q("hp:p"))), "글상자")
                self.assertEqual(text_of(package.tree(package.sections[1])[0]), "둘째 구역")

    def test_malformed_and_protected_sources_fail(self):
        with self.assertRaisesRegex(HwpxError, "Password-protected"):
            convert_hwp(sample_hwp(protected=True))
        damaged = bytearray(sample_hwp())
        pack_into("<I", damaged, 512 + 4, 1)  # Directory FAT chain points to itself.
        with self.assertRaisesRegex(HwpxError, "sector chain"):
            convert_hwp(damaged)

    def test_hancom_difat_terminator(self):
        source = bytearray(sample_hwp())
        difat = len(source) // 512 - 1
        extra_fat = range(difat + 1, difat + 110)
        pack_into("<I", source, 44, 110)
        pack_into("<II", source, 68, difat, 1)
        pack_into("<108I", source, 80, *list(extra_fat)[:108])
        pack_into("<110I", source, 512 + 4 * difat, 0xFFFFFFFC, *([FAT] * 109))
        source.extend(pack("<128I", extra_fat[-1], *([FREE] * 127)))
        source.extend(pack("<128I", *([FREE] * 128)) * 109)
        self.assertEqual(CompoundFile(source).read("prvimage"), bytes(4096))
        self.assertTrue(Package(convert_hwp(source)[0]).validate()["valid"])

    def test_batch_reports_each_file_and_never_overwrites(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, output = root / "in", root / "out"
            (source / "nested").mkdir(parents=True)
            (source / "nested" / "ok.HWP").write_bytes(sample_hwp())
            (source / "bad.hwp").write_bytes(b"malformed")
            (source / "existing.hwp").write_bytes(sample_hwp())
            output.mkdir()
            (output / "existing.hwpx").write_bytes(b"existing data")
            results = StringIO()
            with redirect_stdout(results):
                code = main(["convert", str(source), "--output-dir", str(output), "--recursive"])
            self.assertEqual(code, 2)
            self.assertEqual((json.loads(results.getvalue())["converted"], json.loads(results.getvalue())["failed"]), (1, 2))
            self.assertTrue((output / "nested" / "ok.hwpx").is_file())
            self.assertFalse((output / "bad.hwpx").exists())
            self.assertEqual((output / "existing.hwpx").read_bytes(), b"existing data")

    def test_single_file_workflow_can_edit_saved_result(self):
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            source, output, edited = (Path(directory) / name for name in ("input.hwp", "output.hwpx", "edited.hwpx"))
            original = sample_hwp()
            source.write_bytes(original)
            self.assertEqual(main(["convert", str(source), "--output", str(output)]), 0)
            self.assertEqual(main(["text", "replace", str(output), "--text", "병합 셀", "--with", "수정 완료",
                                   "--output", str(edited)]), 0)
            edited_package = Package(edited.read_bytes())
            self.assertIn("수정 완료", [text_of(node) for _, node, _ in edited_package.elements("p")])
            self.assertIsNone(edited_package.tree(edited_package.sections[0]).find(".//" + q("hp:linesegarray")))
            self.assertEqual(source.read_bytes(), original)
