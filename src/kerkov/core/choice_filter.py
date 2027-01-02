"""Word matching shared by terminal pickers."""

import re


def filter_words(query: str) -> list[str]:
    """Keep a numbered level together so 'Level 1' cannot match the 1 in RHEL 10."""
    return re.findall(r"level [0-9]+\b|\S+", " ".join(query.casefold().split()))
