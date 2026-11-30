from target_game.models import TargetGame
from django.core.exceptions import PermissionDenied
import random
import string
import json
import logging
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.db.models import Max
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import JsonResponse, Http404
from django.urls import reverse
from django.db.models import Sum, F, Case, When, Value, IntegerField, Q
from django.db import connection, transaction, DatabaseError
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from .models import HubGameParticipantSnapshot, HubSession, HubParticipant, HubGameStep
from .host_permissions import authorize_game_host, user_can_manage_hub_session
from .lobby_join import MIN_NICKNAME_LENGTH, check_nickname_availability, nickname_validation_error
from .active_game_guard import resolve_session_game_activation
from .text_matching import validate_threshold, settings_locked as text_matching_settings_locked
from .check_in import (
    complete_session_check_in,
    get_check_in_state,
    participant_check_in,
    reset_session_check_in,
    set_participant_check_in_state,
    start_session_check_in,
)
from .lobby_return_flow import (
    LOBBY_RETURN_COUNTDOWN_SECONDS,
    broadcast_lobby_return_countdown_started,
    ensure_session_players_ready_for_game_start,
    get_lobby_return_countdown_state,
    mark_single_participant_inactive_for_lobby_return,
    recall_session_players,
)
from .spectator import build_spectator_state
from .voting import (
    close_session_voting,
    disable_session_voting,
    get_voting_state,
    open_session_voting,
    submit_session_vote,
)
from QuizGame.models import Quiz as QuizGameModel, QuizParticipant, QuizQuestion
from sorting_ladder.models import SortingLadderGame, SortingLadderParticipant, SortingQuestion
from clue_rush.models import ClueRushGame, ClueRushParticipant
from wer_weiss_mehr.models import WerWeissMehrGame, WerWeissMehrParticipant, WerWeissMehrQuestion
from Assign.models import AssignQuiz, AssignParticipant, AssignQuestion
from Estimation.models import EstimationQuiz, EstimationParticipant, EstimationQuestion
from where_is_this.models import WhereQuiz, WhereParticipant, WhereQuestion
from who_is_lying.models import WhoQuiz, WhoParticipant, WhoQuestion
from who_is_that.models import WhoThatQuiz, WhoThatParticipant, WhoThatQuestion
from black_jack_quiz.models import BlackJackQuiz, BlackJackParticipant, BlackJackQuestion
from buzzer.models import BuzzerGame, BuzzerParticipant
from host_points.models import HostPointsGame, HostPointsParticipant
from wann_war_das.models import WannWarDasGame, WannWarDasParticipant, WannWarDasQuestion


logger = logging.getLogger(__name__)


def gen_code(length=6):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))


def _session_join_url(request, session_code):
    from .utils import session_join_url
    return session_join_url(request, session_code)


def _managed_session_or_error(request, session_code):
    session = get_object_or_404(HubSession, code=session_code)
    if user_can_manage_hub_session(request.user, session):
        return session, None
    return None, JsonResponse({
        'success': False,
        'error': 'Keine Berechtigung fuer diese Session.',
        'code': 'unauthorized',
    }, status=403)


@require_http_methods(["GET", "POST"])
def join_session(request):
    """Participants enter a session code + nickname to join a hub session."""
    error = None
    if request.method == 'POST':
        code = (request.POST.get('code') or '').strip().upper()
        nickname = (request.POST.get('nickname') or '').strip(' ')
        if not code:
            error = 'Bitte einen Session-Code eingeben.'
        elif not nickname:
            error = 'Bitte einen Namen eingeben.'
        elif len(nickname) < MIN_NICKNAME_LENGTH:
            error = 'Der Name ist zu kurz.'
        elif nickname_validation_error(nickname):
            error = nickname_validation_error(nickname)[1]
        else:
            try:
                session = HubSession.objects.get(code=code)
                if session.ended_at:
                    error = 'Diese Session ist bereits beendet.'
                else:
                    from urllib.parse import urlencode
                    return redirect(
                        f"/hub/lobby/{session.code}/?{urlencode({'nickname': nickname})}"
                    )
            except HubSession.DoesNotExist:
                error = 'Session nicht gefunden. Bitte Code prüfen.'
    return render(request, 'hub/join_session.html', {'error': error})


@login_required
@require_http_methods(["GET", "POST"])
def create_session(request):
    if request.method == 'POST':
        name = request.POST.get('name') or ''
        code = request.POST.get('code') or gen_code()
        scoring_settings = _parse_scoring_settings(request.POST)
        from admin_dashboard.models import DashboardSettings
        try:
            text_match_threshold = validate_threshold(request.POST.get('text_match_threshold', DashboardSettings.load().text_match_threshold))
        except ValueError as exc:
            return render(request, 'hub/create_session.html', {'error': str(exc), **_get_game_instances()}, status=400)

        if HubSession.objects.filter(code=code).exists():
            return render(request, 'hub/create_session.html', {
                'error': 'A session with this code already exists. Please choose a different code.',
                **_get_game_instances(),
            })

        # games_order: JSON array of {"game_key": "...", "room_code": "..."} objects
        try:
            games_ordered = json.loads(request.POST.get('games_order', '[]'))
            if not isinstance(games_ordered, list):
                games_ordered = []
        except json.JSONDecodeError:
            games_ordered = []

        from duel.contracts import SessionType
        from duel.oral_material import ORAL_GAMES
        from duel.turn_material import TURN_GAMES
        from duel.input_material import INPUT_GAMES
        from duel.control_games import CONTROL_GAMES, validate_config
        try:
            session_type = SessionType(request.POST.get('session_type', 'multiplayer'))
            if session_type is SessionType.MULTIPLAYER and any(isinstance(e, dict) and e.get("game_key") == "bid" for e in games_ordered):
                raise ValueError("Das Gebotsspiel ist ausschlie?lich f?r 2-Spieler-Sessions freigegeben.")
            if session_type is SessionType.DUEL:
                if not games_ordered or any(not isinstance(e, dict) or e.get('game_key') not in {'estimation', 'quiz', *ORAL_GAMES, *TURN_GAMES, *INPUT_GAMES, *CONTROL_GAMES} for e in games_ordered):
                    raise ValueError('Der Duellspielplan enthält einen noch nicht unterstützten Spieltyp.')
                for entry in games_ordered:
                    planned = HubGameStep(game_key=entry['game_key'], duel_match_config=entry.get('duel_match_config', {}))
                    planned.clean()
                    validate_config(planned.game_key, planned.get_duel_match_config())
        except (ValueError, TypeError, ValidationError) as exc:
            return render(request, 'hub/create_session.html', {'error': str(exc), **_get_game_instances()}, status=400)

        for entry in games_ordered:
            game_key = entry.get('game_key', '')
            room_code = entry.get('room_code', '')
            if not game_key or not room_code:
                continue
            authorization = authorize_game_host(request.user, game_key, room_code)
            if not authorization.allowed:
                return render(request, 'hub/create_session.html', {
                    'error': authorization.message,
                    **_get_game_instances(),
                }, status=403)

        session = HubSession.objects.create(
            code=code,
            name=name,
            creator=request.user,
            session_type=session_type.value,
            is_active=False,
            text_match_threshold=text_match_threshold,
            **scoring_settings,
        )

        GAME_MODEL_MAP = {
            'quiz':           QuizGameModel,
            'estimation':     EstimationQuiz,
            'assign':         AssignQuiz,
            'where':          WhereQuiz,
            'who':            WhoQuiz,
            'who_that':       WhoThatQuiz,
            'blackjack':      BlackJackQuiz,
            'clue_rush':      ClueRushGame,
            'sorting_ladder': SortingLadderGame,
            'wer_weiss_mehr': WerWeissMehrGame,
            'buzzer':         BuzzerGame,
            'host_points':    HostPointsGame,
            'target': TargetGame,
            'wann_war_das':   WannWarDasGame,
        }

        for order, entry in enumerate(games_ordered):
            game_key = entry.get('game_key', '')
            room_code = entry.get('room_code', '')
            title = entry.get('title', game_key.replace('_', ' ').title())
            if not game_key or not room_code:
                continue
            # Reset the game instance to waiting so it can be played fresh
            model = GAME_MODEL_MAP.get(game_key)
            if model and session_type is SessionType.MULTIPLAYER:
                try:
                    from .session_results import freeze_previous_results
                    freeze_previous_results(game_key, model.objects.filter(room_code=room_code).first(), session.code)
                    model.objects.filter(room_code=room_code).update(status='waiting')
                except Exception:
                    pass
            HubGameStep.objects.create(
                session=session,
                order=order,
                game_key=game_key,
                room_code=room_code,
                title=title,
                **({'game_format': 'duel', 'duel_match_config': entry.get('duel_match_config', {})}
                   if session_type is SessionType.DUEL else {}),
            )

        return redirect('admin_dashboard:sessions_overview')

    return render(request, 'hub/create_session.html', _get_game_instances())


def _get_game_instances():
    """Return all game instances grouped by type for the session creation wizard."""
    GAME_TYPES = [
        ('quiz',           QuizGameModel,      'Quick Quiz',      'help-circle'),
        ('estimation',     EstimationQuiz,     'Estimation',      'bar-chart-2'),
        ('assign',         AssignQuiz,         'Assign',          'list-checks'),
        ('where',          WhereQuiz,          'Where Is This?',  'map-pin'),
        ('who',            WhoQuiz,            'Who Is Lying?',   'user-x'),
        ('who_that',       WhoThatQuiz,        'Who Is That?',    'users'),
        ('blackjack',      BlackJackQuiz,      'Black Jack',      'spade'),
        ('clue_rush',      ClueRushGame,       'Clue Rush',       'zap'),
        ('sorting_ladder', SortingLadderGame,  'Sorting Ladder',  'list-ordered'),
        ('buzzer',         BuzzerGame,         'Buzzer',          'radio-tower'),
        ('host_points',    HostPointsGame,     'Host-Punktevergabe', 'clipboard-list'),
        ('wann_war_das',   WannWarDasGame,    'Wann war das?',   'calendar-clock'),
        ('wer_weiss_mehr', WerWeissMehrGame,   'Wer weiß mehr?', 'layers'),
    ]
    from duel.models import BidGame
    GAME_TYPES.append(('target', TargetGame, 'Zielansage', 'flag'))
    GAME_TYPES.append(("bid", BidGame, "Gebotsspiel (nur Duell)", "gavel"))
    games = []
    for game_key, model, label, icon in GAME_TYPES:
        qs = model.objects.all().order_by('-created_at') if hasattr(model, 'created_at') else model.objects.all()
        for obj in qs:
            try:
                q_count = obj.selected_questions.count()
            except Exception:
                q_count = 0
            if game_key == 'target':
                q_count = obj.tasks.filter(is_active=True).count()
            games.append({
                'game_key': game_key,
                'label': label,
                'icon': icon,
                'title': getattr(obj, 'title', getattr(obj, 'name', str(obj))),
                'room_code': obj.room_code,
                'question_count': q_count,
                'status': getattr(obj, 'status', ''),
            })
    from admin_dashboard.models import DashboardSettings
    return {'all_game_instances': games, 'text_match_threshold': DashboardSettings.load().text_match_threshold}


def _parse_scoring_settings(data):
    scoring_mode = data.get('overall_scoring_mode') or HubSession.OVERALL_SCORING_SIMPLE
    weighting_mode = data.get('overall_weighting_mode') or HubSession.OVERALL_WEIGHTING_NONE
    if scoring_mode not in {HubSession.OVERALL_SCORING_SIMPLE, HubSession.OVERALL_SCORING_RANKING}:
        scoring_mode = HubSession.OVERALL_SCORING_SIMPLE
    if weighting_mode not in {HubSession.OVERALL_WEIGHTING_NONE, HubSession.OVERALL_WEIGHTING_LINEAR_CAP}:
        weighting_mode = HubSession.OVERALL_WEIGHTING_NONE
    try:
        weighting_step = float(data.get('weighting_step', 0.15))
    except (TypeError, ValueError):
        weighting_step = 0.15
    try:
        weighting_cap = float(data.get('weighting_cap', 2.0))
    except (TypeError, ValueError):
        weighting_cap = 2.0
    return {
        'overall_scoring_mode': scoring_mode,
        'overall_weighting_mode': weighting_mode,
        'weighting_step': max(weighting_step, 0.0),
        'weighting_cap': max(weighting_cap, 1.0),
    }


def _score_value_for_participant(participant):
    for attr in ('total_score', 'overall_points', 'total_points', 'final_score'):
        value = getattr(participant, attr, None)
        if value is not None:
            return value
    return 0


def _display_score(value):
    value = round(float(value or 0), 2)
    return int(value) if value.is_integer() else value


def get_game_participant_data(session, game_model, participant_model, room_code, game_key):
    """Helper function to get participant data for a specific game"""
    if game_key == 'target':
        from target_game.service import scores_for_session
        return scores_for_session(session, room_code)
    try:
        game = game_model.objects.get(room_code=room_code)
        # Only include participants who joined during this session's window
        participants_qs = participant_model.objects.filter(quiz=game, hub_session_code=session.code).select_related('quiz')
        if session.started_at:
            participants_qs = participants_qs.filter(joined_at__gte=session.started_at)
        if session.ended_at:
            participants_qs = participants_qs.filter(joined_at__lte=session.ended_at)
        participants = participants_qs
        
        data = {}
        for p in participants:
            score_value = _score_value_for_participant(p)
            accuracy_fn = getattr(p, 'get_average_accuracy', None)
            accuracy_value = accuracy_fn() if callable(accuracy_fn) else 0
            data[p.name] = {
                'score': score_value,
                'accuracy': accuracy_value
            }
        return data
    except game_model.DoesNotExist:
        return {}

def _legacy_get_leaderboard_data(session):
    """Generate leaderboard data for a session"""

    try:
        # Get all game steps for the session
        steps = session.steps.all().order_by('order')
        
        # Initialize response data
        games = []
        participants_data = {}
        instance_meta = {}
        
        # Map of game keys to their models and participant models
        # Keys must match HubGameStep.game_key values used throughout the app
        GAME_MODELS = {
            'quiz': (QuizGameModel, QuizParticipant, 'Quiz Game'),
            'clue_rush': (ClueRushGame, ClueRushParticipant, 'Clue Rush Game'),
            'estimation': (EstimationQuiz, EstimationParticipant, 'Estimation'),
            'assign': (AssignQuiz, AssignParticipant, 'Assign'),
            'who': (WhoQuiz, WhoParticipant, 'Who is Lying?'),
            'who_that': (WhoThatQuiz, WhoThatParticipant, 'Who is That?'),
            'where': (WhereQuiz, WhereParticipant, 'Where is This?'),
            'blackjack': (BlackJackQuiz, BlackJackParticipant, 'Black Jack'),
            'sorting_ladder': (SortingLadderGame, SortingLadderParticipant, 'Sorting Ladder'),
            'buzzer': (BuzzerGame, BuzzerParticipant, 'Buzzer'),
            'host_points': (HostPointsGame, HostPointsParticipant, 'Host-Punktevergabe'),
            'target': (TargetGame, None, 'Zielansage'),
            'wann_war_das': (WannWarDasGame, WannWarDasParticipant, 'Wann war das?'),
            'wer_weiss_mehr': (WerWeissMehrGame, WerWeissMehrParticipant, 'Wer weiß mehr?'),
        }
        
        # Process each game step
        for step in steps:
            if step.game_format != 'standard':
                continue  # Duel results never contribute to the evening ranking.
            game_key = step.game_key
            if game_key not in [g['key'] for g in games]:
                games.append({
                    'key': game_key,
                    'name': next((g[2] for k, g in GAME_MODELS.items() if k == game_key), game_key.title())
                })

            # Get participant data for this specific game instance (room)
            if game_key in GAME_MODELS and GAME_MODELS[game_key][1] is not None:
                game_model, participant_model, _ = GAME_MODELS[game_key]
                game_data = get_game_participant_data(session, game_model, participant_model, step.room_code, game_key)

                # Use a per-instance key so multiple steps of same type don't overwrite
                instance_key = f"{game_key}:{step.room_code}"

                # Record instance display metadata (title and type)
                type_name = next((g[2] for k, g in GAME_MODELS.items() if k == game_key), game_key.title())
                # Prefer the actual quiz object's title; fallback to step.title if present
                game_obj = None
                try:
                    game_obj = game_model.objects.only('title').get(room_code=step.room_code)
                except Exception:
                    game_obj = None
                game_title = (getattr(game_obj, 'title', None) or getattr(step, 'title', '') or '')
                # Points awarded to the winner of this step: position 1 → 1 pt, position 2 → 2 pts, …
                hub_points = step.order + 1
                instance_meta[instance_key] = {
                    'title': game_title,
                    'type': type_name,
                    'hub_points': hub_points,
                }

                # Determine winner score for this game
                max_score = max((d['score'] for d in game_data.values()), default=0)

                # Update participants data
                for name, data in game_data.items():
                    if name not in participants_data:
                        participants_data[name] = {
                            'name': name,
                            'total_score': 0,
                            'weighted_score': 0,
                            'games_played': 0,
                            'game_scores': {},
                            'game_accuracies': {}
                        }

                    # Count every game instance played
                    participants_data[name]['games_played'] += 1

                    # Store scores per instance to avoid overwriting when multiple steps exist
                    participants_data[name]['game_scores'][instance_key] = data['score']
                    participants_data[name]['game_accuracies'][instance_key] = data['accuracy']
                    participants_data[name]['total_score'] += data['score']

                    # Winner earns hub_points; ties share; 0 if no one scored
                    if max_score > 0 and data['score'] == max_score:
                        participants_data[name]['weighted_score'] += hub_points
        
        # Apply score adjustments from HubParticipant
        hub_participants = {
            hp.nickname: hp
            for hp in HubParticipant.objects.filter(session=session)
        }
        for name, pdata in participants_data.items():
            hp = hub_participants.get(name)
            pdata['hub_participant_id'] = hp.id if hp else None
            pdata['score_adjustment'] = hp.score_adjustment if hp else 0
            pdata['total_score'] += hp.score_adjustment if hp else 0

        # Convert to list and sort by weighted score
        participants = sorted(participants_data.values(), key=lambda x: x['weighted_score'], reverse=True)
    except Exception as e:
        print("Error getting leaderboard data:", e)
    return {
        'games': games,
        'participants': participants,
        'instances': instance_meta,
    }


def _ranking_points_for_scores(score_by_name, total_players=None):
    total_players = int(total_players or len(score_by_name))
    total_players = max(total_players, len(score_by_name))
    ordered = sorted(score_by_name.items(), key=lambda item: (-item[1], item[0].lower()))
    points_by_name = {}
    ranks_by_name = {}
    previous_score = None
    current_rank = 0

    for index, (name, score) in enumerate(ordered, start=1):
        if previous_score is None or score != previous_score:
            current_rank = index
            previous_score = score
        ranks_by_name[name] = current_rank
        points_by_name[name] = total_players - current_rank + 1

    return points_by_name, ranks_by_name


def _ranking_pool_meta(session, participant_count=None, participant_count_override=None, basis_override=None):
    if basis_override == 'snapshot':
        count = int(participant_count or 0)
        basis = 'snapshot'
        label = 'Spiel-Snapshot'
    elif session.check_in_completed:
        count = int(session.get_locked_participant_count() or 0)
        basis = 'check_in'
        label = 'Check-in'
    elif participant_count_override is not None:
        count = int(participant_count_override)
        basis = 'preview'
        label = 'Theoretische Teilnehmerzahl'
    else:
        count = int(participant_count or 0)
        basis = 'current_participants' if count > 0 else 'unavailable'
        label = 'Aktuelle Teilnehmer' if count > 0 else 'Nicht berechenbar'

    available = count > 0
    if basis == 'snapshot':
        message = f'Berechnet mit {count} Teilnehmern im Spiel-Snapshot.'
    elif session.check_in_completed:
        message = f'Berechnet mit {count} eingecheckten Teilnehmern.'
    elif basis == 'preview':
        message = f'Preview mit {count} Teilnehmern.'
    elif available:
        message = f'Preview mit {count} aktuellen Teilnehmern.'
    else:
        message = 'Ranking-Range nicht berechenbar, da noch keine Teilnehmerzahl vorliegt.'

    return {
        'participant_count': count,
        'basis': basis,
        'basis_label': label,
        'available': available,
        'message': message,
    }


def _ranking_score_range(session, weight, participant_count=None, participant_count_override=None, basis_override=None):
    pool = _ranking_pool_meta(
        session,
        participant_count=participant_count,
        participant_count_override=participant_count_override,
        basis_override=basis_override,
    )
    if session.overall_scoring_mode != HubSession.OVERALL_SCORING_RANKING:
        return {
            **pool,
            'min': None,
            'max': None,
            'weighted_min': None,
            'weighted_max': None,
        }
    if not pool['available']:
        return {
            **pool,
            'min': None,
            'max': None,
            'weighted_min': None,
            'weighted_max': None,
        }
    return {
        **pool,
        'min': 1,
        'max': pool['participant_count'],
        'weighted_min': _display_score(1 * weight),
        'weighted_max': _display_score(pool['participant_count'] * weight),
    }


def _empty_leaderboard_participant(name, hub_participant=None):
    return {
        'name': name,
        'total_score': 0,
        'weighted_score': 0,
        'overall_score': 0,
        'games_played': 0,
        'game_scores': {},
        'game_base_scores': {},
        'game_overall_scores': {},
        'game_ranks': {},
        'game_accuracies': {},
        'hub_participant_id': hub_participant.id if hub_participant else None,
        'score_adjustment': hub_participant.score_adjustment if hub_participant else 0,
    }


def _get_step_snapshot_pool(step):
    snapshots = list(
        HubGameParticipantSnapshot.objects
        .filter(game_step=step)
        .select_related('participant')
        .order_by('participant__joined_at', 'participant__nickname')
    )
    if not snapshots:
        return None
    included = [snapshot for snapshot in snapshots if snapshot.included_in_scoring]
    return {
        'has_snapshot': True,
        'participant_count': len(included),
        'snapshots': included,
        'participants_by_name': {
            snapshot.participant.nickname: snapshot
            for snapshot in included
        },
        'names': [snapshot.participant.nickname for snapshot in included],
    }


def get_leaderboard_data(session, participant_count_override=None):
    """Generate session-wide leaderboard data from concrete session game steps."""
    games = []
    participants = []
    instance_meta = {}

    try:
        steps = session.steps.all().order_by('order')
        participants_data = {}

        GAME_MODELS = {
            'quiz': (QuizGameModel, QuizParticipant, 'Quick Quiz'),
            'clue_rush': (ClueRushGame, ClueRushParticipant, 'Clue Rush'),
            'estimation': (EstimationQuiz, EstimationParticipant, 'Estimation'),
            'assign': (AssignQuiz, AssignParticipant, 'Assign'),
            'who': (WhoQuiz, WhoParticipant, 'Who is Lying?'),
            'who_that': (WhoThatQuiz, WhoThatParticipant, 'Who is That?'),
            'where': (WhereQuiz, WhereParticipant, 'Where is This?'),
            'blackjack': (BlackJackQuiz, BlackJackParticipant, 'Black Jack'),
            'sorting_ladder': (SortingLadderGame, SortingLadderParticipant, 'Sorting Ladder'),
            'buzzer': (BuzzerGame, BuzzerParticipant, 'Buzzer'),
            'host_points': (HostPointsGame, HostPointsParticipant, 'Host-Punktevergabe'),
            'target': (TargetGame, None, 'Zielansage'),
            'wann_war_das': (WannWarDasGame, WannWarDasParticipant, 'Wann war das?'),
            'wer_weiss_mehr': (WerWeissMehrGame, WerWeissMehrParticipant, 'Wer weiss mehr?'),
        }

        official_check_in_completed = session.check_in_completed
        official_participant_qs = session.get_official_participants()
        hub_participants = {
            hp.nickname: hp
            for hp in official_participant_qs.order_by('joined_at', 'nickname')
        }
        for name, hub_participant in hub_participants.items():
            participants_data[name] = _empty_leaderboard_participant(name, hub_participant)

        ranking_pool = _ranking_pool_meta(session, participant_count=len(participants_data))
        range_pool = _ranking_pool_meta(
            session,
            participant_count=len(participants_data),
            participant_count_override=participant_count_override,
        )

        for step in steps:
            game_key = step.game_key
            if step.game_format != 'standard' or game_key not in GAME_MODELS:
                continue

            game_model, participant_model, type_name = GAME_MODELS[game_key]
            game_obj = game_model.objects.filter(room_code=step.room_code).first()
            from .session_results import step_status
            game_status = step_status(step, game_obj)
            game_number = step.order + 1
            weight = session.get_game_weight(game_number)
            snapshot_pool = _get_step_snapshot_pool(step)
            range_participant_count = (
                snapshot_pool['participant_count']
                if snapshot_pool
                else range_pool['participant_count']
            )
            range_basis_override = 'snapshot' if snapshot_pool else None
            game_title = (
                (step.result_snapshot or {}).get('title')
                or getattr(game_obj, 'title', None)
                or getattr(step, 'title', '')
                or type_name
            )
            instance_key = f"step:{step.id}"
            meta = {
                'key': instance_key,
                'game_key': game_key,
                'room_code': step.room_code,
                'title': game_title,
                'name': game_title,
                'type': type_name,
                'game_number': game_number,
                'weight': _display_score(weight),
                'status': game_status,
                'score_range': _ranking_score_range(
                    session,
                    weight,
                    participant_count=range_participant_count,
                    participant_count_override=None if snapshot_pool else participant_count_override,
                    basis_override=range_basis_override,
                ),
            }
            games.append(meta)
            instance_meta[instance_key] = meta

            if game_status != 'completed':
                continue

            game_data = (step.result_snapshot or {}).get('scores')
            if game_data is None:
                game_data = get_game_participant_data(
                    session,
                    game_model,
                    participant_model,
                    step.room_code,
                    game_key,
                )
            if snapshot_pool:
                game_pool_names = snapshot_pool['names']
                for name, snapshot in snapshot_pool['participants_by_name'].items():
                    if name not in participants_data:
                        participants_data[name] = _empty_leaderboard_participant(name, snapshot.participant)
                game_participant_count = snapshot_pool['participant_count']
                score_by_name = {}
                for name, snapshot in snapshot_pool['participants_by_name'].items():
                    score_by_name[name] = 0 if snapshot.auto_zero else _display_score(game_data.get(name, {}).get('score', 0))
                ranking_pool = _ranking_pool_meta(
                    session,
                    participant_count=game_participant_count,
                    basis_override='snapshot',
                )
                range_pool = ranking_pool
                range_override = None
                range_basis_override = 'snapshot'
            else:
                for name in game_data:
                    if not official_check_in_completed and name not in participants_data:
                        participants_data[name] = _empty_leaderboard_participant(name)
                game_pool_names = list(participants_data.keys())
                ranking_pool = _ranking_pool_meta(session, participant_count=len(participants_data))
                range_pool = _ranking_pool_meta(
                    session,
                    participant_count=len(participants_data),
                    participant_count_override=participant_count_override,
                )
                score_by_name = {
                    name: _display_score(game_data.get(name, {}).get('score', 0))
                    for name in game_pool_names
                }
                range_override = participant_count_override
                range_basis_override = None

            meta['score_range'] = _ranking_score_range(
                session,
                weight,
                participant_count=range_pool['participant_count'],
                participant_count_override=range_override,
                basis_override=range_basis_override,
            )
            instance_meta[instance_key] = meta
            ranking_points, ranks = _ranking_points_for_scores(
                score_by_name,
                total_players=ranking_pool['participant_count'] if ranking_pool['available'] else None,
            )

            for name in game_pool_names:
                pdata = participants_data[name]
                raw_score = score_by_name.get(name, 0)
                accuracy = game_data.get(name, {}).get('accuracy', 0)
                if session.overall_scoring_mode == HubSession.OVERALL_SCORING_RANKING:
                    base_score = ranking_points.get(name, 0)
                    rank = ranks.get(name)
                else:
                    base_score = raw_score
                    rank = None

                overall_points = _display_score(base_score * weight)
                pdata['games_played'] += 1
                pdata['game_scores'][instance_key] = raw_score
                pdata['game_base_scores'][instance_key] = base_score
                pdata['game_overall_scores'][instance_key] = overall_points
                pdata['game_ranks'][instance_key] = rank
                pdata['game_accuracies'][instance_key] = accuracy
                pdata['total_score'] = _display_score(pdata['total_score'] + raw_score)
                pdata['weighted_score'] = _display_score(pdata['weighted_score'] + overall_points)
                pdata['overall_score'] = pdata['weighted_score']

        for pdata in participants_data.values():
            pdata['total_with_adjustment'] = _display_score(
                pdata['weighted_score'] + (pdata.get('score_adjustment') or 0)
            )

        participants = sorted(
            participants_data.values(),
            key=lambda pdata: (-float(pdata.get('total_with_adjustment') or 0), pdata['name'].lower()),
        )
        previous_score = None
        rank = 0
        for position, participant in enumerate(participants, 1):
            score = participant['total_with_adjustment']
            if score != previous_score:
                rank = position
            participant['rank'] = rank
            previous_score = score
    except Exception as e:
        print("Error getting leaderboard data:", e)

    return {
        'games': games,
        'participants': participants,
        'instances': instance_meta,
        'settings': {
            'overall_scoring_mode': session.overall_scoring_mode,
            'overall_weighting_mode': session.overall_weighting_mode,
            'weighting_step': session.weighting_step,
            'weighting_cap': session.weighting_cap,
            'check_in_status': session.check_in_status,
            'locked_participant_count': session.locked_participant_count,
            'ranking_pool': _ranking_pool_meta(
                session,
                participant_count=len(participants),
                participant_count_override=participant_count_override,
            ),
        },
    }


def get_participant_leaderboard_data(session, participant_name):
    """Return the authoritative leaderboard reduced to one participant and neighbours."""
    leaderboard = get_leaderboard_data(session)
    current_hub_participant = (
        session.get_official_participants()
        .filter(nickname=(participant_name or '').strip())
        .only('id')
        .first()
    )
    current_hub_participant_id = current_hub_participant.id if current_hub_participant else None
    ranked_participants = []

    for index, participant in enumerate(leaderboard.get('participants', []), start=1):
        row = dict(participant)
        row['rank'] = participant.get('rank') or 1 + sum(
            other.get('total_with_adjustment', 0) > participant.get('total_with_adjustment', 0)
            for other in leaderboard.get('participants', [])
        )
        row['is_current_participant'] = (
            current_hub_participant_id is not None
            and row.get('hub_participant_id') == current_hub_participant_id
        )
        ranked_participants.append(row)

    current_index = next(
        (index for index, row in enumerate(ranked_participants) if row['is_current_participant']),
        None,
    )
    completed_games = [
        game for game in leaderboard.get('games', [])
        if game.get('status') == 'completed'
    ]

    if current_index is None:
        logger.warning(
            'Participant missing from lobby leaderboard',
            extra={
                'hub_session_code': session.code,
                'participant_name': participant_name,
            },
        )
        return {
            **leaderboard,
            'games': completed_games,
            'participants': [],
            'participant_found': False,
            'personalized': True,
        }

    start = max(0, current_index - 1)
    end = min(len(ranked_participants), current_index + 2)
    return {
        **leaderboard,
        'games': completed_games,
        'participants': ranked_participants[start:end],
        'participant_found': True,
        'personalized': True,
    }


def _format_weight_display(weight):
    return f"\u00d7{float(weight or 1):.2f}"


def _scoreboard_rows_for_instance(leaderboard_data, instance_key):
    rows = []
    for participant_data in leaderboard_data.get('participants', []):
        game_scores = participant_data.get('game_scores') or {}
        if instance_key not in game_scores:
            continue
        rows.append(participant_data)
    return rows


def get_post_game_results(session, game_step, participant_name=None):
    """Return the completed single-game scoreboard using overall leaderboard scoring."""
    instance_key = f"step:{game_step.id}"
    leaderboard_data = get_leaderboard_data(session)
    instance_meta = leaderboard_data.get('instances', {}).get(instance_key)

    if not instance_meta:
        return {
            'available': False,
            'message': 'Dieses Spiel ist in der Sessionwertung nicht verfuegbar.',
            'rows': [],
        }

    rows_source = _scoreboard_rows_for_instance(leaderboard_data, instance_key)
    if instance_meta.get('status') != 'completed':
        return {
            'available': False,
            'message': 'Das Spiel ist noch nicht abgeschlossen.',
            'game': instance_meta,
            'rows': [],
        }
    if not rows_source:
        return {
            'available': False,
            'message': 'Fuer dieses Spiel liegen noch keine Ergebnisdaten vor.',
            'game': instance_meta,
            'rows': [],
        }

    score_by_name = {
        row['name']: row.get('game_scores', {}).get(instance_key, 0)
        for row in rows_source
    }
    _, placement_ranks = _ranking_points_for_scores(
        score_by_name,
        total_players=len(score_by_name),
    )
    scoring_mode = session.overall_scoring_mode
    current_name = (participant_name or '').strip()
    weight = float(instance_meta.get('weight') or 1)
    rows = []

    for row in rows_source:
        name = row['name']
        game_points = row.get('game_scores', {}).get(instance_key, 0)
        overall_points = row.get('game_overall_scores', {}).get(instance_key, 0)
        overall_base_points = row.get('game_base_scores', {}).get(instance_key, 0)
        rank = (
            row.get('game_ranks', {}).get(instance_key)
            if scoring_mode == HubSession.OVERALL_SCORING_RANKING
            else None
        ) or placement_ranks.get(name)
        rows.append({
            'participant': name,
            'game_points': _display_score(game_points),
            'rank': rank,
            'weight': _display_score(weight),
            'weight_display': _format_weight_display(weight),
            'overall_base_points': _display_score(overall_base_points),
            'overall_points': _display_score(overall_points),
            'is_current_participant': bool(current_name) and name == current_name,
        })

    rows.sort(key=lambda row: (row.get('rank') or 999999, row['participant'].lower()))
    return {
        'available': True,
        'game': {
            'key': instance_key,
            'game_key': instance_meta.get('game_key'),
            'room_code': instance_meta.get('room_code'),
            'title': instance_meta.get('title') or instance_meta.get('type'),
            'type': instance_meta.get('type'),
            'game_number': instance_meta.get('game_number'),
            'status': instance_meta.get('status'),
        },
        'scoring_mode': scoring_mode,
        'scoring_mode_label': 'Ranking' if scoring_mode == HubSession.OVERALL_SCORING_RANKING else 'Einfach',
        'weight': _display_score(weight),
        'weight_display': _format_weight_display(weight),
        'rows': rows,
    }


@login_required
@require_POST
def set_hub_participant_score(request):
    """Manually set the score adjustment for a HubParticipant."""
    try:
        data = json.loads(request.body)
        participant = get_object_or_404(HubParticipant, id=data['participant_id'])
        if not user_can_manage_hub_session(request.user, participant.session):
            return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=403)
        participant.score_adjustment = int(data['score'])
        participant.save(update_fields=['score_adjustment'])
        return JsonResponse({'success': True, 'new_score': participant.score_adjustment})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
@require_POST
def update_session_scoring_settings(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    if session.scoring_settings_locked:
        return JsonResponse({
            'success': False,
            'error': 'Die Gesamtwertung kann nach Start des ersten Spiels nicht mehr geändert werden.',
        }, status=409)

    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    settings = _parse_scoring_settings(data)
    for field, value in settings.items():
        setattr(session, field, value)
    session.save(update_fields=[
        'overall_scoring_mode',
        'overall_weighting_mode',
        'weighting_step',
        'weighting_cap',
        'updated_at',
    ])

    return JsonResponse({
        'success': True,
        'locked': session.scoring_settings_locked,
        **settings,
    })


@login_required
@require_POST
@transaction.atomic
def update_session_text_matching(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    session = HubSession.objects.select_for_update().get(pk=session.pk)
    if text_matching_settings_locked(session):
        return JsonResponse({'success': False, 'locked': True,
            'error': 'Die Textbewertung kann nur zwischen Spielen und vor dem Sessionende geändert werden. Ein pausiertes Spiel muss zuerst beendet werden.'}, status=409)
    try:
        data = json.loads(request.body or '{}')
        if not isinstance(data, dict):
            raise ValueError('Ungültige Einstellungen.')
        threshold = validate_threshold(data.get('text_match_threshold'))
    except (ValueError, TypeError) as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    session.text_match_threshold = threshold
    session.save(update_fields=['text_match_threshold', 'updated_at'])
    layer = get_channel_layer()
    if layer:
        transaction.on_commit(lambda: async_to_sync(layer.group_send)(f'hub_{session.code}', {
            'type': 'text_matching_updated', 'threshold': threshold, 'locked': False,
        }))
    return JsonResponse({'success': True, 'text_match_threshold': threshold, 'locked': False})


def _broadcast_check_in_update(session, event_type):
    channel_layer = get_channel_layer()
    if not channel_layer:
        return
    async_to_sync(channel_layer.group_send)(
        f"hub_{session.code}",
        {
            'type': 'check_in_update',
            'event_type': event_type,
            'state': get_check_in_state(session),
        },
    )


def session_check_in_state_api(request, session_code):
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)
    session = get_object_or_404(HubSession, code=session_code)
    return JsonResponse({'success': True, **get_check_in_state(session)})


@login_required
@require_POST
def start_check_in(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    result = start_session_check_in(session)
    if result.get('success'):
        session.refresh_from_db()
        _broadcast_check_in_update(session, 'check_in_started')
    return JsonResponse(result, status=200 if result.get('success') else 400)


@login_required
@require_POST
def complete_check_in(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        data = {}
    result = complete_session_check_in(session, allow_empty=bool(data.get('allow_empty')))
    if result.get('success'):
        session.refresh_from_db()
        _broadcast_check_in_update(session, 'check_in_completed')
    return JsonResponse(result, status=200 if result.get('success') else 400)


@login_required
@require_POST
def reset_check_in(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    result = reset_session_check_in(session)
    if result.get('success'):
        session.refresh_from_db()
        _broadcast_check_in_update(session, 'check_in_reset')
    return JsonResponse(result, status=200 if result.get('success') else 400)


@require_POST
def participant_check_in_api(request, session_code):
    session = get_object_or_404(HubSession, code=session_code)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    nickname = data.get('nickname') or data.get('participant_name')
    identity = check_nickname_availability(
        session_code,
        nickname,
        data.get('rejoin_token') or '',
    )
    if identity.get('status') != 'rejoin':
        return JsonResponse({
            'success': False,
            'error': 'Die Teilnahme wurde noch nicht bestätigt.',
        }, status=403)
    nickname = identity['nickname']
    result = participant_check_in(session, nickname)
    if result.get('success'):
        session.refresh_from_db()
        _broadcast_check_in_update(session, 'participant_checked_in')
    return JsonResponse(result, status=200 if result.get('success') else 400)


@login_required
@require_POST
def set_check_in_participant(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)
    result = set_participant_check_in_state(
        session,
        participant_id=data.get('participant_id'),
        nickname=data.get('nickname'),
        checked_in=data.get('checked_in') if 'checked_in' in data else None,
        excluded_by_host=data.get('excluded_by_host') if 'excluded_by_host' in data else None,
    )
    if result.get('success'):
        session.refresh_from_db()
        _broadcast_check_in_update(session, 'participant_checked_in')
    return JsonResponse(result, status=200 if result.get('success') else 400)


def _get_participant_count_override(request):
    raw_value = (
        request.GET.get('participant_count_override')
        or request.GET.get('score_range_participant_count')
        or ''
    ).strip()
    if not raw_value:
        return None, None
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None, 'Die theoretische Teilnehmerzahl muss eine ganze Zahl sein.'
    if value < 1 or value > 200:
        return None, 'Die theoretische Teilnehmerzahl muss zwischen 1 und 200 liegen.'
    return value, None


def session_leaderboard_api(request, session_code):
    """API endpoint to get leaderboard data for a session"""
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        session = HubSession.objects.get(code=session_code)
        participant_count_override, override_error = _get_participant_count_override(request)
        if override_error:
            return JsonResponse({'error': override_error}, status=400)
        participant_name = (request.GET.get('participant_name') or '').strip()
        if participant_name:
            data = get_participant_leaderboard_data(session, participant_name)
        else:
            data = get_leaderboard_data(
                session,
                participant_count_override=participant_count_override,
            )
        return JsonResponse(data)
    except HubSession.DoesNotExist:
        return JsonResponse({'error': 'Session not found'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


def post_game_results_api(request, session_code):
    if request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    session = get_object_or_404(HubSession, code=session_code)
    game_key = (request.GET.get('game_key') or '').strip()
    room_code = (request.GET.get('room_code') or '').strip()
    participant_name = (request.GET.get('participant') or request.GET.get('participant_name') or '').strip()
    if not game_key or not room_code:
        return JsonResponse({
            'available': False,
            'error': 'game_key und room_code sind erforderlich.',
            'rows': [],
        }, status=400)

    step = (
        session.steps
        .filter(game_key=game_key, room_code=room_code)
        .order_by('-order', '-id')
        .first()
    )
    if not step:
        return JsonResponse({
            'available': False,
            'error': 'Spiel wurde in dieser Session nicht gefunden.',
            'rows': [],
        }, status=404)

    return JsonResponse(
        get_post_game_results(session, step, participant_name=participant_name),
        json_dumps_params={'ensure_ascii': False},
    )


def lobby(request, session_code: str):
    session = get_object_or_404(HubSession, code=session_code)
    if session.session_type == 'duel':
        from duel.browser import session_page
        return session_page(request, session, 'participant')
    participants = HubParticipant.objects.filter(session=session)
    next_game_number = session.get_next_game_number()
    
    return render(request, 'hub/lobby.html', {
        'session_code': session_code,
        'session_name': session.name or session_code,
        'join_url': _session_join_url(request, session_code),
        'participants': list(participants.values('id', 'nickname')),
        'next_game_number': next_game_number,
    })

def session_leaderboard(request, session_code: str):
    """Display the final leaderboard for a session."""
    session = get_object_or_404(HubSession, code=session_code)
    leaderboard_data = get_leaderboard_data(session)
    
    # Convert the data to a JSON string for the template
    leaderboard_json = json.dumps(leaderboard_data['participants'], default=str)
    instance_meta_json = json.dumps(leaderboard_data.get('instances', {}), default=str)
    
    #Check if user is admin
    is_admin = False
    if request.user.is_superuser or request.user.is_staff:
        is_admin = True
    
    return render(request, 'hub/leaderboard.html', {
        'session': session,
        'leaderboard_data': leaderboard_json,  # Pass as JSON string
        'participants': leaderboard_data['participants'],    # Also pass as Python object for template loops
        'instance_meta_json': instance_meta_json,
        'is_admin': is_admin
    })

@login_required
def monitor(request, session_code: str):
    if not (request.user.is_staff or request.user.is_superuser):
        raise Http404

    session = get_object_or_404(HubSession, code=session_code)
    if session.session_type == 'duel':
        from duel.browser import session_page
        return session_page(request, session, 'host')
    steps = list(session.steps.all())

    # Annotate each step with the current status of its game instance
    _game_model_map = {
        'quiz':           QuizGameModel,
        'sorting_ladder': SortingLadderGame,
        'clue_rush':      ClueRushGame,
        'assign':         AssignQuiz,
        'estimation':     EstimationQuiz,
        'where':          WhereQuiz,
        'who':            WhoQuiz,
        'who_that':       WhoThatQuiz,
        'blackjack':      BlackJackQuiz,
        'wer_weiss_mehr': WerWeissMehrGame,
        'buzzer': BuzzerGame,
        'host_points': HostPointsGame,
        'target': TargetGame,
        'wann_war_das': WannWarDasGame,
    }
    for step in steps:
        model = _game_model_map.get(step.game_key)
        if model and step.room_code:
            game = model.objects.filter(room_code=step.room_code).first()
            step.game_status = getattr(game, 'status', None) if game else None
        else:
            step.game_status = None
        from duel.hub import ORAL_GAMES, TURN_GAMES, INPUT_GAMES, CONTROL_GAMES
        step.duel_capable = step.game_key in {'estimation', 'quiz', *ORAL_GAMES, *TURN_GAMES, *INPUT_GAMES, *CONTROL_GAMES}
        from duel.tournaments import SUPPORTED, page_url as tournament_url
        step.tournament_capable = step.game_key in SUPPORTED
        if step.game_format == 'tournament':
            run = getattr(step, 'tournament', None)
            step.tournament_url = tournament_url(run, 'host') if run else None
            step.game_status = 'completed' if run and run.status == 'completed' else 'active'
        if step.game_format == 'duel':
            from duel.encounters import page_url
            from .session_results import step_status
            instance = step.duel_instances.order_by('-created_at').first()
            step.duel_url = page_url(instance, 'host') if instance else None
            step.game_status = step_status(step, None)

    next_planned_step = session.get_next_planned_step()

    # Gather waiting games grouped by type for the current user
    user = request.user
    waiting_games = {
        'quiz': QuizGameModel.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'clue_rush': ClueRushGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'assign': AssignQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'estimation': EstimationQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'where': WhereQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'who': WhoQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'who_that': WhoThatQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'blackjack': BlackJackQuiz.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'sorting_ladder': SortingLadderGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'wer_weiss_mehr': WerWeissMehrGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'buzzer': BuzzerGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'host_points': HostPointsGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'target': TargetGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
        'wann_war_das': WannWarDasGame.objects.filter(status='waiting', creator=user).values('title', 'room_code'),
    }

    # All lobby participants for the right column
    session_players = list(
        session.participants.order_by('joined_at').values('id', 'nickname', 'score_adjustment')
    )
    return render(request, 'hub/monitor.html', {
        'session': session,
        'steps': steps,
        'next_planned_step_id': next_planned_step.id if next_planned_step else None,
        'join_url': _session_join_url(request, session_code),
        'waiting_games': waiting_games,
        'session_players': session_players,
        'scoring_settings_locked': session.scoring_settings_locked,
        'text_matching_locked': text_matching_settings_locked(session),
        'voting_state': get_voting_state(session),
    })


def spectate_session(request, session_code: str):
    """Read-only spectator view for a hub session. No participant registration."""
    session = get_object_or_404(HubSession, code=session_code)
    if session.session_type == 'duel':
        from duel.browser import session_page
        return session_page(request, session, 'spectator')
    return render(request, 'hub/spectate.html', {
        'session': session,
        'session_code': session_code,
        'join_url': _session_join_url(request, session_code),
    })


def spectate_session_state(request, session_code: str):
    """Return read-only spectator state. This endpoint never joins a participant."""
    session = get_object_or_404(HubSession, code=session_code)
    return JsonResponse(
        build_spectator_state(session),
        json_dumps_params={'ensure_ascii': False},
    )


@login_required
@require_POST
def add_step_to_session(request, session_code):
    """Add a new game step to a running session."""
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    game_key = data.get('game_key', '').strip()
    title = data.get('title', '').strip()
    question_ids = data.get('question_ids', [])
    # Support single game_id or list of game_ids
    _raw_ids = data.get('game_ids') or ([data['game_id']] if data.get('game_id') else [])
    game_ids = [int(i) for i in _raw_ids if i]

    valid_keys = [choice[0] for choice in HubGameStep.GAME_CHOICES]
    if game_key not in valid_keys:
        return JsonResponse({'error': 'Invalid game type'}, status=400)

    _game_model_map = {
        'quiz': QuizGameModel, 'assign': AssignQuiz, 'estimation': EstimationQuiz,
        'where': WhereQuiz, 'who': WhoQuiz, 'who_that': WhoThatQuiz,
        'blackjack': BlackJackQuiz, 'sorting_ladder': SortingLadderGame, 'clue_rush': ClueRushGame,
        'wer_weiss_mehr': WerWeissMehrGame,
        'buzzer': BuzzerGame,
        'host_points': HostPointsGame,
        'target': TargetGame,
        'wann_war_das': WannWarDasGame,
    }

    if game_ids:
        # Add one step per selected game instance
        game_model = _game_model_map.get(game_key)
        if not game_model:
            return JsonResponse({'error': 'Unknown game type'}, status=400)
        created_steps = []
        for gid in game_ids:
            try:
                game_instance = game_model.objects.get(id=gid)
            except game_model.DoesNotExist:
                continue
            authorization = authorize_game_host(request.user, game_key, game_instance.room_code)
            if not authorization.allowed:
                return JsonResponse({
                    'success': False,
                    'error': authorization.message,
                    'code': authorization.code,
                }, status=403)
            # Reset game state so it can be played again
            game_instance.status = 'waiting'
            game_instance.synced = False
            for attr in ('started_at', 'ended_at', 'question_start_time'):
                if hasattr(game_instance, attr):
                    setattr(game_instance, attr, None)
            if hasattr(game_instance, 'current_question'):
                game_instance.current_question = None
            if hasattr(game_instance, 'current_question_number'):
                game_instance.current_question_number = 0
            game_instance.save()
            max_order = session.steps.aggregate(Max('order'))['order__max']
            next_order = 0 if max_order is None else max_order + 1
            step = HubGameStep.objects.create(
                session=session,
                order=next_order,
                game_key=game_key,
                room_code=game_instance.room_code,
                title=game_instance.title,
            )
            created_steps.append({
                'id': step.id,
                'order': step.order,
                'game_key': step.game_key,
                'game_key_display': step.get_game_key_display(),
                'room_code': step.room_code,
                'title': step.title,
            })
        return JsonResponse({'success': True, 'steps': created_steps})
    else:
        max_order = session.steps.aggregate(Max('order'))['order__max']
        next_order = 0 if max_order is None else max_order + 1
        quiz_title = title or f"{session.name or session.code} - {game_key.replace('_', ' ').title()} {next_order + 1}"
        room_code = auto_create_game_quiz(game_key, request.user, quiz_title)
        if not room_code:
            return JsonResponse({'error': 'Game could not be created'}, status=500)
        if question_ids:
            _assign_questions_to_quiz(game_key, room_code, question_ids)
        step = HubGameStep.objects.create(
            session=session,
            order=next_order,
            game_key=game_key,
            room_code=room_code,
            title=quiz_title,
        )
        return JsonResponse({
            'success': True,
            'steps': [{
                'id': step.id,
                'order': step.order,
                'game_key': step.game_key,
                'game_key_display': step.get_game_key_display(),
                'room_code': step.room_code,
                'title': step.title,
            }]
        })


def _assign_questions_to_quiz(game_key: str, room_code: str, question_ids: list):
    """Assign selected question IDs to a newly created quiz via selected_questions."""
    if game_key in {'buzzer', 'host_points'}:
        return
    from QuizGame.models import QuizQuestion
    from Assign.models import AssignQuestion
    from Estimation.models import EstimationQuestion
    from where_is_this.models import WhereQuestion
    from who_is_lying.models import WhoQuestion
    from who_is_that.models import WhoThatQuestion
    from black_jack_quiz.models import BlackJackQuestion
    from sorting_ladder.models import SortingQuestion
    from clue_rush.models import ClueQuestion
    from wer_weiss_mehr.models import WerWeissMehrQuestion
    from wann_war_das.models import WannWarDasQuestion

    quiz_model_map = {
        'quiz':           (QuizGameModel,      QuizQuestion),
        'assign':         (AssignQuiz,         AssignQuestion),
        'estimation':     (EstimationQuiz,     EstimationQuestion),
        'where':          (WhereQuiz,          WhereQuestion),
        'who':            (WhoQuiz,            WhoQuestion),
        'who_that':       (WhoThatQuiz,        WhoThatQuestion),
        'blackjack':      (BlackJackQuiz,      BlackJackQuestion),
        'sorting_ladder': (SortingLadderGame,  SortingQuestion),
        'clue_rush':      (ClueRushGame,       ClueQuestion),
        'wer_weiss_mehr': (WerWeissMehrGame,   WerWeissMehrQuestion),
        'wann_war_das':   (WannWarDasGame,     WannWarDasQuestion),
    }
    entry = quiz_model_map.get(game_key)
    if not entry:
        return
    quiz_model, question_model = entry
    try:
        quiz = quiz_model.objects.get(room_code=room_code)
        questions = question_model.objects.filter(id__in=question_ids)
        quiz.selected_questions.set(questions)
    except Exception:
        pass


def auto_create_game_quiz(game_key: str, user, title: str):
    """Create a quiz instance for the given game and return its room_code."""
    try:
        if game_key == 'quiz':
            obj = QuizGameModel.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'clue_rush':
            obj = ClueRushGame.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'assign':
            obj = AssignQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'estimation':
            obj = EstimationQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'where':
            obj = WhereQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'who':
            obj = WhoQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'who_that':
            obj = WhoThatQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'blackjack':
            obj = BlackJackQuiz.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'sorting_ladder':
            obj = SortingLadderGame.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'wer_weiss_mehr':
            obj = WerWeissMehrGame.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'buzzer':
            obj = BuzzerGame.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'host_points':
            obj = HostPointsGame.objects.create(creator=user, title=title)
            return obj.room_code
        if game_key == 'wann_war_das':
            obj = WannWarDasGame.objects.create(creator=user, title=title)
            return obj.room_code
    except Exception:
        return None
    return None


@login_required
def get_available_questions(request, game_key):
    """Return available questions for a given game type."""
    if game_key in {'buzzer', 'host_points'}:
        return JsonResponse({'questions': []})
    from QuizGame.models import QuizQuestion
    from Assign.models import AssignQuestion
    from Estimation.models import EstimationQuestion
    from where_is_this.models import WhereQuestion
    from who_is_lying.models import WhoQuestion
    from who_is_that.models import WhoThatQuestion
    from black_jack_quiz.models import BlackJackQuestion
    from sorting_ladder.models import SortingQuestion
    from clue_rush.models import ClueQuestion
    from wann_war_das.models import WannWarDasQuestion

    config = {
        'quiz':           (QuizQuestion,       'question_text'),
        'assign':         (AssignQuestion,      'question_text'),
        'estimation':     (EstimationQuestion,  'question_text'),
        'where':          (WhereQuestion,       'question_text'),
        'who':            (WhoQuestion,         'statement'),
        'who_that':       (WhoThatQuestion,     'question_text'),
        'blackjack':      (BlackJackQuestion,   'question_text'),
        'sorting_ladder': (SortingQuestion,     'question_text'),
        'clue_rush':      (ClueQuestion,        'question_text'),
        'wer_weiss_mehr': (WerWeissMehrQuestion, 'question_text'),
        'wann_war_das':   (WannWarDasQuestion,   'question_text'),
    }
    entry = config.get(game_key)
    if not entry:
        return JsonResponse({'error': 'Unknown game type'}, status=400)

    model, text_field = entry
    questions = [
        {'id': q.id, 'text': getattr(q, text_field, '')}
        for q in model.objects.all().order_by('id')
    ]
    return JsonResponse({'questions': questions})


@login_required
def get_game_instances(request, game_key):
    """Return existing pre-configured game instances for a given game type."""
    model_map = {
        'quiz': QuizGameModel, 'assign': AssignQuiz, 'estimation': EstimationQuiz,
        'where': WhereQuiz, 'who': WhoQuiz, 'who_that': WhoThatQuiz,
        'blackjack': BlackJackQuiz, 'sorting_ladder': SortingLadderGame, 'clue_rush': ClueRushGame,
        'wer_weiss_mehr': WerWeissMehrGame,
        'buzzer': BuzzerGame,
        'host_points': HostPointsGame,
        'target': TargetGame,
        'wann_war_das': WannWarDasGame,
    }
    model = model_map.get(game_key)
    if not model:
        return JsonResponse({'error': 'Unknown game type'}, status=400)
    instances = model.objects.all().order_by('-created_at')
    return JsonResponse({
        'instances': [
            {
                'id': g.id,
                'title': g.title,
                'internal_description': getattr(g, 'internal_description', ''),
                'room_code': g.room_code,
                'q_count': g.selected_questions.count() if hasattr(g, 'selected_questions') else 0,
            }
            for g in instances
        ]
    })


@login_required
@require_POST
def reorder_steps(request, session_code):
    """Reorder game steps. Body: {order: [step_id, step_id, ...]} (list of step PKs in new order)."""
    try:
        data = json.loads(request.body)
        step_ids = data.get('order', [])
        if not isinstance(step_ids, list):
            return JsonResponse({'success': False, 'error': 'Order must be a list.'}, status=400)

        try:
            step_ids = [int(step_id) for step_id in step_ids]
        except (TypeError, ValueError):
            return JsonResponse({'success': False, 'error': 'Order contains invalid step ids.'}, status=400)

        session, error = _managed_session_or_error(request, session_code)
        if error:
            return error
        with transaction.atomic():
            steps = list(session.steps.select_for_update().order_by('order'))
            known_ids = {step.id for step in steps}

            if len(step_ids) != len(steps) or len(set(step_ids)) != len(step_ids) or set(step_ids) != known_ids:
                return JsonResponse({'success': False, 'error': 'Order does not match the session steps.'}, status=400)

            max_order = max((step.order for step in steps), default=-1)
            offset = max_order + len(steps) + 1
            session.steps.update(order=F('order') + offset)

            order_map = {step_id: new_order for new_order, step_id in enumerate(step_ids)}
            for step in steps:
                step.order = order_map[step.id]
                step.save(update_fields=['order'])

        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
@require_POST
def activate_session_game(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    game_key = (data.get('game_key') or '').strip()
    room_code = (data.get('room_code') or '').strip()
    action = (data.get('action') or '').strip() or None
    check_only = bool(data.get('check_only'))

    if not game_key or not room_code:
        return JsonResponse({'success': False, 'error': 'Missing game_key or room_code'}, status=400)

    authorization = authorize_game_host(request.user, game_key, room_code, session.code)
    if not authorization.allowed:
        return JsonResponse({
            'success': False,
            'error': authorization.message,
            'code': authorization.code,
        }, status=403)

    if session.session_type == 'duel' or action in {'start_duel', 'start_tournament'}:
        from duel.hub import start_slot
        from duel.commands import CommandRejected
        try:
            slots = session.steps.filter(game_key=game_key, room_code=room_code)
            step = slots.get(pk=data['step_id']) if data.get('step_id') else slots.get()
            if check_only:
                return JsonResponse({'success': True, 'duel': True})
            if action == 'start_tournament':
                from duel.tournaments import start_tournament
                return JsonResponse(start_tournament(user=request.user, session_code=session.code, step_id=step.pk))
            return JsonResponse(start_slot(user=request.user, session_code=session.code, step_id=step.pk,
                **({'participant_ids': data.get('participant_ids'), 'match_config': data.get('match_config')}
                   if action == 'start_duel' and session.session_type == 'multiplayer' else {})))
        except (HubGameStep.DoesNotExist, HubGameStep.MultipleObjectsReturned):
            return JsonResponse({'success': False, 'error': 'Wähle einen eindeutigen geplanten Spielslot.'}, status=400)
        except (CommandRejected, ValueError) as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=409)
        except DatabaseError:
            logger.exception('Duell-Hubstart konnte nicht gespeichert werden')
            return JsonResponse({'success': False, 'error': 'Der Duellstart konnte nicht gespeichert werden. Versuche es erneut.'}, status=503)

    if game_key in HubGameStep.DUEL_ONLY_GAME_KEYS:
        return JsonResponse({'success': False, 'error': 'Dieser Spieltyp ist ausschließlich für 2-Spieler-Sessions freigegeben.'}, status=409)

    from target_game.service import ActionError as TargetActionError
    try:
        result = resolve_session_game_activation(
            session_code, game_key, room_code, action=action, check_only=check_only,
        )
    except TargetActionError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=409)
    if result.get('check_in_required'):
        status = 428
    else:
        status = 409 if result.get('conflict') else 200
    return JsonResponse(result, status=status)


@login_required
@require_POST
def delete_step(request, session_code, step_id):
    """Delete a game step from a session and renumber remaining steps."""
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    step = get_object_or_404(HubGameStep, id=step_id, session=session)
    step.delete()
    # Renumber remaining steps
    for new_order, s in enumerate(session.steps.order_by('order')):
        if s.order != new_order:
            s.order = new_order
            s.save(update_fields=['order'])
    return JsonResponse({'success': True})


@require_POST
def submit_vote(request, session_code):
    """Participant submits a vote for the next game."""
    try:
        data = json.loads(request.body)
        nickname = data.get('nickname', '').strip()
        step_order = data.get('step_order')
        if not nickname or step_order is None:
            return JsonResponse({'success': False, 'error': 'Missing nickname or step_order'}, status=400)

        session = get_object_or_404(HubSession, code=session_code)
        result = submit_session_vote(session, nickname, step_order)
        status = 200 if result.get('success') else 403
        if result.get('success'):
            _broadcast_voting_update(session)
        return JsonResponse(result, status=status)
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


def get_votes(request, session_code):
    """Return current vote counts for a session."""
    session = get_object_or_404(HubSession, code=session_code)
    nickname = request.GET.get('nickname', '')
    return JsonResponse(get_voting_state(session, participant_nickname=nickname))


@login_required
@require_POST
def configure_voting(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    action = (data.get('action') or 'open').strip()
    mode = (data.get('mode') or HubSession.VOTING_OFF).strip()

    if action == 'close':
        result = close_session_voting(session)
    elif mode == HubSession.VOTING_OFF or action == 'disable':
        result = disable_session_voting(session)
    else:
        result = open_session_voting(session, mode)

    status = 200 if result.get('success') else 400
    if result.get('success'):
        _broadcast_voting_update(session)
    return JsonResponse(result, status=status)


@login_required
def session_lobby_presence_api(request, session_code):
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    presence = ensure_session_players_ready_for_game_start(session.code)
    return JsonResponse({'success': True, **presence})


@login_required
def session_recall_countdown_state_api(request, session_code):
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    _session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    return JsonResponse({
        'success': True,
        **get_lobby_return_countdown_state(session_code),
    })


@login_required
@require_POST
def start_recall_countdown(request, session_code):
    _session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    countdown_state = broadcast_lobby_return_countdown_started(
        session_code,
        duration_seconds=LOBBY_RETURN_COUNTDOWN_SECONDS,
    )
    return JsonResponse({
        'success': True,
        **get_lobby_return_countdown_state(session_code),
        'duration_seconds': countdown_state['duration_seconds'],
        'ends_at': countdown_state['ends_at'],
    })


@login_required
@require_POST
def recall_session_participants_to_lobby(request, session_code):
    session, error = _managed_session_or_error(request, session_code)
    if error:
        return error
    presence = recall_session_players(session.code)
    return JsonResponse({'success': True, **presence})


@never_cache
@require_GET
def participant_lobby_recall_state(request, session_code):
    session = get_object_or_404(
        HubSession.objects.only(
            'code', 'last_lobby_recall_at', 'lobby_return_countdown_ends_at',
            'lobby_return_countdown_duration_seconds',
        ),
        code=session_code,
    )
    return JsonResponse({
        'success': True,
        'last_recalled_at': session.last_lobby_recall_at.isoformat() if session.last_lobby_recall_at else None,
        **get_lobby_return_countdown_state(session_code, session=session),
    })


@require_POST
def participant_return_to_lobby(request, session_code):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid JSON'}, status=400)

    game_key = (data.get('game_key') or '').strip()
    room_code = (data.get('room_code') or '').strip()
    participant_name = (data.get('participant_name') or '').strip()

    if not game_key or not room_code or not participant_name:
        return JsonResponse({'success': False, 'error': 'Missing participant return data.'}, status=400)

    if game_key == 'target':
        from target_game.views import context
        from target_game.service import leave_for_lobby, ActionError
        try:
            run, participant = context(request, room_code, session_code, 'participant', participant_name)
            leave_for_lobby(run.pk, participant)
        except PermissionDenied:
            return JsonResponse({'success': False, 'error': 'Teilnahme nicht bestätigt.'}, status=403)
        except ActionError as exc:
            return JsonResponse({'success': False, 'error': str(exc)}, status=409)
        return JsonResponse({'success': True})

    result = mark_single_participant_inactive_for_lobby_return(
        session_code=session_code,
        game_key=game_key,
        room_code=room_code,
        participant_name=participant_name,
    )
    status = 200 if result.get('success') else 400
    return JsonResponse(result, status=status)


def _broadcast_voting_update(session):
    channel_layer = get_channel_layer()
    if not channel_layer:
        return
    async_to_sync(channel_layer.group_send)(
        f"hub_{session.code}",
        {
            'type': 'voting_update',
            'state': get_voting_state(session),
        },
    )
