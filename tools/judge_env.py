"""Optional setup-only input. Literal values, never executed or exported to the environment."""
from pathlib import Path

SHEETS = ("SHEET_S", "SHEET_M", "SHEET_L", "SHEET_A", "SHEET_CONFLICT", "SHEET_REFERENCE")
FIELDS = {*SHEETS, "GEMINI_API_KEY", "OPENROUTER_COMPETITION_API_KEY",
          "GMAIL_SENDER", "GMAIL_RECIPIENT", "OAUTH_SHEETS", "OAUTH_SEND", "OAUTH_INBOX"}


def read_env(path: Path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise ValueError("env file")
    values = {}
    for line in path.read_text("utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, eq, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not eq or key not in FIELDS or key in values or "\0" in value:
            raise ValueError("unsupported or duplicate field")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError("invalid quoting")
            value = value[1:-1]
        if key.startswith("OAUTH_") and value:
            if value.startswith(("\\", "/")) or Path(value).suffix.lower() != ".json":
                raise ValueError("local JSON file required")
            value = str((path.parent / value).resolve())
        values[key] = value
    return {k: v for k, v in values.items() if v}
