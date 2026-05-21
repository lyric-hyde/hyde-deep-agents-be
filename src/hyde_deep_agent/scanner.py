from __future__ import annotations

import hashlib
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from tqdm import tqdm

from hyde_deep_agent.config import get_settings
from hyde_deep_agent.models import SourceFile, SourceManifest


DATA_EXTENSIONS = {".csv", ".psv", ".tsv", ".jsonl", ".json", ".parquet", ".avro", ".dat", ".ach"}
SOURCE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".rs", ".sql", ".sh", ".yml", ".yaml"}
CONTRACT_EXTENSIONS = {".pdf", ".docx", ".doc", ".md", ".txt", ".eml"}
QUERY_HINTS = {"query", "queries", "sql", "dashboard", "kpi", "recon", "report"}
SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.=-]{0,127}$")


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


def clean_data_root_parts(data_root: str) -> Tuple[bool, List[str]]:
    value = str(data_root).strip()
    if not value:
        raise ValueError("data root is required")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("data root contains unsafe characters")
    if value.startswith("~") or "\\" in value:
        raise ValueError("data root contains unsafe path syntax")
    parts: List[str] = []
    for part in value.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ValueError("data root must not contain parent directory segments")
        if not SAFE_PATH_SEGMENT_RE.match(part):
            raise ValueError("data root contains unsafe path segment: %s" % part)
        parts.append(part)
    return value.startswith("/"), parts


def path_parts_without_anchor(path: Path) -> List[str]:
    return [part for part in path.parts if part and part != path.anchor]


def candidate_under_allowed_root(data_root: str, allowed_roots: Sequence[Path]) -> Path:
    is_absolute, parts = clean_data_root_parts(data_root)
    if not is_absolute:
        return allowed_roots[0].joinpath(*parts)  # lgtm[py/path-injection]
    for allowed in allowed_roots:
        allowed_parts = path_parts_without_anchor(allowed)
        if parts == allowed_parts or parts[: len(allowed_parts)] == allowed_parts:
            return allowed.joinpath(*parts[len(allowed_parts) :])  # lgtm[py/path-injection]
    raise ValueError("data root is outside allowed roots")


def resolve_allowed_data_root(data_root: str, allowed_roots: Optional[Sequence[str]] = None) -> Path:
    roots = allowed_roots if allowed_roots is not None else [get_settings().data_root]
    if not roots:
        raise ValueError("at least one allowed data root is required")
    resolved_allowed = [Path(item).expanduser().resolve() for item in roots]
    root = candidate_under_allowed_root(data_root, resolved_allowed).resolve()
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
