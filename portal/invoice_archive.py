"""Read-only Invoice System records in Lesson Desk's invoice history."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from bson import Binary, ObjectId
from pymongo.errors import DuplicateKeyError

from .invoice_pdf import invoice_pdf

SOURCE = "invoice-system"
SYDNEY = ZoneInfo("Australia/Sydney")


def cents(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            raise ValueError
        return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Invalid amount in Invoice System record.") from None


def legacy_day(value, *, optional=False):
    if optional and value in {None, "", "-"}:
        return None
    if not isinstance(value, str):
        raise ValueError("Missing date in Invoice System record.")
    try:
        return datetime.strptime(value.strip(), "%d/%m/%Y").date()
    except ValueError:
        raise ValueError(f"Invalid Invoice System date: {value!r}.") from None


def archive_snapshot(row, fallback):
    """Keep the values printed on each historical invoice version."""
    data = {**fallback, **row}
    issued = legacy_day(data["invoice_date"])
    due = legacy_day(data.get("due_date"), optional=True)
    items = data.get("description") or []
    if not isinstance(items, list):
        raise ValueError("Invalid Invoice System invoice items.")
    lines = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid Invoice System invoice item.")
        lines.append({
            "description": str(item.get("description") or "Item"),
            "units": str(item.get("units", "")),
            "unit_price_cents": cents(item.get("unit_price", 0)),
            "amount_cents": cents(item.get("total_price", 0)),
        })
    version = data.get("version", 1)
    if type(version) is not int or version < 1:
        raise ValueError("Invalid Invoice System version.")
    return {
        "display_number": str(data["invoice_number"]),
        "reference_number": str(data.get("reference_number", "")),
        "issued_on": issued.isoformat(),
        "issued_at": datetime.combine(issued, time(12), SYDNEY).astimezone(UTC),
        "due_on": due.isoformat() if due else None,
        "due_at": datetime.combine(due + timedelta(days=1), time.min, SYDNEY).astimezone(UTC) if due else None,
        "currency": "AUD",
        "supplier": {"name": str(data.get("sender_name") or ""),
                     "abn": str(data.get("abn") or ""),
                     "address": str(data.get("sender_address") or "")},
        "recipient": {"name": str(data.get("recipient_name") or "Deleted recipient"),
                      "address": str(data.get("recipient_address") or "")},
        "lines": lines,
        "total_cents": cents(data["total_amount"]),
        "note": str(data.get("notes") or ""),
        "version": version,
        "version_reason": str(data.get("version_reason") or "created"),
        "version_created_at": data.get("version_created_at"),
    }


def archive_invoice(row, recipients, tutor_id):
    source_id = row.get("_id")
    if not isinstance(source_id, ObjectId):
        raise ValueError("Invoice System invoice has no MongoDB object ID.")
    recipient = recipients.get(row.get("recipient_id"), {})
    fallback = {**row, "recipient_name": row.get("recipient_name") or recipient.get("name") or "Deleted recipient"}
    fallback.setdefault("version_created_at", source_id.generation_time)
    current = archive_snapshot(row, fallback)
    historical_fallback = {key: value for key, value in fallback.items()
                           if key not in {"version", "version_created_at", "version_reason", "versions"}}
    historical_fallback.update(version=1, version_created_at=source_id.generation_time,
                               version_reason="created")
    versions = [archive_snapshot(version, historical_fallback) for version in row.get("versions", [])]
    numbers = [version["version"] for version in versions] + [current["version"]]
    if len(numbers) != len(set(numbers)):
        raise ValueError("Invoice System record has duplicate version numbers.")
    record = {
        "_id": ObjectId(), "number": f"IS-{source_id}",
        "source": SOURCE, "source_key": f"{SOURCE}:{source_id}",
        "source_id": source_id, "tutor_id": tutor_id,
        # The old system has no parent account identifier or verified email.
        # Historical invoices stay visible only to the assigned tutor and admins.
        "status": "unknown", "delivery": {"state": "archived"},
        "legacy_versions": sorted(versions, key=lambda version: version["version"]),
        **current,
    }
    record["pdf"] = Binary(invoice_pdf(record))
    return record


def import_invoice_rows(rows, recipients, target_db, tutor_id, *, dry_run=False):
    """Validate the whole source before writing; repeated runs skip imported IDs."""
    if not rows:
        raise ValueError("No invoices found in the Invoice System database.")
    recipients = {row["_id"]: row for row in recipients}
    records = []
    for row in rows:
        try:
            records.append(archive_invoice(row, recipients, tutor_id))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"Invoice System record {row.get('_id')} could not be imported: {error}") from None
    keys = [record["source_key"] for record in records]
    if len(keys) != len(set(keys)):
        raise ValueError("Invoice System contains duplicate invoice IDs.")
    existing = {row["source_key"] for row in target_db.invoices.find(
        {"source_key": {"$in": keys}}, {"source_key": 1})}
    pending = [record for record in records if record["source_key"] not in existing]
    if dry_run:
        return {"source": len(rows), "ready": len(pending), "imported": 0, "already_present": len(existing)}
    target_db.invoices.create_index("source_key", unique=True, sparse=True)
    imported = 0
    for record in pending:
        try:
            target_db.invoices.insert_one(record)
            imported += 1
        except DuplicateKeyError:
            if not target_db.invoices.find_one({"source_key": record["source_key"]}, {"_id": 1}):
                raise
    return {"source": len(rows), "ready": len(pending), "imported": imported,
            "already_present": len(rows) - imported}


def import_invoices(source_db, target_db, tutor_id, *, dry_run=False):
    return import_invoice_rows(list(source_db.invoices.find()), list(source_db.recipients.find()),
                               target_db, tutor_id, dry_run=dry_run)
