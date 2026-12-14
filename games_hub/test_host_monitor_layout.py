"""Render the real multiplayer host routes; keep gameplay and layout separate."""
import importlib
import json
import os
import re
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import HubSession, HubGameStep, HubParticipant
from .playwright_e2e import desktop_host_phase_widths
from .test_session_repairs_browser import SessionBrowserBase


GAMES = {
    'assign': ('Assign', 'AssignQuiz', 'AssignQuestion', 'AssignSession'),
    'estimation': ('Estimation', 'EstimationQuiz', 'EstimationQuestion', 'EstimationSession'),
    'who': ('who_is_lying', 'WhoQuiz', 'WhoQuestion', 'WhoSession'),
    'who_that': ('who_is_that', 'WhoThatQuiz', 'WhoThatQuestion', 'WhoThatSession'),
    'clue_rush': ('clue_rush', 'ClueRushGame', 'ClueQuestion', 'ClueRushSession'),
    'blackjack': ('black_jack_quiz', 'BlackJackQuiz', 'BlackJackQuestion', 'BlackJackSession'),
    'sorting_ladder': ('sorting_ladder', 'SortingLadderGame', 'SortingQuestion', 'SortingLadderSession'),
    'wer_weiss_mehr': ('wer_weiss_mehr', 'WerWeissMehrGame', 'WerWeissMehrQuestion', 'WerWeissMehrSession'),
    'where': ('where_is_this', 'WhereQuiz', 'WhereQuestion', 'WhereSession'),
    'wann_war_das': ('wann_war_das', 'WannWarDasGame', 'WannWarDasQuestion', None),
    'buzzer': ('buzzer', 'BuzzerGame', None, None),
    'host_points': ('host_points', 'HostPointsGame', None, None),
}

QUESTION_HEADINGS = re.compile(
    r'^(Aktuelle (Frage|Aufgabe)|Aktuelles Set|Ausgewählte Frage|Auswertung|'
    r'Current Question|Current Set(?: .*)?|Question Review)$'
)


class HostLobbyLinkContractTests(SimpleTestCase):
    def test_host_overviews_do_not_keep_obsolete_danger_action_cards(self):
        directory = Path(__file__).resolve().parent.parent / 'templates/admin_dashboard'
        for path in directory.glob('*_monitor.html'):
            with self.subTest(template=path.name):
                self.assertNotRegex(path.read_text(encoding='utf-8'), r'(?i)gef(?:ä|ae)hrliche Aktion')

    def test_regular_host_templates_use_the_german_points_unit(self):
        directory = Path(__file__).resolve().parent.parent / 'templates/admin_dashboard'
        for path in directory.glob('*_monitor.html'):
            with self.subTest(template=path.name):
                self.assertNotRegex(path.read_text(encoding='utf-8'), r'\bpts\b')

    def test_game_monitors_do_not_render_or_copy_participant_lobby_links(self):
        directory = Path(__file__).resolve().parent.parent / 'templates/admin_dashboard'
        for path in directory.glob('*_monitor.html'):
            with self.subTest(template=path.name):
                source = path.read_text(encoding='utf-8')
                self.assertNotIn('href="{{ lobby_url }}"', source)
                self.assertNotIn('copy-lobby-btn-monitor', source)


class HostHeaderIntroScopeTests(TestCase):
    def test_played_history_is_scoped_when_a_room_is_reused(self):
        from admin_dashboard.views import _host_played_question_ids
        from QuizGame.models import Quiz

        user = User.objects.create_user('history-owner')
        now = timezone.now()
        game = Quiz.objects.create(creator=user, title='Quick Quiz', status='active',
            started_at=now - timedelta(hours=1))
        older = HubSession.objects.create(code='OLDQUIZ', creator=user, started_at=now - timedelta(hours=2))
        newer = HubSession.objects.create(code='NEWQUIZ', creator=user, started_at=now)
        for hub in (older, newer):
            HubGameStep.objects.create(session=hub, game_key='quiz', room_code=game.room_code, order=0)
        history = [None, 1, 1, 2]
        self.assertEqual(_host_played_question_ids('quiz', game, older.code, history), [1, 2])
        self.assertEqual(_host_played_question_ids('quiz', game, newer.code, history), [])
        game.started_at = now + timedelta(minutes=1)
        self.assertEqual(_host_played_question_ids('quiz', game, older.code, [3]), [])
        self.assertEqual(_host_played_question_ids('quiz', game, newer.code, [3]), [3])

    def test_reused_inactive_game_in_another_session_still_gets_a_new_intro(self):
        from unittest.mock import patch
        from where_is_this.models import WhereQuiz
        from wann_war_das.models import WannWarDasGame
        from target_game.models import TargetGame
        from .active_game_guard import resolve_session_game_activation

        user = User.objects.create_user('header-intro-owner')
        for index, (key, model) in enumerate((('where', WhereQuiz), ('wann_war_das', WannWarDasGame), ('target', TargetGame))):
            with self.subTest(game=key):
                hub = HubSession.objects.create(code='HEADINTRO' + str(index), creator=user, is_active=True,
                    started_at=timezone.now(), check_in_status='completed', locked_participant_count=1)
                HubParticipant.objects.create(session=hub, nickname='Alpha', is_active=True,
                    scoring_eligible=True, checked_in_at=timezone.now())
                game = model.objects.create(creator=user, title='Another evening', status='inactive',
                    started_at=timezone.now() - timedelta(days=1), active_hub_session_code='PREVIOUS',
                    **({'answer_seconds': 60, 'scoring_mode': 'simple'} if key == 'target' else {}))
                step = HubGameStep.objects.create(session=hub, game_key=key, room_code=game.room_code, order=0)
                # Exercise the shared intro decision; native resume/start handlers
                # are covered by the browser tests with actual transports below.
                with patch('games_hub.active_game_guard._activate_target_game') as activate:
                    result = resolve_session_game_activation(hub.code, key, game.room_code)
                self.assertTrue(result['success'], result)
                activate.assert_called_once()
                step.refresh_from_db()
                self.assertIsNotNone(step.intro_started_at)
                self.assertIsNotNone(step.intro_ends_at)
                self.assertEqual(step.intro_state_revision, 1)


class MultiplayerHostLayoutBrowserTests(SessionBrowserBase):
    def context(self, **options):
        context = super().context(**options)
        context.add_init_script("""(() => {
            window.hostLayoutMessages = [];
            const Native = window.WebSocket;
            window.WebSocket = class extends Native {
                constructor(...args) {
                    super(...args);
                    this.addEventListener('message', event => {
                        try { window.hostLayoutMessages.push(JSON.parse(event.data).type); } catch (_) {}
                    });
                }
            };
        })();""")
        # Optional local copy of the existing CDN stylesheet for render artifacts.
        # The suite itself never needs to contact a CDN.
        css = Path(os.environ['QUIZ_QA_ROOT']) / 'bootstrap.min.css'
        if css.is_file():
            context.route('**/bootstrap@*/dist/css/bootstrap.min.css',
                lambda route: route.fulfill(path=str(css), content_type='text/css'))
        icons = Path(os.environ['QUIZ_QA_ROOT']) / 'lucide.js'
        if icons.is_file():
            context.route('**/lucide@*/dist/umd/lucide.js',
                lambda route: route.fulfill(path=str(icons), content_type='text/javascript'))
        return context

    def setUp(self):
        super().setUp()
        self.db(self.material)
        self.client.force_login(self.user)
        self.output = Path(os.environ['QUIZ_QA_ROOT']) / 'host-gallery'
        self.output.mkdir(exist_ok=True)

    def material(self):
        self.user = User.objects.create_superuser('layout-host', '', 'pw')
        self.hub = HubSession.objects.create(code='HOSTUI', creator=self.user, is_active=True,
            started_at=timezone.now(), check_in_status='completed', locked_participant_count=3)
        for name in ('Alpha', 'Beta', 'Gamma'):
            HubParticipant.objects.create(session=self.hub, nickname=name, is_active=True,
                scoring_eligible=True, checked_in_at=timezone.now())
        self.materials = {}
        for index, (key, (module, game_name, question_name, session_name)) in enumerate(GAMES.items()):
            models = importlib.import_module(module + '.models')
            game = getattr(models, game_name).objects.create(creator=self.user,
                title=dict(HubGameStep.GAME_CHOICES)[key] + ' · Spieleabend',
                status='active', started_at=timezone.now())
            if hasattr(game, 'active_hub_session_code'):
                game.active_hub_session_code = self.hub.code
                game.save(update_fields=['active_hub_session_code'])
            HubGameStep.objects.create(session=self.hub, order=index, game_key=key,
                room_code=game.room_code, title=game.title)
            question = None
            if question_name:
                values = {'created_by': self.user}
                if key == 'who':
                    values.update(statement='Wer hat einen Nobelpreis erhalten?', people=[
                        {'name': 'Marie Curie', 'is_lying': False}, {'name': 'Ada Lovelace', 'is_lying': True}])
                else:
                    values['question_text'] = {
                        'assign': 'Ordnet die Hauptstädte den Ländern zu.',
                        'estimation': 'Wie hoch ist der Berliner Fernsehturm?',
                        'who_that': 'Welche bekannte Person ist hier zu sehen?',
                        'clue_rush': 'Welche Stadt suchen wir?',
                        'blackjack': 'Wie viele Seiten hat ein Würfel?',
                        'sorting_ladder': 'Sortiert die Städte nach ihrer Einwohnerzahl.',
                        'wer_weiss_mehr': 'Nennt europäische Hauptstädte.',
                        'where': 'Wo liegt Berlin?',
                        'wann_war_das': 'Wann fiel die Berliner Mauer?',
                    }[key]
                values.update({
                    'assign': {'left_items': ['Deutschland', 'Frankreich'], 'right_items': ['Berlin', 'Paris'], 'correct_matches': {'0': 0, '1': 1}},
                    'estimation': {'correct_answer': 368, 'unit': 'meters'},
                    'who_that': {'correct_answer': 'Albert Einstein', 'image': ''},
                    'clue_rush': {'answer': 'Berlin'},
                    'blackjack': {'correct_answer': 6},
                    'where': {'correct_latitude': 52.52, 'correct_longitude': 13.405},
                    'wann_war_das': {'correct_answer': 1989},
                }.get(key, {}))
                question = getattr(models, question_name).objects.create(**values)
                game.selected_questions.add(question)
                if key == 'sorting_ladder':
                    for rank, text in enumerate(['Berlin', 'Paris', 'Rom'], 1):
                        models.SortingItem.objects.create(topic=question, text=text, correct_rank=rank)
                if key == 'clue_rush':
                    models.Clue.objects.create(clue_question=question, clue_text='Hier steht das Brandenburger Tor.', order=1)
                if key == 'wer_weiss_mehr':
                    for text in ['Berlin', 'Paris', 'Rom']:
                        models.WerWeissMehrAnswerOption.objects.create(question=question, canonical_text=text)
            if hasattr(game, 'participants'):
                for name in ('Alpha', 'Beta', 'Gamma'):
                    game.participants.create(name=name, hub_session_code=self.hub.code, is_active=True)
            session = getattr(models, session_name).objects.get_or_create(quiz=game)[0] if session_name else None
            self.materials[key] = (game, question, session)

    def activate(self, key):
        game, question, session = self.materials[key]
        if not question:
            return
        if key == 'wann_war_das':
            game.prepare_question(question, self.hub.code)
        elif key == 'where':
            from where_is_this.runtime import send_question
            send_question(game, question)
        elif key == 'wer_weiss_mehr':
            session.prepare_set(question)
        else:
            game.current_question = question
            game.question_start_time = timezone.now()
            if key == 'blackjack':
                game.question_order = [[question.pk]]
                game.current_question_number = 1
            game.save()
            fields = {f.name for f in session._meta.fields}
            for name, value in {'is_question_active': True, 'is_round_active': True,
                'current_question_number': 1, 'total_questions_sent': 1,
                'current_set_number': 1, 'current_round': 1,
                'question_end_time': timezone.now() + timedelta(minutes=10),
                'round_start_time': timezone.now(), 'round_end_time': timezone.now() + timedelta(minutes=10)}.items():
                if name in fields:
                    setattr(session, name, value)
            session.save()
            if key in {'assign', 'sorting_ladder'}:
                from .authoritative_state import get_runtime_state
                from .models import GameRuntimeState
                runtime = get_runtime_state(key, game.room_code, self.hub.code)
                runtime.question_flow_mode = GameRuntimeState.QUESTION_FLOW_MANUAL_THREE_PHASE
                runtime.question_phase = GameRuntimeState.QUESTION_PHASE_ANSWERING_OPEN
                runtime.current_question_id = question.pk
                runtime.question_presented_at = timezone.now() - timedelta(seconds=5)
                runtime.content_revealed_at = timezone.now() - timedelta(seconds=4)
                runtime.starts_at = game.question_start_time
                runtime.ends_at = timezone.now() + timedelta(minutes=10)
                runtime.save()

    def settle(self, page):
        page.wait_for_selector('body.host-layout-page')
        key = page.locator('[data-host-layout]').get_attribute('data-host-layout')
        message = {'buzzer': 'buzzer_state', 'host_points': 'host_points_state',
            'wann_war_das': 'wann_war_das_state', 'wer_weiss_mehr': 'state', 'where': 'where_state'}.get(key)
        if message:
            page.wait_for_function('type => window.hostLayoutMessages.includes(type)', arg=message)
        page.evaluate("""async () => {
            await document.fonts.ready;
            await Promise.all(document.getAnimations().filter(a => a.effect?.getTiming().iterations !== Infinity)
                .map(a => a.finished.catch(() => {})));
        }""")

    def assert_running_clock(self, page, key):
        phase = page.locator('.host-question-phase')
        clock = phase.get_by_role('timer')
        clock.wait_for()
        self.assertAlmostEqual(*desktop_host_phase_widths(phase), delta=1)
        self.assertEqual(phase.locator('.host-question-phase-label').inner_text(), 'Antwortphase läuft')
        self.assertRegex(clock.inner_text(), r'^\d{2,}:[0-5]\d$')
        self.assertNotEqual(clock.inner_text(), '00:00')
        self.assertEqual(clock.evaluate("e => getComputedStyle(e).fontFamily"), 'system-ui, sans-serif')
        self.assertEqual(clock.evaluate("e => getComputedStyle(e).fontVariantNumeric"), 'tabular-nums')
        self.assertAlmostEqual(clock.bounding_box()['height'], 30, delta=1)
        phase.screenshot(path=str(self.output / (key + '-timer.png')))
        return clock

    def assert_common_header(self, page):
        self.assertEqual(page.locator('.navbar-top .host-layout-identity').count(), 1)
        self.assertEqual(page.locator('.navbar-top .host-layout-global-controls').count(), 1)
        self.assertEqual(page.locator('.quiz-running-controls .host-layout-status').count(), 1)
        self.assertEqual(page.locator('.host-layout-identity .host-layout-status').count(), 0)
        self.assertTrue(page.locator('.host-layout-status').is_visible())
        self.assertIn('Spieltyp:', page.inner_text('.host-layout-identity'))
        self.assertEqual(page.inner_text('.navbar-top [data-host-game-leave]'), 'Zur Hubübersicht')
        self.assertNotIn('Gesamtes Quiz', page.inner_text('.navbar-top'))
        leave = page.locator('.navbar-top [data-host-game-leave]').bounding_box()
        status = page.locator('.host-layout-status').bounding_box()
        self.assertLess(leave['x'], status['x'])
        self.assertEqual(page.locator('.host-layout-status').evaluate('e => getComputedStyle(e).fontSize'), '14px')
        page.wait_for_selector('.quiz-running-controls #setInactiveBtn:not(.d-none)')
        self.assertTrue(page.locator('.quiz-running-controls #setInactiveBtn').is_visible())
        self.assertEqual(page.locator('.quiz-running-controls #setInactiveBtn').text_content().strip(), 'Spiel deaktivieren')
        end = page.locator('.quiz-running-controls :is(#endQuizBtn, #endGameBtn, #finish)')
        self.assertEqual(end.count(), 1)
        self.assertTrue(end.is_visible())
        self.assertEqual(end.text_content().strip(), 'Spiel beenden')
        self.assertEqual(end.evaluate("e => getComputedStyle(e, '::before').content"), 'none')
        # Keep Assign's action icons after Lucide rendering and relocation into
        # the navbar. Offline runs retain the same semantic <i> markers.
        for control, name in (
            (page.locator('.navbar-top [data-host-game-leave]'), 'arrow-left'),
            (page.locator('.quiz-running-controls #setInactiveBtn'), 'pause-circle'),
            (end, 'square'),
        ):
            with self.subTest(icon=name):
                self.assertEqual(control.locator('[data-lucide]').count(), 1)
                icon = control.locator('[data-lucide="' + name + '"]')
                self.assertEqual(icon.count(), 1)
                if (Path(os.environ['QUIZ_QA_ROOT']) / 'lucide.js').is_file():
                    self.assertEqual(icon.evaluate('e => e.tagName.toLowerCase()'), 'svg')
                    self.assertTrue(icon.is_visible())
                    self.assertEqual(icon.get_attribute('viewBox'), '0 0 24 24')
                    box = icon.bounding_box()
                    self.assertAlmostEqual(box['width'], 24, delta=1)
                    self.assertAlmostEqual(box['height'], 24, delta=1)
        self.assertEqual(page.locator('.quiz-running-controls :is(#startQuizBtn, #startGameBtn):visible').count(), 0)
        self.assertEqual(page.locator('.host-layout-tutorial-option:visible').count(), 0)

    def test_all_regular_monitors_keep_controls_and_render_overview_and_question(self):
        for key in GAMES:
            with self.subTest(game=key):
                game = self.materials[key][0]
                path = reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code
                page = self.page(path, host=True, viewport={'width': 1440, 'height': 1000})
                self.settle(page)
                self.assert_common_header(page)
                self.assertEqual(page.locator('.navbar-top [data-host-game-leave]').count(), 1)
                self.assertIn(game.title, page.inner_text('.navbar-top'))
                self.assertTrue(page.locator('.host-layout-identity h2, .host-layout-identity strong').is_visible())
                self.assertEqual(page.locator('[data-host-game-leave]').count(), 1)
                self.assertEqual(page.locator('a[href*="/hub/lobby/"], .copy-lobby-btn-monitor').count(), 0)
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'))
                if page.locator('.host-layout-roster').count():
                    panel = page.locator('.host-layout-roster')
                    self.assertRegex(panel.locator('.card-header :is(h2,h5,h6)').inner_text(), r'^Teilnehmer \(\d+\)$')
                    self.assertEqual(panel.locator('.card-header svg, .card-header i').count(), 0)
                    self.assertEqual(panel.evaluate('e => getComputedStyle(e).backgroundColor'), 'rgb(255, 255, 255)')
                    self.assertFalse(page.locator('.host-layout-context').is_visible())
                    first_list = page.locator('.host-layout-list-panel').first
                    self.assertAlmostEqual(first_list.bounding_box()['y'], panel.bounding_box()['y'], delta=1)
                    self.assertAlmostEqual(first_list.locator('.card-header').first.bounding_box()['height'],
                        panel.locator('.card-header').bounding_box()['height'], delta=1)
                    expected = {'assign': 'Aufgabenliste', 'sorting_ladder': 'Setliste',
                        'wer_weiss_mehr': 'Setliste'}.get(key, 'Fragenliste')
                    self.assertEqual(page.locator('.host-layout-primary > .card-header :is(h2,h5,h6)').inner_text(), expected)
                    self.assertEqual(first_list.locator('.card-header svg, .card-header i').count(), 0)
                    scores = page.locator('.host-layout-roster .participant-score[id]')
                    for score in scores.all():
                        self.assertRegex(score.inner_text(), r' P\.$')
                leaderboard = page.locator('#showLeaderboardBtn')
                if leaderboard.count():
                    self.assertEqual(page.locator('.host-layout-roster > .host-layout-roster-header #showLeaderboardBtn').count(), 1)
                    self.assertTrue(leaderboard.is_visible())
                if key not in {'estimation', 'buzzer', 'host_points'}:
                    entry = page.locator('.host-list-entry').first
                    entry.wait_for(state='visible')
                    self.assertTrue(entry.locator('.host-list-question').is_visible())
                    self.assertTrue(entry.locator('.host-list-answer').is_visible())
                    footer = entry.locator('.host-list-controls')
                    answer = footer.locator('.host-list-answer').bounding_box()
                    timer = footer.locator('.host-list-time').bounding_box()
                    button = footer.locator('button:not(.skip-tutorial-set-btn)').bounding_box()
                    for box in (timer, button):
                        self.assertAlmostEqual(answer['y'], box['y'], delta=1)
                        self.assertAlmostEqual(answer['height'], box['height'], delta=1)
                    self.assertGreaterEqual(button['height'], 44)
                    title = first_list.locator('.card-header :is(h2,h5,h6)').first.bounding_box()
                    self.assertAlmostEqual(title['x'], entry.bounding_box()['x'], delta=1)
                    if key == 'where':
                        self.assertEqual(page.locator('[data-host-question-map]').count(), 0)
                        self.assertFalse(page.locator('#whereMap').is_visible())
                    for width in (1024, 390):
                        page.set_viewport_size({'width': width, 'height': 850})
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'))
                        self.assertTrue(footer.locator('button:not(.skip-tutorial-set-btn)').is_visible())
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                page.locator('.navbar-top').screenshot(path=str(self.output / (key + '-header-active.png')))
                page.screenshot(path=str(self.output / (key + '-overview.png')))
                self.db(lambda: self.activate(key))
                page.reload(wait_until='domcontentloaded')
                self.settle(page)
                self.assert_common_header(page)
                if self.materials[key][1]:
                    page.wait_for_selector('[data-host-layout-screen="question"], [data-host-layout-screen="review"]')
                    self.assertTrue(page.locator('.host-layout-primary').is_visible())
                    panel = page.locator('.host-layout-primary')
                    heading = panel.locator(':scope > .card-header :is(h2,h5,h6)').inner_text().strip()
                    self.assertEqual(panel.get_by_role('heading', name=QUESTION_HEADINGS).all_inner_texts(), [heading])
                    self.assertNotRegex(panel.inner_text(), r'\bCurrent Question\b')
                    self.assertEqual(panel.locator(':scope > .card-header + .host-question-phase').count(), 1)
                    self.assertTrue(panel.locator('.host-question-phase').is_visible())
                    prompt = panel.locator('.question-text, .statement-text, #questionText, #questionPreview, #currentSet h3').first
                    if prompt.is_visible():
                        self.assertGreaterEqual(prompt.bounding_box()['y'], panel.locator('.host-question-phase').bounding_box()['y'])
                        actions = panel.locator('.question-actions:visible').first
                        if actions.is_visible():
                            self.assertGreater(actions.bounding_box()['y'], prompt.bounding_box()['y'])
                    self.assertTrue(page.locator('.host-layout-responses').is_visible())
                    self.assertAlmostEqual(page.locator('.host-layout-primary').bounding_box()['y'],
                        page.locator('.host-layout-responses').bounding_box()['y'], delta=1)
                    self.assertFalse(page.locator('.host-layout-context').is_visible())
                    if key == 'assign':
                        self.assertEqual(heading, 'Aktuelle Aufgabe')
                        self.assertRegex(page.locator('#monitorRoundBadge').inner_text(), r'Runde \d+ von \d+')
                    if key == 'who':
                        self.assertEqual(heading, 'Aktuelles Set')
                        self.assertRegex(panel.locator('.card-header .host-question-progress').inner_text(), r'^Set \d+/\d+$')
                    if key == 'blackjack':
                        self.assertRegex(panel.locator('.card-header .host-question-progress').inner_text(),
                            r'^Set \d+/\d+ · Frage \d+/\d+$')
                    if key in {'where', 'who', 'who_that', 'blackjack', 'sorting_ladder'}:
                        self.assert_running_clock(page, key)
                    if key == 'estimation':
                        self.assertEqual(panel.locator('.host-question-phase-label').inner_text(), 'Frage angezeigt')
                        self.assertFalse(panel.get_by_role('timer').is_visible())
                    if key == 'wann_war_das':
                        self.assertTrue(page.locator('#currentTolerance').is_visible())
                        self.assertTrue(page.locator('#currentPoints').is_visible())
                    if key in {'clue_rush', 'blackjack'}:
                        detail = page.locator('.host-layout-roster .accuracy-badge' if key == 'clue_rush'
                            else '.host-layout-roster .participant-info > .participant-status').first
                        self.assertNotEqual(detail.evaluate('e => getComputedStyle(e).display'), 'none')
                    roster = page.locator('.host-layout-roster')
                    if roster.count():
                        self.assertFalse(roster.is_visible())
                    if leaderboard.count():
                        self.assertFalse(leaderboard.is_visible())
                    for width in (1280, 1024):
                        page.set_viewport_size({'width': width, 'height': 900})
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'), key)
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                screenshot = 'estimation-without-countdown.png' if key == 'estimation' else key + '-question.png'
                page.screenshot(path=str(self.output / screenshot))
                if key == 'who_that':
                    _, question, session = self.materials[key]
                    self.db(lambda: type(session).objects.filter(pk=session.pk).update(is_question_active=False))
                    page.goto(self.live_server_url + path + f'&review_question={question.pk}', wait_until='domcontentloaded')
                    self.settle(page)
                    page.wait_for_selector('[data-host-layout-screen="review"]')
                    self.assertEqual(page.locator('.host-layout-primary').get_by_role('heading', name=QUESTION_HEADINGS)
                        .all_inner_texts(), ['Auswertung'])
                    self.assertTrue(page.locator('#backToQuestionOverviewBtn').is_visible())
                    page.screenshot(path=str(self.output / 'who_that-review.png'))
                self.assertEqual(page.locator('a[href*="/hub/lobby/"], .copy-lobby-btn-monitor').count(), 0)
                if key == 'estimation':
                    page.evaluate("document.documentElement.classList.add('hc')")
                    self.assertEqual(page.locator('.host-layout-identity h2').evaluate('e => getComputedStyle(e).color'), 'rgb(255, 255, 255)')
                    self.assertEqual(page.locator('.host-layout-context').evaluate('e => getComputedStyle(e).color'), 'rgb(255, 255, 255)')
                    page.evaluate("document.documentElement.classList.remove('hc')")
                if key in {'buzzer', 'host_points'}:
                    self.assertTrue(page.locator('#participantRows').is_visible())
                page.close()
        self.assertFalse(self.errors)

    def test_quick_quiz_compact_list_preserves_all_answer_types_and_prepare(self):
        def setup_quiz():
            from QuizGame.models import Quiz, QuizQuestion, QuizSession
            game = Quiz.objects.create(creator=self.user, title='Quick Quiz · Spieleabend',
                status='active', started_at=timezone.now())
            questions = []
            for values in (
                {'question_text': 'Wie heißt die Hauptstadt von Frankreich?', 'question_type': 'text', 'correct_answer': 'Paris'},
                {'question_text': 'Berlin liegt in Deutschland.', 'question_type': 'true_false', 'correct_answer': 'True'},
                {'question_text': 'Welche Stadt liegt an der Seine?', 'question_type': 'multiple_choice',
                    'option_a': 'Paris', 'option_b': 'Berlin', 'option_c': 'Rom', 'option_d': 'Wien', 'correct_answer': 'A'},
            ):
                questions.append(QuizQuestion.objects.create(created_by=self.user, time_limit=63, **values))
            game.selected_questions.set(questions)
            QuizSession.objects.create(quiz=game, current_question_number=1, question_rounds=[questions[0].pk])
            HubGameStep.objects.create(session=self.hub, order=15, game_key='quiz', room_code=game.room_code)
            return game, questions
        game, questions = self.db(setup_quiz)
        page = self.page(reverse('admin_dashboard:quiz_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        page.wait_for_selector('#availableQuestions .host-list-entry')
        page.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
        self.assert_common_header(page)
        page.locator('.navbar-top').screenshot(path=str(self.output / 'quiz-header-active.png'))
        self.assertEqual(page.locator('#availableQuestions .host-list-entry').count(), 3)
        played = page.locator('#availableQuestions [data-host-played]')
        self.assertEqual(played.locator('.host-list-played-label').inner_text(), 'Bereits gespielt')
        self.assertEqual(played.get_attribute('data-question-id'), str(questions[0].pk))
        upcoming = page.locator(f'#availableQuestions .host-list-entry[data-question-id="{questions[1].pk}"]')
        self.assertNotEqual(played.evaluate('e => getComputedStyle(e).backgroundColor'),
                            upcoming.evaluate('e => getComputedStyle(e).backgroundColor'))
        for question in questions:
            entry = page.locator(f'#availableQuestions .host-list-entry[data-question-id="{question.pk}"]')
            self.assertTrue(entry.locator('.host-list-question').is_visible())
            self.assertTrue(entry.locator('.host-list-answer').is_visible())
            self.assertEqual(entry.locator('.question-time-input').input_value(), '63')
        choices = page.locator(f'#availableQuestions [data-question-id="{questions[2].pk}"] .host-list-answer')
        for city in ('Paris', 'Berlin', 'Rom', 'Wien'):
            self.assertIn(city, choices.inner_text())
        self.assertIn('Paris', choices.locator('.answer-correct').inner_text())
        for width in (1440, 1024, 390):
            page.set_viewport_size({'width': width, 'height': 1000})
            self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'))
        page.set_viewport_size({'width': 1440, 'height': 1000})
        page.screenshot(path=str(self.output / 'quiz-overview.png'), full_page=True)
        page.locator('.quiz-question-list-card').screenshot(path=str(self.output / 'quiz-gespielte-fragen.png'))
        page.locator(f'#availableQuestions [data-question-id="{questions[2].pk}"] .send-question-btn').click()
        page.wait_for_selector('#questionDetailScreen:not(.d-none)')
        self.assertEqual(page.locator('.host-monitor-current').get_by_role('heading', name=QUESTION_HEADINGS).count(), 1)
        self.assertIn('Welche Stadt liegt an der Seine?', page.inner_text('#questionDetailScreen'))
        self.assertTrue(page.locator('#sendPreparedQuestionBtn').is_visible())
        self.assertFalse(page.evaluate('id => HostQuestionList.isPlayed(id)', questions[2].pk))
        self.assertFalse(self.errors)

    def test_all_question_monitors_restore_played_marks_from_server_history(self):
        def save_history(key, game, question, session):
            if key == 'assign':
                now = timezone.now()
                game.set_runtimes.create(question=question, hub_session_code=self.hub.code, set_number=1,
                    effective_time_limit=30, round_started_at=now, round_ends_at=now + timedelta(seconds=30))
            elif key == 'blackjack':
                session.asked_question_ids = [question.pk]
                session.save(update_fields=['asked_question_ids'])
            elif key in {'where', 'wann_war_das', 'wer_weiss_mehr'}:
                row = {'question_id': question.pk, 'revealed': True, 'max_points': 1, 'set_number': 1,
                       'hub_session_code': self.hub.code}
                owner = session or game
                owner.question_rounds = [row]
                owner.save(update_fields=['question_rounds'])
            else:
                session.question_rounds = [question.pk]
                session.save(update_fields=['question_rounds'])

        for key, (game, question, session) in self.materials.items():
            if question is None:
                continue
            with self.subTest(game=key):
                self.db(lambda: save_history(key, game, question, session))
                path = reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                page = self.page(path + '?hub_session=' + self.hub.code, host=True)
                try:
                    self.settle(page)
                    row = page.locator(f'[data-host-played][data-question-id="{question.pk}"]').first
                    badge = row.locator('.host-list-played-label')
                    badge.wait_for(state='attached')
                    self.assertEqual(badge.text_content(), 'Bereits gespielt')
                finally:
                    page.context.close()
        self.assertFalse(self.errors, self.errors)

    def test_estimation_list_aligns_answer_time_and_selection_without_changing_prepare(self):
        game, question, _session = self.materials['estimation']

        def add_question():
            from Estimation.models import EstimationQuestion
            from .authoritative_state import get_runtime_state
            from .models import GameRuntimeState
            runtime = get_runtime_state('estimation', game.room_code, self.hub.code)
            runtime.question_flow_mode = GameRuntimeState.QUESTION_FLOW_MANUAL_THREE_PHASE
            runtime.save(update_fields=['question_flow_mode'])
            second = EstimationQuestion.objects.create(
                question_text='Wie lang ist die gesamte Strecke von Berlin nach Paris, '
                    'wenn die Reise durch mehrere europaeische Hauptstaedte fuehrt?',
                correct_answer=1234.5, unit='kilometers', created_by=self.user,
            )
            game.selected_questions.add(second)
        self.db(add_question)
        page = self.page(reverse('admin_dashboard:estimation_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        page.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
        items = page.locator('#availableQuestions .question-item')
        self.assertEqual(items.count(), 2)
        for width, height in ((1440, 1000), (1024, 768), (390, 844)):
            page.set_viewport_size({'width': width, 'height': height})
            self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'))
            heading = page.locator('.question-panel > .card-header h5').bounding_box()
            self.assertAlmostEqual(heading['x'], items.first.bounding_box()['x'], delta=1)
            for item in items.all():
                self.assertEqual(item.locator('.estimation-list-label').all_text_contents(), ['Frage', 'Antwort'])
                self.assertEqual(item.locator('.question-meta, .unit-badge, .points-badge, .tolerance-badge').count(), 0)
                answer = item.locator('.estimation-list-answer').bounding_box()
                timer = item.locator('.estimation-list-time').bounding_box()
                button = item.locator('.send-question-btn').bounding_box()
                self.assertAlmostEqual(timer['y'], button['y'], delta=1)
                self.assertAlmostEqual(answer['height'], timer['height'], delta=1)
                self.assertAlmostEqual(answer['height'], button['height'], delta=1)
                if width >= 576:
                    self.assertAlmostEqual(answer['y'], button['y'], delta=1)
                    prompt = item.locator('.estimation-list-question').bounding_box()
                    self.assertAlmostEqual(prompt['height'], answer['height'], delta=1)
                if width == 1440:
                    self.assertLessEqual(item.bounding_box()['height'], 120)
                    self.assertAlmostEqual(answer['height'], 44, delta=1)
                field_id = item.locator('.question-time-input').get_attribute('id')
                self.assertEqual(item.locator('label').get_attribute('for'), field_id)
            if width == 1440:
                page.screenshot(path=str(self.output / 'estimation-list-overview.png'))

        page.set_viewport_size({'width': 1440, 'height': 1000})
        selected = page.locator(f'#availableQuestions [data-question-id="{question.pk}"]').first
        self.assertIn('368', selected.locator('.correct-answer').inner_text())
        selected.locator('.send-question-btn').click()
        page.wait_for_selector('#preparedQuestion')
        self.settle(page)
        self.assertEqual(page.locator('#sendPreparedQuestionBtn').get_attribute('data-question-id'), str(question.pk))
        self.assertTrue(page.locator('#sendPreparedQuestionBtn').is_visible())
        self.assertEqual(page.locator('.host-layout-primary').get_by_role('heading', name=QUESTION_HEADINGS).all_inner_texts(),
            ['Ausgewählte Frage'])
        page.screenshot(path=str(self.output / 'estimation-prepared.png'))

        def prepared_state():
            from .authoritative_state import current_snapshot
            game.refresh_from_db()
            snapshot = current_snapshot('estimation', game.room_code, self.hub.code)
            return game.current_question_id, snapshot.get('prepared_question_id'), snapshot.get('answering_deadline_at')
        self.assertEqual(self.db(prepared_state), (None, str(question.pk), None))
        self.assertFalse(page.get_by_role('timer').is_visible())
        page.locator('#sendPreparedQuestionBtn').click()
        prompt = page.locator('#activeQuestion [data-host-reveal-prompt]')
        prompt.locator('.host-reveal-pending').wait_for()
        self.assertEqual(prompt.text_content(), question.question_text)
        self.assertTrue(question.question_text.endswith(prompt.locator('.host-reveal-pending').text_content()))
        page.locator('#openAnsweringBtn:not([disabled])').wait_for()
        self.assertEqual(page.locator('.host-question-phase-label').inner_text(), 'Frage vorgestellt')
        self.assertFalse(page.get_by_role('timer').is_visible())
        page.locator('#openAnsweringBtn').click()
        clock = self.assert_running_clock(page, 'estimation')
        value = clock.inner_text()
        page.wait_for_function(
            "value => document.querySelector('.host-question-clock-face')?.textContent < value", arg=value)
        page.reload(wait_until='domcontentloaded')
        self.assert_running_clock(page, 'estimation')
        self.assertLess(clock.inner_text(), value)
        self.settle(page)
        page.screenshot(path=str(self.output / 'estimation-question.png'))
        page.locator('#endQuestionBtn').click()
        clock.wait_for(state='hidden')
        self.assertFalse(self.errors)

    def test_prepared_question_keeps_overview_time_through_reload_and_answering(self):
        from QuizGame.models import Quiz, QuizQuestion
        from .authoritative_state import current_snapshot, reset_question_flow
        from .models import GameRuntimeState

        def setup_games():
            quiz = Quiz.objects.create(creator=self.user, title='Quick Quiz', status='active',
                started_at=timezone.now())
            question = QuizQuestion.objects.create(created_by=self.user, question_text='Welche Stadt?',
                question_type='short_answer', correct_answer='Berlin', time_limit=63)
            quiz.selected_questions.add(question)
            HubGameStep.objects.create(session=self.hub, order=15, game_key='quiz', room_code=quiz.room_code)
            games = {'quiz': (quiz, question), 'estimation': self.materials['estimation'][:2]}
            for key, (game, _) in games.items():
                reset_question_flow(game_key=key, room_code=game.room_code, session_code=self.hub.code,
                    mode=GameRuntimeState.QUESTION_FLOW_MANUAL_THREE_PHASE)
            return games

        for key, (game, question) in self.db(setup_games).items():
            with self.subTest(game=key):
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                page.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
                entry = page.locator(f'#availableQuestions [data-question-id="{question.pk}"]')
                original = entry.locator('.question-time-input').input_value()
                self.assertNotEqual(original, '47')
                entry.locator('.question-time-input').fill('47')
                entry.locator('.send-question-btn').click()
                page.wait_for_selector('#preparedQuestion')
                page.reload(wait_until='domcontentloaded')
                self.assertEqual(page.locator('#preparedQuestionTime').input_value(), '47')
                page.screenshot(path=str(self.output / (key + '-vorbereitet-47-sekunden.png')), animations='disabled')
                page.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
                page.locator('#sendPreparedQuestionBtn').click()
                page.locator('#openAnsweringBtn').click()
                page.wait_for_selector('.host-question-phase [role="timer"]')
                state = self.db(lambda: current_snapshot(key, game.room_code, self.hub.code))
                self.assertEqual(state['answer_duration_seconds'], 47)
                self.assertEqual(state['question_phase'], 'answering_open')
                self.assertEqual((parse_datetime(state['answering_deadline_at'])
                    - parse_datetime(state['answering_started_at'])).total_seconds(), 47)
                page.close()
        self.assertFalse(self.errors, self.errors)

    def test_local_question_selection_uses_edited_time_in_the_server_round(self):
        from .authoritative_state import current_snapshot, reset_question_flow
        from .models import GameRuntimeState

        for key in ('assign', 'blackjack', 'clue_rush', 'sorting_ladder', 'who', 'who_that'):
            with self.subTest(game=key):
                game, question, _ = self.materials[key]

                def setup():
                    if key == 'blackjack':
                        game.question_order = [[question.pk]]
                        game.save(update_fields=['question_order'])
                    reset_question_flow(game_key=key, room_code=game.room_code, session_code=self.hub.code,
                        mode=GameRuntimeState.QUESTION_FLOW_MANUAL_THREE_PHASE)

                self.db(setup)
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True)
                entry = page.locator(f'#availableQuestions [data-question-id="{question.pk}"]')
                duration = entry.locator('.question-time-input')
                button = entry.locator('[data-host-question-select]')
                self.assertNotEqual(duration.input_value(), '47')
                duration.fill('47')
                button.click()
                self.assertEqual(duration.input_value(), '47')
                button.click()
                page.wait_for_selector('[data-host-layout-screen="question"]')

                snapshot = self.db(lambda: current_snapshot(key, game.room_code, self.hub.code))
                self.assertEqual(snapshot['current_question_id'], str(question.pk))
                expected = 47 * len(question.people) if key == 'who' else 47
                self.assertEqual(snapshot['answer_duration_seconds'], expected)
                if key == 'who':
                    self.assertEqual(page.locator('#timePerPersonInput').input_value(), '47')
                page.close()
        self.assertFalse(self.errors, self.errors)

    def test_clue_rush_timer_runs_through_the_last_clue_and_survives_reload(self):
        from clue_rush.models import Clue
        from clue_rush.runtime import start_question_schedule

        game, question, _session = self.materials['clue_rush']
        page = self.page(reverse('admin_dashboard:clue_rush_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        self.assertFalse(page.get_by_role('timer').is_visible())

        def start():
            question.clues.update(duration=6)
            Clue.objects.create(clue_question=question, clue_text='Letzter Hinweis', order=2, duration=25)
            start_question_schedule(quiz_id=game.pk, question_id=question.pk)

        self.db(start)
        page.reload(wait_until='domcontentloaded')
        self.settle(page)
        clock = self.assert_running_clock(page, 'clue_rush-first')
        self.assertIn('Zeit bis zum nächsten Hinweis', clock.get_attribute('aria-label'))
        page.wait_for_function("""() => document.querySelector('.host-question-clock-face')
            ?.getAttribute('aria-label').startsWith('Zeit bis zum Rundenende')""")
        self.assert_running_clock(page, 'clue_rush-last')
        self.assertEqual(page.locator('.host-question-clock-caption').inner_text(), 'Rundenende')
        page.reload(wait_until='domcontentloaded')
        self.settle(page)
        self.assertIn('Zeit bis zum Rundenende', self.assert_running_clock(page, 'clue_rush-reload')
            .get_attribute('aria-label'))
        self.assertFalse(self.errors)

    def test_timed_sets_show_the_round_deadline_in_the_shared_clock(self):
        from Assign.runtime import start_set_runtime
        from .authoritative_state import observe_snapshot

        def start_assign(game, question, _session):
            runtime, _ = start_set_runtime(quiz_id=game.pk, question_id=question.pk,
                hub_session_code=self.hub.code, effective_time_limit=90)
            observe_snapshot('assign', game.room_code, {
                'phase': 'question_active', 'current_question_id': question.pk,
                'starts_at': runtime.round_started_at.isoformat(), 'ends_at': runtime.round_ends_at.isoformat(),
            }, session_code=self.hub.code)

        def start_wer_weiss_mehr(game, question, session):
            session.prepare_set(question, game.participants.all(), time_limit_seconds=90)
            session.open_prepared_round()

        for key, start in [('assign', start_assign), ('wer_weiss_mehr', start_wer_weiss_mehr)]:
            with self.subTest(game=key):
                game, question, session = self.materials[key]
                self.db(lambda: start(game, question, session))
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                self.settle(page)
                clock = self.assert_running_clock(page, key)
                self.assertRegex(clock.inner_text(), r'^01:[0-3]\d$')
                page.close()
        self.assertFalse(self.errors)

    def test_overview_rosters_are_compact_readable_and_scrollable_with_25_participants(self):
        from QuizGame.models import Quiz, QuizParticipant, QuizQuestion, QuizSession

        def prepare():
            names = ['Alpha', 'Beta', 'Gamma'] + [f'Team {number:02}' for number in range(4, 25)]
            names.append('Team 25 mit besonders langem Teilnehmernamen')
            for name in names[3:]:
                HubParticipant.objects.create(session=self.hub, nickname=name, is_active=True,
                    scoring_eligible=True, checked_in_at=timezone.now())
                for game, _, _ in self.materials.values():
                    if hasattr(game, 'participants'):
                        game.participants.create(name=name, hub_session_code=self.hub.code, is_active=True)
            self.hub.locked_participant_count = 25
            self.hub.save(update_fields=['locked_participant_count'])
            quiz = Quiz.objects.create(creator=self.user, title='Quick Quiz · Übersicht',
                status='active', started_at=timezone.now())
            question = QuizQuestion.objects.create(created_by=self.user, question_text='Welche Stadt suchen wir?',
                question_type='multiple_choice', correct_answer='A', option_a='Berlin', option_b='Paris')
            quiz.selected_questions.add(question)
            QuizSession.objects.get_or_create(quiz=quiz)
            HubGameStep.objects.create(session=self.hub, order=15, game_key='quiz', room_code=quiz.room_code)
            for name in names:
                QuizParticipant.objects.create(quiz=quiz, name=name, hub_session_code=self.hub.code, is_active=True)
            return quiz, names

        quiz, names = self.db(prepare)
        cases = [('quiz', quiz)] + [(key, material[0]) for key, material in self.materials.items() if material[1]]
        output = self.output / 'roster-25'
        output.mkdir(exist_ok=True)
        for key, game in cases:
            with self.subTest(game=key):
                path = reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code
                page = self.page(path, host=True, viewport={'width':1440, 'height':1000})
                if key == 'quiz':
                    page.wait_for_selector('#quizOverviewScreen:not(.d-none)')
                    selector = '#quizOverviewScreen .participants-panel'
                else:
                    self.settle(page)
                    selector = '[data-host-layout-screen="overview"] .host-layout-roster'
                panel = page.locator(selector)
                row_selector = '.participant-item, #participantsBox > div:not(.text-muted), tbody tr:not(:has(td[colspan]))'
                page.wait_for_function('selector => document.querySelector(selector)?.textContent.includes("Teilnehmer (25)")', arg=selector)
                # Read each renderer coherently: Where/WWM replace their rows
                # on live updates, including between separate Playwright calls.
                measured = panel.evaluate('''(panel, selectors) => {
                    const rows = [...panel.querySelectorAll(selectors.rows)], first = rows[0];
                    const edit = first.querySelector('.edit-score-btn');
                    return {
                        rows: rows.map(row => ({height:row.getBoundingClientRect().height, text:row.innerText})),
                        padding:['paddingTop','paddingRight','paddingBottom','paddingLeft']
                            .map(side => parseFloat(getComputedStyle(panel.querySelector(':scope > .card-body'))[side])),
                        nameFont:parseFloat(getComputedStyle(first.querySelector(selectors.name)).fontSize),
                        scoreFont:parseFloat(getComputedStyle(first.querySelector(selectors.score)).fontSize),
                        scoreSuffix:getComputedStyle(first.querySelector(selectors.score), '::after').content,
                        editVisible:!edit || edit.getClientRects().length > 0,
                    };
                }''', {'rows':row_selector,
                    'name':'td:nth-child(2)' if key == 'where' else 'td:first-child' if key == 'wann_war_das'
                        else 'strong' if key == 'wer_weiss_mehr' else '.participant-name',
                    'score':'td:last-child' if key in {'where', 'wann_war_das'}
                        else '.text-end > div:first-child' if key == 'wer_weiss_mehr' else '.participant-score[id]'})
                self.assertEqual(len(measured['rows']), 25)
                for padding in measured['padding']:
                    self.assertAlmostEqual(padding, 14.4, delta=.1)
                self.assertGreaterEqual(measured['nameFont'], 14)
                self.assertGreaterEqual(measured['scoreFont'], 14)
                if key in {'where', 'wann_war_das'}:
                    self.assertEqual(measured['scoreSuffix'], '" P."')
                self.assertTrue(measured['editVisible'])
                for row in measured['rows']:
                    self.assertGreaterEqual(row['height'], 38)
                    self.assertLessEqual(row['height'], 42)
                    self.assertNotRegex(row['text'], r'%|answered|rounds|ausgeschieden|aktiv')
                    self.assertIn('0', row['text'])
                self.assertIn(names[-1], measured['rows'][-1]['text'])
                for width, height in ((1440, 1000), (1024, 768)):
                    page.set_viewport_size({'width':width, 'height':height})
                    self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth + 1'))
                    self.assertFalse(panel.evaluate('e => e.scrollWidth > e.clientWidth + 1'))
                    scroll = panel.evaluate('''(panel, selector) => {
                        const body=panel.querySelector(':scope > .card-body'), header=panel.querySelector(':scope > .card-header');
                        const headerBefore=header.getBoundingClientRect().y;
                        body.scrollTop=body.scrollHeight;
                        const rows=body.querySelectorAll(selector), last=rows[rows.length-1];
                        const result={overflows:body.scrollHeight > body.clientHeight, headerBefore,
                            headerAfter:header.getBoundingClientRect().y, lastBottom:last.getBoundingClientRect().bottom,
                            bodyBottom:body.getBoundingClientRect().bottom};
                        body.scrollTop=0;
                        return result;
                    }''', row_selector)
                    self.assertTrue(scroll['overflows'])
                    self.assertAlmostEqual(scroll['headerBefore'], scroll['headerAfter'], delta=1)
                    self.assertLessEqual(scroll['lastBottom'], scroll['bodyBottom'] + 1)
                page.set_viewport_size({'width':1440, 'height':1000})
                page.evaluate('async () => {await document.fonts.ready;}')
                panel.screenshot(path=str(output / (key + '-participants.png')))
                page.screenshot(path=str(output / (key + '-overview.png')))
                page.close()
        self.assertFalse(self.errors)

    def test_relocated_leaderboard_preserves_one_toggle_per_click_and_reload(self):
        game = self.materials['estimation'][0]
        page = self.page(reverse('admin_dashboard:estimation_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True)
        for reload in (False, True):
            if reload:
                page.reload(wait_until='domcontentloaded')
            self.settle(page)
            page.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
            page.evaluate("""() => {
                window.leaderboardActions = [];
                window.hostLayoutMessages = [];
                const socket = window.adminGameMonitor.websocket, send = socket.send.bind(socket);
                socket.send = message => {
                    const type = JSON.parse(message).type;
                    if (['admin_show_leaderboard', 'admin_hide_leaderboard'].includes(type)) leaderboardActions.push(type);
                    send(message);
                };
            }""")
            button = page.locator('.host-layout-roster-header #showLeaderboardBtn')
            button.click()
            self.assertEqual(button.get_attribute('data-lb-visible'), '1')
            page.wait_for_function('hostLayoutMessages.includes("show_leaderboard")')
            page.wait_for_function('document.getElementById("showLeaderboardBtn").textContent.trim() === "Rangliste ausblenden"')
            self.assertEqual(button.locator('svg, i').count(), 0)
            button.click()
            self.assertEqual(button.get_attribute('data-lb-visible'), '0')
            page.wait_for_function('hostLayoutMessages.includes("hide_leaderboard")')
            page.wait_for_function('document.getElementById("showLeaderboardBtn").textContent.trim() === "Rangliste einblenden"')
            self.assertEqual(button.locator('svg, i').count(), 0)
            self.assertEqual(page.evaluate('leaderboardActions'), ['admin_show_leaderboard', 'admin_hide_leaderboard'])
        self.assertFalse(self.errors)

    def test_dynamic_participant_keeps_points_and_edit_control_in_the_compact_roster(self):
        game = self.materials['estimation'][0]
        page = self.page(reverse('admin_dashboard:estimation_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True)
        self.settle(page)
        page.wait_for_function('!!window.adminGameMonitor')
        page.evaluate('''() => {
            window.adminGameMonitor.addParticipant({id:99999,name:"Delta",total_score:7});
            window.adminGameMonitor.updateParticipantCount();
        }''')
        row = page.locator('.host-layout-roster .participant-item[data-participant-name="Delta"]')
        self.assertEqual(row.locator('.participant-score').inner_text(), '7 P.')
        self.assertTrue(row.locator('.participant-name').is_visible())
        self.assertTrue(row.locator('.edit-score-btn').is_visible())
        self.assertFalse(row.locator('.participant-avatar').is_visible())
        self.assertFalse(row.locator('.participant-accuracy').is_visible())
        page.wait_for_function('document.querySelector(".host-layout-roster-count").textContent === "4"')
        self.assertFalse(self.errors)

    def test_local_selection_hides_previous_answers_without_rebinding_send(self):
        game = self.materials['assign'][0]
        def add_second_question():
            from Assign.models import AssignQuestion
            question = AssignQuestion.objects.create(created_by=self.user, question_text='Ordnet die Flüsse zu.',
                left_items=['Paris', 'London'], right_items=['Seine', 'Themse'], correct_matches={'0': 0, '1': 1}, time_limit=37)
            game.selected_questions.add(question)
        self.db(add_second_question)
        page = self.page(reverse('admin_dashboard:assign_monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code,
            host=True)
        self.settle(page)
        page.wait_for_selector('#availableQuestions .host-list-entry')
        self.assertEqual(page.locator('#availableQuestions .host-list-entry:visible').count(), 2)
        page.locator('.question-time-input').first.fill('55')
        page.wait_for_function('!!window.adminGameMonitor')
        page.evaluate("""() => {
            window.layoutSendCalls = 0;
            window.adminGameMonitor.sendQuestion = () => window.layoutSendCalls++;
            document.querySelector('#liveResponses').innerHTML = '<p>Antwort aus der vorherigen Frage</p>';
        }""")
        page.locator('[data-host-question-select]').first.click()
        page.wait_for_selector('[data-host-layout-screen="prepared"]')
        self.assertEqual(page.locator('#availableQuestions .host-list-entry:visible').count(), 1)
        self.assertEqual(page.locator('.host-list-entry:visible .question-time-input').input_value(), '55')
        self.assertEqual(page.evaluate('window.layoutSendCalls'), 0)
        self.assertFalse(page.get_by_text('Antwort aus der vorherigen Frage', exact=True).is_visible())
        self.assertFalse(page.locator('.host-layout-roster').is_visible())
        page.locator('[data-host-question-select]').first.click()
        self.assertEqual(page.evaluate('window.layoutSendCalls'), 1)
        page.locator('[data-host-question-back]').click()
        page.wait_for_selector('[data-host-layout-screen="overview"]')
        self.assertEqual(page.locator('#availableQuestions .host-list-entry:visible').count(), 2)
        self.assertTrue(page.locator('.host-layout-roster').is_visible())
        self.assertFalse(page.locator('.host-layout-responses').is_visible())

    def test_initial_connection_gates_start_and_failure_keeps_retry_available(self):
        script = (Path(__file__).resolve().parent.parent / 'static/js/host-monitor-layout.js').read_text(encoding='utf-8')
        for event in ('open', 'close', 'error'):
            with self.subTest(event=event):
                page = self.browser.new_page()
                try:
                    page.set_content('''<header><div class="navbar-content"><div class="navbar-left"></div></div></header>
                        <main data-host-layout="assign" data-host-game-label="Assign">
                        <div class="quiz-status-header"><h2 class="quiz-title">Connecting</h2>
                        <button id="startQuizBtn" data-host-game-start>Start</button></div>
                        <section class="card question-panel"></section></main>
                        <script>window.starts=0;window.transport=new EventTarget();transport.readyState=0;
                        window.adminGameMonitor={websocket:transport};
                        document.querySelector('button').onclick=()=>window.starts++;</script>
                        <script>''' + script + '</script>')
                    button = page.locator('[data-host-game-start]')
                    self.assertTrue(button.is_disabled())
                    self.assertEqual(page.evaluate('window.starts'), 0)
                    page.evaluate("event => {transport.readyState=event==='open'?1:3;transport.dispatchEvent(new Event(event));}", event)
                    self.assertFalse(button.is_disabled())
                    button.click()
                    self.assertEqual(page.evaluate('window.starts'), 1)
                finally:
                    page.close()

    def test_sorting_review_emphasizes_responses_and_survives_reload(self):
        def review():
            self.activate('sorting_ladder')
            session = self.materials['sorting_ladder'][2]
            session.reveal_state = 'awaiting_reveal'
            session.is_round_active = False
            session.save()

        self.db(review)
        game = self.materials['sorting_ladder'][0]
        page = self.page(reverse('admin_dashboard:sorting_ladder_monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code, host=True)
        for reload in (False, True):
            if reload:
                page.reload(wait_until='domcontentloaded')
            self.settle(page)
            page.wait_for_selector('[data-host-layout-screen="review"][data-host-layout-focus="responses"]')
            self.assertTrue(page.locator('#showSolutionBtn').is_visible())
            self.assertEqual(page.locator('.host-layout-responses').evaluate('e => getComputedStyle(e).backgroundColor'), 'rgb(255, 255, 255)')
            self.assertNotEqual(page.locator('.host-layout-primary').evaluate('e => getComputedStyle(e).backgroundColor'), 'rgb(255, 255, 255)')

    def test_where_list_without_maps_keeps_original_send_path_and_live_map_on_reload(self):
        game, _question, _session = self.materials['where']

        def questions():
            from io import BytesIO
            from PIL import Image
            from django.core.files.uploadedfile import SimpleUploadedFile
            from where_is_this.models import WhereQuestion
            europe = WhereQuestion.objects.create(question_text='Wo liegt Paris?',
                correct_latitude=48.85, correct_longitude=2.35, map_type='europe', time_limit=47, created_by=self.user)
            germany = WhereQuestion.objects.create(question_text='Wo liegt Hamburg?',
                correct_latitude=53.55, correct_longitude=10, map_type='germany', time_limit=83, created_by=self.user)
            photo = BytesIO()
            Image.new('RGB', (160, 80), '#bfd7e8').save(photo, format='PNG')
            germany.image.save('preview.png', SimpleUploadedFile('preview.png', photo.getvalue(), content_type='image/png'))
            game.selected_questions.add(europe, germany)
            return germany.pk
        chosen = self.db(questions)
        context = self.context(host=True, viewport={'width': 1440, 'height': 1000})
        page = context.new_page()
        page.set_default_timeout(15000)
        sends = []
        page.on('websocket', lambda socket: socket.on('framesent', lambda payload: sends.append(json.loads(payload))))
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto(self.live_server_url + reverse('admin_dashboard:where_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, wait_until='domcontentloaded')
        self.settle(page)
        self.assertEqual(page.locator('.host-native-question-list .host-list-entry').count(), 3)
        self.assertEqual(page.locator('[data-host-question-map], .host-question-map').count(), 0)
        self.assertFalse(page.locator('#whereMap').is_visible())
        for entry in page.locator('.host-native-question-list .host-list-entry').all():
            self.assertLessEqual(entry.bounding_box()['height'], 120)
        photo = page.locator(f'.host-list-entry[data-question-id="{chosen}"] .question-thumbnail')
        self.assertTrue(photo.is_visible())
        self.assertLessEqual(photo.bounding_box()['height'], 30)
        page.screenshot(path=str(self.output / 'where-no-maps-overview.png'), full_page=True)
        page.click(f'[data-host-list-action="sendQuestionBtn"][data-question-id="{chosen}"]')
        page.wait_for_selector('[data-host-screen="question"]')
        page.wait_for_function('id => HostQuestionList.isPlayed(id)', arg=chosen)
        self.assertEqual(page.inner_text('#questionText'), 'Wo liegt Hamburg?')
        actions = [data for data in sends if data.get('type') == 'admin_send_question']
        self.assertEqual(len(actions), 1)
        self.assertEqual(str(actions[0]['question_id']), str(chosen))
        self.assertFalse(page.locator('.host-native-question-list').is_visible())
        self.assertTrue(page.locator('#whereMap').is_visible())
        page.wait_for_selector('#whereMap[data-loaded="true"] [data-map-region="germany"]')
        page.reload(wait_until='domcontentloaded')
        self.settle(page)
        page.wait_for_selector('[data-host-screen="question"]')
        self.assertTrue(page.evaluate('id => HostQuestionList.isPlayed(id)', chosen))
        self.assertEqual(page.inner_text('#questionText'), 'Wo liegt Hamburg?')
        self.assertTrue(page.locator('#whereMap').is_visible())
        page.wait_for_selector('#whereMap[data-loaded="true"] [data-map-region="germany"]')
        self.assertFalse(self.errors)

    def test_where_question_editor_can_create_questions_with_each_map(self):
        from where_is_this.models import WhereQuestion

        page = self.page(reverse('admin_dashboard:where_management'), host=True)
        for region in ('world_mercator', 'germany', 'europe'):
            with self.subTest(region=region):
                page.evaluate("""() => {
                    const dialog = document.getElementById('editQuestionModal');
                    dialog.classList.add('show');
                    dialog.dispatchEvent(new Event('shown.bs.modal'));
                }""")
                page.locator('#mapType').select_option(region)
                page.wait_for_selector(f'#locationMap[data-loaded="true"] [data-map-region="{region}"]')
                page.fill('#questionText', f'Kartenprüfung {region}')
                page.locator('#locationMap svg').click()
                page.wait_for_function("document.getElementById('latitude').value && document.getElementById('longitude').value")
                with page.expect_response(lambda reply: reply.url.endswith(reverse('admin_dashboard:add_where_question'))) as saved:
                    page.click('#submitQuestionBtn')
                self.assertEqual(saved.value.status, 200)
                self.assertEqual(self.db(lambda: WhereQuestion.objects.get(question_text=f'Kartenprüfung {region}').map_type), region)
                page.reload(wait_until='domcontentloaded')
        self.assertFalse(self.errors, self.errors)

    def test_wann_list_uses_existing_confirmed_question_start(self):
        game, question, _session = self.materials['wann_war_das']
        def enable_manual_flow():
            from .authoritative_state import get_runtime_state
            from .models import GameRuntimeState
            runtime = get_runtime_state('wann_war_das', game.room_code, self.hub.code)
            runtime.question_flow_mode = GameRuntimeState.QUESTION_FLOW_MANUAL_THREE_PHASE
            runtime.save(update_fields=['question_flow_mode'])
            question.seconds_per_step = 7
            question.time_limit = 91
            question.save(update_fields=['seconds_per_step', 'time_limit'])
        self.db(enable_manual_flow)
        page = self.page(reverse('admin_dashboard:wann_war_das_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        answer = page.locator('.host-native-question-list .host-list-answer')
        self.assertEqual(answer.locator('span:not(.host-list-label)').inner_text(), '1989')
        self.assertEqual(page.locator('.host-native-question-list .host-list-time label').inner_text(), 'Neue Toleranz')
        self.assertEqual(page.locator('.host-native-question-list .host-list-time output').inner_text(), '7 Sek.')
        self.assertEqual(page.locator('.host-native-question-list .host-list-time input').count(), 0)
        self.assertNotRegex(page.inner_text('body'), r'(?i)gef(?:ä|ae)hrliche Aktion')
        self.assertTrue(page.locator('.quiz-running-controls #endGameBtn').is_visible())
        page.screenshot(path=str(self.output / 'wann-warn-free-overview.png'), full_page=True)
        button = page.locator('[data-host-list-action="startQuestionBtn"]')
        page.wait_for_selector('[data-host-list-action="startQuestionBtn"]:not([disabled])')
        button.click()
        page.wait_for_selector('[data-host-screen="question"]')
        pending_prompt = page.locator('#hostQuestionPrompt .host-reveal-pending')
        pending_prompt.wait_for()
        self.assertEqual(page.locator('#hostQuestionPrompt').text_content(), question.question_text)
        self.assertIn('1989', page.inner_text('#questionPreview'))
        self.assertTrue(page.locator('#openAnsweringBtn').is_visible())
        self.assertEqual(page.locator('.host-question-phase-label').inner_text(), 'Frage vorgestellt')
        def current_question():
            game.refresh_from_db()
            question.refresh_from_db()
            return game.current_question_id, question.seconds_per_step, question.get_effective_time_limit()
        self.assertEqual(self.db(current_question), (question.pk, 7, 91))
        page.locator('#openAnsweringBtn').click()
        page.wait_for_function("document.querySelector('.host-question-phase-label')?.textContent === 'Antwortphase läuft'")
        self.assert_running_clock(page, 'wann_war_das')
        self.assertGreater(page.locator('#endQuestionBtn').bounding_box()['y'], page.locator('#questionPreview').bounding_box()['y'])
        page.screenshot(path=str(self.output / 'wann_war_das-question.png'))
        self.assertFalse(self.errors)

    def test_waiting_header_offers_start_without_inactive_or_end_actions(self):
        for key in ('where', 'buzzer', 'wann_war_das', 'host_points'):
            with self.subTest(game=key):
                game = self.materials[key][0]
                def waiting():
                    game.status = 'waiting'
                    game.started_at = None
                    game.save(update_fields=['status', 'started_at'])
                self.db(waiting)
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                self.settle(page)
                page.wait_for_selector('.host-layout-status[data-host-status="waiting"]')
                start = page.locator('.quiz-running-controls :is(#startQuizBtn, #startGameBtn)')
                self.assertTrue(start.is_visible())
                self.assertEqual(start.text_content().strip(), 'Spiel starten')
                self.assertFalse(page.locator('#setInactiveBtn').is_visible())
                self.assertFalse(page.locator('#endQuizBtn, #endGameBtn').is_visible())
                if key == 'wann_war_das':
                    self.assertTrue(page.locator('.host-layout-tutorial-option').is_visible())
                page.locator('.navbar-top').screenshot(path=str(self.output / (key + '-header-waiting.png')))
                page.close()
        self.assertFalse(self.errors)

    def test_header_pause_and_resume_reuses_the_current_game(self):
        for key in ('where', 'buzzer', 'wann_war_das', 'host_points'):
            with self.subTest(game=key):
                game = self.materials[key][0]
                def isolate_game():
                    for other_key, (other, _, _) in self.materials.items():
                        type(other).objects.filter(pk=other.pk).update(status='active' if other_key == key else 'waiting')
                    self.hub.current_step_index = self.hub.steps.get(game_key=key).order
                    self.hub.save(update_fields=['current_step_index'])
                    step = self.hub.steps.get(game_key=key)
                    step.intro_started_at = timezone.now() - timedelta(seconds=30)
                    step.intro_ends_at = timezone.now() - timedelta(seconds=20)
                    step.intro_state_revision = 7
                    step.save(update_fields=['intro_started_at', 'intro_ends_at', 'intro_state_revision'])
                    if key in {'where', 'wann_war_das'}:
                        self.activate(key)
                self.db(isolate_game)
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                alerts = []
                page.on('dialog', lambda dialog: alerts.append(dialog.message))
                self.settle(page)
                self.assert_common_header(page)
                page.wait_for_selector('.quiz-running-controls #setInactiveBtn:not([disabled])')
                def identity():
                    game.refresh_from_db()
                    step = self.hub.steps.get(game_key=key)
                    return (game.pk, game.started_at, getattr(game, 'current_question_id', None), list(game.participants.order_by('pk').values_list('pk', 'total_score')),
                        step.intro_started_at, step.intro_ends_at, step.intro_state_revision)
                before = self.db(identity)
                page.locator('.quiz-running-controls #setInactiveBtn').click()
                page.wait_for_selector('.host-layout-status[data-host-status="inactive"]')
                start = page.locator('.quiz-running-controls :is(#startQuizBtn, #startGameBtn)')
                self.assertTrue(start.is_visible())
                self.assertEqual(start.text_content().strip(), 'Spiel reaktivieren')
                self.assertEqual(start.get_attribute('data-host-game-resume'), 'true')
                self.assertEqual(page.locator('.host-layout-tutorial-option:visible').count(), 0)
                self.assertFalse(page.locator('#setInactiveBtn').is_visible())
                self.assertFalse(page.locator('#endQuizBtn, #endGameBtn').is_visible())
                page.screenshot(path=str(self.output / (key + '-header-inactive.png')), full_page=True)
                page.locator('.navbar-top').screenshot(path=str(self.output / (key + '-header-inactive-strip.png')))
                page.reload(wait_until='domcontentloaded')
                self.settle(page)
                page.wait_for_selector('.host-layout-status[data-host-status="inactive"]')
                page.locator('.quiz-running-controls :is(#startQuizBtn, #startGameBtn)').click()
                try:
                    page.wait_for_selector('.host-layout-status[data-host-status="active"]')
                except Exception:
                    self.fail(f'Resume failed for {key}: alerts={alerts}, messages={page.evaluate("hostLayoutMessages")}, errors={self.errors}')
                self.assert_common_header(page)
                self.assertEqual(self.db(identity), before)
                page.screenshot(path=str(self.output / (key + '-header-resumed.png')), full_page=True)
                page.close()
        self.assertFalse(self.errors)

    def test_end_game_actions_remain_operable_without_danger_cards(self):
        for key in ('buzzer', 'wann_war_das'):
            with self.subTest(game=key):
                game = self.materials[key][0]
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                self.settle(page)
                self.assertNotRegex(page.inner_text('body'), r'(?i)gef(?:ä|ae)hrliche Aktion')
                button = page.locator('.quiz-running-controls #endGameBtn')
                self.assertEqual(page.locator('#endGameBtn').count(), 1)
                page.wait_for_selector('.quiz-running-controls #endGameBtn:not([disabled])')
                page.screenshot(path=str(self.output / (key + '-no-danger-overview.png')), full_page=True)
                button.click()
                page.wait_for_function('document.body.dataset.hostGameStatus === "completed"')
                self.assertEqual(page.locator('.host-layout-status').text_content().strip().casefold(), 'spiel beendet')
                self.assertTrue(button.is_disabled())
                def game_status():
                    game.refresh_from_db()
                    return game.status
                self.assertEqual(self.db(game_status), 'completed')
                page.close()
        self.assertFalse(self.errors)

    def test_active_hosts_see_correct_pairs_order_and_clue_solution(self):
        for key, solutions in {
            'assign': ['Deutschland → Berlin', 'Frankreich → Paris'],
            'sorting_ladder': ['Berlin', 'Paris', 'Rom'],
            'clue_rush': ['Richtige Lösung: Berlin'],
        }.items():
            with self.subTest(game=key):
                self.db(lambda: self.activate(key))
                game = self.materials[key][0]
                path = reverse(f'admin_dashboard:{key}_monitor', args=[game.room_code])
                page = self.page(f'{path}?hub_session={self.hub.code}', host=True)
                solution = page.locator('[data-host-question-solution]')
                solution.wait_for()
                actual = solution.locator('li').all_inner_texts() if key != 'clue_rush' else [solution.inner_text()]
                self.assertEqual(actual, solutions)

    def test_where_question_shows_live_markers_and_keeps_roster_in_overview(self):
        def answer():
            from where_is_this.runtime import save_input
            self.activate('where')
            game, question, _session = self.materials['where']
            save_input(game, game.participants.get(name='Alpha'), {'question_id': question.pk,
                'round_id': 1, 'latitude': 52.5, 'longitude': 13.4}, confirm=True)

        self.db(answer)
        game = self.materials['where'][0]
        page = self.page(reverse('admin_dashboard:where_monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code, host=True)
        self.settle(page)
        self.assertIn('52.5000, 13.4000', page.inner_text('#whereHostResponses'))
        self.assertEqual(page.locator('#whereHostResponses [data-status=waiting]').count(), 2)
        self.assertFalse(page.locator('#whereLeaderboard').is_visible())
        self.assertTrue(page.locator('#whereMap').is_visible())
        page.locator('#whereMap [data-marker="target"]').first.wait_for()

    def test_numeric_response_list_restores_all_25_answers_without_scoring_on_reload(self):
        def answers():
            from Estimation.models import EstimationAnswer
            self.activate('estimation')
            game, question, session = self.materials['estimation']
            session.question_rounds = [question.pk]
            session.save(update_fields=['question_rounds'])
            for index in range(4, 26):
                game.participants.create(name=f'Team {index:02}', hub_session_code=self.hub.code)
            for index, player in enumerate(game.participants.order_by('pk')):
                EstimationAnswer.objects.create(quiz=game, question=question, participant=player,
                    round_number=session.current_question_number, user_answer=0 if index == 0 else 368 + index)
            # Same source question in another occurrence must not leak into this list.
            EstimationAnswer.objects.create(quiz=game, question=question, participant=game.participants.first(),
                round_number=session.current_question_number + 1, user_answer=999999)
            outsider = game.participants.create(name='Andere Session', hub_session_code='OTHER')
            EstimationAnswer.objects.create(quiz=game, question=question, participant=outsider,
                round_number=session.current_question_number, user_answer=888888)
            return list(game.participants.order_by('pk').values_list('total_score', flat=True))
        before = self.db(answers)
        game = self.materials['estimation'][0]
        page = self.page(reverse('admin_dashboard:estimation_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        for reload in (False, True):
            if reload:
                page.reload(wait_until='domcontentloaded')
            self.settle(page)
            self.assertEqual(page.locator('#liveResponses .host-response-item').count(), 25)
            self.assertEqual(page.locator('#liveResponses [data-status=submitted]').count(), 25)
            self.assertEqual(page.locator('#liveResponses .response-avatar').count(), 0)
            self.assertNotIn('999999', page.inner_text('#liveResponses'))
            self.assertNotIn('Andere Session', page.inner_text('#liveResponses'))
            self.assertNotIn('888888', page.inner_text('#liveResponses'))
            self.assertRegex(page.locator('#liveResponses [data-participant=Alpha] .response-answer').inner_text(), r'^0\b')
            self.assertAlmostEqual(page.locator('.host-layout-primary').bounding_box()['y'],
                page.locator('.host-layout-responses').bounding_box()['y'], delta=1)
            for row in page.locator('#liveResponses .host-response-line').all():
                self.assertLessEqual(row.bounding_box()['height'], 58)
        self.assertEqual(self.db(lambda: list(game.participants.order_by('pk').values_list('total_score', flat=True))), before)
        page.screenshot(path=str(self.output / 'estimation-responses-25.png'), full_page=True)
        self.assertFalse(self.errors)

    def test_response_symbols_and_clue_context_do_not_need_avatars(self):
        self.db(lambda: self.activate('clue_rush'))
        game = self.materials['clue_rush'][0]
        page = self.page(reverse('admin_dashboard:clue_rush_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        # Exercise the native host renderer with its existing server projection.
        page.evaluate("""() => {
            const {responseQuestionId: question_id, responseRound: round_number} = adminGameMonitor;
            adminGameMonitor.addLiveResponse({answer_id:101, participant_name:'Alpha', answer_text:'Berlin',
                question_id, round_number, is_correct:true, points_earned:3, submitted_clue_number:2});
            adminGameMonitor.addLiveResponse({answer_id:102, participant_name:'Beta', answer_text:'Paris',
                question_id, round_number, is_correct:false, points_earned:0, submitted_clue_number:3, can_mark_correct:true});
            adminGameMonitor.applyCorrectedAnswer({response:{answer_id:103, participant_name:'Beta',
                question_id, round_number:round_number + 1, answer_text:'Rom', is_manual_override:true}});
        }""")
        self.assertEqual(page.locator('#liveResponses [data-status=correct]').inner_text(), '✓')
        self.assertEqual(page.locator('#liveResponses [data-status=incorrect]').inner_text(), 'X')
        self.assertEqual(page.locator('#liveResponses [data-status=waiting]').inner_text(), 'W')
        self.assertIn('Hinweis 2', page.locator('#liveResponses [data-participant=Alpha]').inner_text())
        self.assertNotIn('manuell korrigiert', page.inner_text('#liveResponses'))
        self.assertTrue(page.locator('#liveResponses .promote-correct-btn[data-answer-id="102"]').is_visible())
        self.assertEqual(page.locator('#liveResponses .response-avatar').count(), 0)

        self.settle(page)
        page.screenshot(path=str(self.output / 'clue-rush-responses.png'), full_page=True)
        # Values and names remain text, even when they resemble markup; zero is an answer.
        page.evaluate("""() => HostResponseList.render(document.getElementById('liveResponses'),
            [{name:'<img src=x onerror=alert(1)>',state:'submitted',answer:0}])""")
        self.assertEqual(page.locator('#liveResponses img').count(), 0)
        self.assertEqual(page.locator('#liveResponses .response-answer').inner_text(), '0')
        page.evaluate("""() => HostResponseList.answers('quiz', document.getElementById('liveResponses'), [{
            participant_name:'Alpha',answer_id:401,is_correct:false,points_earned:1,
            field_results:[{key:'first',label:'Teil 1',answer:'Berlin',is_correct:true},
                {key:'second',label:'Teil 2',answer:'Paris',is_correct:false}]}])""")
        group = page.locator('#liveResponses details[data-participant=Alpha]')
        self.assertIn('1/2 Teilantworten richtig', group.locator('summary').inner_text())
        self.assertEqual(group.locator('summary [data-status=partial]').count(), 1)
        group.locator('summary').click()
        correction = group.locator('.promote-field-correct-btn')
        self.assertEqual(correction.get_attribute('data-answer-id'), '401')
        self.assertEqual(correction.get_attribute('data-field-key'), 'second')
        self.assertFalse(self.errors)

    def test_blackjack_and_who_reload_show_current_native_response_values(self):
        for key in ('blackjack', 'who'):
            with self.subTest(game=key):
                def answer():
                    self.activate(key)
                    game, question, session = self.materials[key]
                    player = game.participants.get(name='Alpha')
                    if key == 'blackjack':
                        from black_jack_quiz.models import BlackJackAnswer
                        saved = BlackJackAnswer.objects.create(quiz=game, question=question, participant=player, user_answer=0)
                        # Legacy rows can lack the display question number. The
                        # authoritative identity is quiz/question/set occurrence.
                        BlackJackAnswer.objects.filter(pk=saved.pk).update(question_number=0)
                    else:
                        from who_is_lying.models import WhoAnswer
                        session.question_rounds = [question.pk]
                        session.save(update_fields=['question_rounds'])
                        WhoAnswer.objects.create(quiz=game, question=question, participant=player, selected_liars=[1], round_number=1)
                self.db(answer)
                game = self.materials[key][0]
                page = self.page(reverse('admin_dashboard:' + key + '_monitor', args=[game.room_code])
                    + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
                for reload in (False, True):
                    if reload:
                        page.reload(wait_until='domcontentloaded')
                    self.settle(page)
                    row = page.locator('#liveResponses [data-participant=Alpha]')
                    self.assertEqual(row.locator('[data-status=submitted]').count(), 1)
                    self.assertEqual(row.locator('.response-answer').inner_text(), '0' if key == 'blackjack' else 'Ada Lovelace')
                    self.assertIn('Sterne' if key == 'blackjack' else 'Zuordnungen', row.inner_text())
                page.screenshot(path=str(self.output / (key + '-responses-reload.png')), full_page=True)
                page.close()
        self.assertFalse(self.errors)

    def test_grouped_responses_keep_correction_drafts_and_one_delegated_action(self):
        self.db(lambda: self.activate('wer_weiss_mehr'))
        game = self.materials['wer_weiss_mehr'][0]
        page = self.page(reverse('admin_dashboard:wer_weiss_mehr_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        page.evaluate("""() => {
            window.responseSample = {phase:'round_active',current_round:1,question:{id:1},
                participants:[{name:'Alpha'},{name:'Beta'},{name:'Gamma'}],
                target_answers:[{id:1,text:'Berlin'},{id:2,text:'Paris'},{id:3,text:'Rom'}],
                responses:[{id:501,participant_name:'Alpha',answer_text:'Berlihn',is_correct:false},
                    {id:502,participant_name:'Alpha',answer_text:'Paris',is_correct:true}]};
            renderResponses(responseSample);
            window.correctionCalls=[];
            applyCorrection=(...args)=>correctionCalls.push(args);
        }""")
        self.assertEqual(page.locator('#responsesBox > .host-response-item').count(), 3)
        group = page.locator('#responsesBox details[data-participant=Alpha]')
        self.assertIn('2 Antworten', group.locator('summary').inner_text())
        self.assertFalse(group.evaluate('e => e.open'))
        group.locator('summary').click()
        select = group.locator('.correction-target[data-response-id="501"]')
        select.select_option('3')
        page.evaluate("""() => {
            responseSample.responses.push({id:503,participant_name:'Beta',answer_text:'Berlin',is_correct:true});
            renderResponses(responseSample); renderResponses(responseSample);
        }""")
        self.assertTrue(group.evaluate('e => e.open'))
        self.assertEqual(select.input_value(), '3')
        group.locator('.correction-btn[data-response-id="501"]').click()
        self.assertEqual(page.evaluate('correctionCalls'), [[501, 3]])
        page.screenshot(path=str(self.output / 'wer-weiss-mehr-response-details.png'), full_page=True)
        page.evaluate("""() => {
            responseSample.responses[0].is_manual_override = true;
            correctionDrafts.clear();
            renderResponses(responseSample);
        }""")
        self.assertEqual(page.locator('#responsesBox').get_by_text('manuell korrigiert').count(), 1)
        page.evaluate("""() => renderResponses({...responseSample, current_set_id: 2, responses: []})""")
        self.assertEqual(page.locator('#responsesBox').get_by_text('manuell korrigiert').count(), 0)
        self.assertFalse(self.errors)

    def test_sorting_response_list_distinguishes_selection_commit_and_waiting(self):
        self.db(lambda: self.activate('sorting_ladder'))
        game = self.materials['sorting_ladder'][0]
        page = self.page(reverse('admin_dashboard:sorting_ladder_monitor', args=[game.room_code])
            + '?hub_session=' + self.hub.code, host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        page.evaluate("""() => adminGameMonitor.renderRoundAnswerStatus({statuses:[
            {participant_name:'Alpha',has_answered:true,is_logged:true},
            {participant_name:'Beta',has_answered:true,is_logged:false},
            {participant_name:'Gamma',has_answered:false,is_logged:false}]})""")
        rows = page.locator('#roundAnswerStatusList')
        self.assertEqual(rows.locator('[data-status=submitted]').count(), 1)
        self.assertEqual(rows.locator('[data-status=selected]').count(), 1)
        self.assertEqual(rows.locator('[data-status=waiting]').count(), 1)
        self.assertIn('gegeben, noch nicht eingeloggt', rows.locator('[data-participant=Beta]').inner_text())
        self.assertEqual(rows.locator('.response-avatar').count(), 0)
        self.settle(page)
        page.screenshot(path=str(self.output / 'sorting-response-status.png'), full_page=True)
        self.assertFalse(self.errors)

    def test_target_keeps_task_selection_and_manual_review_on_the_host_route(self):
        from target_game.models import TargetGame
        from target_game.service import start_for_hub

        def setup_target():
            for other, _, _ in self.materials.values():
                type(other).objects.filter(pk=other.pk).update(status='waiting')
            game = TargetGame.objects.create(creator=self.user, title='Europäische Hauptstädte',
                scoring_mode='simple', answer_seconds=60)
            task = game.tasks.create(question_text='Nennt europäische Hauptstädte.',
                solutions=[{'text': 'Berlin', 'aliases': []}, {'text': 'Paris', 'aliases': []}])
            HubGameStep.objects.create(session=self.hub, order=20, game_key='target', room_code=game.room_code)
            with transaction.atomic():
                start_for_hub(game, self.hub.code)
            return game, task

        game, task = self.db(setup_target)
        page = self.page(reverse('target_game:monitor', args=[game.room_code]) + '?hub_session=' + self.hub.code,
            host=True, viewport={'width': 1440, 'height': 1000})
        self.settle(page)
        page.wait_for_selector('.host-layout-status[data-host-status="active"]')
        self.assert_common_header(page)
        page.wait_for_selector('#task option[value="' + str(task.pk) + '"]', state='attached')
        page.locator('.navbar-top').screenshot(path=str(self.output / 'target-header-active.png'))
        page.screenshot(path=str(self.output / 'target-overview.png'), full_page=True)
        page.select_option('#task', str(task.pk))
        with page.expect_response(lambda r: r.request.method == 'POST' and '/target/' in r.url) as response:
            page.click('#prepare')
        self.assertEqual(response.value.status, 200)
        page.wait_for_selector('[data-host-layout-screen="question"]')
        self.assertTrue(page.locator('#question-card').is_visible())
        self.assertTrue(page.locator('.host-layout-primary .host-question-phase').is_visible())
        self.assertGreater(page.locator('#host-controls').bounding_box()['y'], page.locator('#question-card').bounding_box()['y'])
        self.assertEqual(page.locator('.host-layout-primary').get_by_role('heading', name=QUESTION_HEADINGS).all_inner_texts(),
            ['Aktuelle Aufgabe'])
        self.assertTrue(page.locator('#corrections').is_visible())
        self.assertEqual(page.locator('.navbar-top [data-host-game-leave]').count(), 1)
        self.assertIn(game.title, page.inner_text('.navbar-top'))
        page.screenshot(path=str(self.output / 'target-question.png'), full_page=True)
        page.reload(wait_until='domcontentloaded')
        page.wait_for_selector('[data-host-layout-screen="question"]')
        self.assertIn('Hauptstädte', page.inner_text('#question'))
        def round_identity():
            from target_game.models import Run, Round
            run = Run.objects.get(game=game)
            return (run.pk, Round.objects.get(run=run).pk, run.step.intro_started_at,
                run.step.intro_ends_at, run.step.intro_state_revision)
        before = self.db(round_identity)
        with page.expect_response(lambda r: r.request.method == 'POST' and '/target/' in r.url) as paused:
            page.locator('.quiz-running-controls #setInactiveBtn').click()
        self.assertEqual(paused.value.status, 200)
        page.wait_for_selector('.host-layout-status[data-host-status="inactive"]')
        start = page.locator('.quiz-running-controls #startGameBtn')
        self.assertEqual(start.text_content().strip(), 'Spiel reaktivieren')
        with page.expect_response(lambda r: r.request.method == 'POST' and '/activate-game/' in r.url) as resumed:
            start.click()
        self.assertEqual(resumed.value.status, 200)
        page.wait_for_selector('.host-layout-status[data-host-status="active"]')
        self.assert_common_header(page)
        self.assertEqual(self.db(round_identity), before)
        self.assertIn('Hauptstädte', page.inner_text('#question'))
        with page.expect_response(lambda r: r.request.method == 'POST' and '/target/' in r.url) as ended:
            page.locator('.quiz-running-controls #finish').click()
        self.assertEqual(ended.value.status, 200)
        page.wait_for_selector('.host-layout-status[data-host-status="completed"]')
        self.assertFalse(page.locator('.quiz-running-controls #setInactiveBtn').is_visible())
        self.assertFalse(page.locator('.quiz-running-controls #finish').is_visible())
        self.assertFalse(self.errors)
