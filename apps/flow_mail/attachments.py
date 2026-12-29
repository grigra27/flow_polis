"""Private outgoing document validation. Never parse unbounded Office packages."""
import io
import re
import struct
import zipfile
import warnings

import olefile
from defusedxml import ElementTree
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfReader
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject
from pathlib import PurePath

MAX_FILE_BYTES = 15 * 1024 * 1024
MIME = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".xls": "application/vnd.ms-excel",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def validate_file(filename, data):
    if (
        not isinstance(filename, str)
        or len(filename) > 200
        or filename.startswith(".")
        or filename.strip() != filename
        or re.search(r"[\x00-\x1f\x7f/\\:\u202a-\u202e\u2066-\u2069]", filename)
    ):
        raise ValueError("invalid_filename")
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("invalid_file_size")
    suffix = PurePath(filename).suffix.lower()
    if suffix not in MIME:
        raise ValueError("unsupported_file")
    signature = {
        ".pdf": b"%PDF-",
        ".jpg": b"\xff\xd8\xff",
        ".jpeg": b"\xff\xd8\xff",
        ".png": b"\x89PNG\r\n\x1a\n",
        ".docx": b"PK\x03\x04",
        ".xlsx": b"PK\x03\x04",
        ".doc": bytes.fromhex("D0CF11E0A1B11AE1"),
        ".xls": bytes.fromhex("D0CF11E0A1B11AE1"),
    }
    if not data.startswith(signature[suffix]):
        raise ValueError("invalid_file")
    try:
        if suffix == ".pdf":
            _pdf(data)
        elif suffix in (".docx", ".xlsx"):
            _open_xml(data, suffix)
        elif suffix in (".xls", ".doc"):
            _legacy(data, suffix)
        else:
            _image(data, suffix)
    except Exception:
        # Never propagate a parser error containing the file name or content.
        raise ValueError("unsafe_or_unreadable_file") from None
    return MIME[suffix]


def _check(condition):
    if not condition:
        raise ValueError("invalid_file")


def _image(data, suffix):
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as img:
            _check(img.format == ("PNG" if suffix == ".png" else "JPEG"))
            _check(
                img.width * img.height <= 32_000_000
                and getattr(img, "n_frames", 1) == 1
            )
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            img.load()
    _check(data.endswith(b"IEND\xaeB\x60\x82" if suffix == ".png" else b"\xff\xd9"))


def _pdf(data):
    _check(data.rstrip().endswith(b"%%EOF"))
    reader = PdfReader(io.BytesIO(data), strict=True)
    _check(not reader.is_encrypted and 0 < len(reader.pages) <= 1000)
    pending = [reader.trailer]
    seen = set()
    while pending:
        item = pending.pop()
        if isinstance(item, IndirectObject):
            key = (item.idnum, item.generation)
            if key in seen:
                continue
            seen.add(key)
            _check(len(seen) < 60000)
            pending.append(item.get_object())
        elif isinstance(item, DictionaryObject):
            _check(
                not set(item).intersection(
                    {
                        "/AA",
                        "/OpenAction",
                        "/JS",
                        "/JavaScript",
                        "/EmbeddedFiles",
                        "/EF",
                        "/XFA",
                        "/RichMediaContent",
                    }
                )
            )
            action = str(item.get("/S", ""))
            _check(
                action
                not in {
                    "/Launch",
                    "/JavaScript",
                    "/ImportData",
                    "/SubmitForm",
                    "/GoToR",
                }
            )
            pending.extend(item.values())
        elif isinstance(item, ArrayObject):
            pending.extend(item)


def _open_xml(data, suffix):
    main, mime = {
        ".xlsx": ("xl/workbook.xml", "spreadsheetml.sheet.main+xml"),
        ".docx": ("word/document.xml", "wordprocessingml.document.main+xml"),
    }[suffix]
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        _check(0 < len(infos) <= 2048)
        _check(sum(i.file_size for i in infos) <= 64 * 1024 * 1024)
        names = {i.filename.casefold() for i in infos}
        _check(len(names) == len(infos) and main in names and "_rels/.rels" in names)
        declared = False
        for i in infos:
            name = i.filename.casefold()
            _check(
                not (i.flag_bits & 1) and not name.startswith("/") and "\\" not in name
            )
            _check(".." not in name.split("/") and not i.filename.startswith("."))
            _check(
                not re.search(
                    r"vba|macrosheet|activex|embeddings|externallinks|customui", name
                )
            )
            _check(
                not name.endswith(
                    (".bin", ".exe", ".dll", ".js", ".zip", ".vbs", ".ps1")
                )
            )
            chunk = z.read(i)  # also checks central-directory consistency and CRC
            _check(
                not chunk.startswith(
                    (b"MZ", b"PK\x03\x04", bytes.fromhex("D0CF11E0A1B11AE1"))
                )
            )
            if not name.endswith((".xml", ".rels")):
                continue
            _check(len(chunk) <= 16 * 1024 * 1024)
            root = ElementTree.fromstring(chunk, forbid_dtd=True)
            if name == main:
                _check(
                    root.tag.endswith("}workbook" if suffix == ".xlsx" else "}document")
                )
            for e in root.iter():
                attrs = e.attrib
                content_type = attrs.get("ContentType", "").casefold()
                rel_type = attrs.get("Type", "").casefold()
                _check(
                    not re.search(
                        r"macro|vba|activex|oleobject|attachedtemplate",
                        content_type + rel_type,
                    )
                )
                _check(
                    attrs.get("TargetMode", "").casefold() != "external"
                    or rel_type.endswith("/hyperlink")
                    and attrs.get("Target", "")
                    .lower()
                    .startswith(("https:", "mailto:"))
                )
                if (
                    name == "[content_types].xml"
                    and attrs.get("PartName") == "/" + main
                ):
                    declared = (
                        content_type
                        == "application/vnd.openxmlformats-officedocument." + mime
                    )
                if e.tag.endswith(("}f", "}instrText")):
                    _check(
                        not re.search(
                            r"\b(DDEAUTO|DDE|EXEC|CALL|REGISTER|WEBSERVICE)\b|\|.*!",
                            e.text or "",
                            re.I,
                        )
                    )
        _check(declared)


def _legacy(data, suffix):
    """Limit legacy files to verifiable, unencrypted Word and BIFF8 documents."""
    with olefile.OleFileIO(
        io.BytesIO(data), raise_defects=olefile.DEFECT_INCORRECT
    ) as ole:
        entries = ole.listdir(streams=True, storages=True)
        names = {entry[0].casefold() for entry in entries}
        _check(
            entries and all(len(e) == 1 for e in entries)
        )  # no embedded/VBA storages
        common = {
            "\x05summaryinformation",
            "\x05documentsummaryinformation",
            "\x01compobj",
            "\x01ole",  # LibreOffice writes a standard top-level OLE descriptor.
        }
        if suffix == ".doc":
            _check(
                "worddocument" in names
                and names <= common | {"worddocument", "0table", "1table", "data"}
            )
            word = ole.openstream("WordDocument").read()
            flags = struct.unpack_from("<H", word, 10)[0]
            _check(
                word[:2] == b"\xec\xa5" and len(word) >= 0x160 and not flags & 0x8101
            )
            _check(("1table" if flags & 0x200 else "0table") in names)
            # Word 97+ command customisations may contain macro commands.
            _check(struct.unpack_from("<H", word, 2)[0] >= 0xC1)
            _check(not any(word[0x15C:0x160]))
        else:
            _check("workbook" in names and names <= common | {"workbook"})
            book = ole.openstream("Workbook").read()
            _check(book[:2] == b"\x09\x08")
            pos, sheets, end = 0, 0, False
            while pos + 4 <= len(book):
                kind, size = struct.unpack_from("<HH", book, pos)
                if not kind and not size and not any(book[pos:]):
                    break
                pos += 4
                _check(pos + size <= len(book) and kind not in (0x002F, 0x00D3, 0x01BA))
                if kind == 0x0809:
                    version, subtype = struct.unpack_from("<HH", book, pos)
                    _check(
                        size >= 4 and version == 0x0600 and subtype in (5, 0x10, 0x20)
                    )
                    sheets += int(subtype == 0x10)
                if kind == 0x0085:
                    _check(size >= 6 and book[pos + 5] in (0, 2))
                end = kind == 0x000A
                pos += size
            _check(sheets and end)
        _check(not ole.parsing_issues)


def validate_xlsx_ids(data, request_id, summary_id):
    """Only called for a previously checked response template, never for an extra."""
    try:
        book = load_workbook(
            io.BytesIO(data), read_only=True, data_only=False, keep_links=False
        )
        try:
            sheet = book["_meta"]
            expected = [
                ("template_version", 2),
                ("summary_id", summary_id),
                ("request_id", request_id),
            ]
            actual = list(
                sheet.iter_rows(min_row=1, max_row=3, max_col=2, values_only=True)
            )
            _check(sheet.sheet_state == "veryHidden" and actual == expected)
            _check(all(type(v) is int or v is None for k, v in actual))
        finally:
            book.close()
    except Exception:
        raise ValueError("template_mismatch") from None
