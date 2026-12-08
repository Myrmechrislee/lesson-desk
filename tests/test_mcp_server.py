import asyncio
import hashlib
import json
from datetime import timedelta

from mcp import Client

from portal.core import now
from portal.mcp_server import create_server
from test_portal import app, database, users, lesson_record


def result_text(result):
    return json.dumps(result.model_dump(mode="json"), ensure_ascii=False)


def test_mcp_tools_use_account_token_and_existing_lesson_rules(app, database, users):
    issued = app.test_cli_runner().invoke(args=["issue-mcp-token", "--email", users["tutor"]["email"]])
    assert issued.exit_code == 0
    token = next(line.split(": ", 1)[1] for line in issued.output.splitlines() if line.startswith("Token (shown once): "))
    token_id = next(line.split(": ", 1)[1] for line in issued.output.splitlines() if line.startswith("Token ID: "))
    stored = database.mcp_tokens.find_one({"_id": token_id})
    assert stored["hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(stored)
    lesson = lesson_record(database, users, "student", now() - timedelta(days=2))
    server = create_server(app, token=token)

    async def run():
        async with Client(server) as client:
            listed = await client.list_tools()
            names = {tool.name for tool in listed.tools}
            assert {"list_students_and_parents", "get_lesson", "set_lesson_status",
                    "get_availability", "save_course_plan", "create_invoice",
                    "update_invoice", "list_notifications"} <= names
            directory = await client.call_tool("list_students_and_parents")
            assert not directory.is_error and "student@example.test" in result_text(directory)
            missing_feedback = await client.call_tool("set_lesson_status", {
                "lesson_id": str(lesson["_id"]), "status": "completed",
            })
            assert missing_feedback.is_error and "feedback" in result_text(missing_feedback).lower()
            completed = await client.call_tool("set_lesson_status", {
                "lesson_id": str(lesson["_id"]), "status": "completed", "parent_feedback": "Strong progress",
            })
            assert not completed.is_error and "Strong progress" in result_text(completed)
            created = await client.call_tool("create_invoice", {"parent_id": str(users["parent"]["_id"])})
            assert not created.is_error and "Strong progress" in result_text(created)
            invoice = database.invoices.find_one({})
            edited = await client.call_tool("update_invoice", {
                "invoice_id": str(invoice["_id"]), "expected_revision": 0,
                "patch": {"email_feedback": "Progress report for the parent.", "manual_lesson": {
                    "reference_index": 0, "start": "2026-12-01T15:00",
                    "end": "2026-12-01T16:00", "amount": "15.00",
                }, "manual_lessons": [{
                    "reference_index": 0, "start": "2026-12-02T15:00",
                    "end": "2026-12-02T16:00", "amount": "20.00",
                }]},
            })
            assert not edited.is_error and "Progress report for the parent." in result_text(edited)
            saved = database.invoices.find_one({"_id": invoice["_id"]})
            assert saved["total_cents"] == 10000
            assert [(line["student"], line["topic"]) for line in saved["lines"][1:]] == [
                (saved["lines"][0]["student"], saved["lines"][0].get("topic", ""))] * 2
            assert all("lesson_id" not in line for line in saved["lines"][1:])
            parent_issued = app.test_cli_runner().invoke(args=["issue-mcp-token", "--email", users["parent"]["email"]])
            assert parent_issued.exit_code == 0
            parent_token = next(line.split(": ", 1)[1] for line in parent_issued.output.splitlines()
                                if line.startswith("Token (shown once): "))
            async with Client(create_server(app, token=parent_token)) as parent_client:
                hidden = await parent_client.call_tool("get_invoice", {"invoice_id": str(invoice["_id"])})
                assert hidden.is_error
                empty = await parent_client.call_tool("list_invoices")
                assert not empty.is_error and str(invoice["_id"]) not in result_text(empty)
            topic = database.enrollments.find_one({"tutor_id": users["tutor"]["_id"],
                                                   "student_id": users["student"]["_id"]})
            plan = await client.call_tool("save_course_plan", {
                "topic_id": str(topic["_id"]), "title": "Fractions", "body": "Compare fractions",
                "goals": [], "expected_revision": 0,
            })
            assert not plan.is_error and "Compare fractions" in result_text(plan)
            available = await client.call_tool("save_temporary_availability", {
                "starts_at": "2099-01-02T15:00", "ends_at": "2099-01-02T16:00", "kind": "unavailable",
            })
            assert not available.is_error and "unavailable" in result_text(available)
            changed = await client.call_tool("update_settings", {"time_format": "24"})
            assert not changed.is_error and database.users.find_one({"_id": users["tutor"]["_id"]})["preferences"]["time_format"] == "24"
            revoked_command = app.test_cli_runner().invoke(args=["revoke-mcp-token", "--token-id", token_id])
            assert revoked_command.exit_code == 0
            revoked = await client.call_tool("get_settings")
            assert revoked.is_error

    asyncio.run(run())
