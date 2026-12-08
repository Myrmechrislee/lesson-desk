"""Per-account Lesson Desk MCP server. Run with ``python -m portal.mcp_server``."""
from contextlib import contextmanager
from datetime import timedelta
from functools import wraps
import hashlib
import os

from bson import ObjectId
from flask import abort, g
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from werkzeug.exceptions import HTTPException

from . import create_app
from . import ai, billing, lessons, planning, settings
from .core import Problem, boundary, date_field, db, email_enabled, now, object_id, stamp, today, zone
from .scheduling import availability_owner


def serial(value):
    """Return JSON-safe, bounded records without invoice PDFs or uploaded data."""
    if isinstance(value, ObjectId):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: serial(item) for key, item in value.items() if key not in {
            "pdf", "edit_history", "legacy_versions", "data", "auth0_sub", "billing",
        }}
    if isinstance(value, (list, tuple)):
        return [serial(item) for item in value]
    return value


def create_server(app=None, token=None):
    app = app or create_app()
    token = token or os.getenv("LESSON_DESK_MCP_TOKEN")
    if not token or not token.startswith("ldmcp_"):
        raise RuntimeError("Set LESSON_DESK_MCP_TOKEN to a token from flask issue-mcp-token.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    mcp = MCPServer("Lesson Desk", instructions=(
        "Use these tools only for the account tied to the configured MCP token. "
        "Time inputs use that account's timezone. Read revisions before editing plans or invoices. "
        "A lesson reschedule is a request until the other party approves it."
    ))

    @contextmanager
    def actor():
        with app.test_request_context("/", base_url=app.config["APP_BASE_URL"]):
            credential = db().mcp_tokens.find_one({"hash": digest, "revoked_at": None})
            user = db().users.find_one({"_id": credential["user_id"], "active": True}) if credential else None
            if not user:
                raise Problem("The MCP token is invalid, revoked, or belongs to an inactive account.", 401)
            g.user = user
            yield user

    def guard(*roles):
        def decorate(function):
            @wraps(function)
            def wrapped(*args, **kwargs):
                try:
                    with actor() as user:
                        if roles and user["role"] not in roles:
                            raise Problem("This tool is unavailable for your account.", 403)
                        return function(*args, **kwargs)
                except HTTPException as error:
                    raise ToolError(error.description) from None
                except Problem as error:
                    raise ToolError(error.message) from None
            return wrapped
        return decorate

    def invoke(view, path, *, fields=None, json_body=None, arguments=()):
        """Call the portal's validated mutation, including its role and ownership rules."""
        user = g.user
        with app.test_request_context(path, method="POST", data=fields,
                                      json=json_body, base_url=app.config["APP_BASE_URL"]):
            g.user = user
            result = view(*arguments)
            if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
                if result[1] >= 400:
                    payload = result[0].get_json() if hasattr(result[0], "get_json") else result[0]
                    raise Problem((payload or {}).get("error", "The request failed."), result[1])
            return result

    def invoice_scope():
        role = g.user["role"]
        if role == "admin":
            return {}
        scope = {f"{role}_id": g.user["_id"]}
        if role == "parent":
            scope["delivery.state"] = {"$ne": "draft"}
        return scope

    def read_invoice(invoice_id):
        row = db().invoices.find_one({"_id": object_id(invoice_id), **invoice_scope()}, {"pdf": 0})
        if not row:
            abort(404)
        result = serial(row)
        result["download_url"] = f"{app.config['APP_BASE_URL']}/invoices/{row['_id']}/pdf"
        if g.user["role"] in {"admin", "tutor"} and row.get("source") != "invoice-system":
            result["lesson_evidence"] = serial(billing.invoice_feedback_context(row))
        return result

    @mcp.tool()
    @guard()
    def list_students_and_parents() -> dict:
        """List students and their parents visible to this account."""
        user = g.user
        role = user["role"]
        if role == "admin":
            students = list(db().users.find({"role": "student", "active": True},
                                            {"name": 1, "email": 1, "username": 1, "parent_id": 1}))
        elif role == "tutor":
            ids = db().enrollments.distinct("student_id", {"tutor_id": user["_id"]})
            students = list(db().users.find({"_id": {"$in": ids}, "role": "student", "active": True},
                                            {"name": 1, "email": 1, "username": 1, "parent_id": 1}))
        elif role == "parent":
            students = list(db().users.find({"role": "student", "active": True, "parent_id": user["_id"]},
                                            {"name": 1, "email": 1, "username": 1, "parent_id": 1}))
        else:
            students = [{key: user[key] for key in ("_id", "name", "email", "username", "parent_id") if key in user}]
        parent_ids = {row["parent_id"] for row in students if row.get("parent_id")}
        parents = list(db().users.find({"_id": {"$in": list(parent_ids)}, "active": True, "role": "parent"},
                                       {"name": 1, "email": 1}))
        tutors = list(db().users.find({"role": "tutor", "active": True}, {"name": 1, "email": 1})) if role == "admin" else []
        return {"students": serial(students), "parents": serial(parents), "tutors": serial(tutors)}

    @mcp.tool()
    @guard()
    def list_lessons(start_date: str = "", end_date: str = "", status: str = "") -> list[dict]:
        """List visible lessons; defaults to 30 days back through 60 days ahead. Dates use YYYY-MM-DD."""
        first = date_field(start_date) if start_date else today() - timedelta(days=30)
        last = date_field(end_date) if end_date else today() + timedelta(days=60)
        if last < first or last - first > timedelta(days=366):
            raise Problem("Choose a date range of at most one year.")
        user = g.user
        child_ids = [row["_id"] for row in db().users.find({"parent_id": user["_id"], "role": "student", "active": True}, {"_id": 1})] if user["role"] == "parent" else None
        query = {**lessons.lesson_scope(user["role"], user["_id"], child_ids),
                 "start_at": {"$gte": boundary(first), "$lt": boundary(last + timedelta(days=1))}}
        if status:
            if status not in lessons.STATUSES:
                raise Problem("Choose a valid lesson status.")
            query["status"] = status
        rows = list(db().lessons.find(query, lessons.lesson_fields(user["role"])).sort("start_at", 1).limit(501))
        if len(rows) > 500:
            raise Problem("More than 500 lessons match. Choose a narrower date range.")
        return serial(rows)

    @mcp.tool()
    @guard()
    def get_lesson(lesson_id: str) -> dict:
        """Read one visible lesson, including the plan and allowed feedback."""
        return serial(lessons.get_lesson(lesson_id))

    @mcp.tool()
    @guard("tutor", "parent")
    def request_lesson_reschedule(lesson_id: str, starts_at: str, reason: str = "", acknowledge_late: bool = False) -> dict:
        """Request a new local start time; the other party must approve it."""
        invoke(lessons.request_change, f"/lessons/{lesson_id}/change", arguments=(lesson_id,), fields={
            "starts_at": starts_at, "reason": reason, "acknowledge_late": "yes" if acknowledge_late else "no",
        })
        row = db().change_requests.find_one({"lesson_id": object_id(lesson_id), "status": "pending"}, sort=[("created_at", -1)])
        return serial(row)

    @mcp.tool()
    @guard("tutor", "parent")
    def respond_to_reschedule(change_id: str, action: str, charge_original: bool = False,
                              parent_feedback: str = "", student_feedback: str = "") -> dict:
        """Approve, decline, or withdraw a pending reschedule request."""
        invoke(lessons.resolve, f"/changes/{change_id}", arguments=(change_id,), fields={
            "action": action, "charge_original": "yes" if charge_original else "no",
            "parent_feedback": parent_feedback, "student_feedback": student_feedback,
        })
        return serial(lessons.get_change(change_id))

    @mcp.tool()
    @guard("tutor")
    def set_lesson_status(lesson_id: str, status: str, parent_feedback: str = "",
                          student_feedback: str = "", cancellation_reason: str = "",
                          charge_late: bool = False) -> dict:
        """Complete a lesson (parent feedback required), mark absence, or cancel it."""
        invoke(lessons.outcome, f"/lessons/{lesson_id}/outcome", arguments=(lesson_id,), fields={
            "status": status, "parent_feedback": parent_feedback, "student_feedback": student_feedback,
            "reason": cancellation_reason, "charge_late": "yes" if charge_late else "no",
        })
        return serial(lessons.get_lesson(lesson_id))

    @mcp.tool()
    @guard("tutor")
    def set_lesson_plan(lesson_id: str, lesson_plan: str, expected_revision: int) -> dict:
        """Save a lesson plan using the revision returned by get_lesson."""
        invoke(planning.save_lesson_plan, f"/lessons/{lesson_id}/plan", arguments=(lesson_id,), fields={
            "lesson_plan": lesson_plan, "plan_revision": str(expected_revision),
        })
        return serial(lessons.get_lesson(lesson_id))

    def managed_availability(account_id, student_id):
        if g.user["role"] == "admin" and not account_id:
            raise Problem("Choose an account_id for administrator availability access.")
        values = {"account_id": account_id, "student_id": student_id}
        account = lessons.availability_account(values)
        account, selected_id, _ = lessons.availability_target(account, values)
        owner = availability_owner(account["_id"], selected_id) if selected_id else {
            account["role"] + "_id": account["_id"],
            **({"student_id": {"$exists": False}} if account["role"] == "parent" else {}),
        }
        return account, selected_id, owner

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def get_availability(account_id: str = "", student_id: str = "") -> dict:
        """Read weekly and future temporary availability. Pass student_id for a parent's child-specific calendar."""
        account, selected_id, owner = managed_availability(account_id, student_id)
        return {"account_id": str(account["_id"]), "student_id": str(selected_id) if selected_id else None,
                "weekly": serial(list(db().weekly_availability.find(owner).sort([("weekday", 1), ("start_min", 1)]))),
                "temporary": serial(list(db().availability_exceptions.find({**owner, "end_at": {"$gt": now()}}).sort("start_at", 1).limit(500)))}

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def save_weekly_availability(weekday: int, start: str, end: str, kind: str = "available",
                                 account_id: str = "", student_id: str = "", entry_id: str = "",
                                 end_next_day: bool = False) -> dict:
        """Add or edit a weekly interval. start/end use HH:MM in the account timezone."""
        managed_availability(account_id, student_id)
        invoke(lessons.add_availability, "/availability/weekly", arguments=("weekly",), fields={
            "weekday": str(weekday), "start": start, "end": end, "kind": kind,
            "account_id": account_id, "student_id": student_id, "entry_id": entry_id,
            "week": today().isoformat(), "end_next_day": "yes" if end_next_day else "no",
        })
        return get_availability(account_id, student_id)

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def save_temporary_availability(starts_at: str, ends_at: str, kind: str,
                                    account_id: str = "", student_id: str = "", entry_id: str = "") -> dict:
        """Add or edit temporary available, preferred, or unavailable time."""
        managed_availability(account_id, student_id)
        invoke(lessons.add_availability, "/availability/exception", arguments=("exception",), fields={
            "starts_at": starts_at, "ends_at": ends_at, "kind": kind,
            "account_id": account_id, "student_id": student_id, "entry_id": entry_id,
            "week": today().isoformat(),
        })
        return get_availability(account_id, student_id)

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def remove_availability(kind: str, entry_id: str, account_id: str = "", student_id: str = "") -> dict:
        """Remove a weekly or temporary availability interval by ID."""
        managed_availability(account_id, student_id)
        invoke(lessons.remove_availability, f"/availability/{kind}/{entry_id}/remove",
               arguments=(kind, entry_id), fields={"account_id": account_id, "student_id": student_id,
                                                   "week": today().isoformat()})
        return get_availability(account_id, student_id)

    @mcp.tool()
    @guard("tutor", "parent", "student")
    def list_course_plans() -> list[dict]:
        """List learning topics with course plans visible to this account."""
        topics = list(db().enrollments.find(planning.topic_scope(),
                                            {"student_id": 1, "tutor_id": 1, "topic": 1}))
        plans = {row["_id"]: row for row in db().course_plans.find({"_id": {"$in": [row["_id"] for row in topics]}},
                                                                    {"title": 1, "revision": 1, "updated_at": 1})}
        return serial([{**topic, "plan": plans.get(topic["_id"])} for topic in topics])

    @mcp.tool()
    @guard("tutor", "parent", "student")
    def get_course_plan(topic_id: str) -> dict:
        """Read a course plan, timeline goals, attached resource metadata, and revision."""
        plan = planning.get_plan(topic_id)
        files = list(db().course_plan_files.find({"topic_id": plan["_id"]}, {"data": 0}).sort("created_at", 1))
        return {**serial(plan), "files": serial(files)}

    @mcp.tool()
    @guard("tutor")
    def save_course_plan(topic_id: str, title: str, body: str, goals: list[dict], expected_revision: int) -> dict:
        """Create or edit a course plan. Goals use title, due_at, completed, and optional id."""
        topic = planning.get_topic(topic_id)
        content = planning.validate_plan({"version": 1, "title": title, "body": body, "goals": goals})
        planning.save_plan(topic, content, [], expected_revision)
        return get_course_plan(topic_id)

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def list_invoices() -> list[dict]:
        """List up to 100 visible invoices, newest first, without PDF bytes."""
        rows = db().invoices.find(invoice_scope(), {"pdf": 0, "edit_history": 0, "legacy_versions": 0}).sort("issued_at", -1).limit(100)
        return serial(list(rows))

    @mcp.tool()
    @guard("admin", "tutor", "parent")
    def get_invoice(invoice_id: str) -> dict:
        """Read an invoice, its email feedback and lesson evidence, and the protected PDF URL."""
        return read_invoice(invoice_id)

    @mcp.tool()
    @guard("tutor")
    def create_invoice(parent_id: str) -> dict:
        """Generate an invoice from this tutor's finalized uninvoiced lessons for a parent."""
        invoice_id = billing.generate(g.user["_id"], object_id(parent_id))
        return read_invoice(str(invoice_id))

    @mcp.tool()
    @guard("admin", "tutor")
    def update_invoice(invoice_id: str, expected_revision: int, patch: dict, send: bool = False) -> dict:
        """Edit an invoice. New manual lessons inherit student/topic from a linked invoice line via reference_index."""
        invoice = billing.editable_invoice(invoice_id)
        allowed = {"recipient_name", "recipient_email", "due_on", "status", "supplier_name", "supplier_abn",
                   "supplier_email", "supplier_phone", "supplier_address", "payment", "note", "email_feedback",
                   "line_updates", "manual_lesson", "manual_lessons", "adjustment", "remove_line_indexes"}
        if set(patch) - allowed:
            raise Problem("The invoice patch contains unsupported fields.")
        for key, value in patch.items():
            if key not in {"line_updates", "manual_lesson", "manual_lessons", "adjustment", "remove_line_indexes"} and not isinstance(value, str):
                raise Problem(f"Invoice field {key} must be text.")
        if (not isinstance(patch.get("line_updates", []), list)
                or not all(isinstance(row, dict) for row in patch.get("line_updates", []))
                or not isinstance(patch.get("remove_line_indexes", []), list)
                or not isinstance(patch.get("manual_lesson", {}), dict)
                or not isinstance(patch.get("manual_lessons", []), list)
                or not all(isinstance(row, dict) for row in patch.get("manual_lessons", []))
                or not isinstance(patch.get("adjustment", {}), dict)):
            raise Problem("Use lists for line updates/removals and objects for new lines.")
        supplier = invoice["supplier"]
        fields = {"revision": str(expected_revision), "action": "send" if send else "save",
                  "recipient_name": invoice["recipient"]["name"], "recipient_email": invoice["recipient"]["email"],
                  "due_on": invoice["due_on"], "status": invoice["status"],
                  "supplier_name": supplier["name"], "supplier_abn": supplier["abn"],
                  "supplier_email": supplier["email"], "supplier_phone": supplier.get("phone", ""),
                  "supplier_address": supplier.get("address", ""), "payment": supplier.get("payment", ""),
                  "note": invoice.get("note", ""), "email_feedback": invoice.get("email_feedback", "")}
        fields.update({key: value for key, value in patch.items() if key in allowed and key not in {
            "line_updates", "manual_lesson", "manual_lessons", "adjustment", "remove_line_indexes"}})
        manual_choices = billing.manual_lesson_choices(invoice)
        for index, line in enumerate(invoice["lines"]):
            prefix = f"line_{index}_"
            fields[prefix + "amount"] = f"{line['amount_cents'] / 100:.2f}"
            if line.get("lesson_id") or line.get("manual_lesson"):
                fields.update({prefix + "student": line["student"], prefix + "topic": line.get("topic", ""),
                               prefix + "start": stamp(line["start_at"], "input"),
                               prefix + "end": stamp(line["end_at"], "input")})
                if line.get("manual_lesson") and manual_choices:
                    fields[prefix + "reference"] = str(billing.manual_lesson_reference(line, manual_choices))
            else:
                fields[prefix + "description"] = line["description"]
        for change in patch.get("line_updates", []):
            index = change.get("index")
            if type(index) is not int or not 0 <= index < len(invoice["lines"]):
                raise Problem("Choose an existing invoice line index.")
            if invoice["lines"][index].get("manual_lesson") and (
                    "student" in change or "topic" in change) and "reference_index" not in change:
                fields.pop(f"line_{index}_reference", None)
            for key, value in change.items():
                if key not in {"index", "amount", "student", "topic", "start", "end", "description", "reference_index"}:
                    raise Problem("The invoice line update contains an unsupported field.")
                if key != "index":
                    if key == "reference_index" and not invoice["lines"][index].get("manual_lesson"):
                        raise Problem("Only a manual lesson can change its student and topic reference.")
                    fields[f"line_{index}_{'reference' if key == 'reference_index' else key}"] = str(value)
        for index in patch.get("remove_line_indexes", []):
            if type(index) is not int or not 0 <= index < len(invoice["lines"]) or invoice["lines"][index].get("lesson_id"):
                raise Problem("Only a manual lesson or adjustment can be removed.")
            fields[f"line_{index}_remove"] = "yes"
        manual_rows = ([patch["manual_lesson"]] if patch.get("manual_lesson") else []) + patch.get("manual_lessons", [])
        if len(manual_rows) > 500:
            raise Problem("An invoice can contain up to 500 lines.")
        fields["manual_count"] = str(len(manual_rows))
        for index, manual in enumerate(manual_rows):
            if set(manual) - {"student", "topic", "start", "end", "amount", "reference_index"}:
                raise Problem("The manual lesson contains an unsupported field.")
            fields.update({f"manual_{index}_" + ("reference" if key == "reference_index" else key): str(value)
                           for key, value in manual.items()})
            fields[f"manual_{index}_add"] = "yes"
        adjustment = patch.get("adjustment") or {}
        if adjustment:
            if set(adjustment) - {"description", "amount"}:
                raise Problem("The adjustment contains an unsupported field.")
            fields.update({"adjustment_" + key: str(value) for key, value in adjustment.items()})
        invoke(billing.save_edit, f"/invoices/{invoice_id}/edit", arguments=(invoice_id,), fields=fields)
        return read_invoice(invoice_id)

    @mcp.tool()
    @guard("admin", "tutor")
    def resend_invoice(invoice_id: str) -> dict:
        """Queue the current saved invoice email and PDF link for delivery."""
        invoke(billing.resend, f"/invoices/{invoice_id}/resend", arguments=(invoice_id,), fields={})
        return read_invoice(invoice_id)

    @mcp.tool()
    @guard("admin", "tutor")
    def draft_invoice_feedback(invoice_id: str) -> str:
        """Generate reviewable general feedback from invoiced lessons, whiteboards and homework."""
        result = invoke(ai.generate_invoice_feedback, f"/invoices/{invoice_id}/generate-feedback",
                        arguments=(invoice_id,), json_body={})
        return result["email_feedback"]

    @mcp.tool()
    @guard("tutor")
    def get_billing_profile() -> dict:
        """Read this tutor's billing profile."""
        return dict(g.user.get("billing", {}))

    @mcp.tool()
    @guard()
    def get_settings() -> dict:
        """Read timezone, clock format, and email notification settings."""
        preferences = g.user.get("preferences", {})
        return {"timezone": zone().key, "time_format": preferences.get("time_format", "12"),
                "email_notifications": {key: email_enabled(g.user, key)
                                        for key, _ in settings.EMAIL_CHOICES[g.user["role"]]}}

    @mcp.tool()
    @guard()
    def update_settings(timezone: str = "", time_format: str = "", email_notifications: dict | None = None) -> dict:
        """Update this account's timezone, clock format, or named email choices."""
        changes = {}
        if timezone:
            changes["preferences.timezone"] = settings.timezone_field({"timezone": timezone})
        if time_format:
            if time_format not in {"12", "24"}:
                raise Problem("Choose a 12-hour or 24-hour clock.")
            changes["preferences.time_format"] = time_format
        available = {key for key, _ in settings.EMAIL_CHOICES[g.user["role"]]}
        for key, value in (email_notifications or {}).items():
            if key not in available or type(value) is not bool:
                raise Problem("Choose a valid email notification setting and true or false value.")
            changes[f"preferences.email_notifications.{key}"] = value
        if changes:
            db().users.update_one({"_id": g.user["_id"], "active": True}, {"$set": changes})
            g.user = db().users.find_one({"_id": g.user["_id"]})
        return get_settings()

    @mcp.tool()
    @guard()
    def list_notifications(unread_only: bool = False) -> list[dict]:
        """Read up to 100 recent in-app notifications, or all unread notifications."""
        query = {"user_id": g.user["_id"]}
        if unread_only:
            query["read_at"] = None
        cursor = db().notifications.find(query).sort([("created_at", -1), ("_id", -1)])
        return serial(list(cursor if unread_only else cursor.limit(100)))

    @mcp.tool()
    @guard()
    def get_all_unread_notifications() -> list[dict]:
        """Get all unread in-app notifications for this account."""
        return list_notifications(True)

    @mcp.tool()
    @guard()
    def get_notification(notification_id: str) -> dict:
        """Read one in-app notification belonging to this account."""
        row = db().notifications.find_one({"_id": object_id(notification_id), "user_id": g.user["_id"]})
        if not row:
            abort(404)
        return serial(row)

    return mcp


if __name__ == "__main__":
    create_server().run(transport="stdio")
