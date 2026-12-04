import codecs
import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Dict, List, NamedTuple, Optional, Set, Tuple

from manifest.exceptions import ManifestDataFetchFailed, ManifestDataParseFailed
from manifest.models import RepositoryEntry

SCAN_CHUNK = 64 * 1024
JSON_WHITESPACE = " \t\n\r"


@dataclass(frozen=True)
class CatalogFile:
    """One generation of a catalog file: the offset and length of each element, and the identity of the file they
    belong to. A file that was replaced has another identity, so its old offsets are never used."""

    path: Path
    device: int
    inode: int
    size: int
    spans: List[Tuple[int, int]]
    encoding: str


class Scan(NamedTuple):
    entries: List[RepositoryEntry]
    spans: List[Tuple[int, int]]
    digest: str
    encoding: str


class ElementReader:
    """Reads elements of catalog files. It keeps the file of the element it read last open, so the elements of one
    run come from one generation of that file, and a replaced file is indexed once. Call close() when done."""

    def __init__(self) -> None:
        self._lock = threading.Lock()  # a read in a thread and a close from the loop never overlap
        self._path: Optional[Path] = None
        self._source: Optional[BinaryIO] = None
        self._stat: Optional[os.stat_result] = None
        self._reindexed: Optional[Dict[str, Tuple[int, int]]] = None

    def _close_source(self) -> None:
        if self._source is not None:
            self._source.close()
        self._path, self._source, self._stat, self._reindexed = None, None, None, None

    def close(self) -> None:
        with self._lock:
            self._close_source()

    def _span(self, source: BinaryIO, stat: os.stat_result, item: RepositoryEntry) -> Tuple[int, int]:
        assert item._origin is not None  # the caller checked it
        file, index = item._origin
        if (stat.st_dev, stat.st_ino, stat.st_size) == (file.device, file.inode, file.size):
            return file.spans[index]
        # The file was replaced after it was indexed, so its offsets are not ours. Index the file that this handle
        # holds, which cannot change under us, and take the elements from it.
        if self._reindexed is None:
            source.seek(0)  # earlier elements moved the position
            current = scan(source, file.encoding)
            self._reindexed = {
                other.identifier: span for other, span in reversed(list(zip(current.entries, current.spans)))
            }
        span = self._reindexed.get(item.identifier)
        if span is None:
            raise ManifestDataFetchFailed(f"Extension {item.identifier} is not in the catalog copy anymore")
        return span

    def read(self, item: RepositoryEntry) -> RepositoryEntry:
        """Returns the entry with its readmes, read from its file"""
        if item._origin is None:
            raise ManifestDataFetchFailed(f"The catalog copy that holds extension {item.identifier} is not on the disk")
        path = item._origin[0].path
        with self._lock:
            try:
                if self._path != path or self._source is None or self._stat is None:
                    self._close_source()
                    opened = path.open("rb")
                    self._path, self._source, self._stat = path, opened, os.fstat(opened.fileno())
                assert self._source is not None and self._stat is not None
                span = self._span(self._source, self._stat, item)
                self._source.seek(span[0])
                raw = self._source.read(span[1])
            except OSError as e:
                raise ManifestDataFetchFailed(f"Unable to read catalog copy {path}: {e!r}") from e
            except ValueError as e:
                raise ManifestDataParseFailed(f"Unable to parse catalog copy {path}: {e!r}") from e
        return parse_element(item, raw, path, item._origin[0].encoding)


def scan(source: BinaryIO, encoding: str = "utf-8") -> Scan:
    """Reads a catalog, a JSON list, one element at a time. Keeps each element without its readmes, with the
    offset and length of its bytes in the file, so a readme can be read later without loading the rest."""
    decoder = json.JSONDecoder()
    if "ab".encode(encoding) != "a".encode(encoding) + "b".encode(encoding):
        # The offsets of the elements are the byte lengths of their text, which a byte order mark would break
        raise ValueError(f"The catalog encoding {encoding} is not supported: its text starts with a byte order mark")
    decoder_of_bytes = codecs.getincrementaldecoder(encoding)()
    digest = hashlib.sha256()
    text = ""
    base = 0  # offset in the file of the first byte of `text`
    at_end = False

    def fill() -> None:
        nonlocal text, at_end
        raw = source.read(max(SCAN_CHUNK, len(text)))  # an element longer than a chunk makes the next read longer
        digest.update(raw)
        at_end = not raw
        text += decoder_of_bytes.decode(raw, final=at_end)

    def skip_whitespace(index: int) -> int:
        while True:
            while index < len(text) and text[index] in JSON_WHITESPACE:
                index += 1
            if index < len(text) or at_end:
                return index
            fill()

    index = skip_whitespace(0)
    if text[index : index + 1] != "[":
        raise ValueError("A catalog must be a JSON list")
    index += 1
    entries: List[RepositoryEntry] = []
    spans: List[Tuple[int, int]] = []
    while True:
        index = skip_whitespace(index)
        if text[index : index + 1] == "]":
            break
        if entries:
            if text[index : index + 1] != ",":
                raise ValueError(f"Expected a comma after element {len(entries)}")
            index = skip_whitespace(index + 1)
        while True:
            try:
                element, end = decoder.raw_decode(text, index)
                break
            except json.JSONDecodeError:
                if at_end:
                    raise
                fill()
        spans.append((base + len(text[:index].encode(encoding)), len(text[index:end].encode(encoding))))
        entries.append(RepositoryEntry.parse_obj(element).without_readme())
        base += len(text[:end].encode(encoding))
        text, index = text[end:], 0
    if skip_whitespace(index + 1) < len(text):  # also reads the rest of the file, for the hash
        raise ValueError("Unexpected data after the catalog list")
    return Scan(entries, spans, digest.hexdigest(), encoding)


def file_digest(source: BinaryIO) -> str:
    """The hash that scan() makes, without a parse"""
    digest = hashlib.sha256()
    while chunk := source.read(SCAN_CHUNK):
        digest.update(chunk)
    source.seek(0)
    return digest.hexdigest()


def scan_file(path: Path, encoding: str = "utf-8") -> Scan:
    with path.open("rb") as source:
        return scan(source, encoding)


def attach_origin(path: Path, stat: os.stat_result, scanned: Scan) -> None:
    file = CatalogFile(path, stat.st_dev, stat.st_ino, stat.st_size, scanned.spans, scanned.encoding)
    for index, item in enumerate(scanned.entries):
        item._origin = (file, index)  # pylint: disable=protected-access


def parse_element(item: RepositoryEntry, raw: bytes, path: Path, encoding: str) -> RepositoryEntry:
    try:
        full = RepositoryEntry.parse_obj(json.loads(raw.decode(encoding)))
    except ValueError as e:
        raise ManifestDataParseFailed(f"Unable to parse extension {item.identifier} in {path}: {e!r}") from e
    if full.identifier != item.identifier:
        raise ManifestDataParseFailed(f"Catalog copy {path} changed while it was read")
    return full


def read_full_entries(items: List[RepositoryEntry]) -> List[RepositoryEntry]:
    reader = ElementReader()
    try:
        return [reader.read(item) for item in items]
    finally:
        reader.close()


def check_readable(items: List[RepositoryEntry]) -> None:
    opened: Set[Path] = set()
    for item in items:
        if item._origin is None:
            raise ManifestDataFetchFailed(f"The catalog copy that holds extension {item.identifier} is not on the disk")
        path = item._origin[0].path
        if path not in opened:
            try:
                with path.open("rb"):
                    opened.add(path)
            except OSError as e:
                raise ManifestDataFetchFailed(f"Unable to read catalog copy {path}: {e!r}") from e
