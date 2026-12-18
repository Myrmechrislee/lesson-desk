from io import BytesIO
from datetime import timedelta
from contextlib import contextmanager
import json
from time import monotonic, sleep

from bson import ObjectId
from flask import (
    Blueprint, Response, abort, current_app, flash, g, redirect, render_template,
    request, send_file, session, stream_with_context, url_for,
)
from pymongo.errors import PyMongoError

from .core import Problem, atomic, date_field, db, lock_accounts, now, object_id, people, requires, text_field, zone
from .email_notifications import queue_homework
from .lessons import enrollment_for, tutor_students
from .uploads import (FILE_ACCEPT, MAX_HOMEWORK_BYTES, MAX_HOMEWORK_FILES, homework_bucket,
                      selected_homework_uploads)

bp = Blueprint("homework", __name__)
PHOTO_FIELDS = {"created_at": 1, "homework_id": 1, "kind": 1, "filename": 1, "mimetype": 1, "uploaded_by": 1}


def attachment_query(homework_id, kind="submission"):
    query = {"homework_id": homework_id}
    # Existing photos predate attachment kinds and are student submissions.
    query["kind"] = {"$in": [None, "submission"]} if kind == "submission" else kind
    return query


def photo_rows(homework_id, kind="submission"):
    return list(db().homework_photos.find(attachment_query(homework_id, kind), PHOTO_FIELDS).sort(
        [("created_at", 1), ("_id", 1)],
    ))


def photo_counts(homework_ids):
    groups = db().homework_photos.aggregate([
        {"$match": {"homework_id": {"$in": homework_ids}, "kind": {"$in": [None, "submission"]}}},
        {"$group": {"_id": "$homework_id", "count": {"$sum": 1}}},
    ])
    return {row["_id"]: row["count"] for row in groups}


def assignment_scope(transaction=None):
    role = g.user["role"]
    if role == "parent":
        children = db().users.find(
            {"role": "student", "active": True, "parent_id": g.user["_id"]},
            {"_id": 1}, session=transaction,
        )
        return {"student_id": {"$in": [child["_id"] for child in children]}}
    return {f"{role}_id": g.user["_id"]}


def get_assignment(homework_id, transaction=None):
    assignment = db().homework.find_one({
        "_id": object_id(homework_id), **assignment_scope(transaction),
    }, session=transaction)
    if not assignment:
        abort(404)
    return assignment


def lock_assignment(assignment, transaction):
    roles = {assignment["student_id"]: "student", g.user["_id"]: g.user["role"]}
    lock_accounts(transaction, roles)
    return get_assignment(assignment["_id"], transaction)


@bp.get("/homework")
@requires("tutor", "student", "parent")
def index():
    rows = list(db().homework.find(assignment_scope()).sort("created_at", -1))
    names = people(user_id for row in rows for user_id in (row["tutor_id"], row["student_id"]))
    counts = photo_counts([row["_id"] for row in rows])
    lessons = {row["_id"]: row for row in db().lessons.find(
        {"_id": {"$in": [row["lesson_id"] for row in rows if row.get("lesson_id")]}}, {"title": 1},
    )}
    return render_template("homework.html", assignments=rows, names=names, counts=counts, lessons=lessons)


@bp.get("/homework/new")
@requires("tutor")
def new():
    enrollments, names = tutor_students()
    due_dates = {str(row["student_id"]): next_homework_due(row["student_id"]) for row in enrollments}
    lessons = list(db().lessons.find({"tutor_id": g.user["_id"],
                                      "student_id": {"$in": [row["student_id"] for row in enrollments]},
                                      "status": {"$nin": ["cancelled", "cancelled_late"]}},
                                     {"student_id": 1, "title": 1, "start_at": 1}).sort("start_at", -1))
    default_lessons = {}
    for student_id in {row["student_id"] for row in enrollments}:
        choices = [row for row in lessons if row["student_id"] == student_id]
        upcoming = [row for row in choices if row["start_at"] > now()]
        selected = min(upcoming, key=lambda row: row["start_at"]) if upcoming else (choices[0] if choices else None)
        if selected:
            default_lessons[str(student_id)] = str(selected["_id"])
    selected_lesson = request.args.get("lesson_id", "")
    selected_student = next((str(row["student_id"]) for row in lessons
                             if str(row["_id"]) == selected_lesson), "")
    return render_template("homework_new.html", enrollments=enrollments, names=names,
                           lessons=lessons, default_lessons=default_lessons, selected_lesson=selected_lesson,
                           selected_student=selected_student,
                           due_dates=due_dates, file_accept=FILE_ACCEPT)


def next_homework_due(student_id, transaction=None):
    lesson = db().lessons.find_one({
        "tutor_id": g.user["_id"], "student_id": student_id,
        "status": "scheduled", "start_at": {"$gt": now()},
    }, {"start_at": 1}, sort=[("start_at", 1)], session=transaction)
    if not lesson:
        return None
    # A date is due at the end of that day, so use the day before the lesson.
    # A lesson later today still gets yesterday's date rather than a deadline
    # after the lesson has started.
    return (lesson["start_at"].astimezone(zone()).date() - timedelta(days=1)).isoformat()



def save_attachments(assignment, contents, kind, transaction):
    if not contents:
        return
    existing = list(db().homework_photos.find({"homework_id": assignment["_id"]},
                                             {"upload_size": 1, "size": 1}, session=transaction))
    if len(existing) + len(contents) > MAX_HOMEWORK_FILES:
        raise Problem("An assignment can have up to 100 files.", 413)
    used = sum(item.get("upload_size", item.get("size", 0)) for item in existing)
    if used + sum(item["upload_size"] for item in contents) > MAX_HOMEWORK_BYTES:
        raise Problem("An assignment can have up to 500 MB of files.", 413)
    timestamp = now()
    db().homework_photos.insert_many([
        {
            "homework_id": assignment["_id"], "tutor_id": assignment["tutor_id"],
            "created_at": timestamp, "uploaded_by": g.user["_id"], "kind": kind, **content,
        }
        for content in contents
    ], session=transaction)


@contextmanager
def staged_homework_uploads(*fields, required=True):
    contents = selected_homework_uploads(*fields, required=required)
    bucket = homework_bucket(db())
    staged = []
    try:
        for content in contents:
            owned_stream = content.pop("owned_stream", False)
            stream = content.pop("stream", None)
            if stream is None:
                continue
            blob_id = ObjectId()
            try:
                bucket.upload_from_stream_with_id(blob_id, content["filename"], stream)
            finally:
                if owned_stream:
                    stream.close()
            content["blob_id"] = blob_id
            staged.append(blob_id)
        yield contents
    except Exception:
        for blob_id in staged:
            bucket.delete(blob_id)
        raise
    finally:
        for content in contents:
            if content.pop("owned_stream", False):
                content.pop("stream").close()


def notify_homework(assignment, recipients, message, email_kind, transaction, *, submitted_at=None):
    timestamp = now()
    recipients = {user["_id"]: user for user in recipients if user and user.get("active")}
    if not recipients:
        return
    db().notifications.insert_many([{
        "user_id": user["_id"], "kind": "homework", "target_id": assignment["_id"],
        "created_at": timestamp, "read_at": None, "message": message,
    } for user in recipients.values()], session=transaction)
    for user in recipients.values():
        queue_homework(assignment, user, email_kind, session=transaction, submitted_at=submitted_at)


@bp.post("/homework/new")
@requires("tutor")
def create():
    tutor_id = g.user["_id"]
    student_id = object_id(request.form.get("student_id"))
    if tutor_id == student_id:
        raise Problem("Choose a student account.")
    title = text_field(request.form, "title", "a homework title", limit=100, required=True)
    instructions = text_field(request.form, "instructions", "homework instructions", limit=4000, required=True)
    due = request.form.get("due", "")
    include_due = request.form.get("include_due", "yes") == "yes"
    # The hidden marker distinguishes an unchecked checkbox from older forms.
    if request.form.get("due_options") == "yes":
        include_due = request.form.get("include_due") == "yes"
    due_on = date_field(due).isoformat() if due and include_due else None
    if not request.form.get("lesson_id"):
        raise Problem("Choose a lesson for this homework.")
    requested_lesson_id = object_id(request.form["lesson_id"])
    def assign(transaction):
        lock_accounts(transaction, {tutor_id: "tutor", student_id: "student"})
        enrollment_for(tutor_id, student_id, transaction)
        lesson = db().lessons.find_one({"_id": requested_lesson_id, "tutor_id": tutor_id,
                                        "student_id": student_id,
                                        "status": {"$nin": ["cancelled", "cancelled_late"]}},
                                       {"_id": 1}, session=transaction)
        if not lesson:
            raise Problem("Choose a lesson for this student and tutor.")
        assignment = {
            "tutor_id": tutor_id, "student_id": student_id, "title": title,
            "lesson_id": lesson["_id"],
            "instructions": instructions,
            "due_on": (due_on or next_homework_due(student_id, transaction)) if include_due else None,
            "created_at": now(),
        }
        assignment["_id"] = db().homework.insert_one(assignment, session=transaction).inserted_id
        save_attachments(assignment, contents, "assignment", transaction)
        student = db().users.find_one({"_id": student_id, "active": True}, session=transaction)
        parent = db().users.find_one({"_id": student.get("parent_id"), "role": "parent", "active": True}, session=transaction) if student.get("parent_id") else None
        notify_homework(assignment, [student, parent], f"Homework assigned: {title}.",
                        "homework assigned", transaction)
        return assignment["_id"]

    with staged_homework_uploads("files", required=False) as contents:
        homework_id = atomic(assign)
    flash("Homework assigned.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.get("/homework/<homework_id>")
@requires("tutor", "student", "parent")
def detail(homework_id):
    assignment = get_assignment(homework_id)
    names = people((assignment["student_id"], assignment["tutor_id"]))
    lesson = db().lessons.find_one({"_id": assignment["lesson_id"], "tutor_id": assignment["tutor_id"],
                                    "student_id": assignment["student_id"]}, {"title": 1}) if assignment.get("lesson_id") else None
    lesson_choices = list(db().lessons.find({"tutor_id": assignment["tutor_id"],
                                             "student_id": assignment["student_id"],
                                             "status": {"$nin": ["cancelled", "cancelled_late"]}},
                                            {"title": 1, "start_at": 1}).sort("start_at", -1)) if g.user["role"] == "tutor" else []
    return render_template(
        "homework_detail.html", assignment=assignment, names=names,
        lesson=lesson, lesson_choices=lesson_choices,
        photos=photo_rows(assignment["_id"]), resources=photo_rows(assignment["_id"], "assignment"),
        marked=photo_rows(assignment["_id"], "marked"), file_accept=FILE_ACCEPT,
    )



@bp.post("/homework/<homework_id>/lesson")
@requires("tutor")
def link_lesson(homework_id):
    assignment = get_assignment(homework_id)
    lesson_id = object_id(request.form.get("lesson_id"))

    def save(transaction):
        current = lock_assignment(assignment, transaction)
        lesson = db().lessons.find_one({"_id": lesson_id, "tutor_id": current["tutor_id"],
                                        "student_id": current["student_id"],
                                        "status": {"$nin": ["cancelled", "cancelled_late"]}},
                                       {"_id": 1}, session=transaction)
        if not lesson:
            raise Problem("Choose a lesson for this student and tutor.")
        db().homework.update_one({"_id": current["_id"]}, {"$set": {"lesson_id": lesson_id}},
                                 session=transaction)

    atomic(save)
    flash("Homework lesson updated.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.post("/homework/<homework_id>/photos")
@bp.post("/homework/<homework_id>/files")
@requires("student", "parent", "tutor")
def upload(homework_id):
    assignment = get_assignment(homework_id)
    def save(transaction):
        current = lock_assignment(assignment, transaction)
        save_attachments(current, contents, "submission", transaction)
        db().homework.update_one({"_id": current["_id"]}, {"$unset": {"submitted_at": "", "submission_source": ""}}, session=transaction)

    with staged_homework_uploads("files", "photos") as contents:
        atomic(save)
    flash("Work uploaded. Submit completed homework when it is ready for marking.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.post("/homework/<homework_id>/submit")
@requires("student", "parent", "tutor")
def submit(homework_id):
    assignment = get_assignment(homework_id)
    notes = text_field(request.form, "submission_notes", "homework notes", limit=4000)
    action = request.form.get("action", "submit")
    source = "tutor" if g.user["role"] == "tutor" else "family"
    if action not in {"save", "submit"}:
        raise Problem("Choose whether to save notes or submit completed homework.")

    def save(transaction):
        current = lock_assignment(assignment, transaction)
        if action == "submit" and not notes and not db().homework_photos.find_one(
            attachment_query(current["_id"]), {"_id": 1}, session=transaction,
        ):
            raise Problem("Upload your work or write homework notes before submitting.")
        update = {"$set": {"submission_notes": notes, "submitted_by": g.user["_id"]}}
        new_submission = action == "submit" and (
            not current.get("submitted_at") or current.get("submission_source") != source
            or current.get("submission_notes") != notes
        )
        if action == "submit":
            submitted_at = now() if new_submission else current["submitted_at"]
            update["$set"]["submitted_at"] = submitted_at
            update["$set"]["submission_source"] = source
        else:
            update["$unset"] = {"submitted_at": "", "submission_source": ""}
        db().homework.update_one({"_id": current["_id"]}, update, session=transaction)
        if new_submission and source == "family":
            tutor = db().users.find_one({"_id": current["tutor_id"], "role": "tutor", "active": True}, session=transaction)
            student = db().users.find_one({"_id": current["student_id"]}, {"name": 1}, session=transaction)
            notify_homework(current, [tutor],
                            f"{student['name'] if student else 'Student'} submitted homework: {current['title']}.",
                            "homework submitted", transaction, submitted_at=submitted_at)

    atomic(save)
    flash("Completed homework submitted for marking." if action == "submit" else "Homework notes saved.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.post("/homework/<homework_id>/marked")
@requires("tutor")
def return_marked(homework_id):
    assignment = get_assignment(homework_id)
    feedback = text_field(request.form, "marking_feedback", "homework feedback", limit=4000)
    grade = text_field(request.form, "grade", "a grade", limit=100)
    complete_without_submission = request.form.get("complete_without_submission") == "yes"

    def save(transaction):
        current = lock_assignment(assignment, transaction)
        timestamp = now()
        completion = {}
        if not current.get("submitted_at"):
            if not complete_without_submission:
                raise Problem("Select completed offline to mark this homework without a student or parent submission.", 409)
            completion = {"submitted_at": timestamp, "submitted_by": g.user["_id"], "submission_source": "tutor_override"}
        save_attachments(current, contents, "marked", transaction)
        db().homework.update_one({"_id": current["_id"]}, {"$set": {
            **completion, "marked_at": timestamp, "marked_by": g.user["_id"],
            "marked_submission_at": current.get("submitted_at") or timestamp,
            "marking_feedback": feedback, "grade": grade,
        }}, session=transaction)

    with staged_homework_uploads("files", required=False) as contents:
        atomic(save)
    flash("Homework marked as completed.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.post("/homework/<homework_id>/photos/<photo_id>/delete")
@bp.post("/homework/<homework_id>/files/<photo_id>/delete")
@requires("student", "parent", "tutor")
def delete_file(homework_id, photo_id):
    assignment = get_assignment(homework_id)
    item_id = object_id(photo_id)

    def remove(transaction):
        current = lock_assignment(assignment, transaction)
        if g.user["role"] == "tutor":
            item = db().homework_photos.find_one({
                "_id": item_id, **attachment_query(current["_id"]),
            }, {"uploaded_by": 1}, session=transaction)
            if item and item.get("uploaded_by") != g.user["_id"]:
                abort(403)
        item = db().homework_photos.find_one_and_delete({
            "_id": item_id, **attachment_query(current["_id"]),
        }, session=transaction)
        if not item:
            abort(404)
        db().homework.update_one({"_id": current["_id"]}, {"$unset": {"submitted_at": "", "submission_source": ""}}, session=transaction)
        return item.get("blob_id")

    blob_id = atomic(remove)
    if blob_id:
        homework_bucket(db()).delete(blob_id)
    flash("Uploaded file removed. Submit completed homework again when it is ready.")
    return redirect(url_for("homework.detail", homework_id=homework_id), code=303)


@bp.get("/homework/<homework_id>/photos/<photo_id>")
@bp.get("/homework/<homework_id>/files/<photo_id>")
@requires("tutor", "student", "parent")
def photo(homework_id, photo_id):
    assignment = get_assignment(homework_id)
    item = db().homework_photos.find_one({
        "_id": object_id(photo_id), "homework_id": assignment["_id"],
    }, {"data": 1, "blob_id": 1, "filename": 1, "mimetype": 1})
    if not item:
        abort(404)
    mimetype = item.get("mimetype", "image/jpeg")
    source = BytesIO(item["data"]) if "data" in item else homework_bucket(db()).open_download_stream(item["blob_id"])
    return send_file(
        source, mimetype=mimetype, download_name=item.get("filename", "homework-photo.jpg"),
        as_attachment=mimetype != "image/jpeg",
    )


def event_stream(event_name, match, snapshot):
    tutor_id = g.user["_id"]
    auth_expires_at = session.get("auth_expires_at", 0)
    database = db()

    def event():
        return f"event: {event_name}\ndata: {json.dumps(snapshot(), ensure_ascii=True)}\n\n"

    def still_authorized():
        return now().timestamp() < auth_expires_at and database.users.find_one(
            {"_id": tutor_id, "role": "tutor", "active": True}, {"_id": 1},
        )

    @stream_with_context
    def stream():
        deadline = monotonic() + 27
        yield "retry: 1500\n\n"
        try:
            pipeline = [
                {"$match": {"$or": [
                    {"operationType": {"$in": ["insert", "replace", "update"]}, **match},
                    # Deletes have no fullDocument; refresh this tutor's authorized snapshot.
                    {"operationType": "delete"},
                ]}},
                {"$project": {"_id": 1, "fullDocument.homework_id": 1}},
            ]
            with database.homework_photos.watch(pipeline, max_await_time_ms=1200) as changes:
                yield event()
                heartbeat = monotonic() + 8
                while monotonic() < deadline:
                    change = changes.try_next()
                    if change or monotonic() >= heartbeat:
                        if not still_authorized():
                            return
                        heartbeat = monotonic() + 8
                        yield event() if change else ": keepalive\n\n"
        except PyMongoError:
            current_app.logger.warning("Homework change stream disconnected. Using periodic refresh.")
            while monotonic() < deadline and still_authorized():
                yield event()
                sleep(3)

    return Response(stream(), mimetype="text/event-stream", headers={"X-Accel-Buffering": "no"})


@bp.get("/homework/live")
@requires("tutor")
def live():
    tutor_id = g.user["_id"]

    def snapshot():
        ids = [row["_id"] for row in db().homework.find({"tutor_id": tutor_id}, {"_id": 1})]
        counts = photo_counts(ids)
        return {str(assignment_id): counts.get(assignment_id, 0) for assignment_id in ids}

    return event_stream("counts", {"fullDocument.tutor_id": tutor_id}, snapshot)


@bp.get("/homework/<homework_id>/live")
@requires("tutor")
def live_photos(homework_id):
    assignment = get_assignment(homework_id)

    def snapshot():
        return [
            {
                "id": str(row["_id"]), "filename": row.get("filename", "Homework photo"),
                "is_image": row.get("mimetype", "image/jpeg") == "image/jpeg",
                "url": url_for("homework.photo", homework_id=homework_id, photo_id=row["_id"]),
            }
            for row in photo_rows(assignment["_id"])
        ]

    return event_stream("photos", {"fullDocument.homework_id": assignment["_id"]}, snapshot)
