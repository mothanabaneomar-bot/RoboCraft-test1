"""Read structured CSV/XLSX evidence without executing cells or changing source files."""

from collections.abc import Iterable, Mapping
import csv
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from functools import cache
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import posixpath
import re
import unicodedata
from typing import Literal, get_args, get_origin, get_type_hints
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
from zlib import error as DecompressionError

from defusedxml import ElementTree as XML
from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.utils.exceptions import InvalidFileException

from .contracts import TABLES, ImportReport, Issue, Origin, Record, ReviewDecision, Severity, columns
from .validation import analyze

MAX_BYTES = 12 * 1024 * 1024
MAX_EXPANDED = 64 * 1024 * 1024
MAX_ROWS = 60000
MAX_COLS = 40
MAX_FILES = 128
MAX_BATCH_BYTES = 96 * 1024 * 1024
MAX_XML_DEPTH = 32
MAX_XML_NODES = 2_000_000
MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?\Z")
EXCEL_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?\Z")
CELL_ADDRESS = re.compile(r"[A-Z]{1,2}[1-9][0-9]{0,4}\Z")
LEGACY_OPTIONAL_COLUMNS = {"cash_events": {"installment_ref", "included_in_opening_cash"}, "sales": {"day_complete"},
                           "lots": {"cleared_before", "clearance_ref"},
                           "offers": {"business_line_ref"}, "inbound": {"business_line_ref"},
                           "return_evidence": {"quarantine_exit_ref", "quarantine_exit_at", "quarantine_exit_units"}}


class InvalidInput(ValueError):
    pass


class _ExcelNumber(str):
    """Numeric XML text, distinct from a literal Excel text cell."""


def _safe_identifier(text):
    return (
        bool(text) and text == text.strip()
        and not text.startswith(("=", "+", "-", "@"))
        and text == unicodedata.normalize("NFKC", text)
        and not unicodedata.category(text[0]).startswith("M")
        and all(unicodedata.category(ch)[0] in "LMN" or ch in " _-./:#()" for ch in text)
        and not any(0xFE00 <= ord(ch) <= 0xFE0F or 0xE0100 <= ord(ch) <= 0xE01EF
                    or ord(ch) == 0x034F for ch in text)
    )


def _fixed_excel_number(text):
    if len(text) > 34 or not EXCEL_NUMBER.fullmatch(text):
        raise ValueError("Invalid Excel numeric token")
    number = Decimal(text)
    if abs(number.as_tuple().exponent) > 28 or abs(number.adjusted()) > 27:
        raise ValueError("Excel numeric scale exceeds limit")
    fixed = format(number, "f")
    if len(fixed) > 28:
        raise ValueError("Excel numeric precision exceeds limit")
    return fixed


@cache
def _hints(table):
    return get_type_hints(TABLES[table][0])


def _convert(text, typ):
    args = get_args(typ)
    if type(None) in args:
        if text == "":
            return None
        typ = next(t for t in args if t is not type(None))
    if not text or text != text.strip() or len(text) > 2048:
        raise ValueError("missing, padded or overlong value")
    if typ is str:
        if not _safe_identifier(text):
            raise ValueError("expected plain identifier")
        return text
    if get_origin(typ) is Literal:
        if text not in get_args(typ):
            raise ValueError("unknown enumerated value")
        return text
    if isinstance(typ, type) and issubclass(typ, Enum):
        return typ(text)
    if typ is bool:
        if text not in ("true", "false"):
            raise ValueError("expected true or false")
        return text == "true"
    if isinstance(text, _ExcelNumber) and typ in (int, Decimal):
        text = _fixed_excel_number(text)
        if typ is int and "." in text:
            whole, _, fractional = text.partition(".")
            if not fractional.strip("0"):
                text = whole
    if typ is int:
        if not re.fullmatch(r"-?[0-9]{1,16}", text):
            raise ValueError("expected integer")
        return int(text)
    if typ is Decimal:
        if len(text) > 28 or not DECIMAL.fullmatch(text):
            raise ValueError("expected exact decimal text")
        return Decimal(text)
    if typ is date:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            raise ValueError("expected ISO date")
        return date.fromisoformat(text)
    if typ is datetime:
        value = datetime.fromisoformat(text)
        if "T" not in text or value.utcoffset() is None:
            raise ValueError("timestamp requires a time and UTC offset")
        return value.astimezone(timezone.utc)
    raise TypeError(f"unsupported contract type {typ}")


def _sheet_rows(table, data, filename, digest, records, issues, present, tenant_id):
    iterator = iter(data)
    header = tuple(next(iterator, ()))
    loc = Origin(filename, digest, table, 1)
    if table not in TABLES:
        issues.append(Issue("UNKNOWN_TABLE", Severity.ERROR, "", "Unexpected input table.", (loc,)))
        return
    expected = set(columns(table))
    missing = expected - set(header)
    if (len(header) != len(set(header)) or set(header) - expected
            or missing - LEGACY_OPTIONAL_COLUMNS.get(table, set())):
        issues.append(Issue("HEADER", Severity.ERROR, "", "Missing, duplicate or unknown columns.", (loc,)))
        return
    present.add(table)
    hints = _hints(table)
    for number, row in enumerate(iterator, 2):
        origin = Origin(filename, digest, table, number)
        if number > MAX_ROWS + 1:
            raise InvalidInput("row limit exceeded")
        if not any(v != "" for v in row):
            continue
        if len(row) != len(header):
            issues.append(Issue("ROW_WIDTH", Severity.ERROR, "", "Unexpected field count.", (origin,)))
            continue
        raw = dict(zip(header, row, strict=True))
        if raw["tenant_id"] != tenant_id:
            issues.append(
                Issue(
                    "TENANT_MISMATCH",
                    Severity.ERROR,
                    "tenant_id",
                    "Row does not belong to this import session.",
                    (origin,),
                )
            )
            continue
        typed = {}
        for name, typ in hints.items():
            try:
                value = raw.get(name, "")
                if value is None:
                    raise ValueError("formula or unsupported Excel cell")
                typed[name] = _convert(value, typ)
            except (ValueError, OverflowError):
                code = "MISSING_FIELD" if value == "" else "INVALID_FIELD"
                issues.append(
                    Issue(
                        code,
                        Severity.ERROR,
                        name,
                        "Supply a valid literal in the documented type.",
                        (origin,),
                    )
                )
        if len(typed) == len(expected):
            records.append(Record(origin, TABLES[table][0](**typed), tuple(raw.items())))


def _plain_inline_rows(root):
    """Decode simple text from the already validated XML, letting openpyxl handle other cells."""
    sheet = root.find(MAIN + "sheetData")
    if sheet is None:
        return None
    rows = []
    width = 0
    for row in sheet:
        if row.tag != MAIN + "row" or row.attrib.keys() != {"r"}:
            return None
        expected_row = int(row.attrib["r"])
        if not len(rows) < expected_row <= MAX_ROWS + 1:
            return None
        values = []
        for cell in row:
            if (cell.tag != MAIN + "c" or cell.attrib.keys() != {"r", "t"} or cell.get("t") != "inlineStr"
                    or len(cell) != 1 or cell[0].tag != MAIN + "is"):
                return None
            text = cell[0]
            if len(text) != 1 or text[0].tag != MAIN + "t" or len(text[0]):
                return None
            r, c = coordinate_to_tuple(cell.attrib["r"])
            if r != expected_row or not len(values) < c <= MAX_COLS:
                return None
            values.extend([""] * (c - len(values) - 1))
            values.append(text[0].text or "")
        if values:
            rows.extend([()] * (expected_row - len(rows) - 1))
            rows.append(tuple(values))
            width = max(width, len(values))
    # Fall back on any additional cell outside the rows traversed above.
    if sum(map(len, sheet)) != sum(1 for _ in root.iter(MAIN + "c")):
        return None
    return (row + ("",) * (width - len(row)) for row in rows)


def _preflight_part(archive, entry):
    with archive.open(entry) as stream:
        parser = XML.iterparse(stream, events=("start", "end"), forbid_dtd=True)
        parents = []
        count = 0
        for event, node in parser:
            if event == "end":
                parents.pop()
                if parents:
                    parents[-1].remove(node)
                continue
            count += 1
            if len(parents) >= MAX_XML_DEPTH or count > MAX_XML_NODES:
                raise InvalidInput("XML structure exceeds limits")
            parents.append(node)
            if node.tag == MAIN + "c":
                address = node.get("r", "")
                if not CELL_ADDRESS.fullmatch(address):
                    raise InvalidInput("Invalid worksheet cell address")
                row, col = coordinate_to_tuple(address)
                if row > MAX_ROWS + 1 or col > MAX_COLS:
                    raise InvalidInput("Worksheet dimensions exceed limits")
            elif node.tag == MAIN + "row":
                row = node.get("r")
                if row is not None and (not re.fullmatch(r"[1-9][0-9]{0,4}", row)
                                        or int(row) > MAX_ROWS + 1):
                    raise InvalidInput("Worksheet row exceeds limits")


def _workbook_rows(payload, filename, digest, records, issues, present, tenant_id):
    with ZipFile(BytesIO(payload)) as archive:
        entries = archive.infolist()
        names = {e.filename for e in entries}
        if (
            len(entries) > 500
            or len(names) != len(entries)
            or sum(e.file_size for e in entries) > MAX_EXPANDED
        ):
            raise InvalidInput("unsafe workbook size or duplicate part")
        for entry in entries:
            name = entry.filename
            if (entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED} or entry.flag_bits & 1
                    or "\\" in name or ":" in name
                    or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))):
                raise InvalidInput("Unsupported workbook archive part")
            if name.lower().endswith("vbaproject.bin") or name.lower().startswith("xl/externallinks/"):
                raise InvalidInput("macros or external links are not accepted")
            if name.lower().endswith((".xml", ".rels")):
                _preflight_part(archive, entry)
            if name.endswith(".rels"):
                rels = XML.fromstring(archive.read(name))
                if any(r.get("TargetMode", "").lower() == "external" for r in rels):
                    raise InvalidInput("external relationship")
        book_node = XML.fromstring(archive.read("xl/workbook.xml"))
        book_rels = XML.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {r.attrib["Id"]: r.attrib["Target"] for r in book_rels}
        sheets = book_node.findall(f"{MAIN}sheets/{MAIN}sheet")
        sheet_names = [node.attrib["name"].casefold() for node in sheets]
        if (len(sheets) > len(TABLES) or len(sheet_names) != len(set(sheet_names))
                or len(targets) != len(book_rels)):
            raise InvalidInput("Ambiguous workbook sheets or relationships")
        wb = load_workbook(BytesIO(payload), read_only=True, data_only=False, keep_links=False)
        try:
            for sheet_node in sheets:
                name = sheet_node.attrib["name"]
                if name not in TABLES:
                    _sheet_rows(name, (), filename, digest, records, issues, present, tenant_id)
                    continue
                target = targets[sheet_node.attrib[REL + "id"]]
                part = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
                if not part.startswith("xl/worksheets/"):
                    raise InvalidInput("unexpected worksheet part")
                root = XML.fromstring(archive.read(part))
                worksheet = wb[name]
                simple = _plain_inline_rows(root)
                if simple is not None:
                    _sheet_rows(name, simple, filename, digest, records, issues, present, tenant_id)
                    continue
                # Excel's stored numeric token preserves price precision. A displayed
                # string or a binary floating-point round trip can change a penny/fils.
                numeric = {}
                addresses = set()
                max_row = max_col = 0
                for cell in root.iter(MAIN + "c"):
                    address = cell.attrib["r"]
                    if address in addresses:
                        raise InvalidInput("Duplicate worksheet cell")
                    addresses.add(address)
                    r, c = coordinate_to_tuple(address)
                    max_row, max_col = max(max_row, r), max(max_col, c)
                    if max_row > MAX_ROWS + 1 or max_col > MAX_COLS:
                        raise InvalidInput("worksheet dimensions exceed limits")
                    token = cell.findtext(MAIN + "v")
                    if cell.get("t", "n") == "n" and token is not None:
                        numeric[address] = _ExcelNumber(token)

                def values():
                    for cells in worksheet.iter_rows(min_row=1, min_col=1, max_row=max_row, max_col=max_col):
                        out = []
                        for cell in cells:
                            v = cell.value
                            if cell.data_type in ("f", "e"):
                                out.append(None)
                            elif v is None:
                                out.append("")
                            elif isinstance(v, datetime):
                                # Excel serial dates have no time zone. Accept a midnight
                                # serial for date-only columns; timestamps require ISO text.
                                out.append(v.date().isoformat() if v.time() == time.min else v.isoformat())
                            elif isinstance(v, date):
                                out.append(v.isoformat())
                            elif isinstance(v, bool):
                                out.append(str(v).lower())
                            else:
                                out.append(numeric.get(cell.coordinate, str(v)))
                        yield out

                _sheet_rows(
                    name, values() if max_row else (), filename, digest, records, issues, present, tenant_id
                )
        finally:
            wb.close()


def load_inputs(
    paths: Path | Iterable[Path],
    *,
    tenant_id: str,
    as_of: datetime,
    business_tz: tzinfo | None = None,
    max_age: Mapping[str, timedelta] | None = None,
    warn_above: Mapping[tuple[str, str], Decimal] | None = None,
    reviews: Iterable[ReviewDecision] = (),
) -> ImportReport:
    """Read one workbook, CSV, directory of CSVs, or multiple local sources.

    The caller supplies authenticated tenant context. Financial readiness also
    requires the pharmacy's business zone, freshness windows and anomaly limits.
    A failed file is never partially ingested.
    """
    if not _safe_identifier(tenant_id) or as_of.utcoffset() is None:
        raise ValueError("tenant and timezone-aware cutoff required")
    if business_tz is not None and not isinstance(business_tz, tzinfo):
        raise ValueError("business_tz must be a time zone")
    if isinstance(paths, (str, Path)):
        paths = (Path(paths),)
    records, issues = [], []
    present = set()
    files = []
    for entry in paths:
        path = Path(entry)
        for file in path.glob("*.csv") if path.is_dir() else (path,):
            files.append(file)
            if len(files) > MAX_FILES:
                raise InvalidInput("Import file count exceeds limit")
    files.sort()
    if not files:
        issues.append(Issue("NO_FILES", Severity.ERROR, "", "No input files.", ()))
    remaining_bytes = MAX_BATCH_BYTES
    for path in files:
        digest = ""
        staged, file_issues, file_tables = [], [], set()
        try:
            with path.open("rb") as handle:
                payload = handle.read(max(0, min(remaining_bytes, MAX_BYTES)) + 1)
            remaining_bytes -= len(payload)
            if len(payload) > MAX_BYTES or remaining_bytes < 0:
                raise InvalidInput("input exceeds size limit")
            digest = sha256(payload).hexdigest()
            if path.suffix.lower() == ".csv":
                data = csv.reader(StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
                _sheet_rows(path.stem, data, path.name, digest, staged, file_issues, file_tables, tenant_id)
            elif path.suffix.lower() == ".xlsx":
                _workbook_rows(payload, path.name, digest, staged, file_issues, file_tables, tenant_id)
            else:
                raise InvalidInput("only CSV or XLSX is supported")
        except (
            OSError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            csv.Error,
            BadZipFile,
            ParseError,
            DefusedXmlException,
            InvalidFileException,
            OverflowError,
            RuntimeError,
            DecompressionError,
        ):
            table = path.stem if path.suffix.lower() == ".csv" and path.stem in TABLES else ""
            issues.append(
                Issue(
                    "INVALID_FILE",
                    Severity.ERROR,
                    "",
                    "Unreadable, unsafe or unsupported file.",
                    (Origin(path.name, digest, table, 0),),
                )
            )
            continue
        records.extend(staged)
        issues.extend(file_issues)
        present.update(file_tables)
    return analyze(
        records, issues, tenant_id, as_of.astimezone(timezone.utc),
        max_age or {}, warn_above or {}, tuple(reviews), present, business_tz=business_tz,
    )
