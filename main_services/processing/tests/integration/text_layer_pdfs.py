"""One-page searchable PDFs with an invisible text layer, for the `pdf_text` scan tests.

`layer1_pdf` writes the text as text layer version 1 of the PDF builder did: Helvetica for
each Windows-1252 character, and the ZapfDingbats black square (U+25A0) for each other
character. `layer2_pdf` writes every character through a ToUnicode map, as version 2 does.
`pdftotext` of the first gives black squares for Cyrillic letters, and of the second the letters.
"""


def _pdf(content: bytes, fonts: dict) -> bytes:
    """A one-page A4 PDF. `fonts` maps a resource name to its objects, which start at object 5."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", b"", b""]
    references = []
    for name, bodies in fonts.items():
        first = len(objects) + 1
        references.append(b"/%s %d 0 R" % (name.encode("ascii"), first))
        objects += bodies
    objects[2] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << %s >> >> "
                  b"/Contents 4 0 R >>" % b" ".join(references))
    objects[3] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def _literal(data: bytes) -> bytes:
    return b"(" + data.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def layer1_pdf(lines: list) -> bytes:
    """The text layer of version 1: one black square for each character outside Windows-1252."""
    shows = []
    for row, line in enumerate(lines):
        shows.append(b"1 0 0 1 72 %d Tm" % (770 - 30 * row))
        for char in line:
            try:
                shows.append(b"/F1 12 Tf %s Tj" % _literal(char.encode("cp1252")))
            except UnicodeEncodeError:
                shows.append(b"/F2 12 Tf (n) Tj")
    content = b"BT 3 Tr\n" + b"\n".join(shows) + b"\nET"
    return _pdf(content, {"F1": [b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"],
                          "F2": [b"<< /Type /Font /Subtype /Type1 /BaseFont /ZapfDingbats >>"]})


def layer2_pdf(lines: list) -> bytes:
    """The text layer of version 2: two-byte codes with a ToUnicode map, so every character survives."""
    characters = sorted({char for line in lines for char in line})
    codes = {char: index + 1 for index, char in enumerate(characters)}
    shows = [b"1 0 0 1 72 %d Tm <%s> Tj" % (770 - 30 * row, "".join("%04X" % codes[char] for char in line).encode("ascii"))
             for row, line in enumerate(lines)]
    content = b"BT 3 Tr /F1 12 Tf\n" + b"\n".join(shows) + b"\nET"
    cmap = "\n".join(["/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
                      "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
                      "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
                      "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
                      "%d beginbfchar" % len(codes)]
                     + ["<%04X> <%s>" % (code, char.encode("utf-16-be").hex().upper()) for char, code in codes.items()]
                     + ["endbfchar", "endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"]
                     ).encode("ascii")
    return _layer2(content, cmap)


def _layer2(content: bytes, cmap: bytes) -> bytes:
    font = 5  # the first object after the catalog, the page list, the page and its content
    return _pdf(content, {"F1": [
        b"<< /Type /Font /Subtype /Type0 /BaseFont /GlyphLessFont /Encoding /Identity-H "
        b"/DescendantFonts [%d 0 R] /ToUnicode %d 0 R >>" % (font + 1, font + 3),
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /GlyphLessFont "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/FontDescriptor %d 0 R /DW 500 >>" % (font + 2),
        b"<< /Type /FontDescriptor /FontName /GlyphLessFont /Flags 4 /FontBBox [0 0 500 1000] "
        b"/ItalicAngle 0 /Ascent 1000 /Descent 0 /CapHeight 1000 /StemV 80 >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(cmap), cmap),
    ]})
