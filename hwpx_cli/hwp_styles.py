"""Map HWP DocInfo reference tables to OWPML header definitions."""
# 본 제품은 한컴의 HWP 문서 파일(.hwp) 공개 문서를 참고하여 개발하였습니다.

from collections import defaultdict
from copy import deepcopy
from struct import unpack_from

from lxml import etree as E

from .package import HwpxError, q


LANGUAGES = ("hangul", "latin", "hanja", "japanese", "other", "symbol", "user")
LINE_TYPES = (
    "NONE", "SOLID", "DASH", "DOT", "DASH_DOT", "DASH_DOT_DOT", "LONG_DASH",
    "CIRCLE", "DOUBLE_SLIM", "SLIM_THICK", "THICK_SLIM", "SLIM_THICK_SLIM",
    "WAVE", "DOUBLE_WAVE", "THICK3D", "THICKREV3D", "3D", "REV3D",
)
LINE_WIDTHS = ("0.1", "0.12", "0.15", "0.2", "0.25", "0.3", "0.4", "0.5",
               "0.6", "0.7", "1.0", "1.5", "2.0", "3.0", "4.0", "5.0")
NUMBER_FORMATS = ("DIGIT", "CIRCLED_DIGIT", "ROMAN_CAPITAL", "ROMAN_SMALL", "LATIN_CAPITAL",
                  "LATIN_SMALL", "HANGUL", "HANJA")


def attrs(node, **values):
    node.attrib.update({key: str(value) for key, value in values.items()})


def choice(values, index):
    return values[index] if index < len(values) else values[0]


def rgb(value):
    return f"#{value & 255:02X}{(value >> 8) & 255:02X}{(value >> 16) & 255:02X}"


def hwp_string(data, offset):
    end = offset + 2 + 2 * unpack_from("<H", data, offset)[0]
    if end > len(data):
        raise HwpxError("Truncated HWP string")
    value = data[offset + 2:end].decode("utf-16-le").rstrip("\0")
    return value, end


def descendants(records):
    for tag, data, children in records:
        yield tag, data, children
        yield from descendants(children)


def write_header(head, records, warn):
    by_tag = defaultdict(list)
    for tag, data, _ in descendants(records):
        by_tag[tag].append(data)
    if not by_tag[16] or not by_tag[17]:
        raise HwpxError("Missing HWP document properties or ID mappings")
    sections, *start = unpack_from("<7H", by_tag[16][0])
    attrs(head.find(q("hh:beginNum")), **dict(zip(("page", "footnote", "endnote", "pic", "tbl", "equation"), start)))
    refs = head.find(q("hh:refList"))
    faces = refs.find(q("hh:fontfaces"))
    cursor = 0
    for node, count in zip(faces, unpack_from("<7I", by_tag[17][0], 4)):
        if count > len(by_tag[19]) - cursor:
            raise HwpxError("Truncated HWP font table")
        if count:
            base = deepcopy(node[0])
            del node[:]
            for index, data in enumerate(by_tag[19][cursor:cursor + count]):
                font = deepcopy(base)
                attrs(font, id=index, face=hwp_string(data, 1)[0], type="HFT" if data[0] & 3 == 2 else "TTF")
                node.append(font)
        node.set("fontCnt", str(len(node)))
        cursor += count
    if cursor != len(by_tag[19]):
        raise HwpxError("HWP font table count mismatch")

    for tag, name, start_id, writer in (
        (20, "borderFills", 1, write_border),
        (21, "charProperties", 0, write_character),
        (22, "tabProperties", 0, write_tab),
        (25, "paraProperties", 0, write_paragraph_style),
        (26, "styles", 0, write_style),
    ):
        group = refs.find(q("hh:" + name))
        base = deepcopy(group[0])
        del group[:]
        if not by_tag[tag]:
            attrs(base, id=start_id)
            group.append(base)
        for index, data in enumerate(by_tag[tag], start_id):
            node = deepcopy(base)
            attrs(node, id=index)
            writer(node, data, warn)
            group.append(node)
        attrs(group, itemCnt=len(group))
    for tag, name, writer in ((23, "numberings", write_numbering), (24, "bullets", write_bullet)):
        if by_tag[tag]:
            group = E.Element(q("hh:" + name), itemCnt=str(len(by_tag[tag])))
            refs.insert(refs.index(refs.find(q("hh:paraProperties"))), group)
            for index, data in enumerate(by_tag[tag], 1):
                writer(group, index, data, warn)
    for node in refs.find(q("hh:paraProperties")):
        heading = node.find(q("hh:heading"))
        kind = heading.get("type")
        if kind in ("NUMBER", "BULLET") and not 1 <= int(heading.get("idRef")) <= len(by_tag[23 if kind == "NUMBER" else 24]):
            attrs(heading, type="NONE", idRef=0, level=0)
            warn("Invalid paragraph numbering references were replaced with defaults")
    counts = {
        name: len(refs.find(q("hh:" + name))) for name in ("charProperties", "paraProperties", "styles", "borderFills")
    }
    counts["borderFills"] += 1  # Border IDs are one-based; zero means no border.
    return sections, by_tag[18], counts, len(by_tag[23])


def write_border(node, data, warn):
    flags = unpack_from("<H", data)[0]
    attrs(node, threeD=flags & 1, shadow=(flags >> 1) & 1)
    slash, backslash = (flags >> 8) & 3, (flags >> 10) & 1
    if flags & (1 << 13):
        center = "VERTICAL" if slash & 1 and not backslash else "HORIZONTAL" if not slash & 1 and backslash else "CROSS"
        attrs(node, centerLine=center)
    shapes = ("NONE", "ALL", "CENTER", "CENTER_BELOW", "ALL", "ALL", "CENTER_ABOVE", "ALL")
    attrs(node.find(q("hh:slash")), type=shapes[(flags >> 2) & 7], Crooked=slash, isCounter=(flags >> 11) & 1)
    attrs(node.find(q("hh:backSlash")), type=shapes[(flags >> 5) & 7], Crooked=backslash, isCounter=(flags >> 12) & 1)
    for offset, tag in enumerate(("leftBorder", "rightBorder", "topBorder", "bottomBorder", "diagonal")):
        kind, width, color = unpack_from("<BBI", data, 2 + 6 * offset)
        attrs(node.find(q("hh:" + tag)), type=choice(LINE_TYPES, {2: 3, 3: 2}.get(kind, kind)),
              width=f"{choice(LINE_WIDTHS, width)} mm", color=rgb(color))
    if len(data) >= 36:
        write_fill(node, data, 32, warn)


def write_fill(node, data, offset, warn):
    fill = unpack_from("<I", data, offset)[0]
    if fill == 1:
        face, hatch, pattern = unpack_from("<III", data, offset + 4)
        brush = E.SubElement(node, q("hc:fillBrush"))
        fill_attrs = {"faceColor": "none" if face == 0xFFFFFFFF else rgb(face), "hatchColor": rgb(hatch), "alpha": "0"}
        if pattern < 6:
            fill_attrs["hatchStyle"] = ("HORIZONTAL", "VERTICAL", "BACK_SLASH", "SLASH", "CROSS", "CROSS_DIAGONAL")[pattern]
        E.SubElement(brush, q("hc:winBrush"), **fill_attrs)
    elif fill & 4 and not fill & 2:
        offset += 4 + (12 if fill & 1 else 0)
        kind, angle, x, y, step, count = unpack_from("<B4iI", data, offset)
        if not 2 <= count <= 64:
            warn("Unsupported gradient fill was omitted")
            return
        offset += 21
        if count > 2:
            offset += 4 * count
        colors = unpack_from("<" + str(count) + "I", data, offset)
        offset += 4 * count
        extra = unpack_from("<I", data, offset)[0] if len(data) >= offset + 4 else 0
        center = data[offset + 4] if extra and len(data) > offset + 4 else 0
        alpha_offset = offset + 4 + extra
        alpha = data[alpha_offset] if len(data) > alpha_offset else 0
        brush = E.SubElement(node, q("hc:fillBrush"))
        gradient = E.SubElement(brush, q("hc:gradation"))
        attrs(gradient, type=choice(("LINEAR", "LINEAR", "RADIAL", "CONICAL", "SQUARE"), kind),
              angle=angle, centerX=x, centerY=y, step=step, stepCenter=center, alpha=alpha / 255)
        for color in colors:
            E.SubElement(gradient, q("hc:color"), value=rgb(color))
    elif fill:
        warn("Image or unsupported fills were omitted")


def write_character(node, data, warn):
    for tag, form, offset in (("fontRef", "7H", 0), ("ratio", "7B", 14), ("spacing", "7b", 21),
                              ("relSz", "7B", 28), ("offset", "7b", 35)):
        attrs(node.find(q("hh:" + tag)), **dict(zip(LANGUAGES, unpack_from("<" + form, data, offset))))
    height, flags, sx, sy, text, underline, shade, shadow = unpack_from("<iIbb4I", data, 42)
    border = unpack_from("<H", data, 68)[0] if len(data) >= 70 else 0
    attrs(node, height=height, textColor=rgb(text), shadeColor="none" if shade == 0xFFFFFFFF else rgb(shade),
          useFontSpace=(flags >> 25) & 1, useKerning=(flags >> 30) & 1, borderFillIDRef=border)
    for bit, tag in ((0, "italic"), (1, "bold"), (13, "emboss"), (14, "engrave"), (15, "supscript"), (16, "subscript")):
        if flags & (1 << bit):
            node.insert(5, E.Element(q("hh:" + tag)))
    attrs(node.find(q("hh:underline")), type=("NONE", "BOTTOM", "NONE", "TOP")[(flags >> 2) & 3],
          shape=choice(LINE_TYPES, (flags >> 4) & 15 or 1), color=rgb(underline))
    if (flags >> 18) & 7 and (flags >> 26) & 15:
        strike = unpack_from("<I", data, 70)[0] if len(data) >= 74 else 0
        attrs(node.find(q("hh:strikeout")), shape=choice(LINE_TYPES, (flags >> 26) & 15), color=rgb(strike))
    attrs(node.find(q("hh:shadow")), type=choice(("NONE", "DROP", "CONTINUOUS"), (flags >> 11) & 3),
          color=rgb(shadow), offsetX=sx, offsetY=sy)
    if (flags >> 8) & 7 or (flags >> 21) & 15:
        warn("Character outlines or emphasis marks were omitted")


def write_tab(node, data, warn):
    flags, count = unpack_from("<II", data)
    if count > (len(data) - 8) // 8:
        raise HwpxError("Truncated HWP tab table")
    attrs(node, autoTabLeft=flags & 1, autoTabRight=(flags >> 1) & 1)
    for index in range(count):
        position, kind, leader = unpack_from("<IBB", data, 8 + 8 * index)
        item = E.SubElement(node, q("hh:tabItem"))
        attrs(item, pos=position, type=choice(("LEFT", "RIGHT", "CENTER", "DECIMAL"), kind),
              leader=choice(LINE_TYPES, leader), unit="HWPUNIT")


def write_paragraph_style(node, data, warn):
    flags, left, right, indent, before, after, spacing, tab, numbering, border, *offsets = unpack_from("<I6i3H4h", data)
    flags2 = unpack_from("<I", data, 42)[0] if len(data) >= 46 else 0
    kind = flags & 3
    if len(data) >= 54:
        kind, spacing = unpack_from("<Ii", data, 46)
        kind &= 31
    attrs(node, tabPrIDRef=tab, condense=(flags >> 9) & 127, snapToGrid=(flags >> 8) & 1,
          fontLineHeight=(flags >> 22) & 1)
    attrs(node.find(q("hh:align")), horizontal=choice(("JUSTIFY", "LEFT", "RIGHT", "CENTER", "DISTRIBUTE", "DISTRIBUTE_SPACE"),
                                                    (flags >> 2) & 7),
          vertical=("BASELINE", "TOP", "CENTER", "BOTTOM")[(flags >> 20) & 3])
    level = min(unpack_from("<I", data, 54)[0], 9) if len(data) >= 58 else 0
    attrs(node.find(q("hh:heading")), type=("NONE", "OUTLINE", "NUMBER", "BULLET")[(flags >> 23) & 3],
          idRef=numbering, level=max(level, (flags >> 25) & 7))
    attrs(node.find(q("hh:breakSetting")), breakLatinWord=choice(("KEEP_WORD", "HYPHENATION", "BREAK_WORD"), (flags >> 5) & 3),
          breakNonLatinWord="KEEP_WORD" if flags & 128 else "BREAK_WORD", widowOrphan=(flags >> 16) & 1,
          keepWithNext=(flags >> 17) & 1, keepLines=(flags >> 18) & 1, pageBreakBefore=(flags >> 19) & 1,
          lineWrap=choice(("BREAK", "SQUEEZE", "KEEP"), flags2 & 3))
    attrs(node.find(q("hh:autoSpacing")), eAsianEng=(flags2 >> 4) & 1, eAsianNum=(flags2 >> 5) & 1)
    # HWP stores both whole-unit and character-unit paragraph margins in the same integer.
    margin = node.find(q("hh:margin"))
    line = node.find(q("hh:lineSpacing"))
    attrs(line, type=choice(("PERCENT", "FIXED", "BETWEEN_LINES", "AT_LEAST"), kind), value=spacing)
    for child, value in zip(margin, (indent, left, right, before, after)):
        attrs(child, value=value)
    switch = E.Element(q("hp:switch"))
    case = E.SubElement(switch, q("hp:case"),
                        {q("hp:required-namespace"): "http://www.hancom.co.kr/hwpml/2016/HwpUnitChar"})
    fallback = E.SubElement(switch, q("hp:default"))
    node.insert(node.index(margin), switch)
    case.extend((deepcopy(margin), deepcopy(line)))
    fallback.extend((margin, line))
    for child in case[0]:
        value = int(child.get("value"))
        attrs(child, value=value // 2, unit="CHAR" if value % 2 else "HWPUNIT")
    if kind:
        attrs(case[1], value=int(spacing / 2))
    attrs(node.find(q("hh:border")), borderFillIDRef=border, offsetLeft=offsets[0], offsetRight=offsets[1],
          offsetTop=offsets[2], offsetBottom=offsets[3], connect=(flags >> 28) & 1, ignoreMargin=(flags >> 29) & 1)


def write_style(node, data, warn):
    local, offset = hwp_string(data, 0)
    english, offset = hwp_string(data, offset)
    kind, next_style, language, para, char = unpack_from("<BBhHH", data, offset)
    attrs(node, name=local, engName=english, type="CHAR" if kind & 1 else "PARA", nextStyleIDRef=next_style,
          langID=language, paraPrIDRef=para, charPrIDRef=char)


def para_head(parent, data, level, start=None, checked=False):
    flags, width, distance, char = unpack_from("<IhhI", data)
    head = E.SubElement(parent, q("hh:paraHead"))
    attrs(head, level=level, align=choice(("LEFT", "CENTER", "RIGHT"), flags & 3),
          useInstWidth=(flags >> 2) & 1, autoIndent=(flags >> 3) & 1, widthAdjust=width,
          textOffsetType="HWPUNIT" if flags & 16 else "PERCENT", textOffset=distance,
          numFormat={8: "HANGUL_SYLLABLE", 12: "HANGUL_NUMBER", 13: "HANJA_NUMBER"}.get(
              (flags >> 5) & 15, choice(NUMBER_FORMATS[:6], (flags >> 5) & 15)),
          charPrIDRef=char,
          checkable=int(checked))
    if start is not None:
        attrs(head, start=start)
    return head


def write_numbering(group, ident, data, warn):
    node = E.SubElement(group, q("hh:numbering"), id=str(ident))
    offset = 0
    for level in range(1, 8):
        head = para_head(node, data[offset:offset + 12], level)
        head.text, offset = hwp_string(data, offset + 12)
    start = unpack_from("<H", data, offset)[0]
    attrs(node, start=start)
    offset += 2
    for level, head in enumerate(node):
        level_start = unpack_from("<I", data, offset + 4 * level)[0] if len(data) >= offset + 28 else start
        attrs(head, start=level_start)
    if any(data[offset + 28:]):
        warn("Extended numbering definitions were simplified")


def write_bullet(group, ident, data, warn):
    char = unpack_from("<H", data, 12)[0]
    node = E.SubElement(group, q("hh:bullet"), id=str(ident), char=chr(char) if char else "•", useImage="0")
    if len(data) >= 18 and unpack_from("<I", data, 14)[0]:
        warn("Picture bullets were converted to text bullets")
    checked = unpack_from("<H", data, 22)[0] if len(data) >= 24 else 0
    if checked:
        attrs(node, checkedChar=chr(checked))
    para_head(node, data, 0, checked=bool(checked))
