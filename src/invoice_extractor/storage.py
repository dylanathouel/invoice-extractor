"""File storage for uploaded documents (ADR 0008).

The database keeps only a storage key; the bytes live here. A Protocol lets
us swap the local folder for Amazon S3 in phase 7 without touching the API
or the processing code.
"""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path, PurePosixPath
from typing import Protocol


class FileStorage(Protocol):
    def save(self, key: str, data: bytes) -> None: ...

    def local_path(self, key: str) -> AbstractContextManager[Path]:
        """A path on local disk to read the file, valid inside the `with` block.

        A context manager, not a plain path: an S3 implementation will
        download to a temporary file and delete it when the block ends.
        """
        ...

    def delete(self, key: str) -> None: ...


class LocalFileStorage:
    """Stores files under a root folder. Keys look like `tenant_id/document_id.pdf`."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def save(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @contextmanager
    def local_path(self, key: str) -> Iterator[Path]:
        path = self._path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        yield path

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def _path(self, key: str) -> Path:
        # Keys are built by our code, never from user input. Still refuse
        # anything that could escape the root folder ("../", absolute path).
        parts = PurePosixPath(key).parts
        if not parts or key.startswith("/") or ".." in parts:
            raise ValueError(f"Invalid storage key: {key!r}")
        return self._root.joinpath(*parts)
