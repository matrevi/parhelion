"""Shared byte handling for worker prompts and their pinned context cards."""

from collections.abc import Iterable


def truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n...(truncated)"
    budget = max(64, max_bytes - len(suffix.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore").rstrip() + suffix


def pinned_prefix(cards: Iterable[str]) -> str:
    """Keep preformatted cards byte-for-byte and separate cards without a final newline."""
    return "".join(card + ("\n" if card.endswith("\n") else "\n\n") for card in cards if card)
