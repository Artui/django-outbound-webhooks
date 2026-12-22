from __future__ import annotations


class ReplayRefused(Exception):
    """A delivery cannot be replayed, and the message says what is missing."""
