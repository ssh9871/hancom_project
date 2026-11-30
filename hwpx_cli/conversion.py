"""Convert binary HWP 5.x records into an editable HWPX package."""
# 본 제품은 한컴의 HWP 문서 파일(.hwp) 공개 문서를 참고하여 개발하였습니다.

from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
from itertools import count
from math import isfinite
import re
from struct import error as StructError, iter_unpack, unpack_from

from lxml import etree as E

from .creation import create_blank
from .editing import write_text
from .hwp_container import CompoundFile, inflate, record_tree
from .hwp_styles import LINE_TYPES, LINE_WIDTHS, NUMBER_FORMATS, attrs, choice, hwp_string, rgb, write_fill, write_header
from .images import picture_new
from .package import CONTENT, HEADER, MAX_ENTRIES, MAX_TOTAL, NS, HwpxError, Package, q, text_of
from .tables import cell_element


PARA, TEXT, CHAR_RUN, LINE_SEG, RANGE_TAG, CONTROL, LIST, PAGE = range(66, 74)
TABLE, PICTURE = 77, 85
CONTROL_SLOT = {1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23}
INLINE_SLOT = {4, 5, 6, 7, 8, 9, 19, 20}
MARGINS = ("left", "right", "top", "bottom")
LINE_LAYOUT = ("textpos", "vertpos", "vertsize", "textheight", "baseline", "spacing", "horzpos", "horzsize", "flags")
IMAGE_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff", "webp": "image/webp",
    "wmf": "image/x-wmf", "emf": "image/x-emf",
}


def children_of(records, tag):
    return next((data for key, data, _ in records if key == tag), None)


def paragraph_lists(records):
    """A list's paragraphs can be immediate children or following siblings."""
    header = None
    for tag, data, children in records:
        if tag == LIST:
            if header is not None:
                yield header, paragraphs
            header, paragraphs = data, [record for record in children if record[0] == PARA]
        elif tag == PARA and header is not None:
            paragraphs.append((tag, data, children))
    if header is not None:
        yield header, paragraphs


def coordinates(node, fields, values):
    attrs(node, **dict(zip(fields, values)))


def object_position(node, data):
    flags, y, x, width, height, z, *margins = unpack_from("<IiiIIi4h", data)
    attrs(node, zOrder=max(z, 0), lock=(flags >> 30) & 1,
          numberingType=choice(("NONE", "PICTURE", "TABLE", "EQUATION"), (flags >> 26) & 7),
          textWrap=choice(("SQUARE", "TOP_AND_BOTTOM", "BEHIND_TEXT", "IN_FRONT_OF_TEXT"), (flags >> 21) & 7),
          textFlow=("BOTH_SIDES", "LEFT_ONLY", "RIGHT_ONLY", "LARGEST_ONLY")[(flags >> 24) & 3])
    size = node.find(q("hp:sz"))
    attrs(size, width=max(width, 1), height=max(height, 1), protect=(flags >> 20) & 1,
          widthRelTo=("PAPER", "PAGE", "COLUMN", "PARA", "ABSOLUTE", "ABSOLUTE", "ABSOLUTE", "ABSOLUTE")[(flags >> 15) & 7],
          heightRelTo=("PAPER", "PAGE", "ABSOLUTE", "ABSOLUTE")[(flags >> 18) & 3])
    attrs(node.find(q("hp:pos")), treatAsChar=flags & 1, affectLSpacing=(flags >> 2) & 1,
          flowWithText=(flags >> 13) & 1, allowOverlap=(flags >> 14) & 1,
          vertRelTo=choice(("PAPER", "PAGE", "PARA"), (flags >> 3) & 3),
          horzRelTo=("PAPER", "PAGE", "COLUMN", "PARA")[(flags >> 8) & 3],
          vertAlign=choice(("TOP", "CENTER", "BOTTOM", "INSIDE", "OUTSIDE"), (flags >> 5) & 7),
          horzAlign=choice(("LEFT", "CENTER", "RIGHT", "INSIDE", "OUTSIDE"), (flags >> 10) & 7),
          vertOffset=y, horzOffset=x, holdAnchorAndSO=int(len(data) >= 40 and any(data[36:40])))
    coordinates(node.find(q("hp:outMargin")), MARGINS, margins)
    return max(width, 1), max(height, 1)


class HwpConversion:
    def __init__(self, data):
        self.source = CompoundFile(data)
        header = self.source.read("fileheader")
        if not header.startswith(b"HWP Document File\0") or len(header) < 40 or header[35] != 5:
            raise HwpxError("Only binary HWP 5.x documents are supported")
        self.flags = unpack_from("<I", header, 36)[0]
        if self.flags & 0x796:
            raise HwpxError("Password-protected, distribution, DRM, or digitally signed HWP is unsupported")
        self.remaining = MAX_TOTAL
        self.warnings = set()
        if self.flags & 8:
            self.warn("Embedded scripts were omitted")
        if self.flags & 64:
            self.warn("Document revision history was omitted")
        self.package = Package(create_blank())
        # rhwp uses the HWP 5.x layout rules for this origin and UTF-16 axis.
        self.package.parts["META-INF/rhwp-hwp5-origin"] = b"2:paragraph-utf16"
        self.template = deepcopy(self.package.tree(self.package.sections[0])[0][0])
        self.ids = count(1)
        self.master_ids = count()
        self.master_items = []
        self.pictures = {}
        self.picture_refs = {}
        self.sections, resources, self.ref_counts, self.numberings = write_header(
            self.package.tree(HEADER), record_tree(self.stream("docinfo")), self.warn)
        self.package.mark(HEADER)
        for resource in resources:
            flags = unpack_from("<H", resource)[0]
            if flags & 15 in (1, 2):
                ident = unpack_from("<H", resource, 2)[0]
                extension = hwp_string(resource, 4)[0].casefold()
                self.picture_refs[ident] = extension, (flags >> 4) & 3

    def warn(self, message):
        self.warnings.add(message)

    def stream(self, *path, compressed=None):
        data = self.source.read(*path)
        if compressed is None:
            compressed = bool(self.flags & 1)
        if compressed:
            data = inflate(data)
        self.remaining -= len(data)
        if self.remaining < 0:
            raise HwpxError("Total expanded HWP stream size exceeds limit")
        return data

    def convert(self):
        streams = sorted((int(match[1]), name) for parent, name in (
            path for path in self.source.streams if len(path) == 2) if parent == "bodytext"
            and (match := re.fullmatch(r"section([0-9]{1,5})", name)))
        if not streams or len(streams) != self.sections or len(streams) >= MAX_ENTRIES or any(
            index != expected for expected, (index, _) in enumerate(streams)
        ):
            raise HwpxError("Missing, duplicate, or inconsistent HWP body sections")
        content = self.package.tree(CONTENT)
        manifest = content.find(q("opf:manifest"))
        spine = content.find(q("opf:spine"))
        for index, stream in streams:
            self.master_items.clear()
            name = f"Contents/section{index}.xml"
            section = E.Element(q("hs:sec"), nsmap=NS)
            records = record_tree(self.stream("bodytext", stream))
            if any(tag != PARA for tag, _, _ in records):
                self.warn("Unrecognized top-level body records were omitted")
            for tag, data, children in records:
                if tag == PARA:
                    section.append(self.paragraph(data, children))
            if not len(section):
                section.append(self.paragraph(bytes(12), []))
            if section.find("hp:p/hp:run/hp:secPr", NS) is None:
                defaults = deepcopy(self.template)
                if section.find("hp:p/hp:run/hp:ctrl/hp:colPr", NS) is not None:
                    defaults.remove(defaults.find(q("hp:ctrl")))
                section[0].insert(0, defaults)
                self.clear_line_layout(section[0])
            elif section.find("hp:p/hp:run/hp:ctrl/hp:colPr", NS) is None:
                run = section.find("hp:p/hp:run/hp:secPr", NS).getparent()
                run.insert(run.index(run.find(q("hp:secPr"))) + 1, deepcopy(self.template.find(q("hp:ctrl"))))
                self.clear_line_layout(run.getparent())
            if index:
                ident = f"section{index}"
                E.SubElement(manifest, q("opf:item"), id=ident, href=name, **{"media-type": "application/xml"})
                E.SubElement(spine, q("opf:itemref"), idref=ident, linear="yes")
                self.package.sections.append(name)
            section_item = manifest.find(f"*[@id='section{index}']")
            for item in self.master_items:
                manifest.insert(manifest.index(section_item), item)
            self.package.trees[name] = section
            self.package.mark(name, keep_line_layout=True)
        self.package.tree(HEADER).set("secCnt", str(len(streams)))
        self.package.mark(CONTENT)
        return self.package.bytes(), sorted(self.warnings)

    def ref(self, group, ident):
        if ident >= self.ref_counts[group]:
            self.warn(f"Invalid HWP {group} references were replaced with defaults")
            return 0
        return ident

    @staticmethod
    def clear_line_layout(paragraph):
        layout = paragraph.find(q("hp:linesegarray"))
        if layout is not None:
            paragraph.remove(layout)

    def paragraph(self, data, children):
        para, style, breaks = unpack_from("<HBB", data, 8)
        p = E.Element(q("hp:p"), id=str(next(self.ids)), merged="0")
        attrs(p, paraPrIDRef=self.ref("paraProperties", para), styleIDRef=self.ref("styles", style),
              pageBreak=(breaks >> 2) & 1, columnBreak=(breaks >> 3) & 1)
        text = children_of(children, TEXT) or b""
        units = tuple(value for value, in iter_unpack("<H", text))
        runs = list(iter_unpack("<II", children_of(children, CHAR_RUN) or b"")) or [(0, 0)]
        starts = [pos for pos, _ in runs]
        if starts != sorted(starts) or starts[0] != 0:
            raise HwpxError("Invalid HWP character run offsets")
        markers = self.highlight_markers(children_of(children, RANGE_TAG) or b"", len(units))
        marker_positions = sorted(markers)
        controls = defaultdict(list)
        for tag, payload, nested in children:
            if tag == CONTROL:
                controls[payload[:4]].append((payload, nested))
            elif tag not in (TEXT, CHAR_RUN, LINE_SEG, RANGE_TAG):
                self.warn(f"HWP paragraph record {tag} was omitted")
        # Reverse each queue so popping preserves source order for repeated control IDs.
        for queue in controls.values():
            queue.reverse()
        pos = 0
        active = None
        buffer = []
        run = None
        line_axis_intact = True

        def flush():
            if buffer:
                node = E.SubElement(run, q("hp:t"))
                write_text(node, "".join(buffer))
                buffer.clear()

        while pos < len(units):
            index = bisect_right(starts, pos) - 1
            char = self.ref("charProperties", runs[index][1])
            if char != active:
                flush()
                run = E.SubElement(p, q("hp:run"), charPrIDRef=str(char))
                active = char
            if pos in markers:
                flush()
                if not len(run):
                    p.remove(run)
                self.write_highlights(p, active, markers.pop(pos))
                run = E.SubElement(p, q("hp:run"), charPrIDRef=str(active))
            code = units[pos]
            if code in CONTROL_SLOT or code in INLINE_SLOT:
                if pos + 7 >= len(units) or units[pos + 7] != code:
                    raise HwpxError("Truncated or unmatched HWP inline control")
                flush()
                key = text[pos * 2 + 2:pos * 2 + 6]
                if code == 9:
                    width, leader, kind = unpack_from("<IBB", text, pos * 2 + 2)
                    E.SubElement(E.SubElement(run, q("hp:t")), q("hp:tab"),
                                 width=str(width), leader=str(leader), type=str(kind))
                elif controls[key]:
                    size_before = len(run)
                    self.control(run, *controls[key].pop())
                    if len(run) != size_before + 1 or run[-1].tag == q("hp:t"):
                        line_axis_intact = False
                else:
                    line_axis_intact = False
                    self.warn(f"HWP inline control {code} was omitted")
                pos += 8
            elif code >= 32:
                stop = pos + 1
                if 0xD800 <= code <= 0xDBFF:
                    stop += 1
                limit = starts[index + 1] if index + 1 < len(starts) else len(units)
                marker_index = bisect_right(marker_positions, pos)
                if marker_index < len(marker_positions):
                    limit = min(limit, marker_positions[marker_index])
                while stop < min(limit, len(units)) and units[stop] >= 32:
                    stop += 1
                buffer.append(text[pos * 2:stop * 2].decode("utf-16-le"))
                pos = stop
            else:
                if code in (10, 24, 30, 31):
                    buffer.append({10: "\n", 24: "\u00ad", 30: "\u00a0", 31: "\u2007"}[code])
                elif code != 13:
                    line_axis_intact = False
                    self.warn(f"HWP character control {code} was omitted")
                pos += 1
        flush()
        for queue in controls.values():
            for payload, nested in reversed(queue):
                line_axis_intact = False
                self.warn("Unanchored HWP controls were moved to the paragraph end")
                if run is None:
                    run = E.SubElement(p, q("hp:run"), charPrIDRef="0")
                self.control(run, payload, nested)
        if run is None:
            run = E.SubElement(p, q("hp:run"), charPrIDRef=str(self.ref("charProperties", runs[0][1])))
        self.write_highlights(p, int(run.get("charPrIDRef")), markers.pop(len(units), ()))
        if markers:
            self.warn("HWP highlights with invalid text positions were omitted")
        if not len(run):
            E.SubElement(run, q("hp:t"))
        layout = children_of(children, LINE_SEG)
        if layout and line_axis_intact:
            self.line_layout(p, layout, len(units))
        return p

    def highlight_markers(self, ranges, unit_count):
        markers = defaultdict(list)
        for start, end, value in iter_unpack("<III", ranges):
            if value >> 24 != 2:
                self.warn("Unsupported HWP text range annotations were omitted")
            elif 0 <= start < end <= unit_count:
                markers[start].append(rgb(value))
                markers[end].insert(0, None)
            else:
                self.warn("HWP highlights with invalid text positions were omitted")
        return markers

    @staticmethod
    def write_highlights(paragraph, char_id, markers):
        if not markers:
            return
        run = E.SubElement(paragraph, q("hp:run"), charPrIDRef=str(char_id))
        text = E.SubElement(run, q("hp:t"))
        for color in markers:
            if color is None:
                E.SubElement(text, q("hp:markpenEnd"))
            else:
                E.SubElement(text, q("hp:markpenBegin"), color=color)

    @staticmethod
    def line_layout(paragraph, layout, unit_count):
        if len(layout) % 36:
            return
        lines = list(iter_unpack("<I7iI", layout))
        if not any(line[2] or line[3] for line in lines):
            return
        array = E.Element(q("hp:linesegarray"))
        previous = 0
        for start, *geometry in lines:
            if start > unit_count or start < previous or geometry[-1] & 0x80000000:
                break
            previous = start
            coordinates(E.SubElement(array, q("hp:lineseg")), LINE_LAYOUT, (start, *geometry))
        if len(array):
            paragraph.append(array)

    def sublist(self, node, paragraphs):
        if node.tag != q("hp:subList"):
            node = E.SubElement(node, q("hp:subList"), id="", textDirection="HORIZONTAL", lineWrap="BREAK",
                                vertAlign="TOP", linkListIDRef="0", linkListNextIDRef="0", textWidth="0",
                                textHeight="0", hasTextRef="0", hasNumRef="0")
        for _, data, children in paragraphs:
            node.append(self.paragraph(data, children))
        if not len(node):
            node.append(self.paragraph(bytes(12), []))
        return node

    def control(self, run, data, children):
        key, data = data[:4][::-1], data[4:]
        if key == b"secd":
            self.section_properties(run, data, children)
        elif key == b"cold":
            flags, gap = unpack_from("<Hh", data)
            col = deepcopy(self.template.find("hp:ctrl/hp:colPr", NS))
            columns = max((flags >> 2) & 255, 1)
            unequal = not flags & 4096 and columns > 1
            attrs(col, type=choice(("NEWSPAPER", "BalancedNewspaper", "Parallel"), flags & 3),
                  layout=choice(("LEFT", "RIGHT", "MIRROR"), (flags >> 10) & 3),
                  colCount=columns, sameGap=0 if unequal else gap, sameSz=int(not unequal))
            line_at = 4 + 4 * columns if unequal else 6
            if len(data) >= line_at + 6:
                style, width, color = unpack_from("<BBI", data, line_at)
                if style:
                    E.SubElement(col, q("hp:colLine"), type=choice(LINE_TYPES, style),
                                 width=f"{choice(LINE_WIDTHS, width)} mm", color=rgb(color))
            if unequal:
                for i in range(columns):
                    width, spacing = unpack_from("<hh", data, 4 + 4 * i)
                    E.SubElement(col, q("hp:colSz"), width=str(width), gap=str(spacing))
            E.SubElement(run, q("hp:ctrl")).append(col)
        elif key == b"tbl ":
            run.append(self.table(data, children))
        elif key == b"eqed":
            run.append(self.equation(data, children))
        elif key == b"gso ":
            self.drawing(run, data, children)
        elif key in (b"head", b"foot", b"fn  ", b"en  "):
            self.notes(run, key, data, children)
        elif key in (b"atno", b"nwno"):
            self.auto_number(run, key, data)
        elif key == b"pgnp":
            flags, _, _, _, dash = unpack_from("<I4H", data)
            positions = ("NONE", "TOP_LEFT", "TOP_CENTER", "TOP_RIGHT", "BOTTOM_LEFT", "BOTTOM_CENTER",
                         "BOTTOM_RIGHT", "OUTSIDE_TOP", "OUTSIDE_BOTTOM", "INSIDE_TOP", "INSIDE_BOTTOM")
            E.SubElement(E.SubElement(run, q("hp:ctrl")), q("hp:pageNum"),
                         pos=choice(positions, (flags >> 8) & 15), formatType=choice(NUMBER_FORMATS, flags & 255),
                         sideChar=chr(dash) if dash else "-")
        elif key == b"pghd":
            flags = unpack_from("<I", data)[0]
            hide = E.SubElement(E.SubElement(run, q("hp:ctrl")), q("hp:pageHiding"))
            for bit, item in enumerate(("Header", "Footer", "MasterPage", "Border", "Fill", "PageNum")):
                attrs(hide, **{"hide" + item: (flags >> bit) & 1})
        else:
            # shortcut: preserve nested text from unsupported controls until their OWPML objects are mapped.
            self.warn(f"Unsupported HWP control {key.decode('ascii', 'replace').strip()!r} was simplified or omitted")
            self.fallback_text(run, children)

    def fallback_text(self, run, children):
        paragraphs = [record for _, plist in paragraph_lists(children) for record in plist]
        if paragraphs:
            t = E.SubElement(run, q("hp:t"))
            write_text(t, "\n".join(text_of(self.paragraph(d, k)) for _, d, k in paragraphs))

    def section_properties(self, run, data, children):
        sec = deepcopy(self.template.find(q("hp:secPr")))
        run.append(sec)
        flags, gap, line, char, tab, outline, page_num, pic_num, table_num, eq_num = unpack_from("<IhhhI5H", data)
        attrs(sec, spaceColumns=gap, tabStop=tab, tabStopVal=tab // 2,
              outlineShapeIDRef=outline if outline <= self.numberings else 0)
        attrs(sec.find(q("hp:grid")), lineGrid=line, charGrid=char)
        attrs(sec.find(q("hp:startNum")), page=page_num, pic=pic_num, tbl=table_num, equation=eq_num,
              pageStartsOn=choice(("BOTH", "ODD", "EVEN"), (flags >> 20) & 3))
        attrs(sec.find(q("hp:visibility")), hideFirstHeader=flags & 1, hideFirstFooter=(flags >> 1) & 1,
              hideFirstMasterPage=(flags >> 2) & 1, hideFirstPageNum=(flags >> 5) & 1,
              hideFirstEmptyLine=(flags >> 19) & 1,
              border="HIDE_FIRST" if flags & 8 else "SHOW_FIRST" if flags & 256 else "SHOW_ALL",
              fill="HIDE_FIRST" if flags & 16 else "SHOW_FIRST" if flags & 512 else "SHOW_ALL")
        page = children_of(children, PAGE)
        if page is not None:
            width, height, left, right, top, bottom, header, footer, gutter, flags = unpack_from("<10I", page)
            node = sec.find(q("hp:pagePr"))
            attrs(node, width=width, height=height, landscape="NARROWLY" if flags & 1 else "WIDELY",
                  gutterType=choice(("LEFT_ONLY", "LEFT_RIGHT", "TOP_BOTTOM"), (flags >> 1) & 3))
            coords = (left, right, top, bottom, header, footer, gutter)
            coordinates(node.find(q("hp:margin")), (*MARGINS, "header", "footer", "gutter"), coords)
        for node, record in zip(sec.findall(q("hp:pageBorderFill")), (d for t, d, _ in children if t == 75)):
            flag, *offset, border = unpack_from("<I4hH", record)
            attrs(node, borderFillIDRef=self.ref("borderFills", border),
                  textBorder="CONTENT" if flag & 1 else "PAPER", headerInside=(flag >> 1) & 1,
                  footerInside=(flag >> 2) & 1, fillArea=choice(("PAPER", "PAGE", "BORDER"), (flag >> 3) & 3))
            coordinates(node.find(q("hp:offset")), MARGINS, offset)
        for node in sec.findall(q("hp:pageBorderFill")):
            attrs(node, borderFillIDRef=self.ref("borderFills", int(node.get("borderFillIDRef"))))
        self.master_pages(sec, children, unpack_from("<I", data)[0])

    def master_pages(self, section, children, flags):
        lists = list(paragraph_lists(children))
        before = len(self.master_items)
        seen = set()
        for index, (header, paragraphs) in enumerate(lists):
            if len(header) < 20 or not paragraphs:
                continue
            width, height, text_ref, num_ref, ext = unpack_from("<IIBBH", header, 8)
            if not (width or height):
                continue
            kind = "ODD" if len(lists) == 1 and flags & 0xE0000000 == 0x80000000 else choice(("BOTH", "ODD", "EVEN"), index)
            duplicate = ext & 1
            if ext & 2 or kind in seen:
                kind = "OPTIONAL_PAGE" if ext & 4 else "LAST_PAGE"
                duplicate = 0
            seen.add(kind)
            ident = f"masterpage{next(self.master_ids)}"
            href = f"Contents/{ident}.xml"
            page = E.Element("masterPage", nsmap=NS, id=ident, type=kind, pageNumber="0",
                             pageDuplicate=str(duplicate), pageFront="0")
            sub = self.sublist(page, paragraphs)
            attrs(sub, textWidth=width, textHeight=height, hasTextRef=text_ref, hasNumRef=num_ref)
            self.package.parts[href] = E.tostring(page, encoding="UTF-8", xml_declaration=True)
            self.package.items[ident] = href
            self.master_items.append(E.Element(q("opf:item"), id=ident, href=href, **{"media-type": "application/xml"}))
            E.SubElement(section, q("hp:masterPage"), idRef=ident)
        attrs(section, masterPageCnt=len(self.master_items) - before)

    def notes(self, run, key, data, children):
        kind = {b"head": "header", b"foot": "footer", b"fn  ": "footNote", b"en  ": "endNote"}[key]
        node = E.SubElement(E.SubElement(run, q("hp:ctrl")), q("hp:" + kind))
        if kind in ("header", "footer"):
            attrs(node, id=next(self.ids), applyPageType=choice(("BOTH", "EVEN", "ODD"), unpack_from("<I", data)[0] & 3))
        else:
            number, _, suffix = unpack_from("<IHH", data)
            attrs(node, instId=next(self.ids), number=number, suffixChar=suffix or 41)
        lists = list(paragraph_lists(children))
        sub = self.sublist(node, [record for _, plist in lists for record in plist])
        if kind in ("header", "footer") and lists and len(lists[0][0]) >= 18:
            header = lists[0][0]
            flags = unpack_from("<I", header, 2)[0]
            width, height, text_ref, num_ref = unpack_from("<IIBB", header, 8)
            attrs(sub, vertAlign=choice(("TOP", "CENTER", "BOTTOM"), (flags >> 21) & 3),
                  textWidth=width, textHeight=height, hasTextRef=text_ref, hasNumRef=num_ref)

    def auto_number(self, run, key, data):
        flags, number = unpack_from("<IH", data)
        kind = choice(("PAGE", "FOOTNOTE", "ENDNOTE", "PICTURE", "TABLE", "EQUATION", "TOTAL_PAGE"), flags & 15)
        node = E.SubElement(E.SubElement(run, q("hp:ctrl")), q("hp:autoNum" if key == b"atno" else "hp:newNum"),
                            num=str(number), numType=kind)
        if key == b"atno":
            user, prefix, suffix = unpack_from("<3H", data, 6)
            form = choice(NUMBER_FORMATS, (flags >> 4) & 255)
            E.SubElement(node, q("hp:autoNumFormat"), type=form, userChar=chr(user) if user else "",
                         prefixChar=chr(prefix) if prefix else "", suffixChar=chr(suffix) if suffix else "",
                         supscript=str((flags >> 12) & 1))

    def table(self, data, children):
        index = next((index for index, record in enumerate(children) if record[0] == TABLE), None)
        if index is None:
            raise HwpxError("Missing HWP table record")
        body = children[index][1]
        flags, rows, cols, space, *margins = unpack_from("<IHH5h", body)
        if not (0 < rows <= 1000 and 0 < cols <= 1000 and rows * cols <= 100000):
            raise HwpxError("Invalid HWP table dimensions")
        border = unpack_from("<H", body, 18 + 2 * rows)[0]
        table = E.Element(q("hp:tbl"), id=str(next(self.ids)), dropcapstyle="None")
        attrs(table, rowCnt=rows, colCnt=cols, cellSpacing=space, repeatHeader=(flags >> 2) & 1,
              noAdjust=((flags | unpack_from("<I", data)[0]) >> 3) & 1,
              pageBreak=("NONE", "TABLE", "CELL", "TABLE")[flags & 3], borderFillIDRef=self.ref("borderFills", border))
        E.SubElement(table, q("hp:sz"))
        E.SubElement(table, q("hp:pos"), holdAnchorAndSO="0")
        E.SubElement(table, q("hp:outMargin"))
        object_position(table, data)
        for caption, paragraphs in paragraph_lists(children[:index]):
            cflags, width, gap, last_width = unpack_from("<IIhI", caption, 8)
            cap = E.SubElement(table, q("hp:caption"), side=choice(("LEFT", "RIGHT", "TOP", "BOTTOM"), cflags & 3),
                               fullSz=str((cflags >> 2) & 1), width=str(width), gap=str(gap), lastWidth=str(last_width))
            self.sublist(cap, paragraphs)
        coordinates(E.SubElement(table, q("hp:inMargin")), MARGINS, margins)
        zone_offset = 20 + 2 * rows
        if len(body) >= zone_offset + 2:
            zone_count = unpack_from("<H", body, zone_offset)[0]
            if zone_count:
                zones = E.SubElement(table, q("hp:cellzoneList"))
                for i in range(zone_count):
                    r0, c0, r1, c1, fill = unpack_from("<5H", body, zone_offset + 2 + 10 * i)
                    zone = E.SubElement(zones, q("hp:cellzone"))
                    attrs(zone, startRowAddr=r0, startColAddr=c0, endRowAddr=r1, endColAddr=c1,
                          borderFillIDRef=self.ref("borderFills", fill))
        row_nodes = [E.SubElement(table, q("hp:tr")) for _ in range(rows)]
        for header, paragraphs in paragraph_lists(children[index + 1:]):
            _, list_flags, cell_flags, col, row, cs, rs, w, h, *rest = unpack_from("<HI5HII4hH", header)
            if row >= rows or col >= cols:
                raise HwpxError("HWP table cell address out of bounds")
            cell = cell_element()
            attrs(cell, hasMargin=cell_flags & 1, protect=(cell_flags >> 1) & 1, header=(cell_flags >> 2) & 1,
                  editable=(cell_flags >> 3) & 1, borderFillIDRef=self.ref("borderFills", rest[4]))
            sub = cell.find(q("hp:subList"))
            attrs(sub, textDirection="VERTICAL" if (list_flags >> 16) & 7 else "HORIZONTAL",
                  vertAlign=choice(("TOP", "CENTER", "BOTTOM"), (list_flags >> 21) & 3),
                  lineWrap=choice(("BREAK", "SQUEEZE", "KEEP"), (list_flags >> 19) & 3))
            self.sublist(sub, paragraphs)
            attrs(cell.find(q("hp:cellAddr")), colAddr=col, rowAddr=row)
            attrs(cell.find(q("hp:cellSpan")), colSpan=max(cs, 1), rowSpan=max(rs, 1))
            attrs(cell.find(q("hp:cellSz")), width=w, height=h)
            coordinates(cell.find(q("hp:cellMargin")), MARGINS, rest[:4])
            row_nodes[row].append(cell)
        return table

    def equation(self, data, children):
        raw = children_of(children, 88)
        if raw is None:
            raise HwpxError("Missing HWP equation record")
        flags = unpack_from("<I", raw)[0]
        script, offset = hwp_string(raw, 4)
        size, color, baseline = unpack_from("<IIh", raw, offset)
        offset += 12
        version, offset = hwp_string(raw, offset) if offset < len(raw) else ("", offset)
        font = hwp_string(raw, offset)[0] if offset < len(raw) else ""
        node = E.Element(q("hp:equation"), id=str(next(self.ids)), dropcapstyle="None",
                         version=version or "Equation Version 60", font=font or "HYhwpEQ")
        attrs(node, baseLine=baseline, textColor=rgb(color), baseUnit=size, lineMode="LINE" if flags & 1 else "CHAR")
        E.SubElement(node, q("hp:sz"))
        E.SubElement(node, q("hp:pos"), holdAnchorAndSO="0")
        E.SubElement(node, q("hp:outMargin"))
        E.SubElement(node, q("hp:script")).text = script
        object_position(node, data)
        if any(tag != 88 for tag, _, _ in children):
            self.warn("Additional equation controls were omitted")
        return node

    def drawing(self, run, data, children):
        components = [record for record in children if record[0] == 76]
        if len(components) != 1:
            self.warn("Grouped or unsupported drawing objects were omitted")
            self.fallback_text(run, children)
            return
        _, component, inner = components[0]
        kind = component[:4][::-1]
        records = [record for record in children if record[0] != 76] + inner
        if kind == b"$pic" and (raw := children_of(records, PICTURE)) is not None:
            picture = self.picture(data, component, raw)
            if picture is not None:
                run.append(picture)
            if any(tag == LIST for tag, _, _ in records):
                self.warn("Picture captions were converted to paragraph text")
                self.fallback_text(run, records)
        elif kind == b"$rec" and (raw := children_of(records, 79)) is not None:
            run.append(self.rectangle(data, component, raw, records))
        elif kind == b"$lin" and (raw := children_of(records, 78)) is not None:
            run.append(self.line(data, component, raw))
        elif kind == b"$ole" and (raw := children_of(records, 84)) is not None:
            ole = self.ole(data, component, raw)
            if ole is not None:
                run.append(ole)
        else:
            self.warn(f"Unsupported drawing {kind.decode('ascii', 'replace')!r} was simplified or omitted")
            self.fallback_text(run, records)

    def drawing_transform(self, node, component, width, height):
        offset = 8 if component[:4] == component[4:8] else 4
        x, y, group, _, ow, oh, cw, ch, flags, angle, cx, cy, matrix_count = unpack_from("<iiHHIIIIIhiiH", component, offset)
        attrs(node, groupLevel=group)
        attrs(node.find(q("hp:offset")), x=x, y=y)
        attrs(node.find(q("hp:orgSz")), width=ow or width, height=oh or height)
        attrs(node.find(q("hp:curSz")), width=cw or width, height=ch or height)
        attrs(node.find(q("hp:flip")), horizontal=flags & 1, vertical=(flags >> 1) & 1)
        attrs(node.find(q("hp:rotationInfo")), angle=angle, centerX=cx, centerY=cy, rotateimage=(flags >> 2) & 1)
        offset += 44
        end = offset + 48 + 96 * matrix_count
        if end > len(component):
            raise HwpxError("Truncated HWP drawing transform")
        info = node.find(q("hp:renderingInfo"))
        del info[:]
        kinds = ("transMatrix",) + ("scaMatrix", "rotMatrix") * matrix_count
        for index, kind in enumerate(kinds):
            matrix = unpack_from("<6d", component, offset + index * 48)
            if not all(map(isfinite, matrix)):
                raise HwpxError("Invalid HWP drawing transform")
            coordinates(E.SubElement(info, q("hc:" + kind)), ("e1", "e2", "e3", "e4", "e5", "e6"), matrix)
        return end

    def basic_shape(self, tag, data, component):
        node = picture_new(self.package, ident=str(next(self.ids)))
        node.tag = q("hp:" + tag)
        del node.attrib["reverse"]
        shape_content = [node.find(q("hp:" + tag)) for tag in ("imgRect", "imgClip", "inMargin", "imgDim", "effects")]
        for child in (*shape_content, node.find(q("hc:img"))):
            node.remove(child)
        width, height = object_position(node, data)
        offset = self.drawing_transform(node, component, width, height)
        content = E.Element(q("hp:content"))
        color, stroke_width, flags, outline = unpack_from("<IiIB", component, offset) if len(component) >= offset + 13 else (0, 0, 0, 0)
        E.SubElement(content, q("hp:lineShape"), color=rgb(color), width=str(max(0, stroke_width)),
                     style=choice(LINE_TYPES, flags & 63), endCap=choice(("ROUND", "FLAT", "SQUARE"), (flags >> 6) & 15),
                     headStyle="NORMAL", tailStyle="NORMAL", headfill="0", tailfill="0",
                     headSz="SMALL_SMALL", tailSz="SMALL_SMALL",
                     outlineStyle=choice(("NORMAL", "OUTER", "INNER"), outline), alpha="0")
        if len(component) >= offset + 17:
            write_fill(content, component, offset + 13, self.warn)
        return node, content, width

    def line(self, data, component, raw):
        node, content, _ = self.basic_shape("line", data, component)
        sx, sy, ex, ey, reverse = unpack_from("<4iH", raw)
        attrs(node, isReverseHV=reverse & 1)
        E.SubElement(content, q("hc:startPt"), x=str(sx), y=str(sy))
        E.SubElement(content, q("hc:endPt"), x=str(ex), y=str(ey))
        node[6:6] = list(content)
        return node

    def ole(self, data, component, raw):
        _, x, y, ident = unpack_from("<IiiI", raw)
        name = f"bin{ident:04x}.ole"
        extension, compression = self.picture_refs.get(ident, ("", 0))
        if extension != "ole" or ("bindata", name) not in self.source.streams:
            self.warn("Missing or unsupported embedded OLE data was omitted")
            return None
        if ident not in self.pictures:
            blob = self.stream("bindata", name, compressed=bool(self.flags & 1) if not compression else compression == 1)
            self.register_media(ident, blob, "ole", "application/octet-stream")
        node, content, _ = self.basic_shape("ole", data, component)
        attrs(node, objectType="UNKNOWN", binaryItemIDRef=self.pictures[ident], hasMoniker=0, drawAspect="CONTENT", eqBaseLine=0)
        node.insert(6, E.Element(q("hc:extent"), x=str(x), y=str(y)))
        node[7:7] = list(content)
        # The bundled rhwp reader treats an empty OLE shapeComment as an opening tag.
        node.remove(node.find(q("hp:shapeComment")))
        return node

    def rectangle(self, data, component, raw, records):
        node, content, width = self.basic_shape("rect", data, component)
        ratio, *points = unpack_from("<B8i", raw)
        attrs(node, ratio=ratio)
        lists = list(paragraph_lists(records))
        if lists:
            header, paragraphs = lists[0]
            draw = E.SubElement(content, q("hp:drawText"), name="", editable="0", lastWidth=str(width))
            sub = self.sublist(draw, paragraphs)
            flags = unpack_from("<I", header, 2)[0]
            attrs(sub, vertAlign=choice(("TOP", "CENTER", "BOTTOM"), (flags >> 21) & 3))
            margins = unpack_from("<4h", header, 8) if len(header) >= 16 else (0, 0, 0, 0)
            coordinates(E.SubElement(draw, q("hp:textMargin")), MARGINS, margins)
            if len(lists) > 1:
                self.warn("Additional rectangle text lists were omitted")
        for index, (x, y) in enumerate(zip(points[::2], points[1::2])):
            E.SubElement(content, q(f"hc:pt{index}"), x=str(x), y=str(y))
        node[6:6] = list(content)
        return node

    def picture(self, data, component, raw):
        bright, contrast, effect, ident = unpack_from("<bbBH", raw, 68)
        extension, compression = self.picture_refs.get(ident, ("", 0))
        name = f"bin{ident:04x}.{extension}"
        if (extension not in IMAGE_TYPES and extension != "tmp") or ("bindata", name) not in self.source.streams:
            self.warn("Linked or unsupported picture data was omitted")
            return None
        if ident not in self.pictures:
            blob = self.stream("bindata", name, compressed=bool(self.flags & 1) if not compression else compression == 1)
            if extension == "tmp":
                extension = next((ext for ext, magic in (("png", b"\x89PNG\r\n\x1a\n"), ("jpg", b"\xff\xd8\xff"),
                                  ("gif", b"GIF8"), ("bmp", b"BM")) if blob.startswith(magic)), "")
                if not extension:
                    self.warn("Unrecognized embedded picture data was omitted")
                    return None
            self.register_media(ident, blob, extension, IMAGE_TYPES[extension])
        picture = picture_new(self.package, ident=str(next(self.ids)))
        width, height = object_position(picture, data)
        self.drawing_transform(picture, component, width, height)
        x = unpack_from("<4i", raw, 12)
        y = unpack_from("<4i", raw, 28)
        original = max(x) - min(x), max(y) - min(y)
        if min(original) <= 0:
            original = width, height
            x, y = (0, width, width, 0), (0, 0, height, height)
        for point, px, py in zip(picture.find(q("hp:imgRect")), x, y):
            attrs(point, x=px, y=py)
        clip = unpack_from("<4i", raw, 44)
        coordinates(picture.find(q("hp:imgClip")), ("left", "top", "right", "bottom"), clip)
        coordinates(picture.find(q("hp:inMargin")), MARGINS, unpack_from("<4h", raw, 60))
        if len(raw) >= 90:
            dim = unpack_from("<2I", raw, 82)
        else:
            dim = original
        coordinates(picture.find(q("hp:imgDim")), ("dimwidth", "dimheight"), dim if min(dim) > 0 else original)
        attrs(picture.find(q("hc:img")), binaryItemIDRef=self.pictures[ident], bright=bright, contrast=contrast,
              effect=choice(("REAL_PIC", "GRAY_SCALE", "BLACK_WHITE", "PATTERN_8X8"), effect))
        return picture

    def register_media(self, ident, blob, extension, media_type):
        item = self.pictures[ident] = f"image{ident}"
        href = f"BinData/{item}.{extension}"
        self.package.parts[href] = blob
        self.package.items[item] = href
        manifest = self.package.tree(CONTENT).find(q("opf:manifest"))
        E.SubElement(manifest, q("opf:item"), id=item, href=href, isEmbeded="1", **{"media-type": media_type})


def convert_hwp(data):
    try:
        return HwpConversion(data).convert()
    except (StructError, UnicodeError) as exc:
        raise HwpxError("Malformed HWP binary data") from exc
