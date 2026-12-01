"""Server-only boundary. Never export this in a phone schema.

ArchivedSource keeps the local filesystem path outside the Source JSON.
"""

from pathlib import Path

from .models import Contract, Source


class ArchivedSource(Contract):
    source: Source
    payload_path: Path
