"""PyPI shows the README without the repository or in-page anchors around it."""

import re
from pathlib import Path


def test_readme_links_work_outside_the_repository() -> None:
    readme = Path(__file__).resolve().parents[2] / "README.md"
    text = re.sub(r"```.*?```", "", readme.read_text(encoding="utf-8"), flags=re.S)
    targets = re.findall(r'(?:href|src|srcset)="([^"]+)"', text)
    targets += re.findall(r"\]\(([^)\s]+)", text)
    assert targets
    assert [link for link in targets if not link.startswith("https://")] == []
