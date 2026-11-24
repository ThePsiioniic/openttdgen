from __future__ import annotations

from pathlib import Path

from .chunks import Chunk, iter_chunk_bytes, parse_chunks, serialize_chunks
from .container import Container, read_container, write_container_stream
from .tiles import TileMap


class Savegame:
    def __init__(self, container: Container, keep_original: bool = False) -> None:
        self.method = container.method
        self.version = container.version
        self.minor = container.minor
        self.chunks, self.tail = parse_chunks(container.payload)
        # Only needed by is_byte_identical(). On a 4096x4096 map it is 200 MB.
        self._original_payload = container.payload if keep_original else None
        self._map: TileMap | None = None

    @classmethod
    def load(cls, path: str | Path, keep_original: bool = False) -> Savegame:
        return cls(read_container(path), keep_original=keep_original)

    # Chunk access

    @property
    def by_id(self) -> dict[bytes, Chunk]:
        return {chunk.id: chunk for chunk in self.chunks}

    def get(self, chunk_id: str | bytes) -> Chunk | None:
        if isinstance(chunk_id, str):
            chunk_id = chunk_id.encode("ascii")
        for chunk in self.chunks:
            if chunk.id == chunk_id:
                return chunk
        return None

    # Map access

    @property
    def map(self) -> TileMap:
        if self._map is None:
            self._map = TileMap(self.by_id, self.version)
        return self._map

    # Output

    def payload(self) -> bytes:
        if self._map is not None:
            self._map.flush()
        return serialize_chunks(self.chunks, self.tail)

    def is_byte_identical(self) -> bool:
        if self._original_payload is None:
            raise ValueError("savegame was loaded with keep_original=False")
        return self.payload() == self._original_payload

    def save(
        self,
        path: str | Path,
        method: str | None = None,
        level: int | str | None = None,
    ) -> None:
        if self._map is not None:
            self._map.flush()
        write_container_stream(
            path,
            method=method or self.method,
            version=self.version,
            minor=self.minor,
            parts=iter_chunk_bytes(self.chunks, self.tail),
            level=level,
        )