from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import Quiz, QuizParticipant, QuizQuestion, QuizSession


User = get_user_model()


class QuickQuizHostLayoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username='quick-layout-host',
            email='',
            password='testpass123',
        )
        self.client.force_login(self.user)
        self.question = QuizQuestion.objects.create(
            question_text='What is the capital of Australia?',
            question_type='multiple_choice',
            correct_answer='A',
            option_a='Canberra',
            option_b='Sydney',
            option_c='Melbourne',
            option_d='Perth',
            time_limit=30,
            created_by=self.user,
        )
        self.quiz = Quiz.objects.create(
            title='Quick Quiz',
            creator=self.user,
            status='waiting',
            tutorial_enabled=True,
            tutorial_title='Tutorial',
            tutorial_text='Explanation',
        )
        self.quiz.selected_questions.set([self.question])
        QuizSession.objects.get_or_create(quiz=self.quiz)
        QuizParticipant.objects.create(
            quiz=self.quiz,
            name='Anna',
            total_score=4,
            is_active=True,
        )

    def render_monitor(self):
        return self.client.get(
            reverse('admin_dashboard:quiz_monitor', args=[self.quiz.room_code])
        )

    def test_compact_monitor_keeps_existing_global_and_question_controls(self):
        response = self.render_monitor()
        html = response.content.decode('utf-8')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(html.count('data-quick-quiz-title'), 1)
        self.assertIn('Spieltyp: Quiz', html)
        self.assertIn('class="status-badge status-waiting host-layout-status"', html)
        self.assertIn('id="questionProgress"', html)
        self.assertIn('id="questionTimerWrapper"', html)
        self.assertIn('id="questionTimeLeft"', html)
        self.assertIn('id="participantsList"', html)
        self.assertIn('id="participantCount"', html)
        self.assertNotIn('data-participant-response-status', html)

        for hook in (
            'startQuizBtn',
            'showTutorialToggle',
            'playTutorialToggle',
            'showLeaderboardBtn',
            'backToHubBtn',
            'availableQuestions',
            'questionBankModal',
        ):
            self.assertIn(f'id="{hook}"', html, hook)
        self.assertNotIn('copy-lobby-btn-monitor', html)
        self.assertIn('question-time-input', html)
        self.assertIn('send-question-btn', html)
        self.assertIn('FRAGE SENDEN', html)
        self.assertIn('Fragensammlung', html)
        self.assertIn('id="hostPhaseLabel"', html)
        self.assertIn('id="hostPhaseHint"', html)
        self.assertIn('Nächster Schritt', html)

    def test_overview_has_participants_while_question_stage_has_live_responses(self):
        response = self.render_monitor()
        html = response.content.decode('utf-8')

        live_index = html.index('class="card question-panel host-monitor-current"')
        actions_index = html.index('class="question-actions-card host-monitor-actions"')
        responses_index = html.index('class="quiz-responses-column host-monitor-responses"')
        participants_index = html.index('class="quiz-participant-column host-monitor-participants"')
        question_list_index = html.index('class="card quiz-question-list-card host-monitor-question-list"')

        self.assertLess(live_index, actions_index)
        self.assertLess(actions_index, responses_index)
        self.assertLess(responses_index, question_list_index)
        self.assertLess(question_list_index, participants_index)
        self.assertIn('host-monitor-main d-none" id="questionDetailScreen"', html)
        self.assertIn('quiz-overview-grid" id="quizOverviewScreen"', html)
        question_stage = html.split('id="questionDetailScreen"', 1)[1].split('id="quizOverviewScreen"', 1)[0]
        self.assertNotIn('id="participantsList"', question_stage)
        self.assertIn('id="liveResponses"', question_stage)
        self.assertNotIn('class="card question-actions-card', question_stage)
        self.assertIn('id="currentQuestionBody"', html)
        self.assertIn('id="questionActionsBody"', html)
        self.assertIn('Noch keine Frage aktiv', html)
        self.assertIn('Fragenliste', html)
        self.assertIn('id="questionSelection"', html)

    def test_participant_panel_shows_points_without_question_status_or_duplicate_answer(self):
        response = self.render_monitor()
        html = response.content.decode('utf-8')
        participant_panel = html.split('<aside class="quiz-participant-column ', 1)[1].split('</aside>', 1)[0]

        self.assertIn('Teilnehmer (', participant_panel)
        participant_header = participant_panel.split('class="card-body"', 1)[0]
        self.assertIn('host-layout-roster-header', participant_header)
        self.assertIn('id="showLeaderboardBtn"', participant_header)
        question_list = html.split('id="questionSelection"', 1)[1].split('<aside class="quiz-participant-column ', 1)[0]
        self.assertNotIn('id="showLeaderboardBtn"', question_list)
        self.assertIn('Anna', participant_panel)
        self.assertNotIn('Offen', participant_panel)
        score = response.context['participants'][0].total_score
        self.assertIn(f'{score} P.', participant_panel)
        self.assertNotIn('pts', participant_panel)
        self.assertNotIn('Frage auswählen, Vorschau prüfen', html)
        self.assertNotIn('Canberra', participant_panel)
        self.assertNotIn('response-answer', participant_panel)
        self.assertLess(html.index('id="liveResponses"'), html.index('<aside class="quiz-participant-column '))

    def test_layout_contains_no_redundant_phase_stats_or_invented_log(self):
        response = self.render_monitor()
        html = response.content.decode('utf-8')

        self.assertNotIn('Schnellaktionen', html)
        self.assertNotIn('Seit 00:', html)
        self.assertNotIn('Durchschnittszeit', html)
        self.assertNotIn('Aktueller Highscore', html)
        self.assertNotIn('Richtig beantwortet', html)
        self.assertNotIn('Spiel-Log', html)
        header = html.split('<header class="navbar-top">', 1)[1].split('</header>', 1)[0]
        self.assertNotIn('participantCount', header)
        self.assertIn('data-quick-quiz-title', header)
        self.assertIn('id="backToHubBtn"', header)
        self.assertNotIn('id="hostPhaseLabel"', header)
        self.assertNotIn('id="questionProgress"', header)
        self.assertNotIn('id="showLeaderboardBtn"', header)
        self.assertNotIn('lobby-link-compact', header)
        overview = html.split('id="quizOverviewScreen"', 1)[1]
        self.assertIn('id="showLeaderboardBtn"', overview)
        self.assertNotIn('class="lobby-link-compact"', overview)

    def test_status_is_next_to_game_controls_for_every_lifecycle_state(self):
        for status in ('waiting', 'active', 'inactive', 'completed'):
            with self.subTest(status=status):
                self.quiz.status = status
                self.quiz.save(update_fields=['status'])
                html = self.render_monitor().content.decode('utf-8')
                navbar = html.split('<header class="navbar-top">', 1)[1].split('</header>', 1)[0]
                identity, controls = navbar.split('host-layout-global-controls', 1)
                self.assertNotIn('id="statusBadge"', identity)
                self.assertEqual(navbar.count('id="statusBadge"'), 1)
                self.assertIn('id="statusBadge"', controls.split('class="quiz-running-controls"', 1)[1])
                self.assertNotIn('Gesamtes Quiz', navbar)

    def test_active_question_keeps_all_phase_and_review_action_hooks(self):
        source = Path(
            settings.BASE_DIR / 'templates' / 'admin_dashboard' / 'quiz_monitor.html'
        ).read_text(encoding='utf-8')

        self.assertIn('id="questionActionsTitle"', source)
        self.assertIn('id="questionActionsBody"', source)
        self.assertIn('host-monitor-current', source)
        self.assertIn('host-monitor-actions', source)
        self.assertIn('host-monitor-question-list', source)
        for hook in (
            'revealQuestionContentBtn',
            'openAnsweringBtn',
            'endQuestionBtn',
            'returnToQuestionOverviewBtn',
            'liveResponses',
            'responseCount',
            'editScoreModal',
            'editScoreSave',
        ):
            self.assertIn(hook, source)
        self.assertIn('ANTWORTMÖGLICHKEITEN ANZEIGEN', source)
        self.assertIn('ANTWORTPHASE STARTEN', source)
        self.assertIn('promote-correct-btn', source)
        self.assertIn('promote-field-correct-btn', source)
        self.assertNotIn('renderParticipantResponseStatuses', source)

    def test_layout_css_has_two_column_desktop_and_stacked_narrow_contract(self):
        source = Path(
            settings.BASE_DIR / 'templates' / 'admin_dashboard' / 'quiz_monitor.html'
        ).read_text(encoding='utf-8')

        self.assertIn('grid-template-columns: minmax(0, 1.72fr) minmax(20rem, 1fr);', source)
        self.assertIn('grid-template-rows: auto minmax(15rem, 1fr) auto;', source)
        self.assertIn('.quiz-question-list-card', source)
        self.assertIn('@media (max-width: 991.98px)', source)
        self.assertIn('grid-template-columns: minmax(0, 1fr);', source)
        self.assertIn('overflow-wrap: anywhere;', source)
        self.assertIn('min-width: 0;', source)

    def test_shared_navbar_defaults_remain_unchanged_outside_monitors(self):
        response = self.client.get(reverse('admin_dashboard:home'))
        html = response.content.decode('utf-8')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<body class="qa-host-root">', html)
        self.assertNotIn('quick-quiz-host-page', html)
        self.assertIn('Zielansage verwalten', html)
        navbar = html.split('<header class="navbar-top">', 1)[1].split('</header>', 1)[0]
        self.assertIn('class="page-title"', navbar)
        self.assertNotIn('data-host-layout=', html)
