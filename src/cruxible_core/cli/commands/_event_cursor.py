"""Private, atomic cursor files shared by hook check and watch."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def load_cursor(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("cursor"), str):
        raise ValueError(f"Invalid cursor file {path}")
    return str(value["cursor"])


def save_cursor(path: Path, cursor: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            json.dump({"cursor": cursor}, tmp)
            tmp.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
