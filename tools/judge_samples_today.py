"""Date-only copies of the five pinned judge workbooks. Never reads workspace data."""
from datetime import date
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED
from uuid import uuid4

ORIGIN = date(2026, 12, 14)
PIN = {
    "A.xlsx": "9ee8e5ab5c94c9153ae0cdc5a7c99b89d97c1176524889f7bf6cc70ccd1b1b43",
    "reference.xlsx": "5b6e28ab82b79591329de0ff0e2875989729864b1d2e6915f80bb8f7d3fb7e82",
    "Synthetic-L-2026-12-14-30d.xlsx": "7f157a7f2d261ed6ce39fb2d004f5d4e7fc9bae9093481cf77b58293cdb6a9ca",
    "Synthetic-M-2026-12-14-30d.xlsx": "5e03fcbd6f58efc792bc61c4a40dd0cf3adc331ab50da3faff0ad38e8043f5fc",
    "Synthetic-S-2026-12-14-30d.xlsx": "251e8ecfbdd1c12d651b8109a4192f82cad08ae848c20b27ecbda490a7e57887"
}
TEXT = re.compile(rb"<t>(\d{4}-\d\d-\d\d)((?:T\d\d:\d\d:\d\dZ)?)</t>")


def template(label):
    if label in ("RoboCraft-S", "RoboCraft-M", "RoboCraft-L"):
        return f"Synthetic-{label[-1]}-2026-12-14-30d.xlsx", 30
    if label == "RoboCraft-A":
        return "A.xlsx", 7
    if label in ("RoboCraft Demo Supplier Offers", "RoboCraft-Conflict"):
        return "reference.xlsx", 7
    raise ValueError("Not a judge sample")


def render(name, raw, day):
    if name not in PIN or sha256(raw).hexdigest() != PIN[name]:
        raise ValueError("Unknown or modified sample")
    delta = day - ORIGIN

    @lru_cache(maxsize=1024)
    def moved(value):
        return (date.fromisoformat(value.decode("ascii")) + delta).isoformat().encode("ascii")

    def shift(m):
        return b"<t>" + moved(m[1]) + m[2] + b"</t>"

    # Every ISO cell in these exact files is a date or UTC instant in a worksheet.
    # Keep other cells (including decimal text), sheet structure and styles byte-identical.
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as source, ZipFile(out, "w", ZIP_DEFLATED) as result:
        for key in source.namelist():
            content = source.read(key)
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", key):
                content = TEXT.sub(shift, content)
            result.writestr(source.getinfo(key), content)
    return out.getvalue()


def prepare(root: Path, label, day):
    name, days = template(label)
    raw = (root / "samples" / "local" / name).read_bytes()
    data = render(name, raw, day)
    folder = root / "private" / "judge-samples" / day.isoformat() / label
    folder.mkdir(exist_ok=True, parents=True)
    target = folder / f"{label}-{day}-{days}d.xlsx"
    if target.exists():
        if not target.is_file() or target.read_bytes() != data:
            raise ValueError("Different output already exists")
    else:
        temp = folder / (uuid4().hex + ".tmp")
        temp.write_bytes(data)
        temp.rename(target)
    return target, days, sha256(data).hexdigest()
