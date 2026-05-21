from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List


PROTECTED_ROOT = Path("build/protected")
PROTECTED_APP_DIR = Path("/app/protected")
NUITKA_OUTPUT_DIR = Path("build/protected/nuitka")


def protected_python_sources(root: Path) -> List[Path]:
    paths = [Path("main.py")]
    package_root = root / "src" / "hyde_deep_agent"
    paths.extend(path.relative_to(root) for path in sorted(package_root.rglob("*.py")))
    return paths


def raw_source_guard_command(protected_app_dir: Path) -> str:
    return (
        "test ! -d /app/src && "
        'test -z "$(find %s -name \'*.py\' -print -quit)"'
    ) % protected_app_dir.as_posix()


def run(command: List[str], *, cwd: Path) -> None:
    subprocess.run(command, cwd=str(cwd), check=True)


def assert_no_raw_sources(path: Path) -> None:
    raw_sources = sorted(path.rglob("*.py"))
    if raw_sources:
        raise RuntimeError("raw Python sources remain in protected output: %s" % raw_sources[0])


def stage_sources(root: Path, staging: Path) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "main.py", staging / "main.py")
    shutil.copytree(root / "src" / "hyde_deep_agent", staging / "hyde_deep_agent")


def build_nuitka_package(staging: Path, output: Path) -> Path:
    run(
        [
            sys.executable,
            "-m",
            "nuitka",
            "--mode=module",
            "hyde_deep_agent",
            "--include-package=hyde_deep_agent",
            "--remove-output",
            "--no-pyi-file",
            "--output-dir=%s" % output.as_posix(),
        ],
        cwd=staging,
    )
    candidates = sorted(output.glob("hyde_deep_agent*.so"))
    if not candidates:
        raise RuntimeError("Nuitka did not produce a hyde_deep_agent extension module")
    return candidates[0]


def build_protected_context(root: Path, output: Path) -> Path:
    root = root.resolve()
    output = output.resolve()
    staged_source = output / "source"
    nuitka_output = output / "nuitka"
    app_output = output / "app"
    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)

    stage_sources(root, staged_source)
    package_module = build_nuitka_package(staged_source, nuitka_output)

    app_output.mkdir(parents=True)
    shutil.copy2(package_module, app_output / package_module.name)
    assert_no_raw_sources(app_output)
    return app_output


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Nuitka protected release artifacts.")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, default=PROTECTED_ROOT)
    args = parser.parse_args()
    build_protected_context(args.root, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
