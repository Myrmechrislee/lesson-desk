"""Email delivery history, homework mail, and the administrator's mail view.

The older invoice, onboarding, and reminder queues remain the delivery source of
truth. Their safe metadata is copied here so every delivery has one history row.
Credential setup links and invoice PDFs are never copied into this collection.
"""

from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime, parseaddr
import hashlib
import secrets
import smtplib
import ssl

from flask import Blueprint, Response, abort, current_app, render_template, request
from pymongo import ReturnDocument

from .core import Problem, db, email_enabled, email_field, now, requires, stamp

bp = Blueprint("email_notifications", __name__)
MAX_ATTEMPTS = 3
PAGE_SIZE = 50


class StaleHomeworkDelivery(Exception):
    pass


def message_preview(message):
    """Keep rendered bodies so later edits do not rewrite sent email history."""
    plain = message.get_body(preferencelist=("plain",))
    html = message.get_body(preferencelist=("html",))
    return {"text": plain.get_content() if plain else "",
            "html": html.get_content() if html else ""}


def save_preview(notification_id, preview):
    if preview:
        db().email_notifications.update_one({"_id": notification_id}, {"$set": {"preview": preview}})


def usable_email(user):
    if not user or not user.get("active"):
        return None
    try:
        return email_field(user)
    except Problem:
        return None


def record(notification_id, kind, *, recipient, subject, state, created_at,
           source_id=None, resource_id=None, attempts=0, next_at=None,
           sent_at=None, reason=None, session=None):
    """Upsert metadata without replacing the original creation time."""
    fields = {
        "kind": kind, "subject": subject,
        "state": state, "attempts": attempts, "updated_at": now(),
    }
    # Keep the address captured before account deletion if an old queue did not
    # store its own recipient snapshot.
    if recipient:
        fields["recipient"] = recipient
    for name, value in (("next_at", next_at), ("sent_at", sent_at), ("reason", reason)):
        fields[name] = value
    if source_id is not None:
        fields["source_id"] = source_id
    if resource_id is not None:
        fields["resource_id"] = resource_id
    db().email_notifications.update_one(
        {"_id": notification_id},
        {"$setOnInsert": {"created_at": created_at, **({} if recipient else {"recipient": ""})}, "$set": fields},
        upsert=True, session=session,
    )


def invoice_key(invoice):
    return f"invoice:{invoice['_id']}:{invoice.get('delivery', {}).get('message_id', 'original')}"


def sync_invoice(invoice, *, session=None):
    delivery = invoice.get("delivery", {})
    if invoice.get("source") == "invoice-system" or delivery.get("state") in {"draft", "archived"}:
        return
    record(
        invoice_key(invoice), "invoice", recipient=invoice["recipient"]["email"],
        subject=f"Lesson invoice {invoice['number']}", state=delivery.get("state", "queued"),
        created_at=delivery.get("requested_at") or invoice["issued_at"],
        source_id=invoice["_id"], resource_id=invoice["_id"],
        attempts=delivery.get("attempts", 0), next_at=delivery.get("next_at"),
        sent_at=delivery.get("sent_at"), reason=delivery.get("reason"), session=session,
    )


def supersede_invoice(invoice, *, session=None):
    """Keep the old delivery; remove it from pending if an edit replaces it."""
    sync_invoice(invoice, session=session)
    if invoice.get("delivery", {}).get("state") in {"queued", "sending"}:
        db().email_notifications.update_one({"_id": invoice_key(invoice)}, {"$set": {
            "state": "skipped", "reason": "A newer invoice version replaced this email.",
            "next_at": None, "updated_at": now(),
        }}, session=session)


def sync_reminder(job, *, session=None):
    user = db().users.find_one({"_id": job["user_id"]}, {"email": 1, "active": 1}, session=session)
    subject = job.get("subject") or (
        "Lesson reminder: " + stamp(job["start_at"]) if job["kind"] == "lesson"
        else "Your lessons for the coming week"
    )
    record(
        f"reminder:{job['_id']}", "lesson reminder" if job["kind"] == "lesson" else "weekly lessons",
        recipient=job.get("sent_to") or job.get("recipient") or usable_email(user) or "",
        subject=subject, state=job["state"], created_at=job["created_at"],
        source_id=job["_id"], resource_id=job.get("lesson_id"),
        attempts=job.get("attempts", 0), next_at=job.get("next_at"),
        sent_at=job.get("sent_at"), reason=job.get("reason"), session=session,
    )


def sync_onboarding(job, *, session=None):
    parent = db().users.find_one({"_id": job["parent_id"]}, {"email": 1, "active": 1}, session=session)
    record(
        f"onboarding:{job['_id']}", "onboarding",
        recipient=job.get("sent_to") or job.get("recipient") or usable_email(parent) or "",
        subject=job.get("subject") or ("Your child's Lesson Desk access" if job.get("student_id") else "Welcome to Lesson Desk"),
        state=job["state"], created_at=job["created_at"], source_id=job["_id"],
        attempts=job.get("attempts", 0), next_at=job.get("next_at"),
        sent_at=job.get("sent_at"), reason=job.get("reason"), session=session,
    )


def reconcile_existing():
    """Backfill old queues and repair a history update interrupted after sending."""
    for invoice in db().invoices.find({}, {"pdf": 0, "lines": 0, "supplier": 0, "edit_history": 0}):
        sync_invoice(invoice)
    for job in db().lesson_reminder_deliveries.find():
        sync_reminder(job)
    for job in db().onboarding_deliveries.find():
        sync_onboarding(job)


def queue_homework(assignment, recipient, kind, *, session, submitted_at=None):
    preference = "homework_assigned" if kind == "homework assigned" else "homework_submitted"
    if not email_enabled(recipient, preference):
        return
    address = usable_email(recipient)
    if not address:
        return
    title = " ".join(assignment["title"].split())
    subject = f"Homework assigned: {title}" if kind == "homework assigned" else f"Homework submitted: {title}"
    timestamp = now()
    db().email_notifications.insert_one({
        "kind": kind, "recipient": address, "recipient_id": recipient["_id"],
        "subject": subject, "state": "queued", "attempts": 0,
        "next_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
        "resource_id": assignment["_id"], "submitted_at": submitted_at,
    }, session=session)


def homework_contents(job):
    assignment = db().homework.find_one({"_id": job["resource_id"]})
    recipient = db().users.find_one({"_id": job["recipient_id"]})
    address = usable_email(recipient)
    if not assignment or not address:
        return None
    preference = "homework_assigned" if job["kind"] == "homework assigned" else "homework_submitted"
    if not email_enabled(recipient, preference):
        return None
    student = db().users.find_one({"_id": assignment["student_id"], "active": True}, {"name": 1, "parent_id": 1})
    if not student:
        return None
    if job["kind"] == "homework assigned":
        if job["recipient_id"] not in {assignment["student_id"], student.get("parent_id")}:
            return None
        detail = f"{assignment['title']} has been assigned to {student['name']}."
        if assignment.get("due_on"):
            detail += f"\nDue: {assignment['due_on']}"
    else:
        if job["recipient_id"] != assignment["tutor_id"] or assignment.get("submitted_at") != job.get("submitted_at"):
            return None
        detail = f"{student['name']} has submitted {assignment['title']} for marking."
    body = (f"Hello {recipient['name']},\n\n{detail}\n\n"
            f"View homework: {current_app.config['APP_BASE_URL']}/homework/{assignment['_id']}\n")
    return address, job["subject"], body


def homework_skip_reason(job):
    recipient = db().users.find_one({"_id": job["recipient_id"]})
    preference = "homework_assigned" if job["kind"] == "homework assigned" else "homework_submitted"
    if recipient and not email_enabled(recipient, preference):
        return "The recipient disabled this email in account settings."
    return "Homework or recipient access changed before delivery."


def send_homework(job, contents):
    address, subject, body = contents
    config = current_app.config
    sender = config["MAIL_FROM"].strip()
    message = EmailMessage()
    message["From"], message["To"], message["Reply-To"] = sender, address, sender
    message["Subject"] = subject
    message["Date"] = format_datetime(now())
    delivery_id = hashlib.sha256(str(job["_id"]).encode()).hexdigest()
    message["Message-ID"] = f"<homework-{delivery_id}@{config['AUTH0_DOMAIN']}>"
    message.set_content(body)
    context = ssl.create_default_context()
    connection = (smtplib.SMTP_SSL(config["SMTP_HOST"], config["SMTP_PORT"], context=context, timeout=20)
                  if config["SMTP_SECURITY"] == "ssl" else smtplib.SMTP(config["SMTP_HOST"], config["SMTP_PORT"], timeout=20))
    try:
        if config["SMTP_SECURITY"] == "starttls":
            connection.starttls(context=context)
        if config["SMTP_USERNAME"]:
            connection.login(config["SMTP_USERNAME"], config["SMTP_PASSWORD"])
        # Recheck access after the SMTP handshake, just before handing the
        # message to the relay. A parent link can change while connecting.
        if job.get("recipient_id"):
            current = homework_contents(job)
            if not current or current[0] != address:
                raise StaleHomeworkDelivery()
        connection.send_message(message, from_addr=parseaddr(sender)[1], to_addrs=[address])
    finally:
        connection.close()
    return message


def deliver_next_homework():
    from .billing import email_configuration_reason, email_error_reason

    timestamp, lease = now(), secrets.token_hex(16)
    queue = db().email_notifications
    scope = {"kind": {"$in": ["homework assigned", "homework submitted"]}}
    queue.update_many({**scope, "attempts": {"$gte": MAX_ATTEMPTS}, "$or": [
        {"state": "queued"}, {"state": "sending", "lease_until": {"$lte": timestamp}},
    ]}, {"$set": {"state": "failed", "reason": "Automatic homework email delivery stopped after three attempts.",
                  "updated_at": timestamp}, "$unset": {"lease": "", "lease_until": "", "next_at": ""}})
    reason = email_configuration_reason()
    if reason:
        queue.update_many({**scope, "state": "queued"}, {"$set": {"reason": reason, "updated_at": timestamp}})
        return False
    job = queue.find_one_and_update({**scope, "attempts": {"$lt": MAX_ATTEMPTS}, "$or": [
        {"state": "queued", "next_at": {"$lte": timestamp}},
        {"state": "sending", "lease_until": {"$lte": timestamp}},
    ]}, {"$set": {"state": "sending", "lease": lease, "lease_until": timestamp + timedelta(minutes=5),
                  "updated_at": timestamp}, "$inc": {"attempts": 1}},
        sort=[("next_at", 1)], return_document=ReturnDocument.AFTER)
    if not job:
        return False
    unset = {"lease": "", "lease_until": ""}
    contents = homework_contents(job)
    if not contents:
        update = {"state": "skipped", "reason": homework_skip_reason(job), "next_at": None}
    else:
        try:
            message = send_homework(job, contents)
        except StaleHomeworkDelivery:
            update = {"state": "skipped", "reason": homework_skip_reason(job), "next_at": None}
        except (OSError, smtplib.SMTPException, ValueError) as error:
            stopped = job["attempts"] >= MAX_ATTEMPTS
            update = {"state": "failed" if stopped else "queued", "reason": email_error_reason(error),
                      "last_error_at": now(), "next_at": None if stopped else now() + timedelta(seconds=30 * 2 ** (job["attempts"] - 1))}
            current_app.logger.warning("Homework email delivery %s (%s).", "stopped" if stopped else "will retry", type(error).__name__)
        else:
            update = {"state": "sent", "recipient": contents[0], "sent_at": now(), "reason": None, "next_at": None}
            update["preview"] = message_preview(message) if message else {"text": contents[2], "html": ""}
    queue.update_one({"_id": job["_id"], "lease": lease}, {"$set": {**update, "updated_at": now()}, "$unset": unset})
    return True


@bp.get("/admin/email-notifications")
@requires("admin")
def index():
    selected = request.args.get("state", "all")
    if selected not in {"all", "pending", "sent", "failed", "skipped"}:
        selected = "all"
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    query = {} if selected == "all" else {"state": {"$in": ["queued", "sending"]}} if selected == "pending" else {"state": selected}
    collection = db().email_notifications
    total = collection.count_documents(query)
    page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    rows = list(collection.find(query).sort([("created_at", -1), ("_id", -1)]).skip((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))
    return render_template("email_notifications.html", notifications=rows, selected=selected,
                           page=page, page_size=PAGE_SIZE, total=total)


def preview_for(notice):
    if notice.get("preview"):
        return notice["preview"]
    # Older sent messages have no saved body. Rebuilding one from changed
    # accounts, lessons or invoices would misrepresent what was delivered.
    if notice["state"] == "sent":
        return None
    if notice["kind"] == "invoice":
        from .billing import invoice_message
        invoice = db().invoices.find_one({"_id": notice.get("source_id")}, {"pdf": 0})
        if invoice and invoice_key(invoice) == notice["_id"]:
            return message_preview(invoice_message(invoice))
    elif notice["kind"] in {"homework assigned", "homework submitted"}:
        contents = homework_contents(notice)
        if contents:
            return {"text": contents[2], "html": ""}
    elif notice["kind"] in {"lesson reminder", "weekly lessons"}:
        from .lesson_reminders import current_message
        job = db().lesson_reminder_deliveries.find_one({"_id": notice.get("source_id")})
        contents = current_message(job, now()) if job else None
        if contents:
            return {"text": contents[2], "html": ""}
    elif notice["kind"] == "onboarding":
        from .onboarding import pending_preview
        job = db().onboarding_deliveries.find_one({"_id": notice.get("source_id")})
        if job:
            return pending_preview(job)
    return None


def notification_id_value(value):
    if value.startswith(("invoice:", "reminder:", "onboarding:")):
        return value
    from .core import object_id
    try:
        return object_id(value)
    except Problem:
        abort(404)


@bp.get("/admin/email-notifications/<notification_id>")
@requires("admin")
def detail(notification_id):
    notice = db().email_notifications.find_one({"_id": notification_id_value(notification_id)})
    if not notice:
        abort(404)
    return render_template("email_notification_detail.html", notice=notice,
                           preview=preview_for(notice))


@bp.get("/admin/email-notifications/<notification_id>/html")
@requires("admin")
def preview_html(notification_id):
    notice = db().email_notifications.find_one({"_id": notification_id_value(notification_id)})
    if not notice:
        abort(404)
    preview = preview_for(notice)
    if not preview or not preview.get("html"):
        abort(404)
    return Response(preview["html"], mimetype="text/html", headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    })
