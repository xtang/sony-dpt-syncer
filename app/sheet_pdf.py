"""Morning sheet PDF: pages drawn with Pillow at the reader's resolution, plus an invisible text layer.

Noto CJK ships as CFF-based collections that pure-Python PDF writers cannot embed, so glyphs are drawn
into the page image with FreeType. Note analysis reads page text with pypdf, so each line is also written
as invisible text in a tiny embedded font that has no outlines.
"""
from __future__ import annotations

import re
import struct
import zlib
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# DPT-RP1 screen: 1650x2200 px. At 200 dpi a page is 8.25x11 in, between A4 and Letter.
WIDTH, HEIGHT, DPI = 1650, 2200, 200
LEFT, RIGHT, TOP, BOTTOM = 150, 1500, 150, 2030
SCALE = 72/DPI
NOTO_FACES = {"ja": 0, "ko": 1, "zh": 2}
# (regular file, bold file, collection index per script); every Noto CJK collection uses one order.
FONT_CANDIDATES = [
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", NOTO_FACES),
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc", NOTO_FACES),
    ("/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc", "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Bold.ttc", NOTO_FACES),
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", None, {}),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", None, {}),
    ("/Library/Fonts/Arial Unicode.ttf", None, {}),
]
KANA = re.compile(r"[぀-ヿㇰ-ㇿｦ-ﾟ]")
HANGUL = re.compile(r"[ᄀ-ᇿ㄰-㆏가-힯]")
NO_LINE_START = set("、。，．,.!?！？:;：；)]}）］｝〕〉》」』】’”ー…々ゝゞぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮ")


def sheet_filename(day):
    return f"morning-sheet-{day}.pdf"


def script(text):
    # Han glyph shapes differ by region; kana marks Japanese text, which needs the JP forms.
    return "ja" if KANA.search(text) else "ko" if HANGUL.search(text) else "zh"


class Fonts:
    def __init__(self):
        for regular, bold, faces in FONT_CANDIDATES:
            if Path(regular).is_file():
                self.regular, self.faces = regular, faces
                self.bold = bold if bold and Path(bold).is_file() else regular
                break
        else:
            raise ValueError("未找到可显示中日文的字体（例如 Noto Sans CJK），无法生成晨间练习 PDF。请安装 fonts-noto-cjk；Docker 镜像已包含。")
        self.cache = {}

    def get(self, size, bold=False, lang="zh"):
        key = (size, bold, lang)
        if key not in self.cache:
            self.cache[key] = ImageFont.truetype(self.bold if bold else self.regular, size, index=self.faces.get(lang, 0),
                                                 layout_engine=ImageFont.Layout.BASIC)
        return self.cache[key]


def wrap(text, font, width):
    lines = []
    for paragraph in str(text).split("\n"):
        tokens = []
        for token in re.findall(r"[0-9A-Za-zÀ-ɏ'’_\-]+|\s|.", paragraph):
            tokens += list(token) if font.getlength(token) > width else [token]
        line, used = "", 0
        for token in tokens:
            size = font.getlength(token)
            # Closing punctuation and small kana hang at the line end instead of starting a line.
            if line and used+size > width and not token.isspace() and token[0] not in NO_LINE_START:
                lines.append(line.rstrip())
                line, used = "", 0
            if not line and token.isspace():
                continue
            line, used = line+token, used+size
        lines.append(line.rstrip())
    return lines


def inline(text):
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\*\*|__|`", "", text).strip()


class Layout:
    def __init__(self, fonts):
        self.fonts, self.pages, self.y = fonts, [[]], TOP

    def new_page(self):
        self.pages.append([])
        self.y = TOP

    def need(self, height):
        if self.y+height > BOTTOM and self.y > TOP:
            self.new_page()

    def lines(self, text, size, x=LEFT, width=None, bold=False, lang=None):
        return wrap(text, self.fonts.get(size, bold, lang or script(text)), width or RIGHT-x)

    def height(self, text, size, x=LEFT, width=None, bold=False, lang=None, gap=1.6):
        return len(self.lines(text, size, x, width, bold, lang)) * round(size*gap)

    def text(self, text, size, x=LEFT, width=None, bold=False, lang=None, gap=1.6, fill=0):
        lang = lang or script(text)
        for line in self.lines(text, size, x, width, bold, lang):
            self.need(round(size*gap))
            self.place(line, size, x, self.y+round(size*(gap-1)/2+size*.88), bold, lang, fill)
            self.y += round(size*gap)

    def place(self, line, size, x, baseline, bold=False, lang="zh", fill=0):
        if line.strip():
            self.pages[-1].append(("text", x, baseline, line, size, bold, lang, fill))

    def rule(self, y, x0=LEFT, x1=RIGHT, fill=190, width=2):
        self.pages[-1].append(("rule", x0, y, x1, fill, width))


def summary_body(markdown):
    """The saved summary without its title, basis note and source list, which the sheet header replaces."""
    for line in str(markdown).splitlines():
        line = line.strip()
        if line.startswith("## 来源笔记"):
            break
        if re.match(r"# ", line) or line.startswith(("时区：", "依据：")):
            continue
        yield line


def layout_sheet(fonts, day, zone, note_count, markdown, drill):
    page = Layout(fonts)
    page.text(f"晨间练习 · {day}", 60, bold=True, lang="zh", gap=1.4)
    page.text(f"{day} 的学习回顾 · {note_count} 条笔记 · {zone}", 28, lang="zh", fill=110)
    page.y += 16
    page.rule(page.y, fill=60, width=3)
    page.y += 40
    page.text("昨日总结", 44, bold=True, lang="zh", gap=1.5)
    blank = False
    for line in summary_body(markdown):
        heading = re.match(r"#{1,6}\s+(.*)", line)
        item = re.match(r"([-*+]|\d+[.)])\s+(.*)", line)
        if not line:
            if not blank:
                page.y += 14
            blank = True
            continue
        blank = False
        if heading:
            page.y += 18
            page.need(38*1.5+33*1.7)
            page.text(inline(heading[1]), 38, bold=True, gap=1.5)
        elif item:
            page.need(round(33*1.7))
            page.place("•" if item[1] in "-*+" else item[1], 33, LEFT+8, page.y+round(33*.35+33*.88), lang="zh")
            page.text(inline(item[2]), 33, LEFT+48, gap=1.7)
        else:
            page.text(inline(line), 33, gap=1.7)
    items = drill.get("items") or []
    if not items:
        page.y += 30
        page.need(200)
        page.rule(page.y, fill=170)
        page.y += 24
        page.text("今天没有练习题：练习题未能生成，这份晨间练习只包含总结。原因可在网页的笔记回顾中查看。", 30, lang="zh", fill=90)
        return page
    page.new_page()
    page.text("练习", 48, bold=True, lang="zh", gap=1.4)
    page.text("选择题：圈出你选择的字母。简答题：写在横线上。写完同步后，墨记会核对作答；答案在最后一页。", 28, lang="zh", fill=100, gap=1.6)
    page.text("题目由模型根据昨天的笔记生成，可能有误。", 28, lang="zh", fill=100, gap=1.6)
    page.y += 24
    indent = LEFT+80
    for number, item in enumerate(items, 1):
        lang = script(item["question"]+"".join(item.get("options", [])))
        stem = page.height(item["question"], 36, indent, lang=lang, gap=1.65)
        options = item.get("options") or []
        labels = [f"{chr(65+index)}   {option}" for index, option in enumerate(options)]
        font = fonts.get(34, False, lang)
        widest = max((font.getlength(label) for label in labels), default=0)
        span = RIGHT-indent
        # Short options share a row; each row stays tall enough to circle a letter.
        columns = 4 if widest <= span/4-30 else 2 if widest <= span/2-40 else 1
        rows = -(-len(labels)//columns) if labels else 0
        if columns == 1:
            body = sum(page.height(label, 34, indent+20, lang=lang, gap=1.9) for label in labels)
        else:
            body = rows*round(34*2.1)
        answer_lines = 0 if labels else 3
        page.need(stem+body+answer_lines*100+70)
        top = page.y
        page.place(f"{number}.", 36, LEFT, top+round(36*.325+36*.88), bold=True, lang="zh")
        page.text(item["question"], 36, indent, lang=lang, gap=1.65)
        page.y += 8
        if columns == 1:
            for label in labels:
                page.text(label, 34, indent+20, lang=lang, gap=1.9)
        else:
            for row in range(rows):
                for column in range(columns):
                    index = row*columns+column
                    if index < len(labels):
                        page.place(labels[index], 34, indent+20+column*(span//columns), page.y+round(34*.55+34*.88), lang=lang)
                page.y += round(34*2.1)
        for _ in range(answer_lines):
            page.y += 100
            page.rule(page.y, indent, RIGHT, fill=175)
        page.y += 60
    # The answer key always starts its own final page so answers stay out of sight while working.
    page.new_page()
    page.text("答案与解析", 48, bold=True, lang="zh", gap=1.4)
    page.y += 16
    for number, item in enumerate(items, 1):
        lang = script(item["question"]+item["answer"]+"".join(item.get("options", [])))
        if item.get("options"):
            index = ord(item["answer"])-65
            answer = f"{item['answer']}   {item['options'][index]}"
        else:
            answer = "参考答案：" + item["answer"]
        page.need(round(32*1.6)*2)
        top = page.y
        page.place(f"{number}.", 32, LEFT, top+round(32*.3+32*.88), bold=True, lang="zh")
        page.text(answer, 32, indent, bold=True, lang=lang, gap=1.6)
        notes = item.get("explanation", "")
        if item.get("sources"):
            notes += ("　" if notes else "") + "来源 " + " ".join(f"#{value}" for value in item["sources"])
        if notes:
            page.text(notes, 28, indent, lang=script(notes), gap=1.6, fill=70)
        page.y += 26
    return page


def render_pages(fonts, layout, day):
    pages = []
    for number, ops in enumerate(layout.pages, 1):
        image = Image.new("L", (WIDTH, HEIGHT), 255)
        draw = ImageDraw.Draw(image)
        runs = []
        footer = f"墨记 · 晨间练习 {day} · 第 {number} / {len(layout.pages)} 页"
        width = fonts.get(24, False, "zh").getlength(footer)
        for op in ops+[("text", round((WIDTH-width)/2), HEIGHT-90, footer, 24, False, "zh", 130)]:
            if op[0] == "text":
                _, x, baseline, text, size, bold, lang, fill = op
                font = fonts.get(size, bold, lang)
                draw.text((x, baseline), text, font=font, fill=fill, anchor="ls")
                runs.append((x, baseline, size, text, font.getlength(text)))
            else:
                _, x0, y, x1, fill, line = op
                draw.line((x0, y, x1, y), fill=fill, width=line)
        pages.append((image, runs))
    return pages


def glyphless_font():
    """A TrueType font with two empty glyphs: text set in it is selectable and extractable but never drawn."""
    def checksum(data):
        data += b"\0"*(-len(data) % 4)
        return sum(struct.unpack(f">{len(data)//4}I", data)) & 0xFFFFFFFF
    names = [(1, "MojiGlyphLess"), (2, "Regular"), (4, "MojiGlyphLess"), (6, "MojiGlyphLess")]
    records, strings = b"", b""
    for identifier, value in names:
        raw = value.encode("utf-16-be")
        records += struct.pack(">6H", 3, 1, 0x409, identifier, len(raw), len(strings))
        strings += raw
    tables = {
        b"OS/2": struct.pack(">HhHHHhhhhhhhhhhh10sIIII4sHHHhhhHHII", 1, 500, 400, 5, 0, 650, 700, 0, 140, 650, 700, 0, 480,
                             50, 250, 0, b"\0"*10, 0, 0, 0, 0, b"MOJI", 0x40, 0x20, 0xFFFF, 880, -120, 0, 880, 120, 1, 0),
        b"cmap": struct.pack(">HHHHI12H", 0, 1, 3, 1, 12, 4, 24, 0, 2, 2, 0, 0, 0xFFFF, 0, 0xFFFF, 1, 0),
        b"glyf": b"",
        b"head": struct.pack(">IIIIHHqqhhhhHHhhh", 0x10000, 0x10000, 0, 0x5F0F3CF5, 0x000B, 1000, 0, 0, 0, -120, 1000, 880, 0, 8, 2, 0, 0),
        b"hhea": struct.pack(">IhhhHhhhhhhhhhhhH", 0x10000, 880, -120, 0, 1000, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 2),
        b"hmtx": struct.pack(">HhHh", 1000, 0, 1000, 0),
        b"loca": struct.pack(">HHH", 0, 0, 0),
        b"maxp": struct.pack(">IHHHHHHHHHHHHHH", 0x10000, 2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0),
        b"name": struct.pack(">HHH", 0, len(names), 6+12*len(names))+records+strings,
        b"post": struct.pack(">IIhhIIIII", 0x30000, 0, -100, 50, 0, 0, 0, 0, 0),
    }
    count = len(tables)
    power = 1 << (count.bit_length()-1)
    header = struct.pack(">IHHHH", 0x10000, count, power*16, power.bit_length()-1, count*16-power*16)
    offset = len(header)+16*count
    directory, body = b"", b""
    for tag in sorted(tables):
        data = tables[tag]
        directory += struct.pack(">4sIII", tag, checksum(data), offset+len(body), len(data))
        body += data+b"\0"*(-len(data) % 4)
    font = bytearray(header+directory+body)
    head = offset+sum(len(tables[tag])+(-len(tables[tag]) % 4) for tag in sorted(tables) if tag < b"head")
    struct.pack_into(">I", font, head+8, (0xB1B0AFBA-checksum(bytes(font))) & 0xFFFFFFFF)
    return bytes(font)


def text_string(value):
    return b"<" + ("﻿"+value).encode("utf-16-be").hex().upper().encode() + b">"


def write_pdf(fonts, pages, title, identifier):
    chars = sorted({char for _, runs in pages for run in runs for char in run[3]})
    codes = {char: index for index, char in enumerate(chars, 1)}
    metric = fonts.get(1000)
    widths = {char: max(1, round(metric.getlength(char))) for char in chars}
    objects = {}

    def stream(data, extra=b""):
        packed = zlib.compress(data, 9)
        return b"<<"+extra+b"/Filter/FlateDecode/Length %d>>stream\n" % len(packed)+packed+b"\nendstream"

    first = 10
    kids = b" ".join(b"%d 0 R" % (first+3*index) for index in range(len(pages)))
    objects[1] = b"<</Type/Catalog/Pages 2 0 R>>"
    objects[2] = b"<</Type/Pages/Kids[%s]/Count %d>>" % (kids, len(pages))
    objects[3] = b"<</Type/Font/Subtype/Type0/BaseFont/MojiGlyphLess/Encoding/Identity-H/DescendantFonts[4 0 R]/ToUnicode 8 0 R>>"
    objects[4] = (b"<</Type/Font/Subtype/CIDFontType2/BaseFont/MojiGlyphLess/CIDSystemInfo<</Registry(Adobe)/Ordering(Identity)/Supplement 0>>"
                  b"/FontDescriptor 5 0 R/DW 1000/W[1[" + b" ".join(b"%d" % widths[char] for char in chars) + b"]]/CIDToGIDMap 7 0 R>>")
    objects[5] = b"<</Type/FontDescriptor/FontName/MojiGlyphLess/Flags 4/FontBBox[0 -120 1000 880]/ItalicAngle 0/Ascent 880/Descent -120/CapHeight 700/StemV 80/FontFile2 6 0 R>>"
    font = glyphless_font()
    objects[6] = stream(font, b"/Length1 %d" % len(font))
    # Every character code maps to the empty glyph 1.
    objects[7] = stream(b"\0\0"+b"\0\1"*len(chars))
    cmap = ["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def", "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange"]
    for start in range(0, len(chars), 100):
        chunk = chars[start:start+100]
        cmap += [f"{len(chunk)} beginbfchar"] + [f"<{codes[char]:04X}> <{char.encode('utf-16-be').hex().upper()}>" for char in chunk] + ["endbfchar"]
    cmap += ["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"]
    objects[8] = stream("\n".join(cmap).encode())
    objects[9] = b"<</Title " + text_string(title) + b"/Creator(Moji)/Producer(Moji)>>"
    for index, (image, runs) in enumerate(pages):
        number = first+3*index
        commands = [b"q %.2f 0 0 %.2f 0 0 cm /Im0 Do Q" % (WIDTH*SCALE, HEIGHT*SCALE), b"BT 3 Tr"]
        for x, baseline, size, text, drawn in runs:
            planned = sum(widths[char] for char in text)/1000*size
            # Horizontal scaling keeps the invisible line as wide as the drawn one, so selections line up.
            scale = drawn/planned*100 if planned else 100
            encoded = "".join(f"{codes[char]:04X}" for char in text)
            commands.append(b"/F1 %.2f Tf %.2f Tz 1 0 0 1 %.2f %.2f Tm <%s> Tj" % (size*SCALE, scale, x*SCALE, (HEIGHT-baseline)*SCALE, encoded.encode()))
        commands.append(b"ET")
        objects[number] = (b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 %.2f %.2f]/Resources<</XObject<</Im0 %d 0 R>>/Font<</F1 3 0 R>>/ProcSet[/PDF/Text/ImageB]>>/Contents %d 0 R>>"
                           % (WIDTH*SCALE, HEIGHT*SCALE, number+1, number+2))
        objects[number+1] = stream(image.tobytes(), b"/Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace/DeviceGray/BitsPerComponent 8" % image.size)
        objects[number+2] = stream(b"\n".join(commands))
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for number in sorted(objects):
        offsets[number] = len(output)
        output += b"%d 0 obj\n" % number + objects[number] + b"\nendobj\n"
    size = max(objects)+1
    xref = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % size
    output += b"".join(b"%010d 00000 n \n" % offsets[number] if number in offsets else b"0000000000 65535 f \n" for number in range(1, size))
    # The first /ID entry is permanent across later saves, which identifies a copy already on the reader.
    output += b"trailer\n<</Size %d/Root 1 0 R/Info 9 0 R/ID[<%s><%s>]>>\nstartxref\n%d\n%%%%EOF\n" % (size, identifier.encode(), identifier.encode(), xref)
    return bytes(output)


def render_sheet(day, zone, note_count, markdown, drill, identifier):
    """Return deterministic PDF bytes; drill is {"items": [...]}, identifier a hex string."""
    fonts = Fonts()
    layout = layout_sheet(fonts, day, zone, note_count, markdown, drill)
    return write_pdf(fonts, render_pages(fonts, layout, day), f"晨间练习 {day}", identifier)
