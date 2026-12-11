"""Record the exact evidence and calendar responses used by offline report replay."""

from base64 import b64decode, b64encode
from contextlib import contextmanager
from datetime import date

from pydantic import Field

from stock_analyser.cache import _evidence_reader, digest
from stock_analyser.calendars import CalendarSession, SessionCalendar
from stock_analyser.contracts import Contract, MarketContext

CALENDAR_ERRORS = {error.__name__: error for error in (ValueError, KeyError, OverflowError)}


def _calendar_error_name(exc: Exception) -> str:
    return next(name for name, error in CALENDAR_ERRORS.items() if isinstance(exc, error))


class CalendarVersion(Contract):
    version: str
    error: str | None = None


class CalendarSchedule(Contract):
    sessions: tuple[CalendarSession, ...]
    error: str | None = None


class ReportEvidence(Contract):
    files: dict[str, str | None] = Field(default_factory=dict)
    versions: dict[str, CalendarVersion] = Field(default_factory=dict)
    schedules: dict[str, CalendarSchedule] = Field(default_factory=dict)


class ReportEvidenceReader:
    """Record once per query during composition, then serve from the frozen record."""

    def __init__(self, evidence: ReportEvidence, calendar: SessionCalendar | None = None):
        self.evidence = evidence
        self.calendar = calendar

    @contextmanager
    def read(self):
        token = _evidence_reader.set(self._file)
        try:
            yield self
        finally:
            _evidence_reader.reset(token)

    def _file(self, reference: str, sha256: str) -> bytes:
        from hashlib import sha256 as hash_bytes
        from pathlib import Path

        key = digest([reference, sha256])
        files = self.evidence.files
        if key not in files:
            if self.calendar is None:
                raise RuntimeError("Report replay requested an unrecorded evidence file")
            try:
                content = Path(reference).read_bytes()
                if hash_bytes(content).hexdigest() != sha256:
                    content = None
            except OSError:
                content = None
            files[key] = b64encode(content).decode("ascii") if content is not None else None
        if files[key] is None:
            raise ValueError("Retained evidence was unreadable")
        return b64decode(files[key], validate=True)

    def data_version(self, market: MarketContext, venue: str) -> str:
        key = digest([market.model_dump(mode="json"), venue])
        versions = self.evidence.versions
        if key not in versions:
            if self.calendar is None:
                raise RuntimeError("Report replay requested an unrecorded calendar version")
            try:
                versions[key] = CalendarVersion(version=self.calendar.data_version(market, venue))
            except tuple(CALENDAR_ERRORS.values()) as exc:
                versions[key] = CalendarVersion(version="", error=_calendar_error_name(exc))
        record = versions[key]
        if record.error is not None:
            raise CALENDAR_ERRORS[record.error]("Retained calendar version unavailable")
        return record.version

    def schedule(
        self, market: MarketContext, venue: str, start: date, end: date
    ) -> tuple[CalendarSession, ...]:
        key = digest([market.model_dump(mode="json"), venue, start.isoformat(), end.isoformat()])
        schedules = self.evidence.schedules
        if key not in schedules:
            if self.calendar is None:
                raise RuntimeError("Report replay requested an unrecorded calendar schedule")
            try:
                schedules[key] = CalendarSchedule(
                    sessions=self.calendar.schedule(market, venue, start, end)
                )
            except tuple(CALENDAR_ERRORS.values()) as exc:
                schedules[key] = CalendarSchedule(sessions=(), error=_calendar_error_name(exc))
        record = schedules[key]
        if record.error is not None:
            raise CALENDAR_ERRORS[record.error]("Retained calendar schedule unavailable")
        return record.sessions
