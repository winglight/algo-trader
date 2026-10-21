#!/usr/bin/env python3
"""Identify the complete local inputs of a public base-image build."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import stat


def base_fingerprint(project: Path, platforms: str) -> str:
    project = project.resolve()
    dockerfile = project / "docker/Dockerfile.base"
    inputs = {dockerfile}
    for ignore in (project / ".dockerignore", dockerfile.with_name(dockerfile.name + ".dockerignore")):
        if ignore.exists():
            inputs.add(ignore)
    for line in dockerfile.read_text().replace("\\\n", " ").splitlines():
        parts = shlex.split(line, comments=True)
        if not parts or parts[0].upper() != "COPY":
            continue
        if any(part.startswith("--from=") for part in parts):
            raise ValueError("Base fingerprint needs explicit support for COPY --from contexts")
        for pattern in (part for part in parts[1:-1] if not part.startswith("--")):
            matches = list(project.glob(pattern))
            if not matches:
                raise ValueError(f"Base COPY source not found: {pattern}")
            for path in matches:
                inputs.add(path)
                if path.is_dir() and not path.is_symlink():
                    inputs.update(path.rglob("*"))
    digest = hashlib.sha256(b"ati-public-base-v1\0")
    digest.update(",".join(sorted({p.strip() for p in platforms.split(",")})).encode() + b"\0")
    for path in sorted(inputs):
        metadata = path.lstat()
        entry = [path.relative_to(project).as_posix(), stat.S_IMODE(metadata.st_mode)]
        if path.is_symlink():
            raise ValueError(f"Base COPY symlink requires explicit fingerprint support: {path}")
        elif path.is_file():
            content = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(128 * 1024), b""):
                    content.update(chunk)
            entry.extend(["file", content.hexdigest()])
        elif path.is_dir():
            entry.append("directory")
        else:
            raise ValueError(f"Unsupported base input: {path}")
        digest.update(json.dumps(entry, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")
    return digest.hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--platforms", required=True)
    args = parser.parse_args()
    print(base_fingerprint(args.project, args.platforms))
