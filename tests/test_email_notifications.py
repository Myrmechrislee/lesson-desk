from datetime import timedelta
import smtplib
import pytest

from bson import ObjectId

from portal.billing import deliver_next
from portal.core import now
from portal.email_notifications import deliver_next_homework, send_homework, sync_onboarding
from portal.lesson_reminders import deliver_next_reminder, enqueue_reminders
from portal.onboarding import enqueue_onboarding
from test_email_delivery import create_invoice
from test_portal import app, database, users, lesson_record, post, sign_in


@pytest.mark.parametrize("role, choices", [
    ("tutor", ("weekly_lessons", "daily_lessons", "homework_submitted")),
    ("parent", ("weekly_lessons", "daily_lessons", "invoices", "homework_assigned")),
    ("student", ("weekly_lessons", "daily_lessons", "homework_assigned")),
])
def test_email_settings_default_to_on_and_save_independently(app, database, users, role, choices):
    client = sign_in(app, users[role])
    page = client.get("/settings").get_data(as_text=True)
    for key in choices:
        assert f'name="{key}" value="yes" checked' in page
    assert post(client, "/settings/email", weekly_lessons="yes").status_code == 303
    saved = database.users.find_one({"_id": users[role]["_id"]})
    assert saved["preferences"]["email_notifications"] == {key: key == "weekly_lessons" for key in choices}
    page = client.get("/settings").get_data(as_text=True)
    assert 'name="weekly_lessons" value="yes" checked' in page
    for key in choices[1:]:
        assert f'name="{key}" value="yes" checked' not in page
    assert post(client, "/settings", timezone="Asia/Shanghai", time_format="24").status_code == 303
    assert database.users.find_one({"_id": users[role]["_id"]})["preferences"]["email_notifications"] == saved["preferences"]["email_notifications"]


def test_admin_has_no_optional_email_choices(app, users):
    admin = sign_in(app, users["admin"])
    assert b"Save email preferences" not in admin.get("/settings").data
    assert post(admin, "/settings/email", invoices="yes").status_code == 400


def assign(app, users):
    tutor = sign_in(app, users["tutor"])
    lesson = lesson_record(app.extensions["db"], users, "student", now() - timedelta(days=2))
    assert post(tutor, "/homework/new", student_id=str(users["student"]["_id"]),
                lesson_id=str(lesson["_id"]), title="Fractions", instructions="Show your work").status_code == 303
    return app.extensions["db"].homework.find_one({})["_id"]


def test_homework_assignment_and_submission_are_visible_and_emailed(app, database, users, monkeypatch):
    homework_id = assign(app, users)
    pending = list(database.email_notifications.find({"kind": "homework assigned"}))
    assert {row["recipient"] for row in pending} == {users["student"]["email"], users["parent"]["email"]}
    assert all(row["state"] == "queued" for row in pending)
    assert database.notifications.count_documents({"kind": "homework", "user_id": users["student"]["_id"]}) == 1
    assert database.notifications.count_documents({"kind": "homework", "user_id": users["parent"]["_id"]}) == 1

    admin = sign_in(app, users["admin"])
    page = admin.get("/admin/email-notifications?state=pending")
    assert page.status_code == 200
    assert b"Homework assigned: Fractions" in page.data
    assert users["parent"]["email"].encode() in page.data
    for role in ("tutor", "parent", "student"):
        assert sign_in(app, users[role]).get("/admin/email-notifications").status_code == 403

    student = sign_in(app, users["student"])
    notice = database.notifications.find_one({"kind": "homework", "user_id": users["student"]["_id"]})
    assert post(student, f"/notifications/{notice['_id']}/read").status_code == 303
    assert database.notifications.find_one({"_id": notice["_id"]})["read_at"]

    path = f"/homework/{homework_id}/submit"
    assert post(student, path, submission_notes="My answers").status_code == 303
    first = database.homework.find_one({"_id": homework_id})["submitted_at"]
    assert post(student, path, submission_notes="My answers").status_code == 303
    assert database.homework.find_one({"_id": homework_id})["submitted_at"] == first
    assert database.email_notifications.count_documents({"kind": "homework submitted"}) == 1
    assert database.notifications.count_documents({"kind": "homework", "user_id": users["tutor"]["_id"]}) == 1

    sent = []
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")
    monkeypatch.setattr("portal.email_notifications.send_homework", lambda job, contents: sent.append(contents))
    with app.app_context():
        while deliver_next_homework():
            pass
    assert {contents[0] for contents in sent} == {
        users["student"]["email"], users["parent"]["email"], users["tutor"]["email"],
    }
    assert any("has submitted Fractions" in contents[2] for contents in sent)
    assert database.email_notifications.count_documents({"state": "sent"}) == 3
    assert b"Homework submitted: Fractions" in admin.get("/admin/email-notifications?state=sent").data


def test_homework_opt_out_applies_to_queued_mail_and_new_submissions(app, database, users, monkeypatch):
    homework_id = assign(app, users)
    student = sign_in(app, users["student"])
    tutor = sign_in(app, users["tutor"])
    assert post(student, "/settings/email", weekly_lessons="yes", daily_lessons="yes").status_code == 303
    assert post(tutor, "/settings/email", weekly_lessons="yes", daily_lessons="yes").status_code == 303
    sent = []
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")
    monkeypatch.setattr("portal.email_notifications.send_homework", lambda job, contents: sent.append(contents))
    with app.app_context():
        while deliver_next_homework():
            pass
    assert [address for address, _, _ in sent] == [users["parent"]["email"]]
    assert database.email_notifications.count_documents({"kind": "homework assigned", "state": "skipped"}) == 1
    assert post(student, f"/homework/{homework_id}/submit", submission_notes="Finished").status_code == 303
    assert database.email_notifications.count_documents({"kind": "homework submitted"}) == 0
    assert database.notifications.count_documents({"kind": "homework", "user_id": users["tutor"]["_id"]}) == 1


def test_invoice_opt_out_and_admin_html_preview(app, database, users, monkeypatch):
    invoice = create_invoice(app, database, users)
    parent = sign_in(app, users["parent"])
    tutor = sign_in(app, users["tutor"])
    admin = sign_in(app, users["admin"])
    assert post(parent, "/settings/email", weekly_lessons="yes", daily_lessons="yes", homework_assigned="yes").status_code == 303
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")
    monkeypatch.setattr("portal.billing.send_invoice", lambda row: pytest.fail("Opted-out parent received an invoice email"))
    with app.app_context():
        assert deliver_next()
    assert database.invoices.find_one({"_id": invoice["_id"]})["delivery"]["state"] == "skipped"
    assert database.email_notifications.find_one({"kind": "invoice"})["state"] == "skipped"
    assert post(parent, "/settings/email", weekly_lessons="yes", daily_lessons="yes", invoices="yes", homework_assigned="yes").status_code == 303
    assert post(tutor, f"/invoices/{invoice['_id']}/resend").status_code == 303
    monkeypatch.setattr("portal.billing.send_invoice", lambda row: None)
    with app.app_context():
        assert deliver_next()
    notice = database.email_notifications.find_one({"kind": "invoice", "state": "sent"})
    path = f"/admin/email-notifications/{notice['_id']}"
    assert b"HTML email" in admin.get(path).data
    html = admin.get(path + "/html")
    assert html.status_code == 200 and invoice["number"].encode() in html.data
    assert "frame-ancestors 'self'" in html.headers["Content-Security-Policy"]
    database.invoices.update_one({"_id": invoice["_id"]}, {"$set": {"total_cents": 999999}})
    assert admin.get(path + "/html").data == html.data
    assert parent.get(path).status_code == 403
    assert parent.get(path + "/html").status_code == 403
    assert admin.get("/admin/email-notifications/bad-id").status_code == 404


def test_homework_mail_skips_stale_family_links_and_old_submissions(app, database, users, monkeypatch):
    homework_id = assign(app, users)
    student = sign_in(app, users["student"])
    path = f"/homework/{homework_id}/submit"
    assert post(student, path, submission_notes="First answer").status_code == 303
    assert post(student, path, action="save", submission_notes="Draft revision").status_code == 303
    database.users.update_one({"_id": users["student"]["_id"]}, {"$set": {"parent_id": users["other_parent"]["_id"]}})
    sent = []
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")
    monkeypatch.setattr("portal.email_notifications.send_homework", lambda job, contents: sent.append(contents))
    with app.app_context():
        while deliver_next_homework():
            pass
    assert {contents[0] for contents in sent} == {users["student"]["email"]}
    assert database.email_notifications.count_documents({"state": "skipped"}) == 2
    assert post(student, path, submission_notes="Revised answer").status_code == 303
    with app.app_context():
        assert deliver_next_homework()
    assert sent[-1][0] == users["tutor"]["email"]


def test_invoice_reminder_and_onboarding_history_includes_resends(app, database, users, monkeypatch):
    invoice = create_invoice(app, database, users)
    invoice_rows = list(database.email_notifications.find({"kind": "invoice"}))
    assert len(invoice_rows) == 1 and invoice_rows[0]["state"] == "queued"
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")
    monkeypatch.setattr("portal.billing.send_invoice", lambda row: None)
    with app.app_context():
        assert deliver_next()
    assert database.email_notifications.find_one({"_id": invoice_rows[0]["_id"]})["state"] == "sent"

    tutor = sign_in(app, users["tutor"])
    assert post(tutor, f"/invoices/{invoice['_id']}/resend").status_code == 303
    invoice_rows = list(database.email_notifications.find({"kind": "invoice"}))
    assert {row["state"] for row in invoice_rows} == {"sent", "queued"}

    lesson_record(database, users, "student", now() + timedelta(hours=2))
    with app.app_context():
        enqueue_reminders()
    assert database.email_notifications.count_documents({"kind": "lesson reminder", "state": "queued"}) == 3
    monkeypatch.setattr("portal.lesson_reminders.send_reminder", lambda job, contents: None)
    with app.app_context():
        while deliver_next_reminder():
            pass
        enqueue_onboarding(users["parent"]["_id"])
    assert database.email_notifications.count_documents({"kind": "lesson reminder", "state": "sent"}) == 3
    assert database.email_notifications.count_documents({"kind": "onboarding", "state": "queued"}) == 1
    page = sign_in(app, users["admin"]).get("/admin/email-notifications")
    assert b"Lesson invoice" in page.data and b"Lesson reminder" in page.data and b"Welcome to Lesson Desk" in page.data
    assert b"/setup" not in page.data


def test_homework_mail_uses_configured_sender_and_retry_limit(app, database, users, monkeypatch):
    homework_id = assign(app, users)
    app.config.update(SMTP_HOST="", MAIL_FROM="")
    with app.app_context():
        assert not deliver_next_homework()
    assert database.email_notifications.count_documents({"attempts": 0, "state": "queued"}) == 2

    sent = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def send_message(self, message, *, from_addr, to_addrs):
            sent.append((message, from_addr, to_addrs))

        def close(self):
            pass

    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="Lesson Desk <mail@example.test>")
    monkeypatch.setattr("portal.email_notifications.smtplib.SMTP", SMTP)
    with app.app_context():
        send_homework({"_id": ObjectId()}, (users["parent"]["email"], "Homework assigned: Fractions", "Read the assignment."))
    message, envelope_from, envelope_to = sent[0]
    assert message["From"] == "Lesson Desk <mail@example.test>"
    assert message["Reply-To"] == message["From"]
    assert envelope_from == "mail@example.test" and envelope_to == [users["parent"]["email"]]
    assert message["Subject"] == "Homework assigned: Fractions"

    def fail(*args):
        raise smtplib.SMTPDataError(451, b"Temporary failure")

    monkeypatch.setattr("portal.email_notifications.send_homework", fail)
    for _ in range(3):
        database.email_notifications.update_many({"resource_id": homework_id}, {"$set": {"next_at": now() - timedelta(seconds=1)}})
        with app.app_context():
            while deliver_next_homework():
                pass
    assert database.email_notifications.count_documents({"state": "failed", "attempts": 3}) == 2
    assert database.email_notifications.count_documents({"state": "failed", "reason": {"$regex": "Temporary failure"}}) == 2


def test_onboarding_history_keeps_recipient_after_account_deletion(app, database, users):
    with app.app_context():
        enqueue_onboarding(users["parent"]["_id"])
    job = database.onboarding_deliveries.find_one({})
    database.users.delete_one({"_id": users["parent"]["_id"]})
    with app.app_context():
        sync_onboarding(job)
    history = database.email_notifications.find_one({"kind": "onboarding"})
    assert history["recipient"] == users["parent"]["email"]


def test_homework_parent_access_is_rechecked_after_smtp_connect(app, database, users, monkeypatch):
    assign(app, users)
    database.email_notifications.update_one({"recipient_id": users["student"]["_id"]},
                                            {"$set": {"next_at": now() + timedelta(hours=1)}})
    database.email_notifications.update_one({"recipient_id": users["parent"]["_id"]},
                                            {"$set": {"next_at": now() - timedelta(seconds=1)}})
    app.config.update(SMTP_HOST="smtp.example.test", MAIL_FROM="lessons@example.test")

    class SMTP:
        def __init__(self, *args, **kwargs):
            database.users.update_one({"_id": users["student"]["_id"]},
                                      {"$set": {"parent_id": users["other_parent"]["_id"]}})

        def send_message(self, *args, **kwargs):
            raise AssertionError("A former parent must not receive homework mail")

        def close(self):
            pass

    monkeypatch.setattr("portal.email_notifications.smtplib.SMTP", SMTP)
    with app.app_context():
        assert deliver_next_homework()
    job = database.email_notifications.find_one({"recipient_id": users["parent"]["_id"]})
    assert job["state"] == "skipped"


def test_username_only_student_gets_in_app_alert_and_parent_email(app, database, users):
    database.users.update_one({"_id": users["student"]["_id"]}, {"$unset": {"email": ""}})
    assign(app, users)
    assert database.notifications.count_documents({"kind": "homework", "user_id": users["student"]["_id"]}) == 1
    addresses = [row["recipient"] for row in database.email_notifications.find({"kind": "homework assigned"})]
    assert addresses == [users["parent"]["email"]]
