"""Default lesson titles shared by single and recurring bookings."""

import re


def next_default_title(database, student_id, topic_id, base, *, session=None, reserved=()):
    base = (base or "General lessons")[:300].rstrip()
    titles = set(reserved)
    titles.update(row["title"] for row in database.lessons.find(
        {"student_id": student_id, "topic_id": topic_id}, {"title": 1}, session=session,
    ) if row.get("title"))
    highest = 0
    for title in titles:
        if title == base:
            highest = max(highest, 1)
        else:
            match = re.fullmatch(r"(.*) ([1-9][0-9]*)", title)
            if match and int(match[2]) >= 2 and match[1] == base[:300 - len(match[2]) - 1].rstrip():
                highest = max(highest, int(match[2]))
    if highest == 0:
        return base
    suffix = f" {highest + 1}"
    return base[:300 - len(suffix)].rstrip() + suffix
