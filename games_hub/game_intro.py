from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from .models import HubGameStep


GAME_INTRO_DURATION_MS = 8000
# intro_ends_at starts the shared VHS transition. The Host waits for its
# longest variant so every connected theme has left the intro before sending.
VHS_INTRO_TRANSITION_MS = 2800
INTRO_QUESTION_BUFFER_MS = 1000
QUESTION_START_DELAY_AFTER_INTRO = timedelta(
    milliseconds=VHS_INTRO_TRANSITION_MS + INTRO_QUESTION_BUFFER_MS,
)
INTRO_QUESTION_LOCK_MESSAGE = 'Fragen und Sets können erst nach dem Spielintro gesendet werden.'


def question_start_allowed_at(step):
    if step and step.intro_ends_at:
        return step.intro_ends_at + QUESTION_START_DELAY_AFTER_INTRO
    return None


def intro_blocks_question_start(step, *, at=None):
    allowed_at = question_start_allowed_at(step)
    return allowed_at is not None and (at or timezone.now()) < allowed_at

GAME_INTRO_TITLES = {
    'target': 'ZIELANSAGE',
    'quiz': 'QUICK QUIZ',
    'assign': 'ASSIGN',
    'estimation': 'ESTIMATION',
    'where': 'WHERE IS THIS',
    'who': 'WHO IS LYING',
    'who_that': 'WHO IS THAT',
    'blackjack': 'BLACK JACK',
    'sorting_ladder': 'SORTING LADDER',
    'clue_rush': 'CLUE RUSH',
    'wer_weiss_mehr': 'WER WEISS MEHR',
    'bid': 'GEBOTSSPIEL',
    'buzzer': 'BUZZER',
    'host_points': 'HOST-PUNKTEVERGABE',
    'wann_war_das': 'WANN WAR DAS',
}


def serialize_game_intro(step: HubGameStep, *, server_now=None) -> dict:
    server_now = server_now or timezone.now()
    started_at = step.intro_started_at
    ends_at = step.intro_ends_at
    allowed_at = question_start_allowed_at(step)
    active = bool(started_at and ends_at and started_at <= server_now < ends_at)
    game_title = (step.title or '').strip() or GAME_INTRO_TITLES.get(
        step.game_key,
        step.get_game_key_display(),
    )
    return {
        'intro_active': active,
        'intro_started_at': started_at.isoformat() if started_at else None,
        'intro_ends_at': ends_at.isoformat() if ends_at else None,
        'question_start_allowed_at': allowed_at.isoformat() if allowed_at else None,
        'server_now': server_now.isoformat(),
        'state_revision': int(step.intro_state_revision or 0),
        'game_number': int(step.order) + 1,
        'game_title': game_title.upper(),
        'game_key': step.game_key,
        'game_instance_id': f'{step.game_key}:{step.room_code}:{step.pk}',
    }


def serialize_game_step(step: HubGameStep, *, server_now=None) -> dict:
    return {
        'index': step.order,
        'order': step.order,
        'game_key': step.game_key,
        'game_format': step.game_format,
        'room_code': step.room_code,
        'title': step.title,
        'intro': serialize_game_intro(step, server_now=server_now),
    }


def start_game_intro(session_code: str, game_key: str, room_code: str, *, step_id=None) -> dict | None:
    server_now = timezone.now()
    step = (
        HubGameStep.objects
        .filter(
            session__code=session_code,
            game_key=game_key,
            room_code=room_code,
            **({'pk': step_id} if step_id is not None else {'game_format': 'standard'}),
        )
        .order_by('order', 'pk')
        .first()
    )
    if not step:
        return None

    HubGameStep.objects.filter(
        pk=step.pk,
        intro_started_at__isnull=True,
    ).update(
        intro_started_at=server_now,
        intro_ends_at=server_now + timedelta(milliseconds=GAME_INTRO_DURATION_MS),
        intro_state_revision=F('intro_state_revision') + 1,
    )
    step.refresh_from_db(
        fields=['intro_started_at', 'intro_ends_at', 'intro_state_revision']
    )
    return serialize_game_step(step, server_now=server_now)


def get_game_step(session_code: str, game_key: str, room_code: str) -> dict | None:
    step = get_standard_game_step(game_key, room_code, session_code=session_code)
    return serialize_game_step(step) if step else None


def get_standard_game_step(game_key, room_code, *, session_code=None, session_id=None):
    if not session_code and not session_id:
        return None
    identity = {'session__code': session_code} if session_code else {'session_id': session_id}
    step = (
        HubGameStep.objects
        .filter(
            game_key=game_key,
            room_code=room_code,
            game_format='standard',
            **identity,
        )
        .order_by('order', 'pk')
        .first()
    )
    return step


def standard_intro_blocks_question_start(game_key, room_code, session_code):
    step = get_standard_game_step(game_key, room_code, session_code=session_code)
    return intro_blocks_question_start(step)
