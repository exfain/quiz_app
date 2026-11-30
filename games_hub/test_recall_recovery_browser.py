"""Exercise the shared recall transport on all regular Hub player routes."""
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from QuizGame.models import Quiz
from target_game.models import TargetGame
from target_game.service import start_for_hub

from . import test_host_monitor_layout as layout_fixture
from .models import HubGameStep, HubSession
from .playwright_e2e import install_browser_modal_test_stub
from .test_session_repairs_browser import SessionBrowserBase


class LobbyRecallRecoveryBrowserTests(SessionBrowserBase):
    def setUp(self):
        super().setUp()
        self.db(lambda: layout_fixture.MultiplayerHostLayoutBrowserTests.material(self))
        self.client.force_login(self.user)

    def context(self, **options):
        context = super().context(**options)
        if options.get('host'):
            install_browser_modal_test_stub(context)
        return context

    def lobby_url(self):
        return reverse('games_hub:lobby', args=[self.hub.code])

    def assert_recalled(self, page):
        page.wait_for_url(f'**{self.lobby_url()}?*return=1*')
        page.locator('#joinCard').wait_for(state='hidden')

    def recall_from_host(self, host):
        host.click('[data-session-panel-target="checkInPanel"]')
        host.click('#recallLobbyBtn')
        button = host.locator('#lobbyReturnGuardPrimaryBtn')
        button.click()
        with host.expect_response(lambda response: response.url.endswith('/recall-to-lobby/')) as result:
            button.click()
        self.assertEqual(result.value.status, 200)

    def test_clue_rush_start_recall_and_offline_reload(self):
        game, _, _ = self.materials['clue_rush']

        def reset_game():
            self.hub.steps.exclude(game_key='clue_rush').delete()
            type(game).objects.filter(pk=game.pk).update(status='waiting', started_at=None)
            game.participants.update(is_active=False)
            return list(self.hub.participants.order_by('nickname')[:2])

        players = self.db(reset_game)
        pages = []
        for player in players:
            context = self.context(player=player)
            context.add_init_script("""(() => {
                localStorage.removeItem('hub_session_code');
                window.screenLocks = 0;
                Object.defineProperty(navigator, 'wakeLock', {value: {
                    async request(type) {
                        if (type === 'screen') window.screenLocks++;
                        return {released: false, async release() { this.released = true; }};
                    }
                }});
                const Native = window.WebSocket;
                window.WebSocket = class extends Native {
                    constructor(...args) {
                        super(...args);
                        if (String(args[0]).includes('/ws/hub/')) {
                            this.addEventListener('open', () => window.hubRecallSocketReady = true);
                        }
                        this.addEventListener('message', event => {
                            if (JSON.parse(event.data).type !== 'players_recalled_to_lobby') return;
                            if (window.simulatedSleep) event.stopImmediatePropagation();
                            else window.name = 'received-live-recall';
                        });
                    }
                };
            })();""")
            page = context.new_page()
            page.goto(self.live_server_url + self.lobby_url(), wait_until='domcontentloaded')
            page.locator('#joinCard').wait_for(state='hidden')
            pages.append(page)

        host = self.page(reverse('games_hub:monitor', args=[self.hub.code]), host=True)
        host_events = []
        host.on('websocket', lambda socket: socket.on('framereceived', lambda event: host_events.append(event)))
        host.click(f'.launch-btn[data-room-code="{game.room_code}"]')
        host.wait_for_url('**/clue-rush/**/monitor/**')
        host.wait_for_function('window.adminGameMonitor?.websocket?.readyState === WebSocket.OPEN')
        host.click('#startQuizBtn')
        try:
            host.locator('#endQuizBtn:not(.d-none)').wait_for()
        except Exception as exc:
            self.fail(f'Clue Rush host did not start: {host_events[-12:]!r}; {self.errors}; {exc}')
        for page in pages:
            page.wait_for_url('**/clue-rush/play/**')
            page.wait_for_function("new URL(location.href).searchParams.has('hub_game_entered_at')")
            page.wait_for_function("window.screenLocks === 1")
            page.wait_for_function("window.hubRecallSocketReady === true")
        sleeping = pages[1]
        old_url = sleeping.url
        sleeping.evaluate('window.simulatedSleep = true')
        sleeping.context.set_offline(True)
        host.goto(self.live_server_url + reverse('games_hub:monitor', args=[self.hub.code]))
        self.recall_from_host(host)
        self.assert_recalled(pages[0])
        self.assertEqual(pages[0].evaluate('window.name'), 'received-live-recall')
        self.assertIn('/clue-rush/play/', sleeping.url)
        sleeping.context.set_offline(False)
        self.assert_recalled(sleeping)
        sleeping.goto(old_url, wait_until='domcontentloaded')
        self.assert_recalled(sleeping)
        self.assertFalse(self.db(lambda: game.participants.filter(is_active=True).exists()))

    def check_recovery_without_push(self, games):
        player = self.db(lambda: self.hub.participants.get(nickname='Alpha'))
        context = self.context(player=player)
        context.add_init_script("""(() => {
            const Native = window.WebSocket;
            window.WebSocket = class extends Native {
                constructor(...args) {
                    super(...args);
                    this.addEventListener('message', event => {
                        if (JSON.parse(event.data).type === 'players_recalled_to_lobby') event.stopImmediatePropagation();
                    });
                }
            };
        })();""")
        recall_url = reverse('games_hub:recall_session_participants_to_lobby', args=[self.hub.code])
        steps = self.db(lambda: list(self.hub.steps.order_by('order').values_list('room_code', flat=True)))
        def prepare_game(game):
            HubSession.objects.filter(pk=self.hub.pk).update(current_step_index=steps.index(game.room_code))
            if isinstance(game, TargetGame):
                game.participants.filter(participant=player).update(is_active=True)
            else:
                game.participants.filter(name=player.nickname).update(is_active=True)

        for namespace, game in games.items():
            with self.subTest(game=namespace):
                self.db(lambda: prepare_game(game))
                page = context.new_page()
                page.set_default_timeout(15000)
                try:
                    url = reverse(f'{namespace}:play', args=[game.room_code, player.nickname], query={
                        'hub_session': self.hub.code, 'hub_game_entered_at': timezone.now().isoformat(),
                    })
                    page.goto(self.live_server_url + url, wait_until='domcontentloaded')
                    self.assertIn('/play/', page.url)
                    response = self.db(lambda: self.client.post(recall_url))
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()['all_in_lobby'])
                    self.assert_recalled(page)
                finally:
                    page.close()

    def test_missed_push_recovers_on_real_player_pages(self):
        def add_quick_quiz():
            quiz = Quiz.objects.create(creator=self.user, title='Quick Quiz', status='active')
            quiz.participants.create(name='Alpha', hub_session_code=self.hub.code, is_active=True)
            HubGameStep.objects.create(session=self.hub, order=20, game_key='quiz', room_code=quiz.room_code)
            return quiz

        namespaces = {
            'where': 'where_is_this', 'who': 'who_is_lying', 'who_that': 'who_is_that', 'blackjack': 'black_jack_quiz',
        }
        games = {namespaces.get(key, key): game for key, (game, _, _) in self.materials.items()}
        games['quiz'] = self.db(add_quick_quiz)
        self.assertEqual(len(games), 13)
        self.check_recovery_without_push(games)

    def test_target_game_recovers_after_missed_push(self):
        def start_target():
            game = TargetGame.objects.create(creator=self.user, title='Zielansage',
                scoring_mode='simple', answer_seconds=60)
            game.tasks.create(question_text='Testaufgabe', solutions=[{'text': 'Berlin', 'aliases': []}])
            HubGameStep.objects.create(session=self.hub, order=20, game_key='target', room_code=game.room_code)
            with transaction.atomic():
                start_for_hub(game, self.hub.code)
            return game

        self.check_recovery_without_push({'target_game': self.db(start_target)})
