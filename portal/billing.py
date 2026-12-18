from datetime import timedelta
from decimal import Decimal
from email.message import EmailMessage
from email.utils import format_datetime, parseaddr
from io import BytesIO
import re
import secrets
import smtplib
import ssl
from zoneinfo import ZoneInfo

from bson import Binary, ObjectId
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for
from pymongo import ReturnDocument

from .core import (
    FINAL_STATUSES, Problem, atomic, boundary, date_field, db, email_enabled, email_field, int_field, local_datetime, lock_accounts,
    day_label, money, now, object_id, people, preferences, requires, stamp, text_field, zone,
)
from .invoice_pdf import invoice_pdf
from .invoice_archive import SOURCE as ARCHIVE_SOURCE
from .email_notifications import invoice_key, message_preview, save_preview, sync_invoice, supersede_invoice

bp = Blueprint("billing", __name__)
INVOICE_STATUSES = {"unpaid": "Not paid", "paid": "Paid", "overdue": "Overdue"}
INVOICE_LIST_FIELDS = {"pdf": 0, "lines": 0, "supplier": 0, "email_feedback": 0,
                       "edit_history": 0, "legacy_versions": 0}
MAX_DELIVERY_ATTEMPTS = 3


class InvoiceEmailDisabled(Exception):
    pass


def email_configuration_reason():
    missing = [label for key, label in (("SMTP_HOST", "SMTP host"), ("MAIL_FROM", "sender address"))
               if not current_app.config[key]]
    return "Email is not configured: missing " + " and ".join(missing) + "." if missing else None


def delivery_reason(invoice):
    delivery = invoice.get("delivery", {})
    state = delivery.get("state", "queued")
    if state == "sent":
        return ""
    if state == "sending":
        return "The email worker is sending this invoice."
    if state == "draft":
        return delivery.get("reason") or "Review the invoice email feedback, then send it."
    if state == "skipped":
        return delivery.get("reason") or "The recipient disabled invoice emails."
    if state == "failed":
        return delivery.get("reason") or "Automatic delivery stopped after three attempts. An administrator must retry it."
    return email_configuration_reason() or delivery.get("reason") or "Waiting for the email worker to send this invoice."


def email_error_reason(error):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return "The mail server rejected the SMTP credentials. An administrator must check the email configuration."
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        replies = list(error.recipients.values())
        code, reply = replies[0] if replies else ("", "Recipient rejected")
        if isinstance(reply, bytes):
            reply = reply.decode("utf-8", errors="replace")
        return f"The mail server rejected the recipient ({code}): {' '.join(str(reply).split())[:300]}"
    if isinstance(error, smtplib.SMTPResponseException):
        reply = error.smtp_error
        if isinstance(reply, bytes):
            reply = reply.decode("utf-8", errors="replace")
        return f"Mail server error {error.smtp_code}: {' '.join(str(reply).split())[:300]}"
    if isinstance(error, TimeoutError):
        return "The connection to the mail server timed out."
    if isinstance(error, OSError):
        return "Could not connect to the mail server: " + (error.strerror or type(error).__name__)[:300]
    return "Email delivery failed: " + " ".join(str(error).split())[:300]


def valid_abn(value):
    if not re.fullmatch(r"[0-9]{11}", value):
        return False
    digits = list(map(int, value))
    digits[0] -= 1
    weights = (10, 1, 3, 5, 7, 9, 11, 13, 15, 17, 19)
    return sum(digit * weight for digit, weight in zip(digits, weights)) % 89 == 0


@bp.get("/profile")
@requires("tutor")
def profile():
    return render_template("profile.html", profile=g.user.get("billing", {}))


@bp.post("/profile")
@requires("tutor")
def save_profile():
    abn = "".join(request.form.get("abn", "").split())
    if not valid_abn(abn):
        raise Problem("Enter an 11-digit ABN with valid check digits.")
    profile = {
        "name": text_field(request.form, "name", "a billing name", limit=100, required=True),
        "abn": abn,
        "email": email_field(request.form),
        "phone": text_field(request.form, "phone", "the phone number", limit=40),
        "address": text_field(request.form, "address", "the address", limit=300),
        "payment": text_field(request.form, "payment", "payment instructions", limit=600),
        "due_days": int_field(request.form, "due_days", "the number of days until payment is due", 0, 365),
    }
    result = db().users.update_one(
        {"_id": g.user["_id"], "role": "tutor", "active": True}, {"$set": {"billing": profile}},
    )
    if not result.matched_count:
        abort(403)
    flash("Billing profile saved.")
    return redirect(url_for("billing.profile"), code=303)


def uninvoiced(tutor_id):
    return {
        "tutor_id": tutor_id, "status": {"$in": FINAL_STATUSES}, "invoice_id": None,
        "cancellation_fee_pending": {"$ne": True},
    }


def next_number_counter(key, seed, transaction):
    counters = db().counters
    counters.update_one({"_id": key}, {"$max": {"value": seed}}, upsert=True, session=transaction)
    return counters.find_one_and_update({"_id": key}, {"$inc": {"value": 1}},
                                        return_document=ReturnDocument.AFTER, session=transaction)["value"]


def invoice_identifiers(parent, transaction):
    """Use Invoice System's per-recipient prefix and three-digit sequence."""
    database = db()
    prefix = parent.get("invoice_prefix")
    if prefix:
        prefix = int(prefix)
    if not prefix:
        used = [int(row["invoice_prefix"]) for row in database.users.find(
            {"invoice_prefix": {"$exists": True}}, {"invoice_prefix": 1}, session=transaction,
        ) if str(row["invoice_prefix"]).isdecimal()]
        for row in database.invoices.find({}, {"number": 1, "display_number": 1}, session=transaction):
            number = str(row.get("display_number") or row.get("number", ""))
            if re.fullmatch(r"[0-9]{4,}", number):
                used.append(int(number[:-3]))
        prefix = next_number_counter("invoice-prefix", max(used, default=0), transaction)
        database.users.update_one({"_id": parent["_id"]}, {"$set": {"invoice_prefix": prefix}},
                                  session=transaction)
    numbers = [str(row["number"]) for row in database.invoices.find(
        {"parent_id": parent["_id"], "source": "lesson-desk"}, {"number": 1}, session=transaction,
    )]
    suffixes = [int(number[-3:]) for number in numbers
                if number.isdecimal() and len(number) >= 4 and int(number[:-3]) == prefix]
    suffix = max(suffixes, default=0) + 1
    if suffix > 999:
        raise Problem("This parent has reached the 999-invoice limit for their invoice prefix.", 409)
    references = [int(str(row["reference_number"])) for row in database.invoices.find(
        {"reference_number": {"$exists": True}}, {"reference_number": 1}, session=transaction,
    ) if str(row["reference_number"]).isdecimal()]
    reference = next_number_counter("invoice-reference", max(references, default=0), transaction)
    return str(prefix * 1000 + suffix), reference


def generate(tutor_id, parent_id):
    if tutor_id == parent_id:
        raise Problem("Choose a parent account.")

    def create(transaction):
        database = db()
        lock_accounts(transaction, {tutor_id: "tutor", parent_id: "parent"})
        tutor = database.users.find_one({"_id": tutor_id}, {"billing": 1}, session=transaction)
        parent = database.users.find_one({"_id": parent_id}, {"name": 1, "email": 1, "invoice_prefix": 1}, session=transaction)
        supplier = tutor.get("billing")
        if not supplier:
            raise Problem("Save your ABN and contact details in your billing profile first.")

        lessons = list(database.lessons.find(
            {**uninvoiced(tutor_id), "billing_parent_id": parent_id},
            {"student_id": 1, "start_at": 1, "end_at": 1, "rate_cents": 1, "charge": 1, "topic": 1,
             "status": 1, "parent_feedback": 1, "student_feedback": 1, "feedback": 1},
            session=transaction,
        ).sort([("start_at", 1), ("_id", 1)]))
        if not lessons:
            raise Problem("There are no finalized, uninvoiced lessons for this parent.", 409)
        student_ids = {lesson["student_id"] for lesson in lessons}
        names = people(student_ids, transaction=transaction)
        issued_at = now()
        local_day = issued_at.astimezone(zone()).date()
        due_on = local_day + timedelta(days=supplier["due_days"])
        number, reference_number = invoice_identifiers(parent, transaction)
        lines = [{
            "lesson_id": lesson["_id"],
            "student": names[lesson["student_id"]]["name"],
            **({"topic": lesson["topic"]} if lesson.get("topic") else {}),
            "start_at": lesson["start_at"], "end_at": lesson["end_at"],
            "amount_cents": lesson["rate_cents"] if lesson["charge"] else 0,
            "feedback": lesson.get("parent_feedback") or lesson.get("feedback") or (
                "Lesson completed." if lesson["status"] == "completed" else
                "Student did not attend." if lesson["status"] == "did_not_attend" else "Lesson cancelled."
            ),
        } for lesson in lessons]
        total = sum(line["amount_cents"] for line in lines)
        feedback = "\n\n".join(
            f"{names[lesson['student_id']]['name']} · {stamp(lesson['start_at'], 'full')}: "
            + (lesson.get("parent_feedback") or lesson.get("feedback") or
               ("Lesson completed." if lesson["status"] == "completed" else
                "Student did not attend." if lesson["status"] == "did_not_attend" else "Lesson cancelled."))
            for lesson in lessons
        )[:12000]
        invoice = {
            "_id": ObjectId(), "number": number, "reference_number": reference_number,
            "source": "lesson-desk",
            "tutor_id": tutor_id, "parent_id": parent_id,
            "supplier": supplier, "recipient": {"name": parent["name"], "email": parent["email"]},
            "issued_at": issued_at, "due_on": due_on.isoformat(),
            "due_at": boundary(due_on + timedelta(days=1)),
            "timezone": zone().key, "time_format": preferences().get("time_format", "12"),
            "currency": "AUD", "lines": lines, "total_cents": total, "email_feedback": feedback,
            "status": "unpaid" if total else "paid",
            "delivery": {"state": "draft", "attempts": 0,
                         "reason": "Review the invoice email feedback, then send it."},
        }
        invoice["pdf"] = Binary(invoice_pdf(invoice))
        database.invoices.insert_one(invoice, session=transaction)
        sync_invoice(invoice, session=transaction)
        database.lessons.update_many(
            {"_id": {"$in": [lesson["_id"] for lesson in lessons]}},
            {"$set": {"invoice_id": invoice["_id"]}}, session=transaction,
        )
        return invoice["_id"]

    return atomic(create)


def refresh_overdue(scope=None):
    return db().invoices.update_many(
        {**(scope or {}), "status": "unpaid", "due_at": {"$lte": now()}},
        {"$set": {"status": "overdue"}},
    ).modified_count


@bp.get("/invoices")
@requires("admin", "tutor", "parent")
def index():
    role = g.user["role"]
    scope = {} if role == "admin" else {f"{role}_id": g.user["_id"]}
    if role == "parent":
        scope["delivery.state"] = {"$ne": "draft"}
    refresh_overdue(scope)
    invoices = list(db().invoices.find(scope, INVOICE_LIST_FIELDS).sort("issued_at", -1))
    for invoice in invoices:
        if role in {"admin", "tutor"} and invoice.get("source") != ARCHIVE_SOURCE:
            invoice["delivery_reason"] = delivery_reason(invoice)
    groups = []
    recipients = {}
    if role == "tutor":
        groups = list(db().lessons.aggregate([
            {"$match": {**uninvoiced(g.user["_id"]), "billing_parent_id": {"$ne": None}}},
            {"$group": {"_id": "$billing_parent_id", "count": {"$sum": 1}}},
        ]))
        recipients = people(group["_id"] for group in groups)
        groups.sort(key=lambda group: recipients[group["_id"]]["name"].casefold())
    return render_template(
        "invoices.html", invoices=invoices, recipients=recipients, groups=groups, statuses=INVOICE_STATUSES,
        tutor_names=people(invoice["tutor_id"] for invoice in invoices) if role == "admin" else {},
    )


@bp.post("/invoices")
@requires("tutor")
def create():
    invoice_id = generate(g.user["_id"], object_id(request.form.get("parent_id")))
    flash("Invoice created. Review the lesson feedback and send it when ready.")
    return redirect(url_for("billing.edit", invoice_id=invoice_id), code=303)


@bp.get("/invoices/<invoice_id>/pdf")
@requires("admin", "tutor", "parent")
def download(invoice_id):
    access = {} if g.user["role"] == "admin" else {f"{g.user['role']}_id": g.user["_id"]}
    if g.user["role"] == "parent":
        access["delivery.state"] = {"$ne": "draft"}
    invoice = db().invoices.find_one(
        {"_id": object_id(invoice_id), **access},
    )
    if not invoice:
        abort(404)
    requested_version = request.args.get("version")
    if requested_version is not None:
        if invoice.get("source") != ARCHIVE_SOURCE or not requested_version.isdecimal():
            abort(404)
        version = int(requested_version)
        if version == invoice["version"]:
            selected = invoice
        else:
            selected = next((row for row in invoice["legacy_versions"] if row["version"] == version), None)
            if not selected:
                abort(404)
        pdf = invoice["pdf"] if selected is invoice else invoice_pdf({**invoice, **selected})
        name = f"{invoice['display_number']}-v{version}.pdf"
    else:
        pdf = invoice["pdf"]
        name = (invoice.get("display_number") or invoice["number"]) + ".pdf"
    return send_file(
        BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=name,
    )


@bp.get("/invoices/<invoice_id>/archive")
@requires("admin", "tutor")
def archive_detail(invoice_id):
    scope = {} if g.user["role"] == "admin" else {"tutor_id": g.user["_id"]}
    invoice = db().invoices.find_one({"_id": object_id(invoice_id), "source": ARCHIVE_SOURCE, **scope}, {"pdf": 0})
    if not invoice:
        abort(404)
    versions = [*invoice.get("legacy_versions", []), invoice]
    requested_version = request.args.get("version")
    if requested_version is None:
        selected = invoice
    elif requested_version.isdecimal():
        selected = next((row for row in versions if row["version"] == int(requested_version)), None)
        if not selected:
            abort(404)
    else:
        abort(404)
    return render_template("invoice_archive.html", invoice=invoice, selected=selected,
                           versions=sorted(versions, key=lambda row: row["version"], reverse=True))


def editable_invoice(invoice_id):
    query = {"_id": object_id(invoice_id)}
    if g.user["role"] == "tutor":
        query["tutor_id"] = g.user["_id"]
    invoice = db().invoices.find_one(query)
    if not invoice or invoice.get("source") == ARCHIVE_SOURCE:
        abort(404)
    return invoice


def invoice_revision_query(invoice):
    revision = invoice.get("revision", 0)
    return {"revision": revision} if revision else {"$or": [{"revision": 0}, {"revision": {"$exists": False}}]}


def invoice_amount(value, *, adjustment=False):
    pattern = r"-?[0-9]{1,5}(?:\.[0-9]{1,2})?" if adjustment else r"[0-9]{1,5}(?:\.[0-9]{1,2})?"
    if not re.fullmatch(pattern, value.strip()):
        raise Problem("Enter an amount in AUD with up to two decimal places (maximum 99,999.99 per line).")
    return int(Decimal(value.strip()) * 100)


def invoice_feedback_context(invoice, *, with_board_notes=False):
    """The saved invoice times and current lesson evidence shown to the editor and AI."""
    lesson_ids = [line["lesson_id"] for line in invoice.get("lines", []) if line.get("lesson_id")]
    lessons = {row["_id"]: row for row in db().lessons.find({"_id": {"$in": lesson_ids}}, {
        "student_id": 1, "title": 1, "status": 1, "lesson_plan": 1, "parent_feedback": 1,
        "student_feedback": 1, "feedback": 1, "cancellation_reason": 1,
    })} if lesson_ids else {}
    board_notes = {}
    if with_board_notes and lesson_ids:
        for board in db().whiteboards.find({"_id": {"$in": lesson_ids}}, {"elements": 1}):
            notes = [row.get("text", "")[:1000] for row in board.get("elements", {}).values()
                     if row.get("type") in {"text", "note"} and row.get("text")]
            board_notes[board["_id"]] = notes[:20]
    result = []
    for index, line in enumerate(invoice.get("lines", [])):
        if "start_at" not in line or "end_at" not in line:
            continue
        lesson = lessons.get(line.get("lesson_id"), {})
        result.append({
            "line_index": index, "lesson_id": line.get("lesson_id"), "student_id": lesson.get("student_id"),
            "student": line.get("student", ""), "topic": line.get("topic", ""),
            "start_at": line["start_at"], "end_at": line["end_at"],
            "title": lesson.get("title", ""), "status": lesson.get("status", "manual"),
            "lesson_plan": lesson.get("lesson_plan", ""),
            "parent_feedback": lesson.get("parent_feedback", ""),
            "student_feedback": lesson.get("student_feedback", lesson.get("feedback", "")),
            "invoice_feedback": line.get("feedback", ""),
            "cancellation_reason": lesson.get("cancellation_reason", ""),
            "board_notes": board_notes.get(line.get("lesson_id"), []),
        })
    return result


def invoice_homework_context(invoice, lessons):
    """Homework close to the invoiced lessons, scoped to their tutor and family."""
    if not lessons:
        return {"assignments": [], "truncated": False}
    children = list(db().users.find({"parent_id": invoice["parent_id"], "role": "student", "active": True},
                                    {"name": 1}))
    names = {child["_id"]: child["name"] for child in children}
    for row in lessons:
        if row.get("student_id"):
            names.setdefault(row["student_id"], row["student"])
    name_ids = {}
    for child in children:
        name_ids.setdefault(child["name"], []).append(child["_id"])
    student_ids = {row["student_id"] for row in lessons if row.get("student_id")}
    for row in lessons:
        if not row.get("student_id") and len(name_ids.get(row["student"], [])) == 1:
            student_ids.add(name_ids[row["student"]][0])
    if not student_ids:
        return {"assignments": [], "truncated": False}
    first = min(row["start_at"] for row in lessons)
    last = max(row["end_at"] for row in lessons)
    earliest = first - timedelta(days=14)
    latest = last + timedelta(days=7)
    timezone = ZoneInfo(invoice.get("timezone") or current_app.config["APP_TIMEZONE"])
    due_first = earliest.astimezone(timezone).date().isoformat()
    due_last = latest.astimezone(timezone).date().isoformat()
    rows = list(db().homework.find({
        "tutor_id": invoice["tutor_id"], "student_id": {"$in": list(student_ids)},
        "$or": [{"created_at": {"$gte": earliest, "$lte": latest}},
                {"submitted_at": {"$gte": earliest, "$lte": latest}},
                {"marked_at": {"$gte": earliest, "$lte": latest}},
                {"due_on": {"$gte": due_first, "$lte": due_last}}],
    }, {"student_id": 1, "title": 1, "instructions": 1, "due_on": 1, "created_at": 1,
        "submission_notes": 1, "submitted_at": 1, "grade": 1, "marking_feedback": 1,
        "marked_at": 1, "marked_submission_at": 1}).sort([("created_at", -1), ("_id", -1)]).limit(101))
    assignments = [{
        "id": row["_id"], "student": names.get(row["student_id"], "Student"),
        "title": row.get("title", ""), "instructions": row.get("instructions", ""),
        "due_on": row.get("due_on"), "submission_notes": row.get("submission_notes", ""),
        "submitted_at": row["submitted_at"].isoformat() if row.get("submitted_at") else None,
        "grade": row.get("grade", ""), "marking_feedback": row.get("marking_feedback", ""),
        "marked_at": row["marked_at"].isoformat() if row.get("marked_at") else None,
        "marking_is_current": (row.get("marked_submission_at") == row.get("submitted_at")
                               if row.get("marked_submission_at") and row.get("submitted_at") else None),
    } for row in reversed(rows[:100])]
    return {"assignments": assignments, "truncated": len(rows) > 100}


def manual_lesson_choices(invoice):
    """Use the student and topic pairs already billed on linked lesson lines."""
    choices = []
    seen = set()
    for index, line in enumerate(invoice["lines"]):
        if not line.get("lesson_id"):
            continue
        pair = (line["student"], line.get("topic", ""))
        if pair not in seen:
            seen.add(pair)
            choices.append({"index": index, "student": pair[0], "topic": pair[1],
                            "amount_cents": line["amount_cents"]})
    return choices


def manual_lesson_reference(line, choices):
    pair = (line.get("student"), line.get("topic", ""))
    return next((choice["index"] for choice in choices
                 if (choice["student"], choice["topic"]) == pair), choices[0]["index"])


def queue_invoice_delivery(invoice, timestamp):
    delivery = dict(invoice.get("delivery", {}))
    for key in ("lease", "lease_until", "sent_at", "last_error", "last_error_at"):
        delivery.pop(key, None)
    delivery.update(
        state="queued", attempts=0, next_at=timestamp,
        reason="Invoice queued for delivery." if not invoice.get("delivery", {}).get("total_attempts") else
               "A revised invoice was queued for delivery.",
        requested_by=g.user["_id"], requested_at=timestamp, message_id=secrets.token_hex(16),
    )
    return delivery


@bp.get("/invoices/<invoice_id>/edit")
@requires("admin", "tutor")
def edit(invoice_id):
    invoice = editable_invoice(invoice_id)
    feedback_context = invoice_feedback_context(invoice, with_board_notes=True)
    manual_choices = manual_lesson_choices(invoice)
    manual_references = {
        index: manual_lesson_reference(line, manual_choices)
        for index, line in enumerate(invoice["lines"]) if line.get("manual_lesson")
    } if manual_choices else {}
    valid_pairs = {(choice["student"], choice["topic"]) for choice in manual_choices}
    manual_mismatches = {
        index for index, line in enumerate(invoice["lines"])
        if line.get("manual_lesson") and (line.get("student"), line.get("topic", "")) not in valid_pairs
    }
    return render_template("invoice_edit.html", invoice=invoice, statuses=INVOICE_STATUSES,
                           feedback_context=feedback_context,
                           homework_context=invoice_homework_context(invoice, feedback_context),
                           manual_choices=manual_choices, manual_references=manual_references,
                           manual_mismatches=manual_mismatches,
                           ai_available=bool(current_app.config.get("OPENROUTER_API_KEY")))


@bp.post("/invoices/<invoice_id>/edit")
@requires("admin", "tutor")
def save_edit(invoice_id):
    invoice = editable_invoice(invoice_id)
    revision = int_field(request.form, "revision", "the invoice revision", 0, 2_000_000_000)
    if revision != invoice.get("revision", 0):
        raise Problem("This invoice changed while you were editing it. Reload it and try again.", 409)
    if invoice.get("delivery", {}).get("state") == "sending":
        raise Problem("This invoice is being emailed. Wait for delivery to finish before editing it.", 409)
    action = request.form.get("action", "save")
    if action not in {"save", "send"}:
        raise Problem("Choose whether to save or resend the invoice.")
    if action == "send" and invoice.get("delivery", {}).get("state") == "failed" and g.user["role"] != "admin":
        raise Problem("An administrator must resume this stopped email delivery.", 403)
    due_on = date_field(request.form.get("due_on"))
    recipient = {
        "name": text_field(request.form, "recipient_name", "the recipient name", limit=100, required=True),
        "email": email_field(request.form, "recipient_email"),
    }
    supplier = dict(invoice["supplier"])
    abn = "".join(request.form.get("supplier_abn", "").split())
    if not valid_abn(abn):
        raise Problem("Enter an 11-digit ABN with valid check digits.")
    supplier.update({
        "name": text_field(request.form, "supplier_name", "a billing name", limit=100, required=True),
        "abn": abn, "email": email_field(request.form, "supplier_email"),
        "phone": text_field(request.form, "supplier_phone", "the phone number", limit=40),
        "address": text_field(request.form, "supplier_address", "the address", limit=300),
        "payment": text_field(request.form, "payment", "payment instructions", limit=600),
    })
    note = text_field(request.form, "note", "the invoice note", limit=1000)
    email_feedback = text_field(request.form, "email_feedback", "the invoice email feedback", limit=12000)
    if action == "send" and not email_feedback:
        raise Problem("Write invoice email feedback before sending it.")
    lines = []
    linked_identities = {}
    manual_identities = []
    for index, original in enumerate(invoice["lines"]):
        prefix = f"line_{index}_"
        if not original.get("lesson_id") and request.form.get(prefix + "remove") == "yes":
            continue
        line = dict(original)
        timed = bool(original.get("lesson_id") or original.get("manual_lesson"))
        line["amount_cents"] = invoice_amount(request.form.get(prefix + "amount", ""), adjustment=not timed)
        if timed:
            if original.get("lesson_id"):
                line["student"] = text_field(request.form, prefix + "student", "the student name", limit=100, required=True)
                line["topic"] = text_field(request.form, prefix + "topic", "the topic", limit=100)
                linked_identities[index] = (line["student"], line["topic"])
            else:
                manual_identities.append((line, request.form.get(prefix + "reference", ""),
                                          original.get("student", ""), original.get("topic", "")))
            line["start_at"] = local_datetime(request.form.get(prefix + "start", ""))
            line["end_at"] = local_datetime(request.form.get(prefix + "end", ""))
            if line["end_at"] <= line["start_at"]:
                raise Problem("Each invoice line must end after its start time.")
        else:
            line["description"] = text_field(request.form, prefix + "description", "an adjustment description", limit=300, required=True)
        lines.append(line)
    def linked_identity(reference, student="", topic=""):
        if reference:
            index = int_field({"index": reference}, "index", "the invoice lesson", 0, len(invoice["lines"]) - 1)
            if index not in linked_identities:
                raise Problem("Choose a lesson already on this invoice for its student and topic.")
            return linked_identities[index]
        match = next((pair for pair in linked_identities.values() if pair == (student, topic)), None)
        if match:
            return match
        if len(set(linked_identities.values())) == 1:
            return next(iter(linked_identities.values()))
        raise Problem("Choose a student and topic from the lessons already on this invoice.")

    for line, reference, student, topic in manual_identities:
        line["student"], line["topic"] = linked_identity(reference, student, topic)
    adjustment = text_field(request.form, "adjustment_description", "an adjustment description", limit=300)
    adjustment_amount = request.form.get("adjustment_amount", "").strip()
    if adjustment or adjustment_amount:
        if not adjustment or not adjustment_amount:
            raise Problem("Enter both an adjustment description and amount, or leave both empty.")
        if len(lines) >= 500:
            raise Problem("An invoice can contain up to 500 lines.")
        lines.append({"description": adjustment, "amount_cents": invoice_amount(adjustment_amount, adjustment=True)})
    if "manual_count" in request.form:
        count = int_field(request.form, "manual_count", "the number of new lesson times", 0, 500)
        manual_prefixes = [f"manual_{index}_" for index in range(count)]
    else:
        # Accept the previous form format for tabs opened before this update.
        manual_prefixes = ["manual_"]
    for prefix in manual_prefixes:
        if request.form.get(prefix + "add") != "yes":
            continue
        if len(lines) >= 500:
            raise Problem("An invoice can contain up to 500 lines.")
        manual = {key: request.form.get(prefix + key, "").strip() for key in
                  ("student", "topic", "start", "end", "amount")}
        start = local_datetime(manual["start"])
        end = local_datetime(manual["end"])
        if end <= start:
            raise Problem("Each invoice line must end after its start time.")
        student, topic = linked_identity(request.form.get(prefix + "reference", ""),
                                         manual["student"], manual["topic"])
        lines.append({"manual_lesson": True,
                      "student": student, "topic": topic,
                      "start_at": start, "end_at": end,
                      "amount_cents": invoice_amount(manual["amount"])})
    total = sum(line["amount_cents"] for line in lines)
    if total < 0:
        raise Problem("The invoice total cannot be negative.")
    status = request.form.get("status")
    if status not in INVOICE_STATUSES:
        raise Problem("Choose an invoice status.")
    due_at = boundary(due_on + timedelta(days=1))
    timestamp = now()
    if not total:
        status = "paid"
    elif status != "paid":
        status = "overdue" if due_at <= timestamp else "unpaid"
    changes = {
        "recipient": recipient, "supplier": supplier, "due_on": due_on.isoformat(), "due_at": due_at,
        "lines": lines, "total_cents": total, "status": status, "note": note,
        "email_feedback": email_feedback,
        "revision": revision + 1, "edited_at": timestamp, "edited_by": g.user["_id"],
        "paid_at": (invoice.get("paid_at") or timestamp) if status == "paid" else None,
    }
    updated = {**invoice, **changes}
    changes["pdf"] = Binary(invoice_pdf(updated))
    delivery = dict(invoice.get("delivery", {}))
    if action == "send":
        delivery = queue_invoice_delivery(updated, timestamp)
    elif delivery.get("state") != "failed":
        delivery.update(state="draft", reason="Invoice updated. Choose Resend PDF when it is ready to email.")
        for key in ("lease", "lease_until", "next_at"):
            delivery.pop(key, None)
    changes["delivery"] = delivery
    history = {key: invoice[key] for key in (
        "recipient", "supplier", "due_on", "lines", "total_cents", "status", "note", "email_feedback",
    ) if key in invoice}
    history.update(revision=revision, replaced_at=timestamp, replaced_by=g.user["_id"])
    def persist(transaction):
        result = db().invoices.update_one(
            {"_id": invoice["_id"], "delivery.state": {"$ne": "sending"}, **invoice_revision_query(invoice)},
            {"$set": changes, "$push": {"edit_history": history}}, session=transaction,
        )
        if not result.matched_count:
            raise Problem("This invoice changed or began sending while you were editing it. Reload it and try again.", 409)
        supersede_invoice(invoice, session=transaction)
        if action == "send":
            sync_invoice({**invoice, **changes}, session=transaction)

    atomic(persist)
    flash("Invoice updated and queued for email delivery." if action == "send" else
          "Invoice updated. Send the revised PDF from invoice history when ready.")
    return redirect(url_for("billing.index"), code=303)


@bp.post("/invoices/<invoice_id>/resend")
@requires("admin", "tutor")
def resend(invoice_id):
    invoice = editable_invoice(invoice_id)
    if not invoice.get("email_feedback"):
        raise Problem("Write invoice email feedback before sending it.")
    state = invoice.get("delivery", {}).get("state", "queued")
    if state in {"queued", "sending"}:
        raise Problem("This invoice is already queued or being emailed. Wait for delivery to finish.", 409)
    if state == "failed" and g.user["role"] != "admin":
        raise Problem("An administrator must resume this stopped email delivery.", 403)
    timestamp = now()
    new_delivery = queue_invoice_delivery(invoice, timestamp)

    def persist(transaction):
        result = db().invoices.update_one(
            {"_id": invoice["_id"], "delivery.state": state, **invoice_revision_query(invoice)},
            {"$set": {"delivery": new_delivery}, "$inc": {"revision": 1}}, session=transaction,
        )
        if not result.matched_count:
            raise Problem("This invoice changed. Reload it and try again.", 409)
        supersede_invoice(invoice, session=transaction)
        sync_invoice({**invoice, "delivery": new_delivery}, session=transaction)

    atomic(persist)
    flash("Invoice queued for email delivery.")
    return redirect(url_for("billing.index"), code=303)


@bp.post("/invoices/<invoice_id>/status")
@requires("tutor")
def set_status(invoice_id):
    status = request.form.get("status")
    if status not in INVOICE_STATUSES:
        raise Problem("Choose an invoice status.")
    query = {"_id": object_id(invoice_id), "tutor_id": g.user["_id"], "source": {"$ne": ARCHIVE_SOURCE}}
    invoice = db().invoices.find_one(query, {"due_at": 1, "total_cents": 1, "revision": 1})
    if not invoice:
        abort(404)
    if not invoice["total_cents"]:
        status = "paid"
    elif status == "unpaid" and invoice["due_at"] <= now():
        status = "overdue"
    result = db().invoices.update_one(
        {**query, **invoice_revision_query(invoice)},
        {"$set": {"status": status, "paid_at": now() if status == "paid" else None}, "$inc": {"revision": 1}},
    )
    if not result.matched_count:
        raise Problem("This invoice changed. Reload it and try again.", 409)
    flash("Invoice status saved.")
    return redirect(url_for("billing.index"), code=303)


@bp.post("/invoices/<invoice_id>/retry")
@requires("admin")
def retry_delivery(invoice_id):
    result = db().invoices.update_one(
        {"_id": object_id(invoice_id), "delivery.state": "failed"},
        {"$set": {"delivery.state": "queued", "delivery.attempts": 0, "delivery.next_at": now(),
                  "delivery.reason": "An administrator requested another delivery attempt.",
                  "delivery.retried_by": g.user["_id"], "delivery.retried_at": now()},
         "$unset": {"delivery.lease": "", "delivery.lease_until": ""}, "$inc": {"revision": 1}},
    )
    if not result.matched_count:
        if not db().invoices.find_one({"_id": object_id(invoice_id)}, {"_id": 1}):
            abort(404)
        raise Problem("Only email deliveries that have stopped can be retried.", 409)
    sync_invoice(db().invoices.find_one({"_id": object_id(invoice_id)}, {"number": 1, "delivery": 1, "recipient": 1, "issued_at": 1}))
    flash("Email delivery resumed. It will stop again after three unsuccessful attempts.")
    return redirect(url_for("billing.index"), code=303)


def invoice_message(invoice):
    config = current_app.config
    sender = config["MAIL_FROM"].strip()
    website_url = config["APP_BASE_URL"] + "/invoices"
    download_url = f"{website_url}/{invoice['_id']}/pdf"
    message = EmailMessage()
    message["From"] = sender
    message["To"] = invoice["recipient"]["email"]
    message["Reply-To"] = sender
    message["Date"] = format_datetime(invoice.get("delivery", {}).get("requested_at") or invoice["issued_at"])
    delivery_id = invoice.get("delivery", {}).get("message_id", "original")
    message["Message-ID"] = f"<invoice-{invoice['_id']}-{delivery_id}@{config['AUTH0_DOMAIN']}>"
    message["Subject"] = f"Lesson invoice {invoice['number']}"
    lesson_lines = [line for line in invoice.get("lines", []) if line.get("start_at") and line.get("end_at")]
    invoice_zone = invoice.get("timezone") or config.get("APP_TIMEZONE", "Asia/Shanghai")
    time_user = {"preferences": {"timezone": invoice_zone, "time_format": invoice.get("time_format", "12")}}
    def time_label(value, style):
        return stamp(value, style, user=time_user)
    times = "".join(
        f"- {line.get('student', 'Lesson')}" + (f" · {line['topic']}" if line.get("topic") else "")
        + f": {time_label(line['start_at'], 'full')} to "
        f"{time_label(line['end_at'], 'time')} ({money(line['amount_cents'])})\n"
        for line in lesson_lines
    )
    feedback = invoice.get("email_feedback", "")
    message.set_content(
        f"Hello {invoice['recipient']['name']},\n\n"
        f"Your lesson invoice {invoice['number']} is ready.\n\n"
        + (f"Reference: {int(invoice['reference_number']):04d}\n" if invoice.get("reference_number") else "")
        + f"Total: {money(invoice['total_cents'])} {invoice['currency']}\n"
        f"Payment due: {day_label(invoice['due_on'])}\n\n"
        + (f"Lesson times ({invoice_zone}):\n{times}\n" if times else "")
        + (f"Lesson feedback:\n{feedback}\n\n" if feedback else "")
        + f"Download invoice PDF: {download_url}\n"
        "Sign in with your parent account to download your invoice.\n\n"
        f"For more information, please visit the website: {website_url}\n"
        "If you have any questions, please feel free to reach out by replying to this email.\n\n"
        f"{invoice['supplier']['name']}\n"
    )
    message.add_alternative(render_template(
        "email/invoice.html", invoice=invoice, lesson_lines=lesson_lines,
        time_zone=invoice_zone, format_lesson_time=time_label,
        website_url=website_url, download_url=download_url,
    ), subtype="html")
    return message


def send_invoice(invoice):
    config = current_app.config
    sender = config["MAIL_FROM"].strip()
    sender_address = parseaddr(sender)[1]
    message = invoice_message(invoice)

    context = ssl.create_default_context()
    host, port = config["SMTP_HOST"], config["SMTP_PORT"]
    connection = (
        smtplib.SMTP_SSL(host, port, context=context, timeout=20)
        if config["SMTP_SECURITY"] == "ssl" else smtplib.SMTP(host, port, timeout=20)
    )
    try:
        if config["SMTP_SECURITY"] == "starttls":
            connection.starttls(context=context)
        if config["SMTP_USERNAME"]:
            connection.login(config["SMTP_USERNAME"], config["SMTP_PASSWORD"])
        if invoice.get("parent_id"):
            parent = db().users.find_one({"_id": invoice["parent_id"], "active": True})
            if parent and not email_enabled(parent, "invoices"):
                raise InvoiceEmailDisabled()
        connection.send_message(message, from_addr=sender_address,
                                to_addrs=[invoice["recipient"]["email"]])
    finally:
        # DATA acceptance determines delivery. A failed QUIT must not cause a resend.
        connection.close()
    return message


def deliver_next():
    timestamp = now()
    lease = secrets.token_hex(16)
    invoices = db().invoices
    invoices.update_many({
        "delivery.attempts": {"$gte": MAX_DELIVERY_ATTEMPTS},
        "$or": [{"delivery.state": "queued"},
                {"delivery.state": "sending", "delivery.lease_until": {"$lte": timestamp}}],
    }, [{"$set": {"delivery.state": "failed", "delivery.reason": {"$ifNull": [
        "$delivery.last_error", "Email delivery could not be confirmed after three attempts.",
    ]}}}])
    configuration_reason = email_configuration_reason()
    if configuration_reason:
        invoices.update_many({"delivery.state": "queued"}, {"$set": {"delivery.reason": configuration_reason}})
        return False
    invoice = invoices.find_one_and_update(
        {"delivery.attempts": {"$lt": MAX_DELIVERY_ATTEMPTS}, "$or": [
            {"delivery.state": "queued", "delivery.next_at": {"$lte": timestamp}},
            {"delivery.state": "sending", "delivery.lease_until": {"$lte": timestamp}},
        ]},
        {"$set": {"delivery.state": "sending", "delivery.lease": lease,
                  "delivery.lease_until": timestamp + timedelta(minutes=5)},
         "$inc": {"delivery.attempts": 1, "delivery.total_attempts": 1}},
        sort=[("delivery.next_at", 1)],
        projection={"number": 1, "delivery": 1, "recipient": 1, "supplier": 1, "parent_id": 1, "issued_at": 1,
                    "total_cents": 1, "currency": 1, "due_on": 1, "lines": 1, "email_feedback": 1},
        return_document=ReturnDocument.AFTER,
    )
    if not invoice:
        return False

    unset = {"delivery.lease": "", "delivery.lease_until": ""}
    parent = db().users.find_one({"_id": invoice.get("parent_id"), "active": True})
    if parent and not email_enabled(parent, "invoices"):
        update = {"delivery.state": "skipped", "delivery.reason": "The recipient disabled invoice emails in account settings."}
        unset["delivery.next_at"] = ""
    else:
        try:
            message = send_invoice(invoice)
        except InvoiceEmailDisabled:
            update = {"delivery.state": "skipped", "delivery.reason": "The recipient disabled invoice emails in account settings."}
            unset["delivery.next_at"] = ""
        except (OSError, smtplib.SMTPException, ValueError) as error:
            attempts = invoice["delivery"]["attempts"]
            delay = min(3600, 30 * (2 ** min(8, attempts - 1)))
            stopped = attempts >= MAX_DELIVERY_ATTEMPTS
            reason = email_error_reason(error)
            update = {"delivery.state": "failed" if stopped else "queued", "delivery.reason": reason,
                      "delivery.last_error": reason, "delivery.last_error_at": now()}
            if stopped:
                unset["delivery.next_at"] = ""
            else:
                update["delivery.next_at"] = now() + timedelta(seconds=delay)
            current_app.logger.warning("Invoice %s delivery %s (%s).", invoice["number"],
                                       "stopped" if stopped else "will retry", type(error).__name__)
        else:
            update = {"delivery.state": "sent", "delivery.sent_at": now()}
            unset.update({"delivery.reason": "", "delivery.next_at": ""})
    result = invoices.update_one(
        {"_id": invoice["_id"], "delivery.lease": lease},
        {"$set": update, "$unset": unset},
    )
    if result.matched_count:
        sync_invoice(invoices.find_one({"_id": invoice["_id"]}, {"number": 1, "delivery": 1, "recipient": 1, "issued_at": 1}))
        if update["delivery.state"] == "sent":
            save_preview(invoice_key(invoice), message_preview(message) if message else message_preview(invoice_message(invoice)))
    return True
