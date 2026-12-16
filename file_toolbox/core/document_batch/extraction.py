"""Bounded, opt-in extraction. Parser diagnostics never contain exception strings."""

import logging
import re
import struct
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from io import BytesIO
from typing import Literal
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from .models import RootMap, ScanRecord
from .scanner import ScanInputChanged, check_cancel, read_scan_bytes, verify_scan_fingerprint

MAX_INPUT_BYTES = 16 * 1024 * 1024
_MAX_XML = 4 * 1024 * 1024
_MAX_CHARS = 200_000
_MAX_BLOCKS = 10_000
_MAX_PAGES = 200
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_COMPLEX = frozenset(
    [
        "ins",
        "del",
        "moveFrom",
        "moveTo",
        "cellIns",
        "cellDel",
        "cellMerge",
        "fldSimple",
        "fldChar",
        "instrText",
        "sdt",
        "altChunk",
        "object",
        "drawing",
        "pict",
        "txbxContent",
        "commentRangeStart",
        "commentReference",
        "footnoteReference",
        "endnoteReference",
        "sym",
        "vanish",
        "delText",
        "ruby",
        "subDoc",
    ]
)
_EXTRA_PARTS = re.compile(
    r"word/(?:header[^/]*|footer[^/]*|footnotes|endnotes|comments[^/]*)\.xml$"
)

_INLINE_CONTAINERS = frozenset(
    _W + tag for tag in ("hyperlink", "smartTag", "customXml", "dir", "bdo")
)
_INLINE_METADATA = frozenset(
    _W + tag
    for tag in (
        "pPr",
        "smartTagPr",
        "customXmlPr",
        "bookmarkStart",
        "bookmarkEnd",
        "proofErr",
        "permStart",
        "permEnd",
    )
)

ExtractionStatus = Literal["complete", "partial", "empty", "not_extracted"]


@dataclass(frozen=True)
class TextBlock:
    location: str
    text: str = field(repr=False)
    boundary: str | None = None


@dataclass(frozen=True)
class ExtractionInfo:
    extractor: str
    coverage: str
    status: ExtractionStatus
    issues: tuple[str, ...]
    blocks: int
    limited_locations: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtractedText:
    info: ExtractionInfo
    blocks: tuple[TextBlock, ...] = field(repr=False)


class _StopExtraction(Exception):
    pass


class _Collector:
    def __init__(self, cancel: Callable[[], bool] | None) -> None:
        self.cancel = cancel
        self.blocks: list[TextBlock] = []
        self.issues: set[str] = set()
        self.limited_locations: list[str] = []
        self.chars = 0

    def add(self, location: str, text: str, boundary: str | None = None) -> None:
        check_cancel(self.cancel)
        self.chars += len(text)
        if self.chars > _MAX_CHARS or len(self.blocks) >= _MAX_BLOCKS:
            self.limited_locations.append(location)
            raise _StopExtraction("text_limit")
        if "\ufffd" in text or "\x00" in text:
            self.issues.add("unreliable_characters")
        self.blocks.append(TextBlock(location, text, boundary))

    def finish(self, extractor: str, coverage: str) -> ExtractedText:
        has_text = any(block.text.strip() for block in self.blocks)
        status: ExtractionStatus
        if self.issues:
            status = "partial" if has_text else "not_extracted"
        else:
            status = "complete" if has_text else "empty"
        return ExtractedText(
            ExtractionInfo(
                extractor,
                coverage,
                status,
                tuple(sorted(self.issues)),
                len(self.blocks),
                tuple(dict.fromkeys(self.limited_locations)),
            ),
            tuple(self.blocks),
        )


def _paragraph(node: ET.Element, out: _Collector) -> str:
    chunks: list[str] = []
    # Transparent wrappers preserve run order. Never silently accept unknown
    # inline markup or infer a view of tracked revisions/fields/text boxes.
    pending = [iter(node)]
    while pending:
        child = next(pending[-1], None)
        if child is None:
            pending.pop()
        elif child.tag in _INLINE_CONTAINERS:
            if len(pending) >= 128:
                out.issues.add("docx_inline_depth_limit")
            else:
                pending.append(iter(child))
        elif child.tag == _W + "r":
            for item in child:
                if item.tag == _W + "t":
                    chunks.append(item.text or "")
                elif item.tag in {_W + "tab", _W + "br", _W + "cr"}:
                    chunks.append("\t" if item.tag == _W + "tab" else "\n")
                elif item.tag == _W + "noBreakHyphen":
                    chunks.append("\u2011")
                elif item.tag not in {_W + "rPr", _W + "lastRenderedPageBreak"}:
                    out.issues.add("docx_unhandled_markup")
        elif child.tag not in _INLINE_METADATA and child.tag.removeprefix(_W) not in _COMPLEX:
            out.issues.add("docx_unhandled_inline_content")
    return "".join(chunks)


def _table(table: ET.Element, location: str, out: _Collector) -> None:
    out.add(location, "", "table_start")
    if any(part.tag not in {_W + "tr", _W + "tblPr", _W + "tblGrid"} for part in table):
        out.issues.add("docx_unhandled_table_content")
    for row_no, row in enumerate(table.findall(_W + "tr"), 1):
        row_at = f"{location}/row:{row_no}"
        out.add(row_at, "", "row_start")
        if any(part.tag not in {_W + "tc", _W + "trPr", _W + "tblPrEx"} for part in row):
            out.issues.add("docx_unhandled_table_content")
        for cell_no, cell in enumerate(row.findall(_W + "tc"), 1):
            cell_at = f"{row_at}/cell:{cell_no}"
            props = cell.find(_W + "tcPr")
            if props is not None and any(
                part.tag in {_W + "gridSpan", _W + "vMerge", _W + "hMerge"} for part in props
            ):
                out.issues.add("docx_merged_cells")
            out.add(cell_at, "", "cell_start")
            para = 0
            for child in cell:
                if child.tag == _W + "p":
                    para += 1
                    out.add(f"{cell_at}/paragraph:{para}", _paragraph(child, out))
                elif child.tag != _W + "tcPr":
                    out.issues.add("docx_unhandled_table_content")
        out.add(row_at, "", "row_end")
    out.add(location, "", "table_end")


def _docx(data: bytearray, out: _Collector) -> None:
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise _StopExtraction("docx_encrypted_or_legacy_container")
    # Cap the central directory before ZipFile materializes all its entries.
    # ZIP64 and multi-disk archives are outside the scope of small DOCX files.
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if end < 0 or len(data) - end < 22:
        raise BadZipFile
    disk, central_disk, local_count, count, central_size, start, comment = struct.unpack_from(
        "<HHHHIIH", data, end + 4
    )
    if disk or central_disk or local_count != count or count > 2048 or central_size > 1024 * 1024:
        raise _StopExtraction("docx_archive_limit")
    if start + central_size != end or end + 22 + comment != len(data):
        raise BadZipFile
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 2048:
            raise _StopExtraction("docx_archive_limit")
        docs = [item for item in entries if item.filename == "word/document.xml"]
        if len(docs) != 1:
            raise _StopExtraction("docx_missing_or_duplicate_body")
        info = docs[0]
        if info.flag_bits & 1:
            raise _StopExtraction("encrypted")
        if (
            info.file_size > _MAX_XML
            or info.file_size > max(1, info.compress_size) * 200
            or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
        ):
            raise _StopExtraction("docx_archive_limit")
        if any(_EXTRA_PARTS.fullmatch(item.filename) for item in entries):
            out.issues.add("docx_extra_parts_not_read")
        with archive.open(info) as stream:
            xml = stream.read(_MAX_XML + 1)
        if len(xml) > _MAX_XML:
            raise _StopExtraction("docx_archive_limit")
    decoded = xml.decode("utf-8-sig")
    if "<!DOCTYPE" in decoded or "<!ENTITY" in decoded or "\x00" in decoded:
        raise _StopExtraction("docx_xml_unsupported")
    document = ET.fromstring(decoded)
    bodies = document.findall(_W + "body")
    if document.tag != _W + "document" or len(bodies) != 1:
        raise _StopExtraction("docx_missing_or_duplicate_body")
    body = bodies[0]
    for index, node in enumerate(body.iter()):
        if index % 256 == 0:
            check_cancel(out.cancel)
        tag = node.tag.removeprefix(_W)
        if tag in _COMPLEX or tag.endswith("PrChange") or tag.startswith("move"):
            out.issues.add("docx_complex_or_visual_content")
        elif tag == "numPr":
            out.issues.add("docx_numbering_not_reconstructed")
    paragraphs = tables = 0
    for node in body:
        if node.tag == _W + "p":
            paragraphs += 1
            out.add(f"paragraph:{paragraphs}", _paragraph(node, out))
        elif node.tag == _W + "tbl":
            tables += 1
            _table(node, f"table:{tables}", out)
        elif node.tag != _W + "sectPr":
            out.issues.add("docx_unhandled_body_content")


@contextmanager
def _pdf_diagnostics(out: _Collector) -> Iterator[None]:
    # pypdf emits via module loggers; filter only this extraction's thread/context,
    # without changing levels, handlers, or logging of other workers.
    active = ContextVar("document_batch_pdf_diagnostics", default=False)
    loggers = [
        logging.getLogger(name)
        for name in sys.modules.copy()
        if name == "pypdf" or name.startswith("pypdf.")
    ]

    def suppress(record: logging.LogRecord) -> bool:
        if not active.get():
            return True
        if record.levelno >= logging.WARNING:
            out.issues.add("pdf_parser_warning")
        return False

    token = active.set(True)
    for logger in loggers:
        logger.addFilter(suppress)
    try:
        yield
    finally:
        active.reset(token)
        for logger in loggers:
            logger.removeFilter(suppress)


def _pdf(data: bytearray, out: _Collector) -> None:
    from pypdf import PdfReader
    from pypdf.errors import LimitReachedError

    try:
        from pypdf import apply_configuration
    except ImportError as error:
        # Older API cannot enforce scoped limits; don't fall back to unbounded parsing.
        raise _StopExtraction("pdf_scoped_limits_unavailable") from error

    with (
        _pdf_diagnostics(out),
        apply_configuration(
            maximum_declared_stream_length=2_000_000,
            array_based_stream_maximum_output_length=2_000_000,
            zlib_maximum_output_length=2_000_000,
            zlib_maximum_recovery_input_length=0,
            brotli_maximum_output_length=2_000_000,
            lzw_maximum_output_length=2_000_000,
            run_length_maximum_output_length=2_000_000,
            jbig2_maximum_output_length=2_000_000,
            stream_decoding_work_maximum_length=4_000_000,
            stream_parsing_work_maximum_count=50_000,
            stream_filters_maximum_length=4,
            flate_maximum_columns=10_000,
            flate_maximum_row_length=20_000,
            image_maximum_buffer_size=2_000_000,
            array_maximum_element_count=10_000,
            dictionary_maximum_element_count=10_000,
            page_tree_maximum_entries=1_000,
            page_tree_maximum_page_entries=20_000,
            page_tree_maximum_depth=32,
            xform_maximum_invocations_per_extraction=16,
            jbig2dec_binary=None,
            disable_legacy_handling=True,
        ),
    ):
        try:
            with PdfReader(BytesIO(data), strict=True, xref_stream_maximum_entries=50_000) as pdf:
                if pdf.is_encrypted:
                    raise _StopExtraction("encrypted")
                if "/AcroForm" in pdf.root_object:
                    out.issues.add("pdf_forms_not_read")
                count = len(pdf.pages)
                if count > _MAX_PAGES:
                    out.issues.add("pdf_page_limit")
                    out.limited_locations.append(f"pages:{_MAX_PAGES + 1}-{count}")
                for index in range(min(count, _MAX_PAGES)):
                    check_cancel(out.cancel)
                    location = f"page:{index + 1}"
                    page = pdf.pages[index]
                    if "/Annots" in page:
                        out.issues.add("pdf_annotations_not_read")
                        out.limited_locations.append(location)
                    # The text extractor does not decode image pixels. Forms may carry
                    # text, but the presence of external/inline graphics warrants review.
                    resources = page.get("/Resources")
                    if resources is not None and "/XObject" in resources.get_object():
                        out.issues.add("pdf_visual_content_not_verified")
                        out.limited_locations.append(location)

                    def observe(operator: bytes, *_: object, at: str = location) -> None:
                        if operator == b"INLINE IMAGE":
                            out.issues.add("pdf_visual_content_not_verified")
                            if at not in out.limited_locations:
                                out.limited_locations.append(at)

                    raw = page.extract_text(visitor_operand_before=observe)
                    if not raw.strip():
                        out.issues.add("pdf_page_without_text")
                        out.limited_locations.append(location)
                    else:
                        out.add(location, raw)
                if not count:
                    out.issues.add("pdf_no_pages")
        except LimitReachedError as error:
            raise _StopExtraction("pdf_parser_limit") from error


def extract_text(
    roots: RootMap,
    record: ScanRecord,
    *,
    cancel_check: Callable[[], bool] | None = None,
    verify_unparsed: bool = False,
) -> ExtractedText:
    """Extract verified bytes; optionally recheck unparsed formats/sizes without capturing bytes."""
    out = _Collector(cancel_check)
    check_cancel(cancel_check)
    if record.format == "pdf":
        from pypdf import __version__

        extractor, coverage = f"pypdf/{__version__}:1", "pdf_page_text_layer"
    elif record.format == "docx":
        extractor, coverage = "docx-xml/1", "docx_main_body_paragraphs_and_table_cells"
    elif record.format in {"txt", "md", "markdown"}:
        extractor, coverage = "text/1", "plain_source_lines"
    else:
        extractor, coverage = "none", "none"
        out.issues.add("unsupported_extractor")
    if record.sha256 is None or record.size is None or record.status != "ok":
        out.issues.add("scan_not_verified")
    elif extractor == "none" or record.size > MAX_INPUT_BYTES:
        if extractor != "none":
            out.issues.add("input_size_limit")
        if verify_unparsed:
            try:
                verify_scan_fingerprint(roots, record, cancel_check=cancel_check)
            except ScanInputChanged:
                out.issues.add("input_changed")
            except OSError:
                out.issues.add("read_failed")
    else:
        from pypdf.errors import PyPdfError

        try:
            data = read_scan_bytes(
                roots, record, max_bytes=MAX_INPUT_BYTES, cancel_check=cancel_check
            )
            if record.format == "pdf":
                _pdf(data, out)
            elif record.format == "docx":
                _docx(data, out)
            else:
                encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                text = data.decode(encoding)
                if "\x00" in text:
                    raise _StopExtraction("text_encoding_or_binary")
                for index, line in enumerate(text.splitlines(), 1):
                    out.add(f"line:{index}", line)
        except ScanInputChanged:
            out.issues.add("input_changed")
        except _StopExtraction as error:
            out.issues.add(str(error))  # Only our fixed diagnostic codes.
        except UnicodeError:
            out.issues.add("text_encoding_or_binary")
        except OSError:
            out.issues.add("read_failed")
        except (
            BadZipFile,
            ET.ParseError,
            PyPdfError,
            ZlibError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            OverflowError,
            RuntimeError,
            EOFError,
        ):
            out.issues.add("malformed_document")
    check_cancel(cancel_check)
    return out.finish(extractor, coverage)
