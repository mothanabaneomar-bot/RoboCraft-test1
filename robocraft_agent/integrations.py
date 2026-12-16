"""Application-owned offer revisions, immutable envelopes and durable external attempts."""
import csv
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import uuid4

from robocraft import load_inputs
from robocraft.contracts import Severity
from .contracts import ImportFile, Rejection
from .encoding import digest, dump, load
from .google_demo import GoogleFailure
from .order_excel import attachment, offer_names

SHEET_TOOL = ImportFile("supplier-offers", "offers-v1")


class DemoOperations:
    def __init__(self, app, provider):
        self.app = app
        self.provider = provider
        self.review_offers = None

    def _task(self, db, key, *, human=True):
        p = self.app.principal(human=human)
        snapshot = self.app.store.snapshot(db, p.pharmacy)
        if snapshot:
            self.app.require_isolation(self.app._inputs(snapshot), self)
        if p.pharmacy != self.provider.pharmacy:
            raise Rejection("DEMO_SCOPE_DENIED")
        return self.app.store.task(db, p, key), p

    def _audit(self, db, t):
        def record(operation, code, duration, stage):
            self.app.store.event(db, t, "external_call", operation=operation, code=code, duration_ns=duration, stage=stage)
        return record

    def visible_dispatches(self, db, t):
        rows = db.execute("""SELECT d.id FROM deliveries d JOIN tasks t ON t.id=d.task
            WHERE d.pharmacy=? AND t.actor=? AND d.state IN ('UNCERTAIN','ACCEPTED')
            ORDER BY d.rowid DESC LIMIT 512""", (t["pharmacy"], t["actor"]))
        return frozenset(r[0] for r in rows)

    def refresh(self, key, source=SHEET_TOOL, *, epoch=None):
        app = self.app
        observation = uuid4().hex
        with app.store.transaction(write=True) as db:
            t, p = self._task(db, key)
            if t["mode"] != "purchase" or source != SHEET_TOOL or t["phase"] in ("cancelled","stopped"):
                raise Rejection("SOURCE_DENIED")
            if epoch is not None and (t["epoch"] != epoch or t["phase"] != "planning"):
                raise Rejection("SESSION_REPLACED")
            old = app.store.snapshot(db, p.pharmacy)
            inputs = app._inputs(old)
            db.execute("INSERT OR REPLACE INTO sheet_status VALUES (?,?,'READING',NULL)", (p.pharmacy, observation))
            app.store.event(db, t, "sheet_read_started", observation=observation)
        def audit(*args):
            with app.store.transaction(write=True) as db:
                self._audit(db, t)(*args)
        started = perf_counter_ns()
        try:
            tab, rows = self.provider.offers(audit)
            grid_digest = digest(dump(rows))
            rows, names = offer_names(rows)
            base = Path(self.provider.companions)
            # The host selects local financial data. The remote source supplies only offers.csv.
            companions = [f for f in base.glob("*.csv") if f.name.lower() != "offers.csv"]
            with TemporaryDirectory() as folder:
                remote = Path(folder) / "offers.csv"
                with remote.open("w", encoding="utf-8", newline="") as stream:
                    csv.writer(stream).writerows(rows)
                content = sha256(remote.read_bytes()).hexdigest()
                report = load_inputs([*companions, remote], tenant_id=p.pharmacy, as_of=inputs.report.as_of,
                                     business_tz=inputs.report.business_tz, max_age=inputs.max_age,
                                     warn_above=inputs.warn_above, reviews=inputs.report.applied_reviews)
            def local_rows(r):
                return tuple(row for row in r.originals if row.origin.table != "offers")
            if local_rows(report) != local_rows(inputs.report):
                raise Rejection("COMPANION_REVISION_CHANGED")
            if any(not row.value.source_ref.startswith("SYNTHETIC-") for row in report.originals):
                raise Rejection("SYNTHETIC_SOURCE_REQUIRED")
            offers = [r for r in report.accepted if r.origin.table == "offers"]
            valid = bool(offers) and not any(i.severity != Severity.INFO and
                        any(o.table == "offers" for o in i.origins) for i in report.issues)
            if valid and self.review_offers:
                # A changed, older offer needs a fresh import review. Publish the revision
                # as invalid so prior orders and approvals are withdrawn as usual.
                valid = self.review_offers(report)
            source_identity = (self.provider.spreadsheet, tab, "offers", grid_digest, tuple(sorted(names.items())))
            if inputs.experiment is not None and source_identity == inputs.sheet_source:
                # The temporary CSV can sort before or after the workspace on restart.
                # Local rows already match. Keep the bound inter-table order only
                # when every offer row, including its origin and sequence, also matches.
                def offer_rows(r):
                    return tuple(row for row in r.originals if row.origin.table == "offers")
                if offer_rows(report) == offer_rows(inputs.report):
                    report = replace(report, originals=inputs.report.originals)
            updated = replace(inputs, report=report, sheet_source=source_identity)
        except (Rejection, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            error = exc if isinstance(exc, Rejection) else Rejection("SHEET_IMPORT_FAILED")
            with app.store.transaction(write=True) as db:
                db.execute("UPDATE sheet_status SET state='FAILED' WHERE pharmacy=? AND observation=?",
                           (p.pharmacy, observation))
                app.store.event(db, t, "sheet_read_failed", observation=observation, code=error.code,
                                duration_ns=perf_counter_ns()-started)
            raise error from None
        with app.store.transaction(write=True) as db:
            current, principal = self._task(db, key)
            latest = db.execute("SELECT observation FROM sheet_status WHERE pharmacy=?", (p.pharmacy,)).fetchone()
            if (latest[0] != observation or principal != p or current["phase"] in ("stopped","cancelled")
                    or epoch is not None and current["epoch"] != epoch):
                raise Rejection("REVISION_CHANGED")
            # Only an unchanged, fully revalidated historical input can keep
            # its existing serialization. No shortcut for live data or edits.
            if (valid and inputs.experiment is not None and source_identity == inputs.sheet_source
                    and report == inputs.report):
                bound = app.store.snapshot(db, p.pharmacy)
                if (bound["ref"], bound["revision"]) != (old["ref"], old["revision"]):
                    raise Rejection("REVISION_CHANGED")
                app.require_isolation(app._inputs(bound), self)
                updated.check_contract()
                ref = old["ref"]
            else:
                ref = app._publish(db, p, updated, old["ref"])
            state = "READY" if valid else "INVALID"
            db.execute("UPDATE sheet_status SET state=?,snapshot=? WHERE pharmacy=?", (state, ref, p.pharmacy))
            app.store.event(db, t, "sheet_snapshot", observation=observation, snapshot=ref,
                            source=source_identity[:4], import_sha256=content, observed_at=app.now(), cutoff=report.as_of, accepted=len(offers),
                            issues=tuple(sorted({i.code for i in report.issues})), state=state,
                            duration_ns=perf_counter_ns()-started)
        if not valid:
            raise Rejection("OFFER_VALIDATION_FAILED")
        return ref

    def binding(self, db, t, version, recipient):
        demo = self.provider
        if (t["pharmacy"] != demo.pharmacy or recipient != demo.recipient
                or recipient not in self.app.principal(human=True).recipients):
            raise Rejection("RECIPIENT_DENIED")
        snapshot = self.app.store.snapshot(db, t["pharmacy"])
        inputs = self.app._inputs(snapshot)
        self.app.require_isolation(inputs, self)
        proof = db.execute("SELECT 1 FROM sheet_status WHERE pharmacy=? AND state='READY' AND snapshot=?",
                           (t["pharmacy"], snapshot["ref"])).fetchone()
        if (not proof or not inputs.sheet_source or inputs.sheet_source[0] != demo.spreadsheet
                or not version["card"]["lines"]):
            raise Rejection("VERIFIED_DEMO_SOURCE_REQUIRED")
        return dict(sender=demo.sender, attachment_sha256=sha256(attachment(t["current_order"], version)).hexdigest(),
                    sheet_source=inputs.sheet_source)

    def _delivery(self, db, key, identity):
        t, p = self._task(db, key)
        d = db.execute("SELECT * FROM deliveries WHERE pharmacy=? AND task=? AND id=?",
                       (p.pharmacy,key,identity)).fetchone()
        if not d or t["dispatch"] != identity or d["approval"] != t["approval"]:
            raise Rejection("DISPATCH_IDENTITY_CONFLICT")
        return t, p, d

    def _envelope(self, db, t, d, *, sending):
        app = self.app
        if sending:
            a = app._check_consent(db, t, app.principal(human=True), t["phase"])
        else:
            a = app.store.get(db, t, "approval", d["approval"])
            if (a["order"] != t["current_order"] or a["actor"] != t["actor"]
                    or a["pharmacy"] != t["pharmacy"] or a["intent_to_send"] is not True):
                raise Rejection("APPROVAL_BINDING_INVALID")
        if (a.get("sender") != self.provider.sender or a["recipient"] != self.provider.recipient
                or a["recipient"] not in app.principal(human=True).recipients):
            raise Rejection("RECIPIENT_DENIED")
        v = app.store.get(db, t, "order", a["order"])
        payload = attachment(a["order"], v)
        if (a.get("attachment_sha256") != sha256(payload).hexdigest()
                or not a.get("sheet_source") or sending and a["sheet_source"][0] != self.provider.spreadsheet):
            raise Rejection("APPROVAL_BINDING_INVALID")
        return dict(dispatch=d["id"], order=a["order"], attachment=payload)

    def status(self, key, identity):
        with self.app.store.transaction() as db:
            _, _, d = self._delivery(db, key, identity)
            return dict(d)

    def send(self, key, identity, *, retry=False):
        app = self.app
        with app.store.transaction(write=True) as db:
            t, _, d = self._delivery(db, key, identity)
            if d["state"] in ("UNCERTAIN","ACCEPTED","RECEIVED"):
                return d["state"]
            if not ((d["state"] == "NOT_ATTEMPTED" and retry is False and d["attempts"] == 0)
                    or (retry is True and d["state"] == "FAILED" and d["retryable"] and d["attempts"] == 1)):
                raise Rejection("RETRY_DENIED")
            if t["phase"] != "reserved":
                raise Rejection("DISPATCH_IDENTITY_CONFLICT")
            self._envelope(db, t, d, sending=True)
            # Commit a conservative crash state before any transport call.
            db.execute("UPDATE deliveries SET state='UNCERTAIN',attempts=attempts+1,retryable=0,cause='INTERRUPTED_OR_IN_FLIGHT' WHERE id=?", (identity,))
            db.execute("UPDATE tasks SET phase='uncertain' WHERE id=?", (key,))
            app.store.event(db, t, "dispatch_claimed", dispatch=identity, attempt=d["attempts"]+1)
        with app.store.transaction(write=True) as db:
            # Serialize final revalidation and the bounded POST with changes to financial authority.
            t, _, d = self._delivery(db, key, identity)
            if d["state"] != "UNCERTAIN":
                return d["state"]
            state, cause, retryable, provider_id = "ACCEPTED", None, False, None
            try:
                envelope = self._envelope(db, t, d, sending=True)
            except Rejection as exc:
                state, cause = "FAILED", exc.code
            else:
                try:
                    provider_id = self.provider.submit(envelope, self._audit(db, t))
                except GoogleFailure as exc:
                    state = "FAILED" if exc.before_submission else "UNCERTAIN"
                    cause = exc.code
                    retryable = exc.before_submission and exc.transient and d["attempts"] == 1
            db.execute("UPDATE deliveries SET state=?,cause=?,retryable=?,provider_id=? WHERE id=?",
                       (state,cause,retryable,provider_id,identity))
            if state == "FAILED":
                db.execute("UPDATE tasks SET phase='reserved' WHERE id=?", (key,))
            app.store.event(db, t, "dispatch_outcome", dispatch=identity, state=state, cause=cause, provider_id=provider_id)
            return state

    def release_unsent(self, key, identity):
        with self.app.store.transaction(write=True) as db:
            t, _, d = self._delivery(db, key, identity)
            if d["state"] not in ("NOT_ATTEMPTED","FAILED") or t["phase"] != "reserved":
                raise Rejection("UNRESOLVED_DISPATCH")
            db.execute("UPDATE tasks SET phase='cancelled' WHERE id=?", (key,))
            self.app.store.event(db, t, "unsent_reservation_released", dispatch=identity, state=d["state"])

    def _reconciliation_delivery(self, db, key, identity):
        caller, p = self._task(db, key, human=False)
        row = db.execute("SELECT task FROM deliveries WHERE id=? AND pharmacy=?", (identity,p.pharmacy)).fetchone()
        if not row or (caller["mode"] != "query" and row[0] != key):
            raise Rejection("DISPATCH_IDENTITY_CONFLICT")
        return self._delivery(db, row[0], identity)

    def reconciliation_needs_accounts(self, key, identity):
        # Interactive grants are obtained before taking the SQLite write lock.
        with self.app.store.transaction() as db:
            _, _, d = self._reconciliation_delivery(db, key, identity)
            return d["state"] == "ACCEPTED" and bool(d["provider_id"])

    @staticmethod
    def _accepted_provider_id(db, d):
        if d["state"] != "ACCEPTED" or not d["provider_id"]:
            raise GoogleFailure("ACCEPTED_PROVIDER_ID_REQUIRED")
        rows = db.execute("""SELECT kind,payload FROM events WHERE pharmacy=? AND task=?
                             AND kind IN ('dispatch_identity_reserved','dispatch_outcome')""", (d["pharmacy"],d["task"]))
        approvals, accepted = [], []
        for kind, payload in rows:
            event = load(payload)
            if event.get("dispatch") == d["id"]:
                if kind == "dispatch_identity_reserved":
                    approvals.append(event.get("approval"))
                elif event.get("state") == "ACCEPTED":
                    accepted.append(event.get("provider_id"))
        if approvals != [d["approval"]] or accepted != [d["provider_id"]]:
            raise GoogleFailure("ACCEPTANCE_EVIDENCE_MISMATCH")
        return d["provider_id"]

    def reconcile(self, key, identity, *, manual=False):
        app = self.app
        with app.store.transaction(write=True) as db:
            t, _, d = self._reconciliation_delivery(db, key, identity)
            if d["state"] == "RECEIVED":
                return "RECEIVED"
            if d["state"] not in ("ACCEPTED","UNCERTAIN"):
                raise Rejection("RECONCILIATION_NOT_AVAILABLE")
            if d["checks"] >= 2 and not manual:
                raise Rejection("PHARMACIST_RECONCILIATION_REQUIRED")
            envelope = self._envelope(db, t, d, sending=False)
            cause, receipt = "NO_INBOX_MATCH", None
            try:
                provider_id = self._accepted_provider_id(db, d)
                receipt = self.provider.receipt(envelope, provider_id, self._audit(db, t))
            except GoogleFailure as exc:
                cause = exc.code
            state, ref = d["state"], None
            if receipt:
                state, cause = "RECEIVED", None
                ref = app.store.put(db, t, "receipt", dict(dispatch=identity, approval=d["approval"],
                                                           order=envelope["order"], **receipt))
                db.execute("UPDATE tasks SET phase='stopped' WHERE id=?", (t["id"],))
            db.execute("UPDATE deliveries SET state=?,receipt=?,checks=checks+1 WHERE id=?", (state,ref,identity))
            app.store.event(db, t, "inbox_reconciliation", dispatch=identity, receipt=ref, state=state, cause=cause,
                            check_number=d["checks"]+1, escalated=not receipt and d["checks"] >= 1)
            return state

