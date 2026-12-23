"""File exchange for a dedicated DiaryRepository. No network or background server."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import DateTime, String, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.models import Attendance, AttendanceRevision, Lesson
from app.services.academic import AcademicError
from app.services.teaching import TeachingService, aware_utc
from app.ui.data.repository import RepositoryError


class ExchangeBase(DeclarativeBase):
    """Opt-in tables outside the diary archive and regular schema migration."""


class Assignment(ExchangeBase):
    __tablename__ = "mobile_assignments"
    lesson: Mapped[int] = mapped_column(primary_key=True)
    device: Mapped[str]
    grant: Mapped[str]
    version: Mapped[int] = mapped_column(default=0)
    published: Mapped[str] = mapped_column(default="")


class Receipt(ExchangeBase):
    __tablename__ = "mobile_receipts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    lesson: Mapped[int] = mapped_column(index=True)
    grant: Mapped[str]
    digest: Mapped[str]
    revision: Mapped[str]
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Conflict(ValueError):
    pass


class Waiting(Exception):
    pass


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(obj):
    return sha256(encode(obj)).hexdigest()


def uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Invalid UUID")
    return value


def write_json(path, data):
    payload = encode(data)
    if path.exists() and path.read_bytes() == payload:
        return
    temp = path.with_suffix(".tmp")
    temp.write_bytes(payload)
    temp.replace(path)


class MobileExchange:
    def __init__(self, repo, root):
        self.repo = repo
        self.db = repo.session
        self.root = Path(root)
        self.inbox = self.root / "from_phone"
        self.outbox = self.root / "to_phone"
        if not self.inbox.is_dir() or not self.outbox.is_dir():
            raise ValueError("Select the directory containing from_phone and to_phone")
        ExchangeBase.metadata.create_all(repo.engine)

    def devices(self):
        for path in self.inbox.glob("dda-device-*.json"):
            try:
                device = uuid(path.stem.removeprefix("dda-device-"))
                if json.loads(path.read_bytes())["device"] == device:
                    yield device
            except (OSError, KeyError, ValueError, TypeError):
                continue

    def lock(self, key):
        lesson = self.db.scalar(select(Lesson).where(Lesson.id == key).with_for_update())
        if not lesson:
            raise Conflict("Lesson not found")
        return lesson

    def assign(self, key, device):
        device = uuid(device) if device else ""
        self.db.expire_all()
        with self.db.begin():
            self.lock(key)
            row = self.db.get(Assignment, key)
            if row is None:
                row = Assignment(lesson=key)
                self.db.add(row)
            if row.device != device:
                row.device = device
                row.grant = str(uuid4())
        self.publish(key)

    def state(self, lesson):
        schedule = lesson.schedule
        latest = {}
        for sid, rev in self.db.execute(select(Attendance.student_id, AttendanceRevision)
                .join(AttendanceRevision, AttendanceRevision.attendance_id == Attendance.id)
                .where(Attendance.lesson_id == lesson.id).order_by(AttendanceRevision.id)):
            latest[sid] = rev
        visited = {a.student_id for a in lesson.attendances if a.is_visited}
        groups = {p.student_id: p.group_id for p in lesson.participants}
        students = []
        for s in self.repo.students_for_lesson(lesson):
            rev = latest.get(s.id)
            students.append(dict(id=s.id, name=" ".join(filter(None, (s.surname, s.first_name, s.patronymic))),
                group=groups.get(s.id, s.group_id), revision=rev.id if rev else 0,
                status=rev.status if rev else ("present" if s.id in visited else "absent"),
                seconds=rev.late_seconds if rev else None,
                arrived=rev.arrived_at.isoformat() if rev and rev.arrived_at else None))
        students.sort(key=lambda s: (s["name"], s["id"]))
        return dict(lesson=lesson.id, topic=lesson.topic or schedule.type, date=lesson.date.isoformat(),
            schedule=dict(id=schedule.id, revision=schedule.revision, day=schedule.day,
                          time=schedule.time.strftime("%H:%M"), type=schedule.type, week=schedule.odd_or_even),
            groups=sorted((dict(id=g.group_id, name=g.group.name) for g in schedule.group_links),
                          key=lambda g: g["id"]),
            students=students, complete=lesson.participants_complete,
            completed=lesson.roster_completed_at.isoformat() if lesson.roster_completed_at else "",
            state=self.repo.lesson_status(lesson)[0])

    def publish(self, key):
        self.db.expire_all()
        with self.db.begin():
            lesson = self.lock(key)
            owner = self.db.get(Assignment, key)
            state = self.state(lesson)
            acks = list(self.db.scalars(select(Receipt.id).where(Receipt.lesson == key).order_by(Receipt.id)))
            data = dict(state, v=1, device=owner.device, grant=owner.grant,
                        base=digest(state), acks=acks)
            fingerprint = digest(data)
            if owner.published != fingerprint:
                owner.version += 1
                owner.published = fingerprint
            data["version"] = owner.version
        write_json(self.outbox / f"dda-lesson-{key}.json", data)

    def apply(self, op):
        oid = uuid(op["id"])
        key = op["lesson"]
        if op["v"] != 1 or type(key) is not int or not 0 < key <= 2147483647:
            raise ValueError("Unknown format")
        stamp = aware_utc(datetime.fromisoformat(op["at"]))
        self.db.expire_all()
        with self.db.begin():
            lesson = self.lock(key)
            receipt = self.db.get(Receipt, oid)
            if receipt:
                if receipt.digest != digest(op):
                    raise Conflict("UUID reused with different content")
                return False
            owner = self.db.get(Assignment, key)
            if not owner or not owner.device or (owner.device, owner.grant) != (op["device"], op["grant"]):
                raise Conflict("Device assignment changed")
            expected = op["base"]
            if op["previous"] != "":
                if op["previous"] == oid:
                    raise Conflict("Operation depends on itself")
                parent = self.db.get(Receipt, uuid(op["previous"]))
                if not parent:
                    raise Waiting("Missing dependency")
                if parent.lesson != key or parent.grant != owner.grant:
                    raise Conflict("Wrong dependency")
                expected = parent.revision
            if self.db.bind.dialect.name == "postgresql":
                self.db.execute(text("LOCK TABLE groupmemberships IN SHARE MODE"))
            state = self.state(lesson)
            if expected != digest(state):
                raise Conflict("Revision changed")
            kind = op["kind"]
            if kind == "finish":
                self.repo.complete_lesson_roster(lesson, completed_at=stamp, commit=False)
            else:
                sid = op["student"]
                if type(sid) is not int or sid not in {s["id"] for s in state["students"]}:
                    raise Conflict("Student not in lesson")
                correction = kind == "correct"
                status = op["status"]
                if correction:
                    if status not in ("present", "absent", "excused"):
                        raise ValueError("Invalid correction")
                elif (kind, status) not in (("present", "present"), ("late", "late")):
                    raise ValueError("Invalid action")
                elif (kind == "late") != lesson.participants_complete:
                    raise Conflict("Wrong roll call phase")
                elif kind == "late" and lesson.roster_completed_at is not None:
                    completed = lesson.roster_completed_at
                    if completed.tzinfo is None:
                        completed = completed.replace(tzinfo=timezone.utc)
                    if stamp < completed:
                        raise Conflict("Arrival precedes roll call completion")
                TeachingService(self.db).record_attendance(key, sid, status, "Mobile roll call", oid,
                    source="mobile", mode="correction" if correction else "arrival",
                    arrived_at=None if correction else stamp, occurred_at=stamp)
            self.db.flush()
            self.db.expire_all()
            self.db.add(Receipt(id=oid, lesson=key, grant=op["grant"], digest=digest(op),
                                revision=digest(self.state(lesson)), occurred_at=stamp))
        return True

    def sync(self):
        errors = {}
        pending = {}
        count = 0
        for path in self.inbox.glob("dda-op-*.json"):
            try:
                if path.stat().st_size > 16384:
                    raise ValueError("Operation too large")
                op = json.loads(path.read_bytes())
                if path.name != f"dda-op-{uuid(op['id'])}.json":
                    raise ValueError("Unexpected filename")
                pending[path] = op
            except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
                errors[path.name] = str(exc)
        while pending:
            before = len(pending)
            for path, op in list(pending.items()):
                try:
                    count += self.apply(op)
                except Waiting:
                    continue
                except (Conflict, AcademicError, RepositoryError, ValueError, TypeError, KeyError,
                        SQLAlchemyError, OverflowError) as exc:
                    self.db.rollback()
                    message = type(exc).__name__ if isinstance(exc, SQLAlchemyError) else str(exc)
                    errors[path.name] = message
                    if isinstance(exc, Conflict):
                        write_json(self.outbox / f"dda-conflict-{op['id']}.json",
                                   dict(id=op["id"], error=message))
                del pending[path]
            if len(pending) == before:
                errors.update({p.name: "Missing dependency" for p in pending})
                break
        with self.db.begin():
            keys = list(self.db.scalars(select(Assignment.lesson).join(Lesson, Lesson.id == Assignment.lesson)))
        for key in keys:
            self.publish(key)
        if errors and errors != getattr(self, "_last_errors", None):
            with (self.root / "mobile-errors.log").open("a", encoding="utf8") as log:
                log.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(), errors=errors)) + "\n")
        self._last_errors = errors
        return count, errors
