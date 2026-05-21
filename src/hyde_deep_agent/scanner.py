from __future__ import annotations

import hashlib
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from tqdm import tqdm

from hyde_deep_agent.config import get_settings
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


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def clean_data_root_text(data_root: str) -> str:
    value = str(data_root).strip()
    if not value:
        raise ValueError("data root is required")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("data root contains unsafe characters")
    candidate = Path(value).expanduser()
    if any(part == ".." for part in candidate.parts):
        raise ValueError("data root must not contain parent directory segments")
    return str(candidate)


def resolve_allowed_data_root(data_root: str, allowed_roots: Optional[Sequence[str]] = None) -> Path:
    roots = allowed_roots if allowed_roots is not None else [get_settings().data_root]
    if not roots:
        raise ValueError("at least one allowed data root is required")
    resolved_allowed = [Path(item).expanduser().resolve() for item in roots]
    candidate = Path(clean_data_root_text(data_root))
    if not candidate.is_absolute():
        candidate = resolved_allowed[0] / candidate
    root = candidate.resolve()  # lgtm[py/path-injection]
    if not any(root == allowed or is_relative_to(root, allowed) for allowed in resolved_allowed):
        raise ValueError("data root is outside allowed roots")
    if not root.exists():
        raise FileNotFoundError("data root does not exist: %s" % root)
    if not root.is_dir():
        raise ValueError("data root is not a directory: %s" % root)
    return root


def iter_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*"):
        if path.is_symlink():
            continue
        if path.is_file() and not any(part.startswith(".git") for part in path.parts):
            resolved = path.resolve()
            if not is_relative_to(resolved, root):
                continue
            yield path


def scan_data_root(data_root: str, limit: Optional[int] = None, allowed_roots: Optional[Sequence[str]] = None) -> SourceManifest:
    root = resolve_allowed_data_root(data_root, allowed_roots)
    files: List[SourceFile] = []
    for idx, path in enumerate(tqdm(iter_files(root), desc="scan data root")):
        if limit is not None and idx >= limit:
            break
        stat = path.stat()
        relative_path = str(path.relative_to(root))
        media_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        files.append(
            SourceFile(
                path=relative_path,
                relative_path=relative_path,
                size_bytes=stat.st_size,
                sha256=file_sha256(path),
                media_type=media_type,
                scout_type=classify_file(path),
                modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
            )
        )
    return SourceManifest(data_root=root.name or ".", files=files)


def sample_text(path: str, max_bytes: int = 12000) -> str:
    raw = Path(path).read_bytes()[:max_bytes]
    return raw.decode("utf-8", errors="replace")
