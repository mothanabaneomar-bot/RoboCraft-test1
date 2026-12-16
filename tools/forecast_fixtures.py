"""Reproducible latent demand and observed exports, independent of forecast formulas."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from robocraft.ingestion import _sheet_rows
from robocraft.contracts import columns
from robocraft.validation import analyze

START = datetime(2026, 6, 2, tzinfo=timezone.utc)
PROFILES = ("mixed", "intermittent", "shock", "zero", "censored")


def latent(profile, count=180, seed=17):
    # Scheduled individual events, staggered cycles and a held-out external disruption.
    # No fitted mean, smoothing state, Poisson draw or forecast call creates the truth.
    if profile not in PROFILES:
        raise ValueError("Unknown fixture profile")
    output = []
    for i in range(count):
        events = int((i * 13 + seed) % 17 < 4) + 2 * int((i + seed) % 11 == 0)
        units = 1 + events + (i // 19) % 3
        if profile == "intermittent":
            units = (2 + (i % 5)) if (i + seed) % 13 in (0, 3) else 0
        elif profile == "shock" and i >= 153:
            units += 6 if i < 168 else 2
        elif profile == "zero":
            units = 0
        output.append(units)
    return tuple(output)


def snapshot(values, origin, *, states=None, skus=1, start=START, sku_ids=None):
    """Rebuild a validated snapshot from only evidence available at each origin."""
    cutoff = start + timedelta(days=origin)
    records, issues, present = [], [], set()
    for table in ("items", "sales"):
        header = columns(table)
        rows = [header]
        for sku, sku_id in enumerate(sku_ids or tuple(f"SKU-{i:03}" for i in range(skus))):
            if table == "items":
                v = dict(tenant_id="demo", source_ref=f"SYNTH-ITEM-{sku}", effective_at=start.isoformat(),
                         known_at=start.isoformat(), sku_id=sku_id, base_unit="UNIT",
                         capacity_units="1000", service_tier="1", net_sale_unit="3",
                         variable_sale_unit="0", currency="JOD")
                rows.append(tuple(v[k] for k in header))
            else:
                for i, units in enumerate(values[:origin]):
                    day = start + timedelta(days=i)
                    stamp = (day + timedelta(days=1)).isoformat()
                    state = (states or {}).get(i, "AVAILABLE")
                    if state == "MISSING":
                        continue
                    observed_units = min(units, 1) if state == "STOCKOUT" else units
                    v = dict(tenant_id="demo", source_ref=f"SYNTH-SALE-{sku}-{i}",
                             effective_at=stamp, known_at=stamp, sku_id=sku_id,
                             sales_date=day.date().isoformat(), units_sold=str(observed_units if state != "CLOSED" else 0),
                             availability_state="AVAILABLE" if state == "INCOMPLETE" else state,
                             day_complete="false" if state == "INCOMPLETE" else "true")
                    rows.append(tuple(v[k] for k in header))
        _sheet_rows(table, rows, "synthetic-history", f"synthetic-{origin}", records, issues, present, "demo")
    return analyze(records, issues, "demo", cutoff,
                   {"items": timedelta(days=400), "sales": timedelta(days=400)},
                   {("sales", "units_sold"): Decimal(1000)}, (), present, business_tz=start.tzinfo)
