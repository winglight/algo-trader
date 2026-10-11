#!/usr/bin/env python3
"""Generate the independent Options environment using existing shared credentials."""

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT_DIR))

from scripts.env._env_shared import (  # noqa: E402
    apply_root_env_overrides,
    load_env_file,
    render_env_template,
)


def generate_options_env(path: Path, *, overwrite=False):
    if path.exists() and not overwrite:
        raise SystemExit(f"Refusing to overwrite existing file: {path}. Use --overwrite.")
    template = ROOT_DIR / "config/options_service.env.example"
    values = load_env_file(template, keep_quotes=True)
    # Preserve pairing configuration during regeneration; never mint a second
    # service credential map that would differ from Account/Risk/Orders/Runner.
    if path.exists():
        values.update(load_env_file(path, keep_quotes=True))
    apply_root_env_overrides(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_env_template(template, values), encoding="utf-8")
    path.chmod(0o600)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT_DIR / "config/options_service.env")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    print(f"Generated Options environment at: {generate_options_env(args.output, overwrite=args.overwrite)}")
