from __future__ import annotations

import hashlib
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

from tqdm import tqdm

from hyde_deep_agent.models import SourceFile, SourceManifest


DATA_EXTENSIONS = {".csv", ".psv", ".tsv", ".jsonl", ".json", ".parquet", ".avro", ".dat", ".ach"}
SOURCE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".rs", ".sql", ".sh", ".yml", ".yaml"}
CONTRACT_EXTENSIONS = {".pdf", ".docx", ".doc", ".md", ".txt", ".eml"}
QUERY_HINTS = {"query", "queries", "sql", "dashboard", "kpi", "recon", "report"}


def file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def classify_file(path: Path) -> str:
    lower = str(path).lower()
    suffix = path.suffix.lower()
    if any(hint in lower for hint in QUERY_HINTS) and suffix in DATA_EXTENSIONS.union(CONTRACT_EXTENSIONS).union(SOURCE_EXTENSIONS):
        return "query"
    if "contract" in lower or "legal" in lower or "policy" in lower or suffix in {".pdf", ".docx", ".doc", ".eml"}:
        return "contracts"
    if suffix in SOURCE_EXTENSIONS:
        return "source"
    if suffix in DATA_EXTENSIONS:
        return "dataset"
    return "misc"


def iter_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*"):
        if path.is_file() and not any(part.startswith(".git") for part in path.parts):
            yield path


def scan_data_root(data_root: str, limit: Optional[int] = None) -> SourceManifest:
    root = Path(data_root).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError("data root does not exist: %s" % root)
    paths = list(iter_files(root))
    if limit is not None:
        paths = paths[:limit]
    files: List[SourceFile] = []
    for path in tqdm(paths, desc="scan data root"):
        stat = path.stat()
        media_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        files.append(
            SourceFile(
                path=str(path),
                relative_path=str(path.relative_to(root)),
                size_bytes=stat.st_size,
                sha256=file_sha256(path),
                media_type=media_type,
                scout_type=classify_file(path),
                modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
            )
        )
    return SourceManifest(data_root=str(root), files=files)


def sample_text(path: str, max_bytes: int = 12000) -> str:
    raw = Path(path).read_bytes()[:max_bytes]
    return raw.decode("utf-8", errors="replace")
