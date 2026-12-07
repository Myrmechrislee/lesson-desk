from datetime import UTC, datetime

from bson import ObjectId
from flask import Flask

from portal.invoice_archive import archive_invoice, import_invoices
from portal.email_notifications import reconcile_existing, sync_invoice
from test_portal import app, database, users, post, sign_in


def old_invoice():
    original = {
        "version": 1, "invoice_number": "123001", "reference_number": 23,
        "invoice_date": "19/11/2026", "due_date": "26/11/2026",
        "sender_name": "Previous tutoring business", "abn": "12345678901",
        "sender_address": "Sydney, NSW", "recipient_name": "Old family",
        "recipient_address": "Parramatta, NSW", "notes": "Pay by bank transfer.",
        "description": [{"description": "Maths lessons", "units": 1.5,
                         "unit_price": 75, "total_price": 112.5}],
        "total_amount": 112.5,
    }
    return {"_id": ObjectId(), "recipient_id": ObjectId(), **original,
            "version": 2, "version_created_at": datetime(2026, 11, 20, tzinfo=UTC),
            "version_reason": "edited", "total_amount": 125,
            "description": [{"description": "Maths lessons", "units": 1.5,
                             "unit_price": 75, "total_price": 125}],
            "versions": [{**original, "version_created_at": datetime(2026, 11, 19, tzinfo=UTC)}]}


def test_archive_snapshot_preserves_numbers_and_versions():
    app = Flask(__name__)
    from zoneinfo import ZoneInfo
    app.extensions["zone"] = ZoneInfo("Asia/Shanghai")
    with app.app_context():
        record = archive_invoice(old_invoice(), {}, ObjectId())
        sync_invoice(record)
    assert record["source"] == "invoice-system"
    assert record["display_number"] == "123001"
    assert record["reference_number"] == "23"
    assert record["issued_on"] == "2026-11-19"
    assert record["total_cents"] == 12500
    assert record["legacy_versions"][0]["total_cents"] == 11250
    assert record["lines"][0]["units"] == "1.5"
    assert b"%PDF" == record["pdf"][:4]
    assert record["status"] == "unknown" and record["delivery"]["state"] == "archived"


def test_archive_keeps_unrecorded_due_date_unrecorded():
    app = Flask(__name__)
    from zoneinfo import ZoneInfo
    app.extensions["zone"] = ZoneInfo("Asia/Shanghai")
    source = old_invoice()
    source["due_date"] = "-"
    with app.app_context():
        record = archive_invoice(source, {}, ObjectId())
    assert record["due_on"] is None and record["due_at"] is None
    assert record["pdf"].startswith(b"%PDF")


def test_import_is_repeatable_and_history_is_private(app, database, users):
    source_row = old_invoice()

    class Collection:
        def __init__(self, rows):
            self.rows = rows

        def find(self):
            return self.rows

    class Source:
        invoices = Collection([source_row])
        recipients = Collection([])

    dry = import_invoices(Source(), database, users["tutor"]["_id"], dry_run=True)
    assert dry == {"source": 1, "ready": 1, "imported": 0, "already_present": 0}
    assert database.invoices.count_documents({}) == 0
    assert import_invoices(Source(), database, users["tutor"]["_id"])["imported"] == 1
    assert import_invoices(Source(), database, users["tutor"]["_id"])["imported"] == 0
    saved = database.invoices.find_one({"source": "invoice-system"})
    assert saved["source_id"] == source_row["_id"]
    with app.app_context():
        reconcile_existing()
    assert database.email_notifications.count_documents({}) == 0
    path = f"/invoices/{saved['_id']}"
    tutor = sign_in(app, users["tutor"])
    assert b"123001" in tutor.get("/invoices").data
    assert b"Maths lessons" in tutor.get(path + "/archive").data
    assert b"$112.50" in tutor.get(path + "/archive?version=1").data
    assert tutor.get(path + "/pdf?version=1").data.startswith(b"%PDF")
    assert tutor.get(path + "/pdf?version=3").status_code == 404
    assert tutor.get(path + "/edit").status_code == 404
    assert post(tutor, path + "/resend").status_code == 404
    assert post(tutor, path + "/status", status="paid").status_code == 404
    assert sign_in(app, users["parent"]).get("/invoices").status_code == 200
    assert sign_in(app, users["parent"]).get(path + "/pdf").status_code == 404
    assert sign_in(app, users["other_tutor"]).get(path + "/archive").status_code == 404
    assert sign_in(app, users["admin"]).get(path + "/archive").status_code == 200
