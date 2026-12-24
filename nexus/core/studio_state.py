"""Optional transactional SQL state and a leased, non-replaying Studio job queue.

PostgreSQL supports separate HTTP/worker processes. SQLite exercises the same
contract locally. SQL mode requires a shared definitions/bytes filesystem unless
artifacts use an external store. Credentials are resolved only when jobs execute.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager

logger = logging.getLogger(__name__)

job_fence = contextvars.ContextVar("studio_sql_job_fence", default=None)


class LostLeaseError(RuntimeError):
    pass


class SQLRecordPath:
    def __init__(self, store, collection, identity, path):
        self.store, self.collection, self.identity, self.path = store, collection, identity, path

    def exists(self):
        return self.store.get(self.collection, self.identity, missing=True) is not None

    def read_bytes(self):
        return json.dumps(
            self.store.get(self.collection, self.identity), ensure_ascii=False, sort_keys=True
        ).encode()

    def unlink(self, missing_ok=False):
        self.store.delete(self.collection, self.identity, missing_ok)

    def __getattr__(self, name):
        return getattr(self.path, name)


class SQLWorkspaceLock:
    """Reentrant in-process lock plus one transaction-scoped project row lock."""

    def __init__(self, store):
        self.store = store
        self.mutex = threading.RLock()
        self.local = threading.local()

    def __enter__(self):
        self.mutex.acquire()
        if getattr(self.local, "depth", 0):
            self.local.depth += 1
            return self
        try:
            conn = self.store.engine.connect()
            try:
                if conn.dialect.name == "sqlite":
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
                else:
                    conn.begin()
                conn.execute(
                    self.store.sa.select(self.store.locks.c.namespace)
                    .where(self.store.locks.c.namespace == self.store.namespace)
                    .with_for_update()
                ).first()
            except BaseException:
                conn.close()
                raise
            self.store.local.connection = conn
            self.local.depth = 1
            self.local.failed = False
            self.local.after_commit = []
            self.local.after_rollback = []
            return self
        except BaseException:
            self.mutex.release()
            raise

    def __exit__(self, kind, value, tb):
        self.local.failed = self.local.failed or kind is not None
        self.local.depth -= 1
        try:
            if self.local.depth == 0:
                conn = self.store.local.connection
                committed = False
                try:
                    if self.local.failed:
                        conn.rollback()
                    else:
                        conn.commit()
                        committed = True
                finally:
                    self.store.local.connection = None
                    conn.close()
                    callbacks = self.local.after_commit if committed else self.local.after_rollback
                    self.local.after_commit, self.local.after_rollback = [], []
                    for callback in callbacks:
                        callback()
        finally:
            self.mutex.release()

    def on_transaction_end(self, *, committed, rolled_back):
        """Finalize accompanying file journals only after the outer SQL transaction ends."""
        if not getattr(self.local, "depth", 0):
            raise RuntimeError("Transaction callbacks require an active workspace lock")
        self.local.after_commit.append(committed)
        self.local.after_rollback.append(rolled_back)


def _psycopg2_url(url):
    """Pin bare PostgreSQL URLs to the psycopg2 driver shipped by the postgres extra.

    SQLAlchemy 2.1 maps ``postgresql://`` to psycopg 3, which that extra does not install.
    """
    text = str(url or "")
    for prefix in ("postgresql://", "postgres://"):
        if text.startswith(prefix):
            return "postgresql+psycopg2://" + text[len(prefix) :]
    return url


def choices(value):
    """The accepted values of a record filter: one value, or a collection of them."""
    return tuple(value) if isinstance(value, (tuple, list, set, frozenset)) else (value,)


def matches(record, where, without=None):
    """The same record filter as ``StudioSQLState.records``, for records already loaded."""


    def field(name):
        value = record
        for key in name.split("."):
            value = value.get(key) if isinstance(value, dict) else None
        return value

    return all(field(name) in choices(value) for name, value in where.items()) and not any(
        field(name) in choices(value) for name, value in (without or {}).items()
    )


class StudioSQLState:
    def __init__(self, url, namespace):
        try:
            import sqlalchemy as sa
        except ImportError:
            raise ValueError("Install nexus-arc[postgres] for SQL Studio state") from None
        if not isinstance(namespace, str) or not namespace or len(namespace) > 96:
            raise ValueError(
                "SQL state requires an explicit workspace namespace (up to 96 characters)"
            )
        self.sa, self.namespace, self.local = sa, namespace, threading.local()
        self.engine = sa.create_engine(
            _psycopg2_url(url), pool_pre_ping=True, hide_parameters=True
        )
        if self.engine.dialect.name not in {"postgresql", "sqlite"}:
            self.engine.dispose()
            raise ValueError("Studio SQL state supports PostgreSQL or SQLite")
        schema = sa.MetaData()
        self.table = sa.Table(
            "nexus_studio_records",
            schema,
            sa.Column("namespace", sa.String(96), primary_key=True),
            sa.Column("collection", sa.String(512), primary_key=True),
            sa.Column("identity", sa.String(96), primary_key=True),
            sa.Column("body", sa.JSON, nullable=False),
        )
        self.locks = sa.Table(
            "nexus_studio_locks", schema, sa.Column("namespace", sa.String(96), primary_key=True)
        )
        self.jobs = sa.Table(
            "nexus_studio_jobs",
            schema,
            sa.Column("namespace", sa.String(96), primary_key=True),
            sa.Column("run_id", sa.String(96), primary_key=True),
            sa.Column("payload", sa.JSON, nullable=False),
            sa.Column("session_id", sa.String(96), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("token", sa.String(32)),
            sa.Column("expires", sa.Float),
            sa.Column("created", sa.Float, nullable=False),
        )
        schema.create_all(self.engine)
        from sqlalchemy.exc import IntegrityError

        try:
            with self.engine.begin() as conn:
                conn.execute(self.locks.insert().values(namespace=namespace))
        except IntegrityError:
            pass
        self.lock = SQLWorkspaceLock(self)

    @contextmanager
    def transaction(self):
        active = getattr(self.local, "connection", None)
        if active is not None:
            yield active
        else:
            with self.engine.begin() as conn:
                yield conn

    def ping(self):
        """Whether the database answers."""
        try:
            with self.engine.connect() as conn:
                conn.execute(self.sa.select(1))
            return True
        except Exception:
            logger.warning("Studio state database does not answer", exc_info=True)
            return False

    def where(self, collection, identity):
        return self.sa.and_(
            self.table.c.namespace == self.namespace,
            self.table.c.collection == collection,
            self.table.c.identity == identity,
        )

    def check_fence(self, conn):
        fence = job_fence.get()
        if fence:
            run_id, token = fence
            row = conn.execute(
                self.sa.select(self.jobs.c.token, self.jobs.c.expires, self.jobs.c.status)
                .where(self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == run_id)
                .with_for_update()
            ).first()
            if (
                not row
                or row.token != token
                or row.status != "running"
                or row.expires <= time.time()
            ):
                raise LostLeaseError("Worker lease lost; execution results are fenced")

    def get(self, collection, identity, missing=False):
        with self.transaction() as conn:
            row = conn.execute(
                self.sa.select(self.table.c.body).where(self.where(collection, identity))
            ).first()
        if row is None and not missing:
            raise FileNotFoundError("Studio record not found")
        return row[0] if row else None

    def put(self, collection, identity, body):
        with self.transaction() as conn:
            self.check_fence(conn)
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = (pg_insert if conn.dialect.name == "postgresql" else sqlite_insert)(
                self.table
            ).values(namespace=self.namespace, collection=collection, identity=identity, body=body)
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=["namespace", "collection", "identity"], set_={"body": body}
                )
            )

    def delete(self, collection, identity, missing_ok=False):
        with self.transaction() as conn:
            self.check_fence(conn)
            count = conn.execute(
                self.table.delete().where(self.where(collection, identity))
            ).rowcount
        if not count and not missing_ok:
            raise FileNotFoundError("Studio record not found")

    def delete_where(self, collection, **where):
        """Delete the records whose fields have one of the given values."""
        with self.transaction() as conn:
            self.check_fence(conn)
            conn.execute(
                self.table.delete().where(
                    self.table.c.namespace == self.namespace,
                    self.table.c.collection == collection,
                    *(self._is(name, value) for name, value in where.items()),
                )
            )

    def delete_jobs(self, run_ids):
        """Forget the saved requests of finished runs."""
        with self.transaction() as conn:
            conn.execute(
                self.jobs.delete().where(
                    self.jobs.c.namespace == self.namespace,
                    self.jobs.c.run_id.in_(run_ids),
                    self.jobs.c.status.not_in(("queued", "running")),
                )
            )

    def run_rows(self, collection, run_id):
        # Keep unrelated workflow contents out of the replay process.
        with self.transaction() as conn:
            query = self.sa.select(self.table.c.body).where(
                self.table.c.namespace == self.namespace,
                self.table.c.collection == collection,
                self.table.c.body["run_id"].as_string() == run_id,
            )
            return list(conn.execute(query).scalars())

    def _field(self, name):
        """The text of a body field; a dot reaches into a nested object."""
        return self.table.c.body[tuple(name.split("."))].as_string()

    def _is(self, name, value):
        accepted = self._field(name).in_([item for item in choices(value) if item is not None])
        if None in choices(value):
            accepted = self.sa.or_(accepted, self._field(name).is_(None))
        return accepted

    def _sortable(self, text):
        """Timestamps compare by character, not by the rules of the database's language."""
        return text.collate("C") if self.engine.dialect.name == "postgresql" else text

    def _owned(self, owner):
        first = self.sa.func.nullif(self._field("owner_id"), "")
        return self.sa.func.coalesce(first, self._field("requester_nexus_id")) == owner

    def _grouped(self, collection, columns, conditions, totals):
        """Rows of ``columns`` with their ``totals``, a function of the inner query's columns."""
        sa = self.sa
        # The inner query names each expression once: PostgreSQL does not see two
        # expressions with their own bound parameters as the same GROUP BY key.
        inner = (
            sa.select(*(column.label(name) for name, column in columns.items()))
            .where(
                self.table.c.namespace == self.namespace,
                self.table.c.collection == collection,
                *conditions,
            )
            .subquery()
        )
        keys, sums = totals(inner.c)
        with self.transaction() as conn:
            return conn.execute(sa.select(*keys, *sums).select_from(inner).group_by(*keys)).all()

    def count(self, collection, by, owner, inside, where):
        """See ``studio_totals.count``."""
        sa = self.sa
        columns = {
            f"k{index}": self.table.c.body[name].as_boolean() if name == "ok" else self._field(name)
            for index, name in enumerate(by)
        }
        conditions = [self._is(name, value) for name, value in where.items()]
        if owner is not None:
            conditions.append(self._owned(owner))
        if inside:
            other = self.table.alias()
            conditions.append(
                self.table.c.identity.in_(
                    sa.select(other.c.identity).where(
                        other.c.namespace == self.namespace,
                        other.c.collection == inside[0],
                        other.c.body["status"].as_string() == inside[1],
                    )
                )
            )
        rows = self._grouped(
            collection,
            columns or {"k": self.table.c.namespace},
            conditions,
            lambda c: (list(c), [sa.func.count()]),
        )
        return {tuple(row[:-1]) if columns else (): row[-1] for row in rows}

    def usage(self, names, tiers, since, owner):
        """See ``studio_totals.usage``; ``tiers`` are the prompt sizes where a price changes."""
        sa, body = self.sa, self.table.c.body
        created = sa.func.coalesce(self._field("created_at"), "")
        prompt, completion, total = (
            body[("usage", key)].as_float()
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        )
        spent = sa.func.coalesce(prompt, 0) + sa.func.coalesce(completion, 0)
        columns = {
            **{
                f"k{index}": sa.func.substr(created, 1, 10) if name == "day" else self._field(name)
                for index, name in enumerate(names)
            },
            "tier": sum(
                (sa.case((prompt > limit, 1), else_=0) for limit in tiers), sa.literal(0)
            ),
            "reported": sa.case((sa.func.coalesce(prompt, completion, total).is_(None), 0), else_=1),
            "metered": sa.case((sa.or_(prompt.is_(None), completion.is_(None)), 0), else_=1),
            "prompt": sa.func.coalesce(prompt, 0),
            "completion": sa.func.coalesce(completion, 0),
            "total": sa.func.coalesce(total, spent),
            "seconds": sa.func.coalesce(body["duration_seconds"].as_float(), 0),
        }
        conditions = [self._sortable(created) >= since]
        if owner is not None:
            conditions.append(self._owned(owner))

        def totals(c):
            timed = sa.case((c.seconds > 0, c.seconds), else_=0)
            keys = [c[name] for name in columns if name.startswith("k")]
            return [*keys, c.tier, c.reported, c.metered], [
                sa.func.count(),
                sa.func.min(c.prompt),
                sa.func.sum(c.prompt),
                sa.func.sum(c.completion),
                sa.func.sum(c.total),
                sa.func.sum(timed),
                sa.func.sum(sa.case((c.seconds > 0, 1), else_=0)),
            ]

        groups = []
        for row in self._grouped("invocation-traces", columns, conditions, totals):
            _, reported, metered, calls, smallest, *tokens, seconds, timed = row[len(names) :]
            groups.append(
                {
                    **dict(zip(names, row, strict=False)),
                    "reported": bool(reported),
                    "metered": bool(metered),
                    "smallest_prompt": int(smallest),
                    "calls": calls,
                    "prompt_tokens": int(tokens[0]),
                    "completion_tokens": int(tokens[1]),
                    "total_tokens": int(tokens[2]),
                    "seconds": float(seconds),
                    "timed": int(timed),
                }
            )
        return groups

    def records(
        self, collection, limit=None, *, keep=None, without=None, since=None, before=None, **where
    ):
        """Records of a collection; with a limit, the most recently updated ones.

        The database applies ``where``, ``without`` and the limit, so other
        records are not loaded. See ``StudioService.records``.
        """

        query = self.sa.select(self.table.c.body).where(
            self.table.c.namespace == self.namespace, self.table.c.collection == collection
        )
        for name, value in where.items():
            query = query.where(self._is(name, value))
        if since:
            query = query.where(self._sortable(self._field(since[0])) >= since[1])
        if before:
            query = query.where(self._sortable(self._field(before[0])) < before[1])
        for name, value in (without or {}).items():
            query = query.where(self.sa.func.coalesce(self._field(name), "").not_in(choices(value)))
        if limit is not None:
            updated = self.sa.func.coalesce(self._field("updated_at"), "")
            query = query.order_by(self._sortable(updated).desc())
            if keep is None:
                query = query.limit(limit)
        with self.transaction() as conn:
            if keep is None:
                return list(conn.execute(query).scalars())
            found = []
            rows = conn.execute(query, execution_options={"yield_per": 100}).scalars()
            for body in rows:
                if limit is not None and len(found) >= limit:
                    break
                if keep(body):
                    found.append(body)
            rows.close()
            return found

    def job_request(self, run_id):
        """Private original request for an explicitly reviewed Activity retry."""
        with self.transaction() as conn:
            row = (
                conn.execute(
                    self.sa.select(
                        self.jobs.c.payload,
                        self.jobs.c.session_id,
                        self.jobs.c.status,
                    ).where(self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == run_id)
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def enqueue(self, run_id, payload, session_id):
        # Safe JSON copy rejects callbacks, credentials embedded as objects, etc.
        payload = json.loads(json.dumps(payload))
        with self.transaction() as conn:
            existing = conn.execute(
                self.sa.select(self.jobs).where(
                    self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == run_id
                )
            ).first()
            if existing and existing.status in {"queued", "running"}:
                raise ValueError("This run is already queued or executing")
            self.delete("job-resumptions", run_id, missing_ok=True)
            if existing:
                conn.execute(
                    self.jobs.delete().where(
                        self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == run_id
                    )
                )
            conn.execute(
                self.jobs.insert().values(
                    namespace=self.namespace,
                    run_id=run_id,
                    payload=payload,
                    session_id=session_id,
                    status="queued",
                    created=time.time(),
                )
            )

    def resume(self, run_id, payload, session_id):
        """Fence a requested continuation behind the currently finishing worker."""
        payload = json.loads(json.dumps(payload))
        with self.lock:
            with self.transaction() as conn:
                row = (
                    conn.execute(
                        self.sa.select(self.jobs).where(
                            self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == run_id
                        )
                    )
                    .mappings()
                    .first()
                )
                if row and row["status"] == "running":
                    run = self.get("runs", run_id)
                    if run["status"] != "queued" or not (
                        payload.get("resume_graph") or payload.get("resume_yaml")
                    ):
                        raise ValueError(
                            "Only an approved workflow continuation can wait for its worker"
                        )
                    receipt = {
                        "format": "nexus-workflow-resumption/v1",
                        "run_id": run_id,
                        "owner_id": run.get("requester_nexus_id"),
                        "source_token": row["token"],
                        "payload": payload,
                        "session_id": session_id,
                    }
                    pending = self.get("job-resumptions", run_id, missing=True)
                    if pending and pending != receipt:
                        raise ValueError("This workflow already has a pending continuation")
                    self.put("job-resumptions", run_id, receipt)
                    return
                self.enqueue(run_id, payload, session_id)

    def claim(self, lease_seconds):
        with self.lock:
            with self.transaction() as conn:
                row = (
                    conn.execute(
                        self.sa.select(self.jobs)
                        .where(
                            self.jobs.c.namespace == self.namespace, self.jobs.c.status == "queued"
                        )
                        .order_by(self.jobs.c.created)
                        .limit(1)
                        .with_for_update(skip_locked=True)
                    )
                    .mappings()
                    .first()
                )
                if not row:
                    return None
                token = uuid.uuid4().hex
                conn.execute(
                    self.jobs.update()
                    .where(
                        self.jobs.c.namespace == self.namespace, self.jobs.c.run_id == row["run_id"]
                    )
                    .values(status="running", token=token, expires=time.time() + lease_seconds)
                )
                return {**row, "token": token}

    def heartbeat(self, run_id, token, lease_seconds):
        with self.transaction() as conn:
            count = conn.execute(
                self.jobs.update()
                .where(
                    self.jobs.c.namespace == self.namespace,
                    self.jobs.c.run_id == run_id,
                    self.jobs.c.token == token,
                    self.jobs.c.status == "running",
                    self.jobs.c.expires > time.time(),
                )
                .values(expires=time.time() + lease_seconds)
            ).rowcount
            return count == 1

    def finish(self, run_id, token):
        with self.lock, self.transaction() as conn:
            pending = self.get("job-resumptions", run_id, missing=True)
            row = conn.execute(
                self.sa.select(self.jobs).where(
                    self.jobs.c.namespace == self.namespace,
                    self.jobs.c.run_id == run_id,
                    self.jobs.c.token == token,
                    self.jobs.c.status == "running",
                )
            ).first()
            if row and pending and pending.get("source_token") == token:
                run = self.get("runs", run_id)
                if run["status"] in {"queued", "waiting"}:
                    conn.execute(
                        self.jobs.update()
                        .where(
                            self.jobs.c.namespace == self.namespace,
                            self.jobs.c.run_id == run_id,
                            self.jobs.c.token == token,
                            self.jobs.c.status == "running",
                        )
                        .values(
                            payload=pending["payload"],
                            session_id=pending["session_id"],
                            status="queued",
                            token=None,
                            expires=None,
                            created=time.time(),
                        )
                    )
                    run["status"] = "queued"
                    if run.get("cancellation_cleanup"):
                        run["cleanup_status"] = "queued"
                    self.put("runs", run_id, run)
                    self.delete("job-resumptions", run_id)
                    return
                self.delete("job-resumptions", run_id)
            conn.execute(
                self.jobs.update()
                .where(
                    self.jobs.c.namespace == self.namespace,
                    self.jobs.c.run_id == run_id,
                    self.jobs.c.token == token,
                    self.jobs.c.status == "running",
                )
                .values(status="finished", expires=None)
            )

    def reap(self, on_interrupted=None):
        """Interrupt runs whose worker lease expired; return how many were reaped."""
        with self.lock:
            with self.transaction() as conn:
                rows = (
                    conn.execute(
                        self.sa.select(self.jobs)
                        .where(
                            self.jobs.c.namespace == self.namespace,
                            self.jobs.c.status == "running",
                            self.jobs.c.expires <= time.time(),
                        )
                        .with_for_update()
                    )
                    .mappings()
                    .all()
                )
                for row in rows:
                    conn.execute(
                        self.jobs.update()
                        .where(
                            self.jobs.c.namespace == self.namespace,
                            self.jobs.c.run_id == row["run_id"],
                        )
                        .values(status="interrupted", token=None)
                    )
                    run = self.get("runs", row["run_id"], missing=True)
                    if run and run["status"] in {"running", "queued"}:
                        run.update(
                            status="interrupted",
                            error="Worker lease expired. Review external effects before resuming.",
                        )
                        self.put("runs", row["run_id"], run)
                    remote = self.get("external-runs", row["run_id"], missing=True)
                    if remote and remote.get("status") not in {
                        "completed",
                        "failed",
                        "canceled",
                        "cancelled",
                        "rejected",
                        "input-required",
                        "auth-required",
                    }:
                        remote["status"] = "uncertain"
                        self.put("external-runs", row["run_id"], remote)
                    campaign_id = row["payload"].get("campaign_id")
                    campaign = (
                        self.get("campaigns", campaign_id, missing=True) if campaign_id else None
                    )
                    if campaign and campaign.get("active_run") == row["run_id"]:
                        campaign.update(
                            status="uncertain",
                            recovery_note="Worker lease expired during this attempt. Review its remote outcomes before another publish.",
                        )
                        campaign.pop("active_run", None)
                        self.put("campaigns", campaign_id, campaign)
        if on_interrupted:
            for row in rows:
                try:
                    on_interrupted(row["run_id"], row["payload"])
                except Exception:  # the lease is already settled; keep reaping
                    logger.exception("Could not save the interrupted turn of run %s", row["run_id"])
        return len(rows)


class StudioDurableExecutor:
    # Idle workers look for new work often just after some was queued here, then
    # slow down. Jobs queued by another process wait at most ``idle_poll``.
    busy_poll, idle_poll, busy_window = 0.2, 1.0, 5.0
    longest_error_wait = 5.0

    def __init__(self, studio, workers=4, lease_seconds=60):
        if type(workers) is not int or not 0 <= workers <= 16:
            raise ValueError("Choose zero to sixteen Studio workers")
        self.studio, self.store = studio, studio.sql_state
        self.lease_seconds, self.stop = lease_seconds, threading.Event()
        self.wake, self.queued_at = threading.Condition(), time.monotonic()
        self.reaping, self.next_reap = threading.Lock(), 0.0
        self.threads = [
            threading.Thread(target=self.worker, name=f"nexus-durable-{i}", daemon=True)
            for i in range(workers)
        ]
        for thread in self.threads:
            thread.start()

    def submit(self, callback, run_id, payload, session_id):
        if callback != self.studio._execute:
            raise ValueError("Durable executor accepts Studio execution jobs only")
        self.store.enqueue(run_id, payload, session_id)
        self.nudge()

    def resume(self, run_id, payload, session_id):
        self.store.resume(run_id, payload, session_id)
        self.nudge()

    def nudge(self):
        """Tell idle workers that work was queued."""
        with self.wake:
            # The caller may not have committed yet, so workers also keep polling quickly.
            self.queued_at = time.monotonic()
            self.wake.notify_all()

    def pause(self):
        """Wait for work, a shutdown, or the next poll."""
        with self.wake:
            if self.stop.is_set():
                return
            busy = time.monotonic() - self.queued_at < self.busy_window
            self.wake.wait(self.busy_poll if busy else self.idle_poll)

    def reap(self):
        """Settle expired leases. One worker at a time, a few times per lease, is enough."""
        if time.monotonic() < self.next_reap or not self.reaping.acquire(blocking=False):
            return
        try:
            self.next_reap = time.monotonic() + min(2.0, self.lease_seconds / 4)
            if self.store.reap(self.studio.save_unsuccessful_turn):
                self.studio.speech.cleanup()
        finally:
            self.reaping.release()

    def worker(self):
        failures = 0
        while not self.stop.is_set():
            try:
                self.reap()
                job = self.store.claim(self.lease_seconds)
                failures = 0
                if not job:
                    self.pause()
                    continue
                done = threading.Event()

                def renew(job=job, done=done):
                    while not done.wait(self.lease_seconds / 3):
                        try:
                            valid = self.store.heartbeat(
                                job["run_id"], job["token"], self.lease_seconds
                            )
                        except Exception:
                            valid = False
                        try:
                            requested = self.studio.run(job["run_id"]).get("cancel_requested")
                        except Exception:
                            requested = False
                        if requested and not self.studio.run(job["run_id"]).get(
                            "cancellation_cleanup"
                        ):
                            with self.studio.lock:
                                active = self.studio.active_tasks.get(job["run_id"])
                            if active:

                                def cancel_requested_task(active=active):
                                    if not self.studio.run(job["run_id"]).get(
                                        "cancellation_cleanup"
                                    ):
                                        active[1].cancel()

                                active[0].call_soon_threadsafe(cancel_requested_task)
                        if not valid:
                            with self.studio.lock:
                                active = self.studio.active_tasks.get(job["run_id"])
                            if active:
                                active[0].call_soon_threadsafe(active[1].cancel)
                            return

                heartbeat = threading.Thread(target=renew, daemon=True, name="nexus-job-lease")
                heartbeat.start()
                fence = job_fence.set((job["run_id"], job["token"]))
                try:
                    self.studio._execute(job["run_id"], job["payload"], job["session_id"])
                finally:
                    job_fence.reset(fence)
                    done.set()
                    heartbeat.join(timeout=2)
                    self.store.finish(job["run_id"], job["token"])
                    if job["payload"].get("kind") == "speech":
                        self.studio.speech.cleanup()
            except Exception:
                # Do not replay ambiguous attempts. A lease expiration exposes
                # interruption; an operator reviews persisted checkpoints/effects.
                logger.exception("Studio worker could not run or claim a job")
                failures += 1
                self.stop.wait(min(self.longest_error_wait, 0.2 * 2 ** min(failures - 1, 10)))

    def shutdown(self, wait=True, cancel_futures=False):
        self.stop.set()
        with self.wake:
            self.wake.notify_all()
        if wait:
            for thread in self.threads:
                thread.join()


class StudioWorkflowStorage:
    """The workflow engine's persisted workflow/audit operations over Studio state."""

    def __init__(self, studio):
        self.studio = studio

    async def save_workflow(self, workflow):
        from nexus.adapters.storage._workflow_serde import workflow_to_dict

        self.studio._write(
            self.studio._path("yaml-runtime", workflow.id), workflow_to_dict(workflow)
        )

    async def load_workflow(self, workflow_id):
        from nexus.adapters.storage._workflow_serde import dict_to_workflow

        path = self.studio._path("yaml-runtime", workflow_id)
        return dict_to_workflow(self.studio._read(path)) if path.exists() else None

    async def append_audit_event(self, event):
        from dataclasses import asdict

        data = json.loads(json.dumps(asdict(event), default=str))
        self.studio._write(self.studio._path("yaml-audit", uuid.uuid4().hex), data)
