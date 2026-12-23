"""Local Markdown boards for cooperating operators and tracks."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ergora.identity import canonical_json_bytes, nonblank_text, sha256_bytes
from ergora.storage.assets import decode_record, read_regular_with_stat, write_atomic_bytes
from ergora.storage.state import now

from ._records import locked, read_or_empty, utc_timestamp


def _line(value: str) -> str:
    if not nonblank_text(value) or value.splitlines() != [value]:
        raise ValueError('Expected one nonempty line')
    return value


def _lines(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError('Expected a sequence, not a string')
    return tuple(_line(value) for value in values)


@dataclass(frozen=True)
class BulletinSnapshot:
    content: str
    sha256: str
    updated_at: str | None


@dataclass(frozen=True)
class OperatorBulletin:
    path: Path

    def post(self, title: str, body: str, *, author: str = 'operator') -> BulletinSnapshot:
        with locked(self.path):
            content = f'# {_line(title)}\n\n_By {_line(author)} · {now()}_\n\n{body}\n'
            write_atomic_bytes(self.path, content.encode())
            return self.read()

    def read(self) -> BulletinSnapshot:
        # An atomic replacement gives readers either complete snapshot even without the writer lock.
        try:
            raw, stat = read_regular_with_stat(self.path)
        except FileNotFoundError:
            return BulletinSnapshot('', sha256_bytes(b''), None)
        return BulletinSnapshot(raw.decode(), sha256_bytes(raw), datetime.fromtimestamp(stat.st_mtime, UTC).isoformat())

    def changed_since(self, known_sha256: str | None) -> bool:
        snapshot = self.read()
        return snapshot.updated_at is not None if known_sha256 is None else snapshot.sha256 != known_sha256


@dataclass(frozen=True)
class FindingEntry:
    timestamp: str
    track: str
    title: str
    bullets: tuple[str, ...]
    commit: str | None
    run_ids: tuple[str, ...]
    tags: tuple[str, ...]

    def markdown(self) -> str:
        metadata = dict(timestamp=self.timestamp, track=self.track, commit=self.commit, run_ids=self.run_ids, tags=self.tags)
        items = '\n'.join(f'- {line}' for line in self.bullets)
        return f'## {self.title}\n\n    {canonical_json_bytes(metadata).decode()}\n\n{items}\n\n'


@dataclass(frozen=True)
class SharedFindingsBoard:
    path: Path

    def append(self, track: str, title: str, bullets: Sequence[str], *, commit: str | None = None,
               run_ids: Sequence[str] = (), tags: Sequence[str] = ()) -> FindingEntry:
        with locked(self.path):
            entry = FindingEntry(now(), _line(track), _line(title), _lines(bullets),
                                 None if commit is None else _line(commit), _lines(run_ids), _lines(tags))
            if not entry.bullets:
                raise ValueError('Expected at least one bullet')
            raw = read_or_empty(self.path)
            self._parse(raw)
            write_atomic_bytes(self.path, raw + entry.markdown().encode())
            return entry

    @staticmethod
    def _parse(raw: bytes) -> list[FindingEntry]:
        blocks = raw.decode().split('\n\n')
        if blocks.pop() or len(blocks) % 3:
            raise ValueError('Incomplete findings board')
        entries = []
        for i in range(0, len(blocks), 3):
            heading, info, body = blocks[i:i + 3]
            data = decode_record(info.encode())
            try:
                entry = FindingEntry(data['timestamp'], _line(data['track']), _line(heading[3:]),
                                     _lines([line[2:] for line in body.split('\n')]),
                                     None if data['commit'] is None else _line(data['commit']),
                                     _lines(data['run_ids']), _lines(data['tags']))
            except (KeyError, TypeError) as error:
                raise ValueError('Invalid finding metadata') from error
            if not utc_timestamp(entry.timestamp) or entry.markdown() != f'{heading}\n\n{info}\n\n{body}\n\n':
                raise ValueError('Invalid finding')
            entries.append(entry)
        return entries

    def tail(self, n: int = 10) -> list[FindingEntry]:
        if n < 0:
            raise ValueError('Expected a nonnegative count')
        return self._parse(read_or_empty(self.path))[-n:] if n else []

    def search(self, query: str) -> list[FindingEntry]:
        needle = query.casefold()
        return [entry for entry in self._parse(read_or_empty(self.path)) if needle in entry.markdown().casefold()]
