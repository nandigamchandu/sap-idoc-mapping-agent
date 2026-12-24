"""Prompt templates are stored as plain-text files beside this module.

Keeping prompts out of Python code lets them be reviewed and versioned
independently of agent logic.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_PROMPT_DIR = Path(__file__).parent


@lru_cache
def load_prompt(name: str) -> str:
    """Load ``<name>.txt`` from the prompts directory."""
    path = (_PROMPT_DIR / f"{name}.txt").resolve()
    if path.parent != _PROMPT_DIR.resolve() or not path.is_file():
        raise FileNotFoundError(f"Prompt template not found: {name}")
    return path.read_text(encoding="utf-8").strip()
