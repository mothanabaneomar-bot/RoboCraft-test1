"""Supplier-facing fields only. Excel renders the commercial projection frozen in the order."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from io import BytesIO
import unicodedata
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.writer.excel import ExcelWriter
from robocraft.contracts import Installment
from robocraft.ingestion import DECIMAL
from .contracts import Rejection


def offer_names(rows):
    """Remove commercial display columns before passing the offers to the frozen CSV contract."""
    header = rows[0]
    if len(set(header)) != len(header) or "sku_id" not in header:
        raise Rejection("INVALID_OFFER_HEADER")
    extra = {"medicine_name", "base_unit_price_jod"}
    keep = [i for i, field in enumerate(header) if field not in extra]
    mapped, names = [[header[i] for i in keep]], {}
    for row in rows[1:]:
        if len(row) != len(header):
            raise Rejection("INVALID_OFFER_WIDTH")
        values = dict(zip(header,row))
        name = values.get("medicine_name", "")
        sku = values["sku_id"]
        if name:
            if (len(name) > 160 or name != name.strip() or name[0] in "=+-@"
                    or any(unicodedata.category(c).startswith("C") for c in name)
                    or sku in names and names[sku] != name):
                raise Rejection("INVALID_MEDICINE_NAME")
            names[sku] = name
        unit_price = values.get("base_unit_price_jod")
        if unit_price:
            try:
                if any(len(values[k]) > 28 for k in ("base_unit_price_jod","units_per_pack","pack_price")):
                    raise ValueError
                # Fixed notation only, before exact arithmetic on untrusted source text.
                if not all(DECIMAL.fullmatch(values[k]) for k in ("base_unit_price_jod","pack_price")):
                    raise ValueError
                if Fraction(Decimal(unit_price)) * int(values["units_per_pack"]) != Fraction(Decimal(values["pack_price"])):
                    raise ValueError
            except (KeyError, ValueError, InvalidOperation):
                raise Rejection("INCONSISTENT_QUOTED_PRICE") from None
        mapped.append([row[i] for i in keep])
    return mapped, names


def jod(fils):
    return f"{fils // 1000}.{fils % 1000:03d}"


def purchase_order(card, inputs, created):
    names = dict(inputs.sheet_source[4])
    amounts = card.get("commercial", {})
    suppliers, lines = [], []
    contracts = {i["terms"]:i for i in card["ledger"]["invoices"]}
    for terms, invoice in contracts.items():
        schedule = sorted((r.value for r in inputs.report.accepted if isinstance(r.value, Installment)
                           and r.value.terms_id == terms), key=lambda x:x.seq)
        if not schedule or terms not in amounts.get("suppliers", {}):
            return None
        payment_terms = "؛ ".join(f"{s.share_num}/{s.share_den} في {s.due_at.isoformat()}" for s in schedule)
        if invoice["fee"]:
            payment_terms += "؛ رسم الطلب المشمول " + jod(invoice["fee"]) + " د.أ"
        suppliers.append((invoice["supplier"], jod(amounts["suppliers"][terms]), payment_terms))
    for line in card["lines"]:
        sku, offer = line["sku"], line["offer"]
        if sku not in names or offer not in amounts.get("lines", {}):
            return None
        lines.append((contracts[line["terms"]]["supplier"], sku, names[sku], line["packs"],
                      f'{line["units_per_pack"]} {card["base_units"][sku]}', line["pack_price_jod"],
                      jod(amounts["lines"][offer])))
    return dict(date=created.isoformat(), suppliers=tuple(suppliers), lines=tuple(lines))


def attachment(order_id, version):
    po = version.get("purchase_order")
    if not po or not po["lines"]:
        raise Rejection("COMMERCIAL_ORDER_FIELDS_REQUIRED")
    book = Workbook()
    book.properties.creator = "RoboCraft"
    book.properties.created = book.properties.modified = datetime(2000, 1, 1)
    summary = book.active
    summary.title = "الطلب"
    summary.append(("رقم الطلبية التجريبية", "التاريخ", "المورد", "الإجمالي (دينار)", "شروط الدفع المتفق عليها"))
    for supplier, total, terms in po["suppliers"]:
        summary.append((order_id, po["date"], supplier, total, terms))
    lines = book.create_sheet("البنود")
    lines.append(("المورد", "معرف الدواء", "الاسم", "الكمية (عبوات)", "محتوى العبوة",
                  "سعر الوحدة الشرائية حسب العرض (دينار)", "إجمالي البند (دينار)"))
    for row in po["lines"]:
        lines.append(row)
    for sheet in book:
        sheet.sheet_view.rightToLeft = True
        sheet.freeze_panes = "A2"
        for column in sheet.columns:
            for cell in column:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
            sheet.column_dimensions[get_column_letter(column[0].column)].width = min(74, max(len(str(c.value)) for c in column)+3)
    source, output = BytesIO(), BytesIO()
    ExcelWriter(book, ZipFile(source, "w", ZIP_DEFLATED)).save()
    with ZipFile(source) as generated, ZipFile(output, "w") as normalized:
        for name in sorted(generated.namelist()):
            normalized.writestr(ZipInfo(name), generated.read(name), compress_type=ZIP_DEFLATED)
    return output.getvalue()

