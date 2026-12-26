"""Incidents and their latest events, in SQLite or PostgreSQL."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from sqlalchemy import JSON, BigInteger, Column, Float, Index, Integer, MetaData, String, Table, Text, create_engine, delete, event, func, insert, or_, select, text, update

from aidbg.analyzer.fingerprint import compute_fingerprint, severity

meta = MetaData()
KEEP_EVENTS = 20

incidents = Table("aidbg_incidents", meta,
    Column("id", String(8), primary_key=True), Column("error_type", String(200), nullable=False), Column("error_message", Text, nullable=False),
    Column("service", String(100), nullable=False), Column("language", String(30), nullable=False), Column("place", String(500), nullable=False),
    Column("severity", String(10), nullable=False), Column("status", String(10), nullable=False), Column("came_back", Integer, nullable=False, default=0),
    Column("count", Integer, nullable=False), Column("first_seen", Float(53), nullable=False), Column("last_seen", Float(53), nullable=False, index=True),
    Column("note", Text, nullable=False, default=""), Column("explanation", JSON), Column("opinion", JSON))
events = Table("aidbg_events", meta,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), primary_key=True), Column("incident", String(8), nullable=False), Column("time", Float(53), nullable=False),
    Column("data", JSON, nullable=False), Index("aidbg_events_incident", "incident", "id"))
hours = Table("aidbg_hours", meta, Column("incident", String(8), primary_key=True), Column("hour", Integer, primary_key=True, autoincrement=False), Column("count", Integer, nullable=False))


class Store:
    def __init__(self, url: str) -> None:
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, pool_pre_ping=True)
        self.kind = self.engine.dialect.name
        self.lock = threading.Lock()
        if self.kind == "sqlite":
            @event.listens_for(self.engine, "connect")
            def _(connection, _record):
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA busy_timeout=5000")
        meta.create_all(self.engine)
        if self.kind == "postgresql":
            # Supabase shows tables without row security to everybody who has the public key
            with self.engine.begin() as c:
                for table in meta.tables:
                    c.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))

    def add(self, report: dict) -> dict:
        """Counts a report. `analyse` tells whether an explanation is needed: for new problems and those that came back."""
        now, key = time.time(), compute_fingerprint(report)
        hour = int(now // 3600)
        own = [f for f in report["frames"] if f.get("own")] or report["frames"]
        place = f"{own[-1]['filename']}:{own[-1]['lineno']}" if own else ""
        with self.lock, self.engine.begin() as c:
            old = c.execute(select(incidents.c.count, incidents.c.status, incidents.c.came_back, incidents.c.explanation, incidents.c.place).where(incidents.c.id == key)).first()
            if not c.execute(update(hours).where(hours.c.incident == key, hours.c.hour == hour).values(count=hours.c.count + 1)).rowcount:
                c.execute(insert(hours).values(incident=key, hour=hour, count=1))
            last_hour = c.scalar(select(func.sum(hours.c.count)).where(hours.c.incident == key, hours.c.hour >= hour - 1))
            values = {"count": (old.count if old else 0) + 1, "last_seen": now, "error_message": report["error_message"], "place": place[:500],
                      "severity": severity(report, (old.count if old else 0) + 1, last_hour)}
            back = bool(old and old.status == "resolved")
            if old:
                if back:
                    values |= {"status": "open", "came_back": old.came_back + 1}
                c.execute(update(incidents).where(incidents.c.id == key).values(**values))
            else:
                c.execute(insert(incidents).values(id=key, error_type=report["error_type"], service=str(report["tags"].get("service", "app"))[:100], language=str(report["tags"].get("language", ""))[:30],
                                                   status="open", came_back=0, first_seen=now, note="", **values))
            c.execute(insert(events).values(incident=key, time=now, data=report))
            keep = select(events.c.id).where(events.c.incident == key).order_by(events.c.id.desc()).limit(KEEP_EVENTS)
            c.execute(delete(events).where(events.c.incident == key, events.c.id.not_in(list(c.scalars(keep)))))
        # Explain again when the code moved, but not for each of ten thousand equal errors
        return {"incident": key, "count": values["count"], "new": old is None, "came_back": back, "analyse": old is None or back or old.explanation is None or old.place != place}

    def list(self, status: str | None = None, service: str | None = None, level: str | None = None, search: str | None = None, limit: int = 100) -> list[dict]:
        columns = [c for c in incidents.c if c.name not in ("explanation", "opinion")]
        query = select(*columns, incidents.c.explanation).order_by(incidents.c.last_seen.desc()).limit(limit)
        for column, value in ((incidents.c.status, status), (incidents.c.service, service), (incidents.c.severity, level)):
            if value:
                query = query.where(column == value)
        if search:
            pattern = "%" + search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            query = query.where(or_(*(func.lower(c).like(pattern, escape="\\") for c in (incidents.c.id, incidents.c.error_type, incidents.c.error_message, incidents.c.place))))
        with self.engine.connect() as c:
            rows = [dict(r) for r in c.execute(query).mappings()]
            first = int(time.time() // 3600) - 23
            counts: dict = {}
            for r in c.execute(select(hours).where(hours.c.hour >= first, hours.c.incident.in_([r["id"] for r in rows]))):
                counts[r.incident, r.hour] = r.count
        for r in rows:
            r["summary"] = (r.pop("explanation") or {}).get("summary")
            r["day"] = [counts.get((r["id"], first + i), 0) for i in range(24)]
        return rows

    def get(self, key: str) -> dict | None:
        with self.engine.connect() as c:
            row = c.execute(select(incidents).where(incidents.c.id == key)).mappings().first()
            if not row:
                return None
            latest = c.execute(select(events).where(events.c.incident == key).order_by(events.c.id.desc()).limit(KEEP_EVENTS)).mappings().all()
        return {**row, "event": latest[0]["data"] if latest else None,
                "recent": [{"time": e["time"], "message": e["data"].get("error_message"), "request": {k: (e["data"].get("request") or {}).get(k) for k in ("method", "path")}} for e in latest]}

    def change(self, key: str, **values) -> bool:
        with self.lock, self.engine.begin() as c:
            return bool(c.execute(update(incidents).where(incidents.c.id == key).values(**values)).rowcount)

    def delete(self, key: str) -> bool:
        with self.lock, self.engine.begin() as c:
            for table in (events, hours):
                c.execute(delete(table).where(table.c.incident == key))
            return bool(c.execute(delete(incidents).where(incidents.c.id == key)).rowcount)

    def overview(self) -> dict:
        first = int(time.time() // 3600) - 23
        with self.engine.connect() as c:
            by_status = {s: n for s, n in c.execute(select(incidents.c.status, func.count()).group_by(incidents.c.status))}
            per_hour = {h: n for h, n in c.execute(select(hours.c.hour, func.sum(hours.c.count)).where(hours.c.hour >= first).group_by(hours.c.hour))}
            services = sorted(c.scalars(select(incidents.c.service).distinct()))
            critical = c.scalar(select(func.count()).where(incidents.c.status == "open", incidents.c.severity == "critical"))
        return {"open": by_status.get("open", 0), "resolved": by_status.get("resolved", 0), "ignored": by_status.get("ignored", 0), "critical": critical,
                "services": services, "day": [int(per_hour.get(first + i, 0)) for i in range(24)]}
