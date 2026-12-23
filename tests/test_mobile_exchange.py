"""Protocol tests with isolated temporary diary and real repository guards."""
from datetime import date, datetime, time, timedelta, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models import AttendanceRevision, Lesson, Schedule, ScheduleGroupLink
from app.ui.data import repository
from app.ui.data.mobile import Conflict, MobileExchange, Receipt, Waiting, write_json


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    monkeypatch.setattr(repository, "DATABASE_URL", f"sqlite:///{tmp_path}/mobile.db")
    repo = repository.DiaryRepository()
    group = repo.create_group("Mobile")
    for first in ("One", "Two"):
        repo.create_student(group, first, "Example")
    schedule = Schedule(day="Monday", time=time(10), odd_or_even="even", type="Lecture")
    db = repo.session
    db.add(schedule)
    db.flush()
    db.add(ScheduleGroupLink(schedule_id=schedule.id, group_id=group.id))
    db.flush()
    db.add(Lesson(schedule_id=schedule.id, date=date.today()))
    db.commit()
    for folder in ("to_phone", "from_phone"):
        (tmp_path / folder).mkdir()
    x = MobileExchange(repo, tmp_path)
    x.assign(1, str(uuid4()))
    yield x
    repo.close()
    repo.engine.dispose()


def snapshot(x):
    return json.loads((x.outbox / "dda-lesson-1.json").read_bytes())


def action(x, kind="present", student=1, previous="", seconds=0):
    data = snapshot(x)
    at = datetime.combine(date.today(), time(0), timezone.utc) + timedelta(seconds=seconds)
    return dict(v=1, id=str(uuid4()), device=data["device"], grant=data["grant"],
                lesson=1, base=data["base"], previous=previous, student=student,
                kind=kind, status=kind, at=at.isoformat())


def send(x, op):
    path = x.inbox / f"dda-op-{op['id']}.json"
    write_json(path, op)
    return path


def test_reverse_order_retry_and_time(exchange):
    x = exchange
    present = action(x)
    finish = action(x, "finish", 0, present["id"], 15)
    late = action(x, "late", 2, finish["id"], 80)
    send(x, late)
    assert x.sync()[1]
    assert not snapshot(x)["acks"]
    send(x, finish)
    send(x, present)
    assert x.sync() == (3, {})
    assert x.sync() == (0, {})
    data = snapshot(x)
    assert len(data["acks"]) == 3 and data["complete"]
    revisions = x.db.scalars(select(AttendanceRevision).order_by(AttendanceRevision.id)).all()
    assert len(revisions) == 2 and revisions[1].late_seconds == 65
    assert revisions[1].occurred_at == datetime.fromisoformat(late["at"])
    assert revisions[1].arrived_at == revisions[1].occurred_at


def test_revision_and_assignment(exchange):
    x = exchange
    op = action(x)
    stale = action(x, student=2)
    assert x.apply(op)
    with pytest.raises(Conflict, match="Revision"):
        x.apply(stale)
    with pytest.raises(Conflict, match="UUID"):
        x.apply(dict(op, student=2))
    x.assign(1, "")
    with pytest.raises(Conflict, match="assignment"):
        x.apply(stale)
    assert x.apply(op) is False


def test_correction_and_recovery(exchange, monkeypatch):
    x = exchange
    op = action(x)
    path = send(x, op)
    with monkeypatch.context() as m:
        original = x.db.flush
        def fail(*args, **kwargs):
            if any(isinstance(v, Receipt) for v in x.db.new):
                raise ValueError("simulated failure before commit")
            return original(*args, **kwargs)
        m.setattr(x.db, "flush", fail)
        assert x.sync()[1]
    assert not snapshot(x)["acks"] and path.exists()
    with x.db.begin():
        assert not x.db.scalar(select(AttendanceRevision.id))
    assert x.sync() == (1, {})
    send(x, dict(action(x, "correct"), status="absent"))
    assert x.sync() == (1, {})
    assert snapshot(x)["students"][0]["status"] == "absent"


def test_invalid_and_missing_dependency(exchange):
    x = exchange
    (x.inbox / "dda-op-invalid.json").write_text("{")
    assert x.sync()[1]
    assert (x.root / "mobile-errors.log").is_file()
    with pytest.raises(Waiting):
        x.apply(action(x, previous=str(uuid4())))
    assert snapshot(x)["acks"] == []


def test_desktop_update_prevents_stale_finish(exchange):
    x = exchange
    op = action(x, "finish", 0)
    with x.db.begin():
        from app.services.teaching import TeachingService
        TeachingService(x.db).record_attendance(1, 1, "present", "Desktop", str(uuid4()))
    path = send(x, op)
    count, errors = x.sync()
    assert count == 0 and errors[path.name] == "Revision changed"
    assert path.exists() and not snapshot(x)["complete"]
    assert (x.outbox / f"dda-conflict-{op['id']}.json").exists()


def test_commit_survives_ack_failure(exchange, monkeypatch):
    x = exchange
    op = action(x, "finish", 0)
    send(x, op)
    def broken(*args):
        raise OSError("Temporary disk failure")
    with monkeypatch.context() as m:
        m.setattr(x, "publish", broken)
        with pytest.raises(OSError):
            x.sync()
    assert not snapshot(x)["acks"]
    assert x.sync() == (0, {})
    assert snapshot(x)["acks"] == [op["id"]]
    assert snapshot(x)["complete"]


def test_same_device_keeps_pending_work(exchange):
    x = exchange
    op = action(x)
    x.assign(1, op["device"])
    assert x.apply(op)
