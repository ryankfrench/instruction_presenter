from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch
from uuid import UUID, uuid4, uuid5

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from instruction_presenter.auth_views import RATE_LIMIT_MESSAGE
from instruction_presenter.manifest import (
    InstructionManifest,
    get_cached_manifest,
    set_cached_manifest,
)
from instruction_presenter.models import InstructionSession, LoginAttempt
from instruction_presenter.routing import websocket_urlpatterns
from instruction_presenter.session_state import (
    PLAY_LEAD_SECONDS,
    adjust_page,
    begin_playback,
    clear_ephemeral_state,
    get_current_page_sync,
    get_media_clock,
    list_subject_groups,
    media_command_for_join,
    pause_playback,
    register_subject,
    registered_sessions,
    reset_page,
    reset_session_for_reuse,
    set_current_page,
    unregister_subject,
)
from instruction_presenter.staff_sessions import index_rows

_ws_application = URLRouter(websocket_urlpatterns)


def _play_timestamps(session_id: str) -> list:
    return list(
        InstructionSession.objects.values_list('play_timestamps', flat=True).get(
            pk=session_id
        )
    )


def _player_key_from_subject_path(url: str) -> str:
    player_key = urlsplit(url).path.rstrip('/').split('/')[-1]
    UUID(player_key)
    return player_key


class StaffIndexTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()
        self.user = User.objects.create_user('staffer', password='secret-pass')

    def test_index_requires_login(self):
        response = self.client.get(reverse('instruction_presenter:staff_index'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_login_page_renders(self):
        response = self.client.get(reverse('login'))
        self.assertContains(response, 'Staff sign in')

    def test_create_session_and_open_presenter_without_login(self):
        self.client.login(username='staffer', password='secret-pass')
        response = self.client.post(
            reverse('instruction_presenter:staff_index'),
            {
                'name': 'Morning deck',
                'base_url': 'https://localhost/static/deck/',
                'page_count': '2',
                'complete_url': 'https://localhost/done',
                'staff_complete_url': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        created = parse_qs(urlsplit(response.url).query)['created'][0]
        follow = self.client.get(response.url)
        self.assertContains(follow, 'Session created: Morning deck.')
        self.assertContains(follow, 'Morning deck')
        self.assertEqual(InstructionSession.objects.get(pk=created).name, 'Morning deck')
        stored = get_cached_manifest(created)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.files, ('page001.pdf', 'page002.pdf'))
        self.assertContains(follow, '{player_key}')
        self.assertContains(follow, '{id}')
        self.assertContains(follow, f'/instructions/{created}/subject/{{id}}/')
        self.assertContains(follow, 'Copy subject id')
        self.assertContains(follow, 'complete_url=https%3A%2F%2Flocalhost%2Fdone')
        self.assertContains(follow, 'Copy join link')
        self.assertContains(follow, f'/instructions/{created}/subject/?')

        self.client.logout()
        presenter = self.client.get(
            reverse('instruction_presenter:staff_home', args=[created])
        )
        self.assertEqual(presenter.status_code, 200)
        self.assertContains(presenter, 'Previous')
        status = self.client.get(
            reverse('instruction_presenter:staff_status', args=[created])
        )
        self.assertEqual(status.status_code, 200)
        self.assertContains(status, 'Session status')
        self.assertContains(status, 'Session name')
        self.assertContains(status, 'Morning deck')
        self.assertContains(status, 'page001.pdf')
        self.assertContains(status, 'Subject join URL')
        self.assertContains(status, 'Subject id URL')
        self.assertContains(status, 'Click to copy')
        self.assertContains(status, f'/instructions/{created}/subject/?')
        self.assertContains(status, f'/instructions/{created}/subject/{{id}}/')
        presenter_path = reverse('instruction_presenter:staff_home', args=[created])
        self.assertContains(status, 'Open presenter')
        self.assertContains(status, 'id="play-timestamps-panel" hidden')
        self.assertContains(
            status,
            f'href="{presenter_path}"',
        )
        body = status.content.decode()
        self.assertLess(body.index('Open presenter'), body.index('Reset instructions'))

    def test_rejects_disallowed_completion_url(self):
        self.client.login(username='staffer', password='secret-pass')
        response = self.client.post(
            reverse('instruction_presenter:staff_index'),
            {
                'name': 'Bad completion',
                'base_url': 'https://localhost/static/deck/',
                'page_count': '1',
                'complete_url': 'https://evil.example/phish',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Invalid base URL')
        self.assertEqual(index_rows(), [])

    def test_subject_link_loads_without_complete_url(self):
        session_id = uuid4()
        player_key = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        response = self.client.get(
            reverse(
                'instruction_presenter:subject_home',
                args=[session_id, player_key],
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Page 1')

    def test_subject_join_assigns_distinct_player_keys(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        join_url = reverse('instruction_presenter:subject_join', args=[session_id])
        first = self.client.get(join_url)
        second = self.client.get(join_url)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        first_key = _player_key_from_subject_path(first.url)
        second_key = _player_key_from_subject_path(second.url)
        self.assertNotEqual(first_key, second_key)
        followed = self.client.get(first.url)
        self.assertEqual(followed.status_code, 200)
        self.assertContains(followed, 'Page 1')

    def test_subject_join_preserves_complete_url(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='https://localhost/session-done',
                staff_complete_url=None,
            ),
        )
        response = self.client.get(
            reverse('instruction_presenter:subject_join', args=[session_id]),
            {'complete_url': 'https://localhost/done'},
        )
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response.url).query)
        self.assertEqual(query['complete_url'], ['https://localhost/done'])
        followed = self.client.get(response.url)
        self.assertEqual(followed.status_code, 200)

    def test_subject_join_rejects_other_parameters_and_unknown_sessions(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        rejected = self.client.get(
            reverse('instruction_presenter:subject_join', args=[session_id]),
            {'base_url': 'https://localhost/static/deck/'},
        )
        self.assertEqual(rejected.status_code, 400)
        missing = self.client.get(
            reverse('instruction_presenter:subject_join', args=[uuid4()])
        )
        self.assertEqual(missing.status_code, 400)

    def test_subject_id_resolves_to_stable_player_key(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        short = reverse('instruction_presenter:subject_by_id', args=[session_id, 1])
        explicit = reverse(
            'instruction_presenter:subject_by_id_path', args=[session_id, 1]
        )
        other = reverse('instruction_presenter:subject_by_id', args=[session_id, 2])
        unused = reverse('instruction_presenter:subject_by_id', args=[session_id, 4])
        first = self.client.get(short)
        again = self.client.get(short)
        via_id = self.client.get(explicit)
        second = self.client.get(other)
        fourth = self.client.get(unused)
        expected = str(uuid5(session_id, 'subject:1'))
        self.assertEqual(first.status_code, 302)
        self.assertEqual(_player_key_from_subject_path(first.url), expected)
        self.assertEqual(_player_key_from_subject_path(again.url), expected)
        self.assertEqual(_player_key_from_subject_path(via_id.url), expected)
        self.assertEqual(
            _player_key_from_subject_path(second.url),
            str(uuid5(session_id, 'subject:2')),
        )
        self.assertEqual(
            _player_key_from_subject_path(fourth.url),
            str(uuid5(session_id, 'subject:4')),
        )
        self.assertNotEqual(
            _player_key_from_subject_path(second.url),
            expected,
        )
        followed = self.client.get(first.url)
        self.assertEqual(followed.status_code, 200)
        self.assertContains(followed, 'Page 1')
        self.assertContains(followed, expected)

    def test_subject_id_preserves_complete_url(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='https://localhost/session-done',
                staff_complete_url=None,
            ),
        )
        response = self.client.get(
            reverse('instruction_presenter:subject_by_id', args=[session_id, 3]),
            {'complete_url': 'https://localhost/done'},
        )
        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlsplit(response.url).query)
        self.assertEqual(query['complete_url'], ['https://localhost/done'])
        self.assertEqual(
            _player_key_from_subject_path(response.url),
            str(uuid5(session_id, 'subject:3')),
        )
        followed = self.client.get(response.url)
        self.assertEqual(followed.status_code, 200)

    def test_subject_id_rejects_invalid_ids_and_unknown_sessions(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        rejected = self.client.get(
            reverse('instruction_presenter:subject_by_id', args=[session_id, 1]),
            {'base_url': 'https://localhost/static/deck/'},
        )
        self.assertEqual(rejected.status_code, 400)
        zero = self.client.get(
            reverse('instruction_presenter:subject_by_id', args=[session_id, 0])
        )
        negative = self.client.get(
            reverse('instruction_presenter:subject_by_id', args=[session_id, -1])
        )
        self.assertEqual(zero.status_code, 400)
        self.assertEqual(negative.status_code, 400)
        missing = self.client.get(
            reverse('instruction_presenter:subject_by_id', args=[uuid4(), 1])
        )
        self.assertEqual(missing.status_code, 400)
        missing_alt = self.client.get(
            reverse('instruction_presenter:subject_by_id_path', args=[uuid4(), 1])
        )
        self.assertEqual(missing_alt.status_code, 400)

    def test_status_page_links_connected_subject_instructions(self):
        session_id = uuid4()
        player_key = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        register_subject(str(session_id), str(player_key), 'chan-1')
        response = self.client.get(
            reverse('instruction_presenter:staff_status', args=[session_id])
        )
        instructions_url = reverse(
            'instruction_presenter:subject_home',
            args=[session_id, player_key],
        )
        self.assertContains(response, 'Instructions URL')
        self.assertContains(response, instructions_url)
        self.assertContains(response, 'id="play-timestamps-panel" hidden')

    def test_status_page_lists_play_timestamps_for_video(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('intro.mp4', 'page002.pdf'),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        begin_playback(
            str(session_id),
            pressed_at='2026-12-07 14:31:05.123',
        )
        begin_playback(
            str(session_id),
            pressed_at='2026-12-07 14:32:06.456',
        )
        response = self.client.get(
            reverse('instruction_presenter:staff_status', args=[session_id])
        )
        self.assertContains(response, 'Play timestamps')
        self.assertContains(response, 'overflow-y: auto')
        self.assertContains(response, 'Page 1 — 2026-12-07 14:32:06.456')
        body = response.content.decode()
        self.assertLess(
            body.index('2026-12-07 14:32:06.456'),
            body.index('2026-12-07 14:31:05.123'),
        )
        self.assertNotContains(response, 'id="play-timestamps-panel" hidden')

    def test_status_page_keeps_timestamp_only_history(self):
        session_id = uuid4()
        set_cached_manifest(
            str(session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('intro.mp4',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        session = InstructionSession.objects.get(pk=session_id)
        session.play_timestamps = ['2026-12-01 09:00:00.000']
        session.save(update_fields=['play_timestamps'])
        begin_playback(str(session_id), pressed_at='2026-12-07 14:31:05.123')
        response = self.client.get(
            reverse('instruction_presenter:staff_status', args=[session_id])
        )
        body = response.content.decode()
        self.assertContains(response, 'Page 1 — 2026-12-07 14:31:05.123')
        self.assertLess(
            body.index('Page 1 — 2026-12-07 14:31:05.123'),
            body.index('2026-12-01 09:00:00.000'),
        )

    def test_direct_presenter_link_registers_session(self):
        session_id = uuid4()
        response = self.client.get(
            reverse('instruction_presenter:staff_home', args=[session_id]),
            {
                'base_url': 'https://localhost/static/deck/',
                'f': ['page001.pdf', 'page002.pdf'],
            },
        )
        self.assertEqual(response.status_code, 200)
        rows = index_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['session_id'], str(session_id))
        self.assertEqual(rows[0]['name'], '')
        self.assertEqual(
            rows[0]['presenter_path'],
            reverse('instruction_presenter:staff_home', args=[session_id]),
        )
        stored = get_cached_manifest(str(session_id))
        self.assertEqual(stored.files, ('page001.pdf', 'page002.pdf'))

        named = self.client.get(
            reverse('instruction_presenter:staff_home', args=[session_id]),
            {
                'base_url': 'https://localhost/static/deck/',
                'f': ['page001.pdf', 'page002.pdf'],
                'name': '  Linked deck  ',
            },
        )
        self.assertEqual(named.status_code, 200)
        self.assertEqual(
            InstructionSession.objects.get(pk=session_id).name,
            'Linked deck',
        )

        again = self.client.get(
            reverse('instruction_presenter:staff_home', args=[session_id]),
            {
                'base_url': 'https://localhost/static/deck/',
                'f': ['page001.pdf', 'page002.pdf'],
            },
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(
            InstructionSession.objects.get(pk=session_id).name,
            'Linked deck',
        )

    def test_create_session_from_file_list(self):
        self.client.login(username='staffer', password='secret-pass')
        response = self.client.post(
            reverse('instruction_presenter:staff_index'),
            {
                'name': 'Intro clip',
                'base_url': 'https://localhost/static/deck/',
                'page_count': '',
                'files': 'intro.mp4\npage002.pdf',
                'complete_url': '',
                'staff_complete_url': '',
            },
        )
        self.assertEqual(response.status_code, 302)
        created = parse_qs(urlsplit(response.url).query)['created'][0]
        stored = get_cached_manifest(created)
        self.assertEqual(stored.files, ('intro.mp4', 'page002.pdf'))
        self.assertEqual(InstructionSession.objects.get(pk=created).name, 'Intro clip')

    def test_create_session_requires_name(self):
        self.client.login(username='staffer', password='secret-pass')
        response = self.client.post(
            reverse('instruction_presenter:staff_index'),
            {
                'name': '   ',
                'base_url': 'https://localhost/static/deck/',
                'page_count': '1',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Provide a session name.')
        self.assertEqual(index_rows(), [])

    def test_create_session_rejects_unsupported_file(self):
        self.client.login(username='staffer', password='secret-pass')
        response = self.client.post(
            reverse('instruction_presenter:staff_index'),
            {
                'name': 'Bad file',
                'base_url': 'https://localhost/static/deck/',
                'page_count': '',
                'files': 'notes.txt',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Each file must be a .pdf or .mp4.')
        self.assertEqual(index_rows(), [])


class VideoPageTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()
        self.session_id = uuid4()
        self.player_key = uuid4()
        set_cached_manifest(
            str(self.session_id),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf', 'intro.mp4'),
                complete_url='',
                staff_complete_url=None,
            ),
        )

    def test_pdf_page_still_uses_pdf_viewer(self):
        staff = self.client.get(
            reverse('instruction_presenter:staff_home', args=[self.session_id])
        )
        subject = self.client.get(
            reverse(
                'instruction_presenter:subject_home',
                args=[self.session_id, self.player_key],
            )
        )
        self.assertContains(staff, 'pdf.min.js')
        self.assertNotContains(staff, 'id="instruction-video"')
        self.assertContains(subject, 'pdf.min.js')
        self.assertNotContains(subject, 'id="instruction-video"')

    def test_mp4_page_uses_video_player(self):
        set_current_page(str(self.session_id), 2)
        staff = self.client.get(
            reverse('instruction_presenter:staff_home', args=[self.session_id])
        )
        subject = self.client.get(
            reverse(
                'instruction_presenter:subject_home',
                args=[self.session_id, self.player_key],
            )
        )
        self.assertContains(staff, 'id="instruction-video"')
        self.assertContains(staff, 'intro.mp4')
        self.assertContains(staff, 'Click to enable video')
        self.assertContains(staff, 'Ready for Video: 0/0')
        self.assertContains(staff, 'id="play-btn"')
        self.assertNotContains(staff, 'pdf.min.js')
        self.assertNotContains(staff, 'Read Aloud')
        self.assertContains(subject, 'id="instruction-video"')
        self.assertContains(subject, 'intro.mp4')
        self.assertContains(subject, 'Ready to play video')
        self.assertNotContains(subject, 'Click to enable video')
        self.assertNotContains(subject, 'id="play-btn"')
        self.assertNotContains(subject, 'pdf.min.js')

    def test_unsupported_extension_is_rejected(self):
        response = self.client.get(
            reverse('instruction_presenter:staff_home', args=[uuid4()]),
            {
                'base_url': 'https://localhost/static/deck/',
                'f': 'notes.txt',
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(
            response,
            'Each file must be a .pdf or .mp4.',
            status_code=400,
        )

        bad_session = uuid4()
        set_cached_manifest(
            str(bad_session),
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('notes.txt',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        subject = self.client.get(
            reverse(
                'instruction_presenter:subject_home',
                args=[bad_session, self.player_key],
            )
        )
        self.assertEqual(subject.status_code, 400)


class MediaClockTests(TestCase):
    def setUp(self):
        clear_ephemeral_state()
        self.session_id = str(uuid4())
        set_cached_manifest(
            self.session_id,
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('intro.mp4', 'page002.pdf'),
                complete_url='',
                staff_complete_url=None,
            ),
        )

    def test_play_at_is_a_lead_after_server_time(self):
        payload = begin_playback(self.session_id, now=1_700_000_000.0)
        self.assertEqual(payload['command'], 'play')
        self.assertEqual(payload['position'], 0.0)
        self.assertEqual(payload['server_time'], 1_700_000_000.0)
        self.assertAlmostEqual(
            payload['play_at'] - payload['server_time'],
            PLAY_LEAD_SECONDS,
            places=5,
        )

    def test_pause_and_resume_keep_media_position(self):
        begin_playback(self.session_id, now=1000.0)
        paused = pause_playback(self.session_id, now=1002.0)
        self.assertEqual(paused['command'], 'pause')
        self.assertAlmostEqual(paused['position'], 1.6)
        resumed = begin_playback(self.session_id, now=1010.0)
        self.assertAlmostEqual(resumed['position'], 1.6)
        self.assertAlmostEqual(resumed['play_at'], 1010.4)

    def test_join_targets_the_shared_media_time(self):
        begin_playback(self.session_id, now=1000.0)
        joined = media_command_for_join(self.session_id, now=1005.0)
        self.assertEqual(joined['command'], 'play')
        self.assertAlmostEqual(joined['position'], 5.0)
        self.assertAlmostEqual(joined['play_at'], 1005.4)

    def test_page_change_clears_the_clock(self):
        begin_playback(self.session_id, now=1000.0)
        adjust_page(self.session_id, 1, 2)
        self.assertIsNone(get_media_clock(self.session_id))

    def test_play_timestamps_append_in_order(self):
        begin_playback(
            self.session_id,
            now=1000.0,
            pressed_at='2026-12-07 14:31:05.123',
        )
        set_current_page(self.session_id, 2)
        begin_playback(
            self.session_id,
            now=1010.0,
            pressed_at='2026-12-07 14:32:06.456',
        )
        session = InstructionSession.objects.get(pk=self.session_id)
        self.assertEqual(
            session.play_timestamps,
            [
                {'pressed_at': '2026-12-07 14:31:05.123', 'page': 1},
                {'pressed_at': '2026-12-07 14:32:06.456', 'page': 2},
            ],
        )

    def test_malformed_pressed_at_does_not_append(self):
        payload = begin_playback(self.session_id, now=1000.0, pressed_at='not-a-time')
        self.assertEqual(payload['command'], 'play')
        begin_playback(self.session_id, now=1010.0)
        session = InstructionSession.objects.get(pk=self.session_id)
        self.assertEqual(session.play_timestamps, [])

    def test_resets_keep_play_timestamps(self):
        begin_playback(
            self.session_id,
            now=1000.0,
            pressed_at='2026-12-07 14:31:05.123',
        )
        set_current_page(self.session_id, 2)
        reset_page(self.session_id)
        session = InstructionSession.objects.get(pk=self.session_id)
        self.assertEqual(session.current_page, 1)
        self.assertIsNone(get_media_clock(self.session_id))
        self.assertEqual(
            session.play_timestamps,
            [{'pressed_at': '2026-12-07 14:31:05.123', 'page': 1}],
        )

        begin_playback(self.session_id, now=1020.0)
        reset_session_for_reuse(self.session_id)
        session.refresh_from_db()
        self.assertEqual(session.current_page, 1)
        self.assertIsNone(get_media_clock(self.session_id))
        self.assertEqual(
            session.play_timestamps,
            [{'pressed_at': '2026-12-07 14:31:05.123', 'page': 1}],
        )


class SessionRegistryTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()

    def test_saved_session_remains_after_cache_clear(self):
        session_id = str(uuid4())
        set_cached_manifest(
            session_id,
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf',),
                complete_url='',
                staff_complete_url=None,
            ),
        )
        self.assertEqual(len(registered_sessions()), 1)
        cache.clear()
        rows = index_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['session_id'], session_id)
        self.assertEqual(len(registered_sessions()), 1)

    def test_subject_presence_groups_by_player_key(self):
        session_id = str(uuid4())
        player_key = str(uuid4())
        register_subject(session_id, player_key, 'chan-1')
        register_subject(session_id, player_key, 'chan-2')
        rows = list_subject_groups(session_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['connection_count'], 2)
        unregister_subject(session_id, 'chan-1')
        self.assertEqual(list_subject_groups(session_id)[0]['connection_count'], 1)


class StatusSocketTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()
        self.session_id = str(uuid4())
        self.player_key = str(uuid4())
        set_cached_manifest(
            self.session_id,
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('page001.pdf', 'page002.pdf'),
                complete_url='https://localhost/done',
                staff_complete_url='https://localhost/staff-done',
            ),
        )

    def test_reset_close_and_end(self):
        async_to_sync(self._exercise)()
        reopened = self.client.get(
            reverse('instruction_presenter:staff_home', args=[self.session_id])
        )
        self.assertEqual(reopened.status_code, 200)
        self.assertContains(reopened, 'Page 1')

    async def _exercise(self):
        from channels.testing import WebsocketCommunicator

        await database_sync_to_async(set_current_page)(self.session_id, 2)
        status = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/status/',
        )
        subject = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/{self.player_key}/',
        )
        staff = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/',
        )
        self.assertTrue((await subject.connect())[0])
        self.assertTrue((await staff.connect())[0])
        self.assertTrue((await status.connect())[0])

        snapshot = await status.receive_json_from()
        self.assertEqual(snapshot['type'], 'snapshot')
        self.assertEqual(snapshot['current_page'], 2)
        self.assertEqual(snapshot['subjects'][0]['player_key'], self.player_key)
        self.assertIn(
            f'/instructions/{self.session_id}/subject/{self.player_key}/',
            snapshot['subjects'][0]['instructions_url'],
        )
        self.assertIn('complete_url=', snapshot['subjects'][0]['instructions_url'])

        await status.send_json_to({'action': 'reset_instructions'})
        staff_page = await staff.receive_json_from()
        subject_page = await subject.receive_json_from()
        reset_snapshot = await status.receive_json_from()
        self.assertEqual(staff_page['type'], 'update_page')
        self.assertEqual(staff_page['message'], 1)
        self.assertEqual(subject_page['message'], 1)
        self.assertEqual(reset_snapshot['current_page'], 1)
        self.assertEqual(
            await database_sync_to_async(get_current_page_sync)(self.session_id),
            1,
        )

        await status.send_json_to(
            {'action': 'close_subject', 'player_key': self.player_key}
        )
        closed = await subject.receive_json_from()
        self.assertEqual(closed['type'], 'close_tab')

        await database_sync_to_async(begin_playback)(self.session_id, now=1000.0)
        await staff.send_json_to({'action': 'end_instructions'})
        ended = await status.receive_json_from()
        self.assertEqual(ended['type'], 'session_ended')
        manifest = await database_sync_to_async(get_cached_manifest)(self.session_id)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest.files, ('page001.pdf', 'page002.pdf'))
        self.assertEqual(
            await database_sync_to_async(get_current_page_sync)(self.session_id),
            1,
        )
        self.assertIsNone(await database_sync_to_async(get_media_clock)(self.session_id))
        self.assertEqual(len(await database_sync_to_async(registered_sessions)()), 1)

        await status.disconnect()
        await subject.disconnect()
        await staff.disconnect()


class VideoSyncSocketTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()
        self.session_id = str(uuid4())
        self.player_key = str(uuid4())
        set_cached_manifest(
            self.session_id,
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('intro.mp4', 'page002.pdf'),
                complete_url='',
                staff_complete_url=None,
            ),
        )

    def test_play_pause_and_page_change(self):
        async_to_sync(self._exercise)()

    async def _exercise(self):
        from channels.testing import WebsocketCommunicator

        status = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/status/',
        )
        subject = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/{self.player_key}/',
        )
        staff = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/',
        )
        self.assertTrue((await subject.connect())[0])
        self.assertTrue((await staff.connect())[0])
        self.assertTrue((await status.connect())[0])
        await status.receive_json_from()
        ready = await staff.receive_json_from()
        self.assertEqual(ready['type'], 'video_enabled')
        self.assertEqual(ready['enabled'], 0)
        self.assertEqual(ready['total'], 1)

        await staff.send_json_to({
            'action': 'play_media',
            'pressed_at': '2026-12-07 14:31:05.123',
        })
        staff_play = await staff.receive_json_from()
        subject_play = await subject.receive_json_from()
        self.assertEqual(staff_play['type'], 'media_command')
        self.assertEqual(staff_play['command'], 'play')
        self.assertEqual(subject_play['command'], 'play')
        self.assertGreater(staff_play['play_at'], staff_play['server_time'])
        self.assertAlmostEqual(
            staff_play['play_at'] - staff_play['server_time'],
            PLAY_LEAD_SECONDS,
            places=5,
        )
        play_snapshot = await status.receive_json_from()
        self.assertEqual(play_snapshot['type'], 'snapshot')
        self.assertEqual(
            play_snapshot['play_timestamps'],
            [{'pressed_at': '2026-12-07 14:31:05.123', 'page': 1}],
        )

        await subject.disconnect()
        left = await staff.receive_json_from()
        self.assertEqual(left['type'], 'video_enabled')
        self.assertEqual(left['total'], 0)
        subject = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/{self.player_key}/',
        )
        self.assertTrue((await subject.connect())[0])
        returned = await staff.receive_json_from()
        self.assertEqual(returned['type'], 'video_enabled')
        self.assertEqual(returned['total'], 1)
        joined = await subject.receive_json_from()
        self.assertEqual(joined['type'], 'media_command')
        self.assertEqual(joined['command'], 'play')
        self.assertGreater(joined['play_at'], joined['server_time'])

        await staff.send_json_to({'action': 'pause_media'})
        staff_pause = await staff.receive_json_from()
        subject_pause = await subject.receive_json_from()
        self.assertEqual(staff_pause['command'], 'pause')
        self.assertEqual(subject_pause['command'], 'pause')
        self.assertGreaterEqual(staff_pause['position'], 0)
        self.assertNotIn('play_at', staff_pause)

        await staff.send_json_to({'action': 'next_page'})
        staff_page = await staff.receive_json_from()
        subject_page = await subject.receive_json_from()
        self.assertEqual(staff_page['type'], 'update_page')
        self.assertEqual(subject_page['type'], 'update_page')
        self.assertIsNone(await database_sync_to_async(get_media_clock)(self.session_id))
        self.assertEqual(
            await database_sync_to_async(get_current_page_sync)(self.session_id),
            2,
        )
        self.assertEqual(
            await database_sync_to_async(_play_timestamps)(self.session_id),
            [{'pressed_at': '2026-12-07 14:31:05.123', 'page': 1}],
        )

        await status.disconnect()
        await subject.disconnect()
        await staff.disconnect()


class VideoReadyCountTests(TestCase):
    def setUp(self):
        cache.clear()
        clear_ephemeral_state()
        self.session_id = str(uuid4())
        self.player_a = str(uuid4())
        self.player_b = str(uuid4())
        set_cached_manifest(
            self.session_id,
            InstructionManifest(
                base_url='https://localhost/static/deck/',
                files=('intro.mp4',),
                complete_url='',
                staff_complete_url=None,
            ),
        )

    def test_ready_count_tracks_subject_screens(self):
        async_to_sync(self._exercise)()

    async def _exercise(self):
        from channels.testing import WebsocketCommunicator

        status = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/status/',
        )
        subject_a = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/{self.player_a}/',
        )
        subject_b = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/{self.player_b}/',
        )
        staff = WebsocketCommunicator(
            _ws_application,
            f'/ws/instructions/{self.session_id}/',
        )
        self.assertTrue((await status.connect())[0])
        await status.receive_json_from()
        self.assertTrue((await staff.connect())[0])
        initial = await staff.receive_json_from()
        self.assertEqual(initial['type'], 'video_enabled')
        self.assertEqual(initial['enabled'], 0)
        self.assertEqual(initial['total'], 0)

        self.assertTrue((await subject_a.connect())[0])
        after_a = await staff.receive_json_from()
        await status.receive_json_from()
        self.assertEqual(after_a['enabled'], 0)
        self.assertEqual(after_a['total'], 1)

        self.assertTrue((await subject_b.connect())[0])
        after_b = await staff.receive_json_from()
        await status.receive_json_from()
        self.assertEqual(after_b['enabled'], 0)
        self.assertEqual(after_b['total'], 2)

        await subject_a.send_json_to({'action': 'video_enabled'})
        ready = await staff.receive_json_from()
        self.assertEqual(ready['type'], 'video_enabled')
        self.assertEqual(ready['enabled'], 1)
        self.assertEqual(ready['total'], 2)
        self.assertTrue(await status.receive_nothing(timeout=0.1))

        await subject_b.disconnect()
        remaining = await staff.receive_json_from()
        self.assertEqual(remaining['enabled'], 1)
        self.assertEqual(remaining['total'], 1)

        await status.disconnect()
        await subject_a.disconnect()
        await staff.disconnect()


_ESI_SETTINGS = {
    'ESI_AUTH_URL': 'https://esi.example',
    'ESI_AUTH_APP': 'Instruction Presenter',
    'ESI_AUTH_USERNAME': 'svc-user',
    'ESI_AUTH_PASS': 'svc-pass',
    'ESI_AUTH_CLIENT_ID': 'client-id',
    'ESI_AUTH_CLIENT_SECRET': 'client-secret',
}
_ESI_BLANK = {name: '' for name in _ESI_SETTINGS}


def _http_response(status_code, payload):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


class StaffLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            'staffer',
            email='staffer@example.edu',
            password='secret-pass',
        )

    @override_settings(**_ESI_BLANK)
    @patch('instruction_presenter.esi_auth.requests.get', side_effect=AssertionError('ESI called'))
    @patch('instruction_presenter.esi_auth.requests.post', side_effect=AssertionError('ESI called'))
    def test_local_password_signs_in_when_esi_is_not_configured(self, post, get):
        response = self.client.post(
            reverse('login'),
            {'username': 'staffer', 'password': 'secret-pass'},
        )
        self.assertRedirects(response, reverse('instruction_presenter:staff_index'))
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)
        post.assert_not_called()
        get.assert_not_called()

    @override_settings(**_ESI_SETTINGS)
    @patch('instruction_presenter.esi_auth.requests.get', side_effect=AssertionError('ESI called'))
    @patch('instruction_presenter.esi_auth.requests.post', side_effect=AssertionError('ESI called'))
    def test_local_password_signs_in_without_calling_esi(self, post, get):
        response = self.client.post(
            reverse('login'),
            {'username': 'staffer', 'password': 'secret-pass'},
        )

        self.assertRedirects(response, reverse('instruction_presenter:staff_index'))
        self.assertEqual(int(self.client.session['_auth_user_id']), self.user.pk)
        post.assert_not_called()
        get.assert_not_called()

    @override_settings(**_ESI_SETTINGS)
    @patch('instruction_presenter.esi_auth.requests.get')
    @patch('instruction_presenter.esi_auth.requests.post')
    def test_esi_profile_creates_a_session(self, post, get):
        post.return_value = _http_response(
            200,
            {
                'access_token': 'access-token',
                'refresh_token': 'refresh-token',
                'expires_in': 3600,
            },
        )
        get.return_value = _http_response(
            200,
            {
                'profile': {
                    'global_id': 'esi-global-1',
                    'email': 'Ada@Example.edu',
                    'first_name': 'Ada',
                    'last_name': 'Lovelace',
                },
            },
        )

        response = self.client.post(
            reverse('login'),
            {'username': 'Ada@Example.edu', 'password': 'esi-secret'},
        )

        self.assertRedirects(response, reverse('instruction_presenter:staff_index'))
        created = User.objects.get(username='esi-global-1')
        self.assertEqual(created.email, 'ada@example.edu')
        self.assertEqual(created.first_name, 'Ada')
        self.assertEqual(created.last_name, 'Lovelace')
        self.assertEqual(int(self.client.session['_auth_user_id']), created.pk)
        self.assertFalse(created.check_password('esi-secret'))
        self.assertEqual(get.call_args.kwargs['json']['username'], 'ada@example.edu')
        self.assertEqual(
            get.call_args.kwargs['headers']['Authorization'],
            'Bearer access-token',
        )
        self.assertTrue(
            created.login_attempts.filter(success=True).exists()
        )

    @override_settings(**_ESI_SETTINGS)
    @patch('instruction_presenter.esi_auth.requests.get')
    @patch('instruction_presenter.esi_auth.requests.post')
    def test_esi_profile_refuses_an_email_already_in_use(self, post, get):
        post.return_value = _http_response(
            200,
            {
                'access_token': 'access-token',
                'refresh_token': 'refresh-token',
                'expires_in': 3600,
            },
        )
        get.return_value = _http_response(
            200,
            {
                'profile': {
                    'global_id': 'esi-other',
                    'email': 'staffer@example.edu',
                    'first_name': 'Other',
                    'last_name': 'Person',
                },
            },
        )

        response = self.client.post(
            reverse('login'),
            {'username': 'staffer', 'password': 'esi-secret'},
        )

        self.assertContains(response, 'Username or password was not recognized')
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertFalse(User.objects.filter(username='esi-other').exists())
        self.assertTrue(self.user.check_password('secret-pass'))
        self.assertTrue(
            self.user.login_attempts.filter(success=False, note='Email already exists').exists()
        )

    @override_settings(**_ESI_SETTINGS)
    @patch('instruction_presenter.esi_auth.requests.get')
    @patch('instruction_presenter.esi_auth.requests.post')
    def test_blocks_after_more_than_five_failures_in_a_minute(self, post, get):
        post.return_value = _http_response(
            200,
            {
                'access_token': 'access-token',
                'refresh_token': 'refresh-token',
                'expires_in': 3600,
            },
        )
        get.return_value = _http_response(200, {'status': 'fail'})

        for _ in range(6):
            response = self.client.post(
                reverse('login'),
                {'username': 'staffer', 'password': 'wrong'},
            )
            self.assertContains(response, 'Username or password was not recognized')

        post.reset_mock()
        get.reset_mock()
        response = self.client.post(
            reverse('login'),
            {'username': 'staffer', 'password': 'secret-pass'},
        )

        self.assertContains(response, RATE_LIMIT_MESSAGE)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(
            LoginAttempt.objects.filter(user=self.user, success=False).count(),
            6,
        )
        post.assert_not_called()
        get.assert_not_called()

