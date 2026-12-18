"""Optional real-browser regression for two-way media and autoplay recovery.

RUN_BROWSER_TESTS=1 enables this test. Install Playwright and Chromium first,
or set BROWSER_EXECUTABLE to an existing Chrome/Chromium executable.
"""
from datetime import timedelta
import os
from threading import Thread

import pytest
from werkzeug.serving import make_server

from test_portal import app, database, users, lesson_record, now, sign_in


@pytest.mark.skipif(os.getenv('RUN_BROWSER_TESTS') != '1', reason='Set RUN_BROWSER_TESTS=1 to run real-browser media checks.')
def test_microphone_permission_is_required_even_when_muted(app, database, users):
    playwright = pytest.importorskip('playwright.sync_api')
    app.config.update(CALL_ICE_SERVERS='[]', CALL_TURN_URLS='', CALL_TURN_SECRET='')
    lesson = lesson_record(database, users, 'student', now()-timedelta(minutes=1))
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://localhost:{server.server_port}'
    try:
        with playwright.sync_playwright() as runtime:
            launch = {'headless': True, 'args': ['--use-fake-device-for-media-stream']}
            if os.getenv('BROWSER_EXECUTABLE'):
                launch['executable_path'] = os.environ['BROWSER_EXECUTABLE']
            browser = runtime.chromium.launch(**launch)
            try:
                context = browser.new_context(viewport={'width': 1440, 'height': 1000})
                context.grant_permissions([], origin=origin)
                cookie = sign_in(app, users['tutor']).get_cookie(app.config['SESSION_COOKIE_NAME'])
                context.add_cookies([{'name': cookie.key, 'value': cookie.value, 'domain': 'localhost', 'path': '/'}])
                page = context.new_page()
                page.goto(f'{origin}/lessons/{lesson["_id"]}/call?mobile=1')
                page.locator('[data-call-open]').first.click()
                page.locator('[data-call-dialog] [data-call-toggle="audio"]').click()
                page.locator('[data-call-dialog] [data-call-toggle="video"]').click()
                page.locator('[data-call-join]').click()
                page.locator('[data-call-status]').filter(has_text='Cannot join call, website does not have permission from browser to access microphone').wait_for()
                assert database.call_participants.count_documents({'lesson_id': lesson['_id']}) == 0
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.skipif(os.getenv('RUN_BROWSER_TESTS') != '1', reason='Set RUN_BROWSER_TESTS=1 to run real-browser media checks.')
def test_two_way_call_uses_one_audio_and_video_channel_and_recovers_blocked_audio(app, database, users):
    playwright = pytest.importorskip('playwright.sync_api')
    app.config.update(CALL_ICE_SERVERS='[]', CALL_TURN_URLS='', CALL_TURN_SECRET='')
    database.users.update_many({'_id': {'$in': [users[role]['_id'] for role in ['tutor', 'student']]}},
                               {'$set': {'preferences': {'timezone': 'Asia/Shanghai', 'time_format': '12'}}})
    lesson = lesson_record(database, users, 'student', now()-timedelta(minutes=1))
    server = make_server('127.0.0.1', 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://localhost:{server.server_port}'
    errors = []
    try:
        with playwright.sync_playwright() as runtime:
            launch = {'headless': True, 'args': ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream',
                                                '--autoplay-policy=document-user-activation-required']}
            if os.getenv('BROWSER_EXECUTABLE'):
                launch['executable_path'] = os.environ['BROWSER_EXECUTABLE']
            browser = runtime.chromium.launch(**launch)
            try:
                pages = []
                for role in ['tutor', 'student']:
                    context = browser.new_context(viewport={'width': 1440, 'height': 1000}, permissions=['camera', 'microphone'])
                    context.add_init_script('''
                        window.callPeers = [];
                        const Peer = window.RTCPeerConnection;
                        window.RTCPeerConnection = class extends Peer {
                            constructor(...args) { super(...args); window.callPeers.push(this); }
                        };
                        const play = HTMLMediaElement.prototype.play;
                        HTMLMediaElement.prototype.play = function() {
                            if (window.blockRemoteAudio && this.tagName === 'AUDIO' && this.srcObject)
                                return Promise.reject(new DOMException('Gesture required', 'NotAllowedError'));
                            return play.call(this);
                        };
                        const autoplay = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'autoplay');
                        Object.defineProperty(HTMLMediaElement.prototype, 'autoplay', {
                            get: autoplay.get,
                            set(value) { autoplay.set.call(this, window.blockRemoteAudio && this.tagName === 'AUDIO' ? false : value); }
                        });
                    ''')
                    cookie = sign_in(app, users[role]).get_cookie(app.config['SESSION_COOKIE_NAME'])
                    context.add_cookies([{'name': cookie.key, 'value': cookie.value, 'domain': 'localhost', 'path': '/'}])
                    page = context.new_page()
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(f'{origin}/lessons/{lesson["_id"]}/call?mobile=1')
                    if role == 'student':
                        page.evaluate('window.blockRemoteAudio = true')
                    page.locator('[data-call-open]').first.click()
                    page.locator('[data-call-status]').filter(has_text='Preview ready').wait_for()
                    page.locator('[data-call-join]').click()
                    pages.append(page)

                for index, page in enumerate(pages):
                    page.wait_for_function("() => window.callPeers.length === 1 && window.callPeers[0].connectionState === 'connected'")
                    page.wait_for_function("() => window.callPeers[0].getTransceivers().length === 2 && window.callPeers[0].getTransceivers().every(t => t.currentDirection === 'sendrecv')")
                    page.wait_for_function("() => [...document.querySelectorAll('.call-tile:not([data-call-self-tile]) video')].some(v => v.videoWidth > 0 && !v.paused)")
                    if index == 1:
                        page.locator('[data-call-enable-audio]').wait_for()
                        assert page.locator('.call-tile audio').first.evaluate('(audio) => audio.paused')
                        page.evaluate('window.blockRemoteAudio = false')
                        page.locator('[data-call-enable-audio]').click()
                    page.wait_for_function("() => [...document.querySelectorAll('.call-tile audio')].some(audio => audio.srcObject?.getAudioTracks().length && !audio.paused)")
                    page.wait_for_function('''async () => {
                        const reports = [...(await window.callPeers[0].getStats()).values()];
                        return ['audio', 'video'].every(kind => reports.some(r => r.type === 'inbound-rtp' && r.kind === kind && r.bytesReceived > 0));
                    }''')
                pages[0].locator('[data-call-active-controls] [data-call-toggle="video"]').click()
                pages[1].locator('.call-tile:not([data-call-self-tile]).is-audio-only').wait_for()
                pages[0].locator('[data-call-active-controls] [data-call-toggle="video"]').click()
                pages[1].locator('.call-tile:not([data-call-self-tile]):not(.is-audio-only)').wait_for()
                assert errors == []
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
