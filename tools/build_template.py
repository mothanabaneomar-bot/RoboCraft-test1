"""Rebuild the synthetic workbook from the versioned CSV fixture tables."""

import argparse
import csv
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


TEMPLATES = Path(__file__).resolve().parents[1] / "docs" / "templates"
SHEETS = (
    "policy",
    "items",
    "targets",
    "lots",
    "inbound",
    "supplier_terms",
    "offers",
    "installments",
    "cash_events",
    "sales",
    "returns",
    "return_evidence",
    "scenarios",
)


def build(output: Path, csv_dir: Path = TEMPLATES / "csv") -> None:
    workbook = Workbook()
    workbook.remove(workbook.active)
    workbook.properties.creator = "RoboCraft"
    workbook.properties.title = "Synthetic purchasing inputs – schema v1"
    for name in SHEETS:
        sheet = workbook.create_sheet(name)
        with (csv_dir / f"{name}.csv").open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            if name == "cash_events" and header.count("included_in_opening_cash") != 1:
                raise ValueError("Current cash template requires the opening-balance inclusion field")
            sheet.append(header)
            for row in reader:
                sheet.append([value or None for value in row])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.iter_cols():
            header = column[0]
            header.fill = PatternFill("solid", fgColor="195962")
            header.font = Font(name="Calibri", bold=True, color="FFFFFF")
            width = max(len(str(cell.value or "")) for cell in column)
            sheet.column_dimensions[get_column_letter(header.column)].width = min(50, max(13, width + 3))
        sheet.row_dimensions[1].height = 23
    workbook.save(output)
    workbook.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=TEMPLATES / "purchasing.xlsx")
    build(parser.parse_args().output)
