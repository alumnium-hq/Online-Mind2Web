"""Markdown helpers shared by the ledgers and the overall results."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from urllib.parse import quote


def inline(value):
    return " ".join(str(value).split()).replace("&", "&amp;").replace("<", "&lt;").replace(
        ">", "&gt;").replace("|", "\\|")


def link(label, path, directory):
    return f"[{label}]({quote(os.path.relpath(path, directory), safe='/._-')})"


def atomic_markdown(path, content):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()
