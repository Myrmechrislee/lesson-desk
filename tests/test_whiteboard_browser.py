"""Optional Chrome check for whiteboard import layout and menus."""

from datetime import timedelta
from io import BytesIO
import os
from threading import Thread

from bson import ObjectId
from PIL import Image
import pytest
from reportlab.pdfgen import canvas
from werkzeug.serving import make_server

from portal.planning import validate_plan
from test_portal import app, database, users, lesson_record, now, sign_in


@pytest.mark.skipif(os.getenv('RUN_BROWSER_TESTS') != '1', reason='Set RUN_BROWSER_TESTS=1 to run Chrome checks.')
def test_whiteboard_imports_pages_left_to_right_and_adds_all_homework_files(app, database, users):
    playwright = pytest.importorskip('playwright.sync_api')
    topic = database.enrollments.find_one({'student_id': users['student']['_id']})
    lesson = lesson_record(database, users, 'student', now() - timedelta(minutes=1),
                           topic_id=topic['_id'], topic='Mathematics')
    plan = validate_plan({'version': 1, 'title': 'Mathematics', 'body': '', 'goals': [
        {'title': f'Goal {number}', 'due_at': f'2099-01-{number:02d}', 'completed': number <= 4}
        for number in range(1, 13)
    ]})
    database.course_plans.insert_one({'_id': topic['_id'], **plan})
    assignment = {'_id': ObjectId(), 'title': 'Practice pages', 'tutor_id': users['tutor']['_id'],
                  'student_id': users['student']['_id'], 'lesson_id': lesson['_id'], 'created_at': now()}
    database.homework.insert_one(assignment)
    photo = BytesIO()
    Image.new('RGB', (80, 60), 'red').save(photo, 'JPEG')
    pdf = BytesIO()
    document = canvas.Canvas(pdf)
    for number in range(3):
        document.drawString(70, 700, f'Page {number + 1}')
        document.showPage()
    document.save()
    database.homework_photos.insert_many([
        {'homework_id': assignment['_id'], 'filename': f'photo-{number}.jpg',
         'kind': 'assignment', 'mimetype': 'image/jpeg', 'size': len(photo.getvalue()),
         'data': photo.getvalue(), 'created_at': now()}
        for number in range(2)
    ])
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://localhost:{server.server_port}'
    try:
        with playwright.sync_playwright() as runtime:
            launch = {'headless': True}
            if os.getenv('BROWSER_EXECUTABLE'):
                launch['executable_path'] = os.environ['BROWSER_EXECUTABLE']
            browser = runtime.chromium.launch(**launch)
            try:
                context = browser.new_context(viewport={'width': 1440, 'height': 1000})
                tutor = sign_in(app, users['tutor'])
                cookie = tutor.get_cookie(app.config['SESSION_COOKIE_NAME'])
                context.add_cookies([{'name': cookie.key, 'value': cookie.value, 'domain': 'localhost', 'path': '/'}])
                page = context.new_page()
                page.goto(f'{origin}/lessons/{lesson["_id"]}/whiteboard')
                page.locator('[data-board-status]').filter(has_text='All changes saved').wait_for()
                assert page.locator('.board-heading h1').inner_text() == lesson['title']
                page.locator('[data-board-upload]').set_input_files([
                    {'name': 'pages.pdf', 'mimeType': 'application/pdf', 'buffer': pdf.getvalue()},
                    {'name': 'photo.jpg', 'mimeType': 'image/jpeg', 'buffer': photo.getvalue()},
                ])
                page.wait_for_function('''() => document.querySelector('[data-board-upload]').value === '' &&
                    document.querySelector('[data-board-status]').textContent === 'All changes saved' ''')
                first = tutor.get(f'/lessons/{lesson["_id"]}/whiteboard/state').json['elements']
                first.sort(key=lambda item: item['x'])
                assert len(first) == 4
                assert len({item['y'] for item in first}) == 1
                assert all(right['x'] >= left['x'] + left['w'] for left, right in zip(first, first[1:]))

                page.locator('.board-homework summary').click()
                page.locator('.board-homework-all').filter(has_text='Add all files').click()
                page.wait_for_function('''() => !document.querySelector('[data-board-homework]').open &&
                    document.querySelector('[data-board-status]').textContent === 'All changes saved' ''')
                all_elements = tutor.get(f'/lessons/{lesson["_id"]}/whiteboard/state').json['elements']
                added = sorted((item for item in all_elements if item['id'] not in {row['id'] for row in first}),
                               key=lambda item: item['x'])
                assert len(added) == 2 and added[0]['y'] == added[1]['y']
                assert added[1]['x'] >= added[0]['x'] + added[0]['w']

                for kind in ('number-line-blank', 'number-line'):
                    page.locator('.board-templates summary').click()
                    page.locator(f'[data-board-template="{kind}"]').click()
                    page.locator('[data-board-status]').filter(has_text='All changes saved').wait_for()
                templates = [item for item in tutor.get(f'/lessons/{lesson["_id"]}/whiteboard/state').json['elements']
                             if item['type'] == 'template']
                assert {item['template'] for item in templates} == {'number-line-blank', 'number-line'}
                assert all((item['w'], item['h']) == (600, 160) for item in templates)

                page.locator('.board-goals summary').click()
                menu = page.locator('.board-goals-menu')
                page.wait_for_function("() => document.querySelector('.board-goals-menu').scrollTop > 0")
                current = menu.locator('[data-current-goal]')
                assert current.locator('strong').inner_text() == 'Goal 5'
                assert menu.evaluate('''(node) => {
                    const current = node.querySelector('[data-current-goal]').getBoundingClientRect();
                    const menu = node.getBoundingClientRect();
                    return current.top >= menu.top && current.top < menu.top + 90 &&
                        node.querySelector('.timeline-goal:last-child').getBoundingClientRect().top > menu.bottom;
                }''')
                assert current.locator('.goal-check').evaluate('(node) => getComputedStyle(node).backgroundColor') == 'rgb(255, 255, 255)'
                current.locator('.goal-check').click()
                page.wait_for_function("() => document.querySelector('.board-goals-menu [data-current-goal] strong')?.textContent === 'Goal 6'")
                page.locator('.board-goals summary').click()
                menu.evaluate('(node) => node.scrollTop = 0')
                page.locator('.board-goals summary').click()
                page.wait_for_function("() => document.querySelector('.board-goals-menu').scrollTop > 0")
                assert menu.locator('[data-current-goal] strong').inner_text() == 'Goal 6'
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
