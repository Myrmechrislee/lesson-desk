from datetime import UTC, datetime, timedelta

from bson import ObjectId

from portal.billing import invoice_message
from portal.core import now, today
from portal.lesson_titles import next_default_title
from portal.planning import schedule_progress, validate_plan
from portal.recurring import maintain_series
from test_booking_workflows import booking
from test_portal import app, database, users, lesson_record, post, sign_in


def test_numbering_keeps_a_full_length_goal_title():
    class Lessons:
        titles = []

        def find(self, *_args, **_kwargs):
            return ({"title": title} for title in self.titles)

    class Database:
        lessons = Lessons()

    base = "x" * 300
    assert next_default_title(Database(), None, None, base) == base
    Database.lessons.titles.append(base)
    assert next_default_title(Database(), None, None, base) == "x" * 298 + " 2"
    Database.lessons.titles.append("x" * 298 + " 2")
    assert next_default_title(Database(), None, None, base) == "x" * 298 + " 3"


def test_goal_progress_reports_how_many_goals_ahead_or_behind(app):
    with app.app_context():
        plan = validate_plan({"version": 1, "title": "Algebra", "body": "", "goals": [
            {"title": "First", "due_at": "2030-01-01", "completed": False},
            {"title": "Second", "due_at": "2030-01-02", "completed": False},
            {"title": "Third", "due_at": "2030-01-10", "completed": False},
        ]})
        reference = datetime(2030, 1, 3, tzinfo=UTC)
        assert schedule_progress(plan, reference) == {
            "difference": -2, "message": "You are 2 goals behind schedule.",
        }
        for goal in plan["goals"]:
            goal["completed"] = True
        assert schedule_progress(plan, reference) == {
            "difference": 1, "message": "Congratulations! You are 1 goal ahead of schedule.",
        }


def test_automatic_lesson_titles_count_repeated_goals_and_fallback_course_name(app, database, users):
    tutor = sign_in(app, users["tutor"])
    topic = database.enrollments.find_one({"student_id": users["student"]["_id"]})
    database.course_plans.insert_one({"_id": topic["_id"], **validate_plan({
        "version": 1, "title": "Algebra", "body": "", "goals": [
            {"title": "Understanding inequalities", "due_at": "2099-01-01", "completed": False},
        ],
    })})
    form = booking(app, users, title="", auto_title="yes", repeat="count", weeks="3", topic_id=str(topic["_id"]))
    assert post(tutor, "/lessons/new", **form).status_code == 303
    titles = [row["title"] for row in database.lessons.find({"topic_id": topic["_id"]}).sort("start_at", 1)]
    assert titles == ["Understanding inequalities", "Understanding inequalities 2", "Understanding inequalities 3"]
    assert b'data-current-goal="Understanding inequalities 4"' in tutor.get("/lessons/new").data

    sibling_topic = database.enrollments.find_one({"student_id": users["sibling"]["_id"]})
    database.course_plans.insert_one({"_id": sibling_topic["_id"], **validate_plan({
        "version": 1, "title": "Foundations", "body": "", "goals": [],
    })})
    later = booking(app, users, day=datetime.now(UTC).date() + timedelta(days=32),
                    student_id=str(users["sibling"]["_id"]), title="", auto_title="yes", repeat="once",
                    topic_id=str(sibling_topic["_id"]))
    assert post(tutor, "/lessons/new", **later).status_code == 303
    assert database.lessons.find_one({"student_id": users["sibling"]["_id"]})["title"] == "Foundations"


def test_ongoing_lesson_titles_follow_the_new_current_goal(app, database, users):
    tutor = sign_in(app, users["tutor"])
    topic = database.enrollments.find_one({"student_id": users["student"]["_id"]})
    plan = validate_plan({"version": 1, "title": "Algebra", "body": "", "goals": [
        {"title": "Inequalities", "due_at": "2099-01-01", "completed": False},
        {"title": "Quadratics", "due_at": "2099-01-02", "completed": False},
    ]})
    database.course_plans.insert_one({"_id": topic["_id"], **plan})
    assert post(tutor, "/lessons/new", **booking(app, users, title="", auto_title="yes",
                                                 topic_id=str(topic["_id"]))).status_code == 303
    series = database.lesson_series.find_one({})
    before = list(database.lessons.find({"series_id": series["_id"]}).sort("start_at", 1))
    assert before[0]["title"] == "Inequalities" and before[1]["title"] == "Inequalities 2"
    assert post(tutor, f"/course-plans/{topic['_id']}/goals/{plan['goals'][0]['id']}",
                completed="yes").status_code == 303
    with app.app_context():
        maintain_series(scope={"tutor_id": users["tutor"]["_id"]}, until=today() + timedelta(weeks=16))
    after = list(database.lessons.find({"series_id": series["_id"]}).sort("start_at", 1))
    assert len(after) > len(before)
    assert after[len(before)]["title"] == "Quadratics"
    assert after[len(before) + 1]["title"] == "Quadratics 2"


def test_lesson_panel_shows_linked_homework_completion_score_and_feedback(app, database, users):
    tutor = sign_in(app, users["tutor"])
    lesson = lesson_record(database, users, "student", now() + timedelta(days=3))
    other = lesson_record(database, users, "sibling", now() + timedelta(days=4))
    form = {"student_id": str(users["student"]["_id"]), "lesson_id": str(lesson["_id"]),
            "title": "Inequality practice", "instructions": "Solve questions 1–5",
            "include_due": "no", "due_options": "yes"}
    assert post(tutor, "/homework/new", **{key: value for key, value in form.items()
                                            if key != "lesson_id"}).status_code == 400
    assert post(tutor, "/homework/new", **{**form, "lesson_id": str(other["_id"])}).status_code == 400
    assert post(tutor, "/homework/new", **form).status_code == 303
    assignment = database.homework.find_one({})
    assert assignment["lesson_id"] == lesson["_id"]
    path = f"/lessons/{lesson['_id']}"
    parent = sign_in(app, users["parent"])
    assert b"Not completed" in parent.get(path).data
    assert b"Inequality practice" in parent.get(path).data
    assert post(tutor, f"/homework/{assignment['_id']}/marked", complete_without_submission="yes",
                grade="8/10", marking_feedback="Good use of inverse operations.").status_code == 303
    page = parent.get(path).data
    assert b"Completed" in page and b"8/10" in page and b"Good use of inverse operations." in page
    assert b"Inequality practice" not in parent.get(f"/lessons/{other['_id']}").data
    link = f"/homework/{assignment['_id']}/lesson"
    assert post(parent, link, lesson_id=str(lesson["_id"])).status_code == 403
    assert post(tutor, link, lesson_id=str(other["_id"])).status_code == 400
    next_lesson = lesson_record(database, users, "student", now() + timedelta(days=5))
    assert post(tutor, link, lesson_id=str(next_lesson["_id"])).status_code == 303
    assert b"Inequality practice" not in parent.get(path).data
    assert b"Inequality practice" in parent.get(f"/lessons/{next_lesson['_id']}").data


def test_invoice_system_prefix_sequence_and_reference_follow_imported_history(app, database, users):
    database.invoices.insert_one({"_id": ObjectId(), "number": "IS-history", "display_number": "123001",
                                  "reference_number": "42", "source": "invoice-system"})
    tutor = sign_in(app, users["tutor"])
    def invoice_for(student, parent):
        lesson = lesson_record(database, users, student, now() - timedelta(days=2))
        assert post(tutor, f"/lessons/{lesson['_id']}/outcome", status="completed",
                    parent_feedback="Good progress").status_code == 303
        assert post(tutor, "/invoices", parent_id=str(users[parent]["_id"])).status_code == 303
        return database.invoices.find_one({"source": "lesson-desk", "lines.lesson_id": lesson["_id"]})

    first = invoice_for("student", "parent")
    second = invoice_for("sibling", "parent")
    third = invoice_for("other_student", "other_parent")
    assert [(row["number"], row["reference_number"]) for row in (first, second, third)] == [
        ("124001", 43), ("124002", 44), ("125001", 45),
    ]
    assert database.users.find_one({"_id": users["parent"]["_id"]})["invoice_prefix"] == 124
    database.invoices.delete_one({"number": "IS-history"})
    assert b"Ref 0043" in sign_in(app, users["tutor"]).get("/invoices").data
    app.config["MAIL_FROM"] = "billing@example.test"
    with app.app_context():
        message = invoice_message(first)
    assert "Reference: 0043" in message.get_body(preferencelist=("plain",)).get_content()
    assert "Reference</td>" in message.get_body(preferencelist=("html",)).get_content()
