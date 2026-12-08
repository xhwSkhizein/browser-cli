"""Shared normalization for browser navigation commands."""

from __future__ import annotations


def normalize_url(url: str) -> str:
    if "://" in url or url.lower().startswith(("data:", "about:")):
        return url
    return f"https://{url}"
