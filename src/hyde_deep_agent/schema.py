from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List


def sql_dir() -> Path:
    candidates = []
    if os.environ.get("HYDE_DEEP_AGENT_SQL_DIR"):
        candidates.append(Path(os.environ["HYDE_DEEP_AGENT_SQL_DIR"]))
    candidates.extend(
        [
            Path.cwd() / "sql",
            Path(__file__).resolve().parents[2] / "sql",
            Path("/app/sql"),
        ]
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0] if candidates else Path("sql")


def migration_files() -> List[Path]:
    return sorted(sql_dir().glob("*.sql"))


def migration_sql() -> Iterable[str]:
    for path in migration_files():
        yield path.read_text(encoding="utf-8")
