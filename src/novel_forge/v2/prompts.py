"""CONSTRAINT: Editorial prompts use the isolated V2 configuration directory."""

from pathlib import Path
from string import Template

DEFAULT_PROMPTS = Path(__file__).resolve().parents[3] / "config" / "v2_lean" / "prompts"


def render_prompt(directory: Path, name: str, **values: str | int) -> tuple[str, str]:
    system = (directory / f"{name}_system.md").read_text(encoding="utf-8").strip()
    user = Template((directory / f"{name}_user.md").read_text(encoding="utf-8"))
    return system, user.substitute(values)
