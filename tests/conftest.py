"""A new directory per case. All evidence is synthetic and has a fixed cutoff."""

import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import shutil

import pytest

from robocraft import load_inputs
from robocraft.contracts import TABLES


TEMPLATES = Path(__file__).resolve().parents[1] / "docs" / "templates"
CUTOFF = datetime.fromisoformat("2026-11-29T08:00:00+00:00")
SYNTHETIC_LIMITS = {
    (table, field): Decimal("1000000")
    for table, names in {
        "policy": "opening_cash reserve_cash budget_remaining",
        "cash_events": "amount",
        "items": "capacity_units net_sale_unit variable_sale_unit",
        "targets": "target_units",
        "lots": "on_hand unit_book_cost",
        "inbound": "ordered_units unit_book_cost",
        "supplier_terms": "min_goods final_order_fee",
        "offers": "pack_price units_per_pack max_packs",
        "returns": "units",
        "scenarios": "expected_units",
    }.items()
    for field in names.split()
}


@pytest.fixture
def inputs(tmp_path):
    return Path(shutil.copytree(TEMPLATES / "csv", tmp_path / "inputs"))


def read_table(folder, table):
    with (folder / f"{table}.csv").open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        return list(reader.fieldnames), list(reader)


def write_table(folder, table, headers, rows):
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / f"{table}.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def change(folder, table, field, new_value, index=0):
    headers, rows = read_table(folder, table)
    rows[index][field] = new_value
    write_table(folder, table, headers, rows)


def add_row(folder, table, **values):
    headers, rows = read_table(folder, table)
    stamp = CUTOFF.isoformat()
    row = dict.fromkeys(headers, "")
    row.update(tenant_id="demo", source_ref="SYNTHETIC-TEST", known_at=stamp, effective_at=stamp)
    row.update(values)
    write_table(folder, table, headers, rows + [row])


def run(paths, **options):
    # Permissive synthetic policy only. Real cutoffs must come from the pharmacy.
    options.setdefault("business_tz", timezone.utc)
    options.setdefault("max_age", {table: timedelta(days=300) for table in TABLES})
    options.setdefault("warn_above", SYNTHETIC_LIMITS)
    return load_inputs(paths, tenant_id=options.pop("tenant_id", "demo"),
                       as_of=options.pop("as_of", CUTOFF), **options)


def codes(report):
    return {issue.code for issue in report.issues}


def states(report):
    return {r.capability: r.state for r in report.readiness}
