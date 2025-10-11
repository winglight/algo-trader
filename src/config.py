"""Project-wide configuration utilities."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

__all__ = ["load_project_env"]


def load_project_env() -> None:
    """Load project environment variables from .env file."""
    # Find the project root directory (where .env file is located)
    current_dir = Path(__file__).resolve()
    project_root = None
    
    # Search for .env file in parent directories
    for parent in current_dir.parents:
        env_file = parent / ".env"
        if env_file.exists():
            project_root = parent
            break
    
    if project_root:
        env_file = project_root / ".env"
        load_dotenv(env_file)
    else:
        # Fallback: try to load from current working directory
        load_dotenv()