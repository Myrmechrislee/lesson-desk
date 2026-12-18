from datetime import UTC, datetime, timedelta

import pytest
import pypdfium2 as pdfium
from bson import ObjectId

from portal.billing import deliver_next
from portal.core import now
from test_email_delivery import create_invoice
from test_portal import app, database, users, post, sign_in


def pdf_text(pdf):
    with pdfium.PdfDocument(pdf) as document:
        page = document[0]
        try:
            text_page = page.get_textpage()
            try:
                return text_page.get_text_range()
            finally:
                text_page.close()
        finally:
            page.close()


def edit_data(invoice, **changes):
    data = {
        "revision": str(invoice.get("revision", 0)), "recipient_name": invoice["recipient"]["name"],
        "recipient_email": invoice["recipient"]["email"], "due_on": invoice["due_on"],
        "status": invoice["status"], "payment": invoice["supplier"].get("payment", ""),
        "supplier_name": invoice["supplier"]["name"], "supplier_abn": invoice["supplier"]["abn"],
        "supplier_email": invoice["supplier"]["email"], "supplier_phone": invoice["supplier"].get("phone", ""),
        "supplier_address": invoice["supplier"].get("address", ""),
        "note": invoice.get("note", ""), "email_feedback": invoice.get("email_feedback", ""), "action": "save",
    }
    # The fixture uses Asia/Shanghai; use a constant offset without depending on
    # the host timezone when populating the HTML datetime-local fields.
    for index, line in enumerate(invoice["lines"]):
        prefix = f"line_{index}_"
        data[prefix + "amount"] = f"{line['amount_cents'] / 100:.2f}"
        if line.get("lesson_id") or line.get("manual_lesson"):
            data.update({
                prefix + "student": line["student"], prefix + "topic": line.get("topic", ""),
                prefix + "start": (line["start_at"] + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M"),
                prefix + "end": (line["end_at"] + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M"),
            })
        else:
            data[prefix + "description"] = line["description"]
    return {**data, **changes}


def test_edit_preserves_lesson_links_regenerates_pdf_and_keeps_history(app, database, users):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    assert tutor.get(path).status_code == 200
    data = edit_data(invoice, recipient_name="Updated parent", recipient_email="corrected@example.test",
                     line_0_amount="75.25", note="Corrected lesson rate", payment="Updated bank details",
                     adjustment_description="Lesson credit", adjustment_amount="-5.25", due_on="2099-01-01")
    assert post(tutor, path, **data).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["total_cents"] == 7000
    assert saved["recipient"] == {"name": "Updated parent", "email": "corrected@example.test"}
    assert saved["lines"][0]["lesson_id"] == invoice["lines"][0]["lesson_id"]
    assert saved["lines"][1] == {"description": "Lesson credit", "amount_cents": -525}
    assert saved["pdf"].startswith(b"%PDF") and saved["pdf"] != invoice["pdf"]
    assert saved["delivery"]["state"] == "draft"
    assert saved["revision"] == invoice.get("revision", 0) + 1 and saved["edited_by"] == users["tutor"]["_id"]
    assert saved["edit_history"][0]["lines"] == invoice["lines"]
    assert saved["edit_history"][0]["total_cents"] == 6500
    assert database.lessons.find_one({"_id": invoice["lines"][0]["lesson_id"]})["invoice_id"] == invoice["_id"]
    assert post(tutor, "/invoices", parent_id=str(users["parent"]["_id"])).status_code == 409
    assert post(tutor, path, **data).status_code == 409
    parent = sign_in(app, users["parent"])
    assert parent.get(f"/invoices/{invoice['_id']}/pdf").status_code == 404
    assert post(tutor, f"/invoices/{invoice['_id']}/resend").status_code == 303
    assert parent.get(f"/invoices/{invoice['_id']}/pdf").data == saved["pdf"]
    assert b"Resend PDF" not in parent.get("/invoices").data


def test_resend_keeps_current_pdf_download_and_cannot_queue_duplicate(app, database, users, monkeypatch):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}"
    assert post(tutor, path + "/edit", **edit_data(invoice, line_0_amount="50", action="send")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["delivery"]["state"] == "queued"
    assert saved["pdf"] != invoice["pdf"]
    first_message_id = saved["delivery"]["message_id"]
    assert post(tutor, path + "/resend").status_code == 409
    calls = []
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="billing@example.test")
    monkeypatch.setattr("portal.billing.send_invoice", lambda row: calls.append(row))
    with app.app_context():
        assert deliver_next()
        assert not deliver_next()
    assert len(calls) == 1 and calls[0]["_id"] == saved["_id"]
    assert "pdf" not in calls[0]
    parent = sign_in(app, users["parent"])
    history = parent.get("/invoices")
    assert history.status_code == 200
    assert b"Updated " in history.data and b"$50.00" in history.data
    downloaded_pdf = parent.get(path + "/pdf").data
    assert downloaded_pdf == saved["pdf"]
    contents = pdf_text(downloaded_pdf)
    assert "$50.00" in contents and "$65.00" not in contents
    assert post(tutor, path + "/resend").status_code == 303
    queued = database.invoices.find_one({"_id": invoice["_id"]})
    assert queued["delivery"]["message_id"] != first_message_id
    assert queued["delivery"]["attempts"] == 0
    assert queued["delivery"]["requested_by"] == users["tutor"]["_id"]
    assert queued["pdf"] == saved["pdf"]
    assert post(tutor, path + "/resend").status_code == 409


def test_admin_revision_reaches_parent_history_and_pdf(app, database, users, monkeypatch):
    invoice = create_invoice(app, database, users)
    admin = sign_in(app, users["admin"])
    path = f"/invoices/{invoice['_id']}"
    assert post(admin, path + "/edit", **edit_data(invoice, line_0_amount="80", action="send")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["edited_by"] == users["admin"]["_id"]
    assert saved["pdf"] != invoice["pdf"]

    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="billing@example.test")
    sent = []
    monkeypatch.setattr("portal.billing.send_invoice", lambda row: sent.append(row["_id"]))
    with app.app_context():
        assert deliver_next()
    assert sent == [invoice["_id"]]

    parent = sign_in(app, users["parent"])
    history = parent.get("/invoices")
    assert history.status_code == 200
    assert b"Updated " in history.data and b"$80.00" in history.data
    downloaded_pdf = parent.get(path + "/pdf").data
    assert downloaded_pdf == saved["pdf"]
    contents = pdf_text(downloaded_pdf)
    assert "$80.00" in contents and "$65.00" not in contents


def test_only_invoice_staff_can_edit_or_resend(app, database, users):
    invoice = create_invoice(app, database, users)
    path = f"/invoices/{invoice['_id']}"
    for role in ("parent", "student"):
        client = sign_in(app, users[role])
        assert client.get(path + "/edit").status_code == 403
        assert post(client, path + "/edit", **edit_data(invoice)).status_code == 403
        assert post(client, path + "/resend").status_code == 403
    other_tutor = sign_in(app, users["other_tutor"])
    assert other_tutor.get(path + "/edit").status_code == 404
    assert post(other_tutor, path + "/edit", **edit_data(invoice)).status_code == 404
    assert post(other_tutor, path + "/resend").status_code == 404
    admin = sign_in(app, users["admin"])
    assert admin.get(path + "/edit").status_code == 200
    assert post(admin, path + "/edit", **edit_data(invoice, note="Reviewed by administrator")).status_code == 303


@pytest.mark.parametrize("changes", [
    {"line_0_amount": "NaN"}, {"line_0_amount": "-1"}, {"line_0_amount": "999999"},
    {"recipient_email": "invalid"}, {"due_on": "not-a-date"}, {"supplier_abn": "123"},
    {"adjustment_description": "Credit", "adjustment_amount": "-100"},
    {"adjustment_description": "Credit"}, {"status": "unknown"},
])
def test_invalid_edits_leave_invoice_untouched(app, database, users, changes):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    assert post(tutor, f"/invoices/{invoice['_id']}/edit", **edit_data(invoice, **changes)).status_code == 400
    assert database.invoices.find_one({"_id": invoice["_id"]}) == invoice


def test_sending_lease_prevents_edit_and_edit_cannot_erase_new_lease(app, database, users, monkeypatch):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}"
    database.invoices.update_one({"_id": invoice["_id"]}, {"$set": {"delivery.state": "sending"}})
    assert post(tutor, path + "/edit", **edit_data(invoice)).status_code == 409
    assert post(tutor, path + "/resend").status_code == 409
    database.invoices.update_one({"_id": invoice["_id"]}, {"$set": {"delivery.state": "queued"}})
    from portal.invoice_pdf import invoice_pdf

    def claim_during_pdf_render(row):
        database.invoices.update_one({"_id": invoice["_id"]}, {"$set": {"delivery.state": "sending", "delivery.lease": "claimed"}})
        return invoice_pdf(row)

    monkeypatch.setattr("portal.billing.invoice_pdf", claim_during_pdf_render)
    assert post(tutor, path + "/edit", **edit_data(invoice, note="Must not be saved")).status_code == 409
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["delivery"]["lease"] == "claimed" and "note" not in saved


def test_stopped_delivery_keeps_admin_retry_requirement_after_edit(app, database, users):
    invoice = create_invoice(app, database, users)
    database.invoices.update_one({"_id": invoice["_id"]}, {"$set": {"delivery.state": "failed", "delivery.attempts": 3}})
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}"
    assert post(tutor, path + "/edit", **edit_data(invoice, action="send")).status_code == 403
    assert post(tutor, path + "/edit", **edit_data(invoice, note="Corrected" )).status_code == 303
    assert database.invoices.find_one({"_id": invoice["_id"]})["delivery"]["state"] == "failed"
    assert post(tutor, path + "/resend").status_code == 403
    assert post(sign_in(app, users["admin"]), path + "/resend").status_code == 303


def test_adjustments_can_be_changed_removed_and_zero_total_is_paid(app, database, users):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    assert post(tutor, path, **edit_data(invoice, adjustment_description="Full credit", adjustment_amount="-65")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["total_cents"] == 0 and saved["status"] == "paid"
    assert post(tutor, path, **edit_data(saved, line_1_remove="yes", status="unpaid")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert len(saved["lines"]) == 1 and saved["total_cents"] == 6500 and saved["status"] == "unpaid"


def test_manual_lesson_and_email_feedback_are_saved_and_emailed(app, database, users):
    from portal.billing import invoice_message

    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    assert post(tutor, path, **edit_data(invoice,
        manual_count="1", manual_0_add="yes", manual_0_reference="0",
        manual_0_start="2026-12-01T15:00",
        manual_0_end="2026-12-01T16:00", manual_0_amount="35.00",
        line_0_topic="Algebra",
        email_feedback="Both lessons focused on building algebra confidence.",
        line_0_feedback="This must remain view only.")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["total_cents"] == 10000
    assert saved["lines"][1]["manual_lesson"] is True
    assert "lesson_id" not in saved["lines"][1]
    assert (saved["lines"][1]["student"], saved["lines"][1]["topic"]) == (
        saved["lines"][0]["student"], saved["lines"][0].get("topic", ""))
    assert "feedback" not in saved["lines"][1]
    assert saved["lines"][0]["feedback"] == invoice["lines"][0]["feedback"]
    assert saved["pdf"].startswith(b"%PDF")
    editor = tutor.get(path).get_data(as_text=True)
    assert "Good progress" in editor
    assert 'name="line_0_feedback"' not in editor and 'name="manual_feedback"' not in editor
    assert '<details class="panel"' in editor
    assert 'data-manual-delete' in editor and 'data-manual-undo' in editor
    assert 'name="line_1_remove" value="no"' in editor
    app.config.update(MAIL_FROM="billing@example.test")
    with app.app_context():
        message = invoice_message(saved)
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    for body in (plain, html):
        assert "Lesson times" in body and "Algebra" in body
        assert "Both lessons focused" in body
        assert "Good progress" not in body
        assert "This must remain view only" not in body
        assert "Download invoice PDF" in body
    assert post(tutor, path, **edit_data(saved, line_0_topic="Geometry", line_1_reference="0",
                                          line_1_amount="40.00")).status_code == 303
    revised = database.invoices.find_one({"_id": invoice["_id"]})
    assert revised["total_cents"] == 10500
    assert revised["lines"][1]["topic"] == "Geometry"
    assert "feedback" not in revised["lines"][1]
    assert post(tutor, path, **edit_data(revised, line_1_remove="yes")).status_code == 303
    removed = database.invoices.find_one({"_id": invoice["_id"]})
    assert len(removed["lines"]) == 1 and removed["total_cents"] == 6500


def test_manual_lesson_is_added_explicitly_without_linking_an_upcoming_booking(app, database, users):
    from test_portal import lesson_record

    invoice = create_invoice(app, database, users)
    weekly = lesson_record(database, users, "student", now() + timedelta(days=7),
                           topic="Algebra", rate_cents=8800, series_id=ObjectId())
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    editor = tutor.get(path).get_data(as_text=True)
    start = (weekly["start_at"] + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M")
    end = (weekly["end_at"] + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M")
    assert 'name="manual_count" value="0"' in editor
    assert 'data-manual-add-row' in editor and 'data-manual-row-template' in editor
    assert 'name="manual___INDEX___reference" value="0"' in editor
    assert 'Include this lesson time' not in editor and 'Use assigned lesson' not in editor
    assert start not in editor and end not in editor
    assert post(tutor, path, **edit_data(invoice, manual_count="0")).status_code == 303
    unchanged = database.invoices.find_one({"_id": invoice["_id"]})
    assert len(unchanged["lines"]) == 1
    assert post(tutor, path, **edit_data(unchanged, manual_count="1", manual_0_add="yes",
                                          manual_0_reference="0", manual_0_start=start,
                                          manual_0_end=end, manual_0_amount="88.00",
                                          manual_0_student="Wrong student", manual_0_topic="Wrong topic")).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert saved["lines"][1]["student"] == saved["lines"][0]["student"]
    assert saved["lines"][1]["topic"] == saved["lines"][0].get("topic", "")
    assert saved["lines"][1]["start_at"] == weekly["start_at"].replace(second=0, microsecond=0)
    assert saved["lines"][1]["end_at"] == weekly["end_at"].replace(second=0, microsecond=0)
    assert saved["lines"][1]["amount_cents"] == 8800
    assert "lesson_id" not in saved["lines"][1]
    assert database.lessons.find_one({"_id": weekly["_id"]})["invoice_id"] is None


def test_manual_lesson_reference_must_be_a_linked_invoice_line(app, database, users):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    data = edit_data(invoice, manual_count="1", manual_0_add="yes", manual_0_reference="1",
                     manual_0_start="2026-12-02T15:00", manual_0_end="2026-12-02T16:00",
                     manual_0_amount="35.00")
    assert post(tutor, path, **data).status_code == 400
    assert database.invoices.find_one({"_id": invoice["_id"]}) == invoice


def test_multiple_manual_lessons_can_be_added_in_one_edit(app, database, users):
    from portal.billing import invoice_message
    from test_portal import lesson_record

    tutor = sign_in(app, users["tutor"])
    first = lesson_record(database, users, "student", now() - timedelta(days=2), topic="Algebra")
    second = lesson_record(database, users, "sibling", now() - timedelta(days=1), topic="Geometry")
    for lesson in (first, second):
        assert post(tutor, f"/lessons/{lesson['_id']}/outcome", status="completed",
                    parent_feedback="Good progress").status_code == 303
    assert post(tutor, "/invoices", parent_id=str(users["parent"]["_id"])).status_code == 303
    invoice = database.invoices.find_one({})
    path = f"/invoices/{invoice['_id']}/edit"
    editor = tutor.get(path).get_data(as_text=True)
    assert 'name="manual___INDEX___reference"' in editor
    assert '>Student · Algebra</option>' in editor and '>Sibling · Geometry</option>' in editor
    rows = {
        "manual_count": "3",
        "manual_0_add": "yes", "manual_0_reference": "0",
        "manual_0_start": "2026-12-02T15:00", "manual_0_end": "2026-12-02T16:00", "manual_0_amount": "35.00",
        "manual_1_add": "yes", "manual_1_reference": "1",
        "manual_1_start": "2026-12-03T17:00", "manual_1_end": "2026-12-03T18:30", "manual_1_amount": "45.50",
        "manual_2_reference": "0", "manual_2_topic": "Unused",
        "manual_2_start": "2026-12-04T12:00", "manual_2_end": "2026-12-04T13:00", "manual_2_amount": "99.00",
    }
    assert post(tutor, path, **edit_data(invoice, **rows)).status_code == 303
    saved = database.invoices.find_one({"_id": invoice["_id"]})
    assert len(saved["lines"]) == 4 and saved["total_cents"] == 21050
    assert [line["student"] for line in saved["lines"][2:]] == ["Student", "Sibling"]
    assert [line["topic"] for line in saved["lines"][2:]] == ["Algebra", "Geometry"]
    assert [line["amount_cents"] for line in saved["lines"][2:]] == [3500, 4550]
    assert all("lesson_id" not in line for line in saved["lines"][2:])
    assert saved["pdf"].startswith(b"%PDF")
    app.config.update(MAIL_FROM="billing@example.test")
    with app.app_context():
        email = invoice_message(saved).get_body(preferencelist=("plain",)).get_content()
    assert "Algebra" in email and "Geometry" in email and "Unused" not in email
    assert post(tutor, path, **edit_data(saved, line_2_remove="yes")).status_code == 303
    revised = database.invoices.find_one({"_id": invoice["_id"]})
    assert len(revised["lines"]) == 3 and revised["total_cents"] == 17550


def test_invalid_second_manual_lesson_does_not_save_first(app, database, users):
    invoice = create_invoice(app, database, users)
    tutor = sign_in(app, users["tutor"])
    path = f"/invoices/{invoice['_id']}/edit"
    rows = {
        "manual_count": "2",
        "manual_0_add": "yes", "manual_0_reference": "0",
        "manual_0_start": "2026-12-02T15:00", "manual_0_end": "2026-12-02T16:00", "manual_0_amount": "35.00",
        "manual_1_add": "yes", "manual_1_reference": "0",
        "manual_1_start": "2026-12-03T17:00", "manual_1_end": "2026-12-03T16:00", "manual_1_amount": "45.50",
    }
    assert post(tutor, path, **edit_data(invoice, **rows)).status_code == 400
    assert database.invoices.find_one({"_id": invoice["_id"]}) == invoice


def test_invoice_ai_draft_receives_every_lesson_plan_time_and_feedback(app, database, users, monkeypatch):
    from portal.core import now
    from test_portal import lesson_record

    tutor = sign_in(app, users["tutor"])
    first = lesson_record(database, users, "student", now() - timedelta(days=4), lesson_plan="Compare fractions")
    second = lesson_record(database, users, "student", now() - timedelta(days=3), lesson_plan="Review homework")
    database.whiteboards.insert_one({"_id": first["_id"], "elements": {
        "note-1": {"type": "text", "x": 0, "y": 0, "w": 200, "h": 40, "text": "1/2 = 2/4"},
    }})
    database.homework.insert_one({
        "tutor_id": users["tutor"]["_id"], "student_id": users["student"]["_id"],
        "title": "Fraction practice", "instructions": "Show equivalent fractions",
        "due_on": first["start_at"].date().isoformat(), "created_at": first["start_at"],
        "submission_notes": "Explained two examples", "submitted_at": first["start_at"],
        "grade": "Good", "marking_feedback": "Check the third example", "marked_at": first["start_at"],
        "marked_submission_at": first["start_at"],
    })
    assert post(tutor, f"/lessons/{first['_id']}/outcome", status="completed",
                parent_feedback="Understood equivalent fractions", student_feedback="Clear working").status_code == 303
    assert post(tutor, f"/lessons/{second['_id']}/outcome", status="did_not_attend").status_code == 303
    assert post(tutor, "/invoices", parent_id=str(users["parent"]["_id"])).status_code == 303
    invoice = database.invoices.find_one({})
    captured = {}

    def draft(kind, system, context, images):
        captured["kind"] = kind
        captured["system"] = system
        captured["images"] = images
        captured.update(context)
        return {"email_feedback": "Draft for review"}

    monkeypatch.setattr("portal.ai.completion", draft)
    response = post(tutor, f"/invoices/{invoice['_id']}/generate-feedback")
    assert response.status_code == 200 and response.json == {"email_feedback": "Draft for review"}
    assert len(captured["lessons"]) == 2
    assert captured["lessons"][0]["lesson_plan"] == "Compare fractions"
    assert captured["lessons"][0]["parent_feedback"] == "Understood equivalent fractions"
    assert captured["lessons"][0]["student_feedback"] == "Clear working"
    assert captured["lessons"][0]["start"]
    assert "1/2 = 2/4" in captured["lessons"][0]["whiteboard"]["objects"]
    assert captured["lessons"][0]["whiteboard"]["snapshot_index"] == 1
    assert len(captured["images"]) == 1 and captured["images"][0].startswith("data:image/jpeg;base64,")
    assert captured["homework"][0]["title"] == "Fraction practice"
    assert captured["homework"][0]["submission_notes"] == "Explained two examples"
    assert captured["homework"][0]["marking_feedback"] == "Check the third example"
    assert captured["homework"][0]["marking_is_current"] is True
    assert captured["kind"] == "invoice_feedback"
    assert 'student "Student"' in captured["system"]
    for phrase in ("all the lessons", "all topics", "whiteboard", "homework", "strengths", "weaknesses", "future"):
        assert phrase in captured["system"]
    assert captured["lessons"][1]["status"] == "did_not_attend"
    editor = tutor.get(f"/invoices/{invoice['_id']}/edit").get_data(as_text=True)
    assert "1/2 = 2/4" in editor and "Fraction practice" in editor and "Check the third example" in editor
    assert database.invoices.find_one({"_id": invoice["_id"]})["email_feedback"] == invoice["email_feedback"]


def test_invoice_email_uses_saved_invoice_timezone(app, database, users):
    from portal.billing import invoice_message
    from test_portal import lesson_record

    database.users.update_one({"_id": users["tutor"]["_id"]}, {"$set": {
        "preferences.timezone": "Australia/Sydney", "preferences.time_format": "24",
    }})
    tutor = sign_in(app, users["tutor"])
    lesson = lesson_record(database, users, "student", datetime(2026, 12, 1, 5, 0, tzinfo=UTC))
    assert post(tutor, f"/lessons/{lesson['_id']}/outcome", status="completed",
                parent_feedback="Practised equations").status_code == 303
    assert post(tutor, "/invoices", parent_id=str(users["parent"]["_id"])).status_code == 303
    invoice = database.invoices.find_one({})
    assert invoice["timezone"] == "Australia/Sydney" and invoice["time_format"] == "24"
    with app.app_context():
        plain = invoice_message(invoice).get_body(preferencelist=("plain",)).get_content()
    assert "Lesson times (Australia/Sydney)" in plain
    assert "01 Dec 2026 · 16:00 to 17:00" in plain
