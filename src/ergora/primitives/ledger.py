"""Append-only local experiments. A linked receipt pins an observation, not a promotion."""

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from ergora.identity import canonical_json_bytes, canonical_sha256, nonblank_text, sha256
from ergora.storage.assets import decode_record, fsync_directory, read_regular_bytes
from ergora.storage.state import now

from ._records import encode_record, finite, locked, read_or_empty, utc_timestamp
from .measure import verify_receipt

_Verdict = Literal['keep', 'reject', 'inconclusive', 'baseline']


@dataclass(frozen=True)
class LedgerEntry:
    run_id: str
    timestamp: str
    commit: str
    baseline_id: str | None
    metric_name: str
    value: float
    baseline_value: float | None
    ci_low: float | None
    ci_high: float | None
    receipt_path: str | None
    receipt_sha256: str | None
    verdict: _Verdict
    notes: str
    metadata: dict[str, Any]

    def __post_init__(self) -> None:
        if not (
            all(map(nonblank_text, (self.run_id, self.commit, self.metric_name))) and utc_timestamp(self.timestamp)
            and (self.baseline_id is None or nonblank_text(self.baseline_id))
            and self.verdict in ('keep', 'reject', 'inconclusive', 'baseline')
            and finite(self.value) and all(v is None or finite(v) for v in (self.baseline_value, self.ci_low, self.ci_high))
            and (self.ci_low is None or self.ci_high is None or self.ci_low <= self.ci_high)
            and isinstance(self.notes, str) and isinstance(self.metadata, dict)
            and ((self.receipt_path is None and self.receipt_sha256 is None) or (
                isinstance(self.receipt_path, str) and Path(self.receipt_path).is_absolute() and sha256(self.receipt_sha256)))
        ):
            raise ValueError('Invalid ledger entry schema')


def _check_link(entry: LedgerEntry, payload: dict[str, Any] | None = None) -> None:
    if entry.receipt_path is None:
        return
    receipt = payload or verify_receipt(Path(entry.receipt_path))
    if canonical_sha256(receipt) != entry.receipt_sha256:
        raise ValueError(f'Receipt SHA-256 mismatch for {entry.run_id}')
    if receipt['git_head'] is not None and receipt['git_head'] != entry.commit:
        raise ValueError('Commit differs from measured Git HEAD')
    if entry.verdict in ('keep', 'baseline') and receipt['status'] != 'succeeded':
        raise ValueError('Cannot keep a failed measurement')
    metrics = receipt['metrics']
    if metrics and (not finite(metrics.get(entry.metric_name)) or metrics[entry.metric_name] != entry.value):
        raise ValueError('Metric differs from receipt')


@dataclass(frozen=True)
class ExperimentLedger:
    path: Path

    def _load(self, *, require_existing: bool = False) -> tuple[dict[str, LedgerEntry], str | None]:
        entries: dict[str, LedgerEntry] = {}
        previous = None
        contents = read_regular_bytes(self.path) if require_existing else read_or_empty(self.path)
        for number, raw in enumerate(contents.splitlines(keepends=True), 1):
            try:
                row = decode_record(raw)
                if canonical_json_bytes(row) + b'\n' != raw:
                    raise ValueError('Incomplete or noncanonical JSONL record')
                digest = row.pop('entry_sha256')
                if canonical_sha256([previous, row]) != digest:
                    raise ValueError('Ledger SHA-256 mismatch')
                entry = LedgerEntry(**row)
                if entry.run_id in entries:
                    raise ValueError('Duplicate run ID')
                _check_link(entry)
                entries[entry.run_id] = entry
                previous = digest
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f'Invalid ledger row {number}: {error}') from error
        return entries, previous

    def record(
        self, run_id: str, *, commit: str, baseline_id: str | None, metric_name: str, value: float,
        baseline_value: float | None = None, ci_low: float | None = None, ci_high: float | None = None,
        receipt_path: Path | None = None, receipt_sha256: str | None = None, verdict: _Verdict = 'inconclusive',
        notes: str = '', metadata: dict[str, Any] | None = None,
    ) -> LedgerEntry:
        with locked(self.path):
            entries, previous = self._load()
            if run_id in entries:
                raise ValueError(f'Duplicate run ID: {run_id}')
            path = Path(receipt_path).absolute() if receipt_path is not None else None
            payload = verify_receipt(path) if path else None
            if payload is not None and receipt_sha256 is None:
                receipt_sha256 = canonical_sha256(payload)
            entry = LedgerEntry(run_id, now(), commit, baseline_id, metric_name, value, baseline_value, ci_low, ci_high,
                                str(path) if path else None, receipt_sha256, verdict, notes, {} if metadata is None else metadata)
            _check_link(entry, payload)
            row = asdict(entry)
            row['entry_sha256'] = canonical_sha256([previous, row])
            raw = encode_record(row) + b'\n'
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            with os.fdopen(os.open(self.path, flags, 0o600), 'ab') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            fsync_directory(self.path.parent)
            return entry

    def list(self, verdict: _Verdict | None = None, limit: int | None = None) -> list[LedgerEntry]:
        """Return matching entries in insertion order, optionally just the last `limit`."""
        if limit is not None and limit < 0:
            raise ValueError('Expected a nonnegative limit')
        with locked(self.path):
            rows = [e for e in self._load()[0].values() if verdict is None or e.verdict == verdict]
        if limit is None:
            return rows
        return rows[-limit:] if limit else []

    def best(self, metric_name: str, higher_is_better: bool = True, verdict: _Verdict = 'keep') -> LedgerEntry | None:
        rows = [e for e in self.list(verdict) if e.metric_name == metric_name]
        return (max if higher_is_better else min)(rows, key=lambda e: e.value, default=None)

    def compare(self, candidate_id: str, baseline_id: str) -> dict[str, Any]:
        with locked(self.path):
            entries, _ = self._load()
        if candidate_id not in entries or baseline_id not in entries:
            raise ValueError('Unknown candidate or baseline ID')
        candidate, baseline = entries[candidate_id], entries[baseline_id]
        if (candidate.metric_name != baseline.metric_name or candidate.baseline_id not in (None, baseline_id)
                or candidate.baseline_value not in (None, baseline.value)):
            raise ValueError('Incompatible metric or baseline')
        delta = candidate.value - baseline.value
        return dict(candidate_id=candidate_id, baseline_id=baseline_id, metric_name=candidate.metric_name,
                    value=candidate.value, baseline_value=baseline.value, delta=delta,
                    relative_delta=delta / abs(baseline.value) if baseline.value else None)

    def verify_integrity(self) -> dict[str, Any]:
        with locked(self.path):
            entries, digest = self._load(require_existing=True)
        return {'ok': True, 'entries': len(entries), 'head_sha256': digest}
