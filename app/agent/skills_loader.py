"""Skills: Markdown instructions the model loads on demand. A tool works only once its skill is active."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SKILL_DIR = Path(__file__).parent / "skills"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    tools: tuple[str, ...]
    body: str


def load_skills(folder: Path = SKILL_DIR) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for path in sorted(folder.glob("*.md")):
        _, front, body = path.read_text(encoding="utf-8").split("---\n", 2)
        meta = dict(line.split(": ", 1) for line in front.strip().splitlines())
        tools = tuple(t.strip() for t in meta["tools"].split(","))
        skills[meta["name"]] = Skill(meta["name"], meta["description"], tools, body.strip())
    return skills
