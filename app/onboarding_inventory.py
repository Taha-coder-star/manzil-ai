"""Read and validate the pilot inventory template before any live-table writes."""

import csv
import io
import posixpath
import re
import unicodedata
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

from psycopg.rows import tuple_row

from app import gazetteer, location
from app import onboarding_uploads as uploads
from app.demo_dataset import BEDROOMS_REQUIRED, PROPERTY_TYPES, TYPE_CATEGORY

MAX_ROWS = 500
MAX_COLUMNS = 64
MAX_PHOTOS = 20
STATUSES = {"active", "reserved", "on_hold", "sold", "rented", "withdrawn", "archived"}
UNITS = {"sq_ft": "sq_ft", "sqft": "sq_ft", "square_feet": "sq_ft", "sq_yd": "sq_yd",
         "sqyd": "sq_yd", "square_yards": "sq_yd", "marla": "marla", "kanal": "kanal"}
ALIASES = {
    "reference": "property_reference", "purpose": "purpose_sale_or_rent",
    "area_value": "size", "area_unit": "size_unit", "price_pkr": "asking_price_pkr",
    "last_availability_confirmation_yyyy_mm_dd": "last_availability_confirmation",
}
REQUIRED = {"property_reference", "area", "property_type", "purpose_sale_or_rent", "status", "size", "size_unit"}


class InventoryError(ValueError):
    pass


def token(value):
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")


def reference_key(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def has_restriction(value):
    return reference_key(value).rstrip(".") not in {"", "none", "no restrictions"}


def csv_rows(data):
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return ((number, cells, False) for number, cells in enumerate(
        csv.reader(io.StringIO(data.decode(encoding), newline=""), strict=True), 1,
    ))


def cell_column(reference):
    match = re.fullmatch(r"([A-Z]{1,3})[1-9][0-9]{0,6}", reference)
    if match is None:
        raise InventoryError("The workbook contains an invalid cell reference.")
    number = 0
    for char in match[1]:
        number = number * 26 + ord(char) - ord("A") + 1
    return number - 1


def cell_value(cell, strings):
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(item.text or "" for item in cell.iterfind(".//{*}t"))
    value = cell.findtext("{*}v", default="")
    if kind == "s":
        if not re.fullmatch(r"[0-9]{1,7}", value) or int(value) >= len(strings):
            raise InventoryError("The workbook contains an invalid shared string.")
        return strings[int(value)]
    return value


def workbook_rows(data):
    with ZipFile(io.BytesIO(data)) as archive:
        book = uploads.workbook_xml(archive, "xl/workbook.xml")
        links = uploads.workbook_xml(archive, "xl/_rels/workbook.xml.rels")
        epoch = book.find("{*}workbookPr")
        date_offset = 1462 if epoch is not None and epoch.get("date1904") in {"true", "1"} else 0
        sheets = [sheet for sheet in book.findall("./{*}sheets/{*}sheet")
                  if sheet.get("state", "visible") == "visible"]
        if not sheets:
            raise InventoryError("Make the inventory worksheet visible and upload it again.")
        relationship_id = next((value for key, value in sheets[0].attrib.items() if key.endswith("}id")), None)
        target = next((link.get("Target") for link in links
                       if link.get("Id") == relationship_id and link.get("Type", "").endswith("/worksheet")
                       and link.get("TargetMode") != "External"), None)
        path = posixpath.normpath(posixpath.join("xl", target or "")).lstrip("/")
        if not re.fullmatch(r"xl/worksheets/[^/]+\.xml", path):
            raise InventoryError("Put the inventory on the first visible worksheet.")
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = uploads.workbook_xml(archive, "xl/sharedStrings.xml", 4 * uploads.MIB)
            strings = ["".join(t.text or "" for t in item.iterfind(".//{*}t")) for item in shared]
        sheet = uploads.workbook_xml(archive, path, 8 * uploads.MIB)
        return date_offset, read_cells(sheet, strings)


def read_cells(sheet, strings):
    last_row = 0
    for row in sheet.findall("./{*}sheetData/{*}row"):
        number = int(row.get("r", last_row + 1))
        if not last_row < number <= 1048576:
            raise InventoryError("The worksheet has invalid row numbers.")
        last_row = number
        cells = {}
        invalid = False
        for cell in row.findall("{*}c"):
            index = cell_column(cell.get("r", ""))
            value = cell_value(cell, strings)
            is_invalid = cell.find("{*}f") is not None or cell.get("t") == "e"
            if index >= MAX_COLUMNS:
                if value or is_invalid:
                    raise InventoryError(f"Use at most {MAX_COLUMNS} inventory columns.")
                continue
            cells[index] = value
            invalid |= is_invalid
        yield number, [cells.get(i, "") for i in range(max(cells, default=-1) + 1)], invalid


def input_rows(data, content_type):
    try:
        offset, records = (None, csv_rows(data)) if content_type == "text/csv" else workbook_rows(data)
        header = None
        rows = []
        for number, cells, invalid in records:
            if not invalid and not any(cell.strip() for cell in cells):
                continue
            if header is None:
                keys = [token(value) for value in cells]
                header = [ALIASES.get(key, key) for key in keys]
                names = [key for key in header if key]
                if invalid or len(header) > MAX_COLUMNS or len(names) != len(set(names)):
                    raise InventoryError("Use unique column headings in the inventory template.")
                if missing := REQUIRED.difference(names):
                    raise InventoryError("Missing columns: " + ", ".join(sorted(missing)) + ".")
                if not {"asking_price_pkr", "rent_amount_pkr"}.intersection(names):
                    raise InventoryError("Add the asking_price_pkr or rent_amount_pkr column.")
                continue
            if len(rows) == MAX_ROWS:
                raise InventoryError(f"Use at most {MAX_ROWS} inventory rows for the pilot.")
            errors = ["Replace formulas and Excel errors with values."] if invalid else []
            if any(cell.strip() for i, cell in enumerate(cells) if i >= len(header) or not header[i]):
                errors.append("One or more values have no column heading.")
            values = {key: cell.strip() for key, cell in zip(header, cells) if key}
            if any(len(value) > 2000 or "\x00" in value for value in values.values()):
                errors.append("Use at most 2,000 characters per cell and remove unsupported characters.")
                values = {key: value[:2000].replace("\x00", "") for key, value in values.items()}
            rows.append((number, values, errors))
        if not rows:
            raise InventoryError("Add at least one property row below the headings.")
        return rows, offset
    except (BadZipFile, CompressionError, KeyError, ElementTree.ParseError, csv.Error, OSError, RuntimeError):
        raise InventoryError("The inventory could not be read. Save it as XLSX or export it as CSV.") from None
    except ValueError as exc:
        if isinstance(exc, InventoryError):
            raise
        raise InventoryError("The inventory could not be read. Save it as XLSX or export it as CSV.") from None


def amount(raw, maximum, places):
    grouped = r"[0-9]{1,3}(?:,[0-9]{2})*,[0-9]{3}(?:\.[0-9]+)?|[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?"
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,2})?", raw) and not re.fullmatch(grouped, raw):
        return None
    try:
        value = Decimal(raw.replace(",", ""))
        if 0 < value <= maximum and value == value.quantize(Decimal(10) ** -places):
            return value
    except InvalidOperation:
        return None
    return None


def confirmation_date(raw, offset):
    if not raw:
        return None
    if offset is not None and re.fullmatch(r"[0-9]{1,5}(?:\.0+)?", raw):
        result = date(1899, 12, 30) + timedelta(days=int(Decimal(raw)) + offset)
    else:
        result = date.fromisoformat(raw)
    if not date(1900, 1, 1) <= result <= datetime.now(UTC).date():
        raise ValueError
    return result.isoformat()


def find_place(values, snapshot, coverage):
    area, phase, block = (values.get(key, "") for key in ("area", "phase", "block"))
    if phase.isnumeric():
        phase = f"Phase {phase}"
    if block and not re.match(r"(?i)^(?:block|precinct|sector|zone)\b", block):
        block = f"Block {block}"
    label = " ".join(filter(None, (area, phase, block)))
    by_code = next((place for place in snapshot.places.values() if place.code == label.upper()), None)
    if by_code and by_code.level != "city" and by_code.id in coverage:
        return by_code
    result = location.resolve(label, None, snapshot)
    if result.status == location.RESOLVED and result.method != "fuzzy" and len(result.nodes) == 1:
        place = snapshot.places[result.nodes[0]]
        if place.level != "city" and place.id in coverage:
            return place
    return None


def normalize(values, errors, snapshot, coverage, offset):
    ref = values.get("property_reference", "")
    if not ref or len(ref) > 80 or any(unicodedata.category(char) == "Cc" for char in ref):
        errors.append("Enter a property reference up to 80 characters.")
    kind = token(values.get("property_type", ""))
    if kind not in PROPERTY_TYPES:
        errors.append("Choose a supported property type.")
    purpose = token(values.get("purpose_sale_or_rent", ""))
    purpose = {"for_sale": "sale", "for_rent": "rent"}.get(purpose, purpose)
    if purpose not in {"sale", "rent"}:
        errors.append("Set purpose to sale or rent.")
    status = token(values.get("status", ""))
    status = "active" if status == "available" else status
    if status not in STATUSES:
        errors.append("Enter a supported inventory status.")
    place = find_place(values, snapshot, coverage)
    if place is None:
        errors.append("Use a supported, unambiguous area or location code.")
    price_raw = values.get("asking_price_pkr")
    if purpose == "rent":
        price_raw = values.get("rent_amount_pkr") or price_raw
    price = amount(price_raw or "", 2**63 - 1, 0)
    if price is None:
        errors.append("Enter a positive price in whole PKR.")
    if purpose == "rent" and token(values.get("rental_period", "")) not in {"month", "monthly", "per_month"}:
        errors.append("Use a monthly rental amount and set rental_period to Monthly.")
    size = amount(values.get("size", ""), Decimal("9999999999.99"), 2)
    unit = UNITS.get(token(values.get("size_unit", "")))
    if size is None or unit is None:
        errors.append("Enter a positive size and use sq ft, sq yd, marla, or kanal.")
    rooms = {}
    for field in ("bedrooms", "bathrooms"):
        text = values.get(field, "")
        valid = re.fullmatch(r"[0-9]{1,3}(?:\.0+)?", text)
        if (text and not valid) or (field == "bedrooms" and kind in BEDROOMS_REQUIRED and not valid):
            errors.append(f"Enter a whole number for {field}.")
        rooms[field] = int(Decimal(text)) if valid else None
    confirmed = None
    try:
        confirmed = confirmation_date(values.get("last_availability_confirmation", ""), offset)
    except ValueError:
        errors.append("Use a current or past availability date in YYYY-MM-DD format.")
    restricted = has_restriction(values.get("customer_sharing_restrictions"))
    return {
        "reference": ref, "location": place.display_name if place else None,
        "location_id": str(place.id) if place else None, "property_type": kind, "purpose": purpose,
        "category": TYPE_CATEGORY.get(kind), "status": "on_hold" if restricted and status == "active" else status,
        "price_pkr": str(int(price)) if price is not None else None, "area_value": str(size) if size is not None else None,
        "area_unit": unit, "last_confirmed_at": confirmed, "restricted": restricted,
        "private_fields": {key: values[key] for key in ("branch", "location_details", "features", "assigned_broker",
                           "photo_folder_reference", "customer_sharing_restrictions") if values.get(key)},
        **rooms,
    }


def preview(conn, file, snapshot, data):
    parsed, offset = input_rows(data, file["content_type"])
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(gazetteer.LOCATION_SQL)
        places = cur.fetchall()
        cur.execute(gazetteer.ALIAS_SQL)
        aliases = cur.fetchall()
        cur.execute("SELECT id FROM location WHERE in_coverage")
        coverage = {row[0] for row in cur}
    locations = gazetteer.build_snapshot(places, aliases).gazetteer
    keys = Counter(reference_key(values.get("property_reference")) for _, values, _ in parsed)
    rows = []
    for number, values, errors in parsed:
        item = normalize(values, errors, locations, coverage, offset)
        key = reference_key(item["reference"])
        if key and keys[key] > 1:
            errors.append("Duplicate property reference.")
        rows.append({"row": number, "errors": errors, **item})
    by_key = {reference_key(row["reference"]): row for row in rows if not row["errors"]}
    settings = snapshot["questionnaire"].get("4", {})
    restrictions = settings.get("inventory.sharing_restrictions", "")
    allow_photos = settings.get("inventory.material_permission") == "Yes - permission confirmed for all supplied material"
    photos = []
    for image in snapshot["files"]:
        if image["kind"] != "photo":
            continue
        match = by_key.get(reference_key(image["property_reference"]))
        if not match:
            reason = "No unique valid row matches this property reference."
        elif match["restricted"] or has_restriction(restrictions):
            reason = "Sharing restrictions apply. This photo stays private."
        elif not allow_photos or match["status"] != "active":
            reason = "Customer sharing is unconfirmed or the property is inactive."
        else:
            reason = None
        photos.append({key: image[key] for key in ("id", "filename", "property_reference")}
                      | {"row": match["row"] if match else None, "private_reason": reason})
    return {"file_id": file["id"], "filename": file["filename"], "rows": rows, "photos": photos,
            "sharing_restrictions": restrictions if has_restriction(restrictions) else "", "max_photos": MAX_PHOTOS}
