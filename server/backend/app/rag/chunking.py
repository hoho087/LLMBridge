"""Split text into overlapping chunks.

Fixed-size windows (in characters) with overlap, nudged back to a natural break
(paragraph, sentence end, line end) when one is close. Characters rather than tokens
keep this dependency-free; for mixed Chinese/English text 800 characters stays well
inside BGE-M3's input limit.
"""

from __future__ import annotations

import re

# Ordered by preference: paragraph > sentence end > line end > clause.
_BREAKS = ("\n\n", "。", "！", "？", ". ", "! ", "? ", "\n", "；", "; ", "，", ", ")


def normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_text(text: str, size: int = 800, overlap: int = 150) -> list[str]:
    if overlap >= size:
        raise ValueError("overlap must be smaller than size")
    text = normalize(text)
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            window = text[start:end]
            for sep in _BREAKS:
                cut = window.rfind(sep)
                if cut >= size // 2:
                    end = start + cut + len(sep)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks
