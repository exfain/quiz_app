from urllib.parse import urlencode

from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.deprecation import MiddlewareMixin
from django.utils.timezone import is_naive

from .models import HubGameStep, HubSession


class ParticipantRecallMiddleware(MiddlewareMixin):
    """Redirect an old Hub-issued player URL before a play view renews presence."""

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        entered = request.GET.get('hub_game_entered_at')
        session_code = request.GET.get('hub_session')
        play = request.method == 'GET' and match.url_name in {'play', 'result'}
        join = request.method == 'POST' and match.url_name == 'join'
        if not (play or join) or not entered or not session_code:
            return None
        game_key = {
            'where_is_this': 'where', 'who_is_lying': 'who', 'who_is_that': 'who_that',
            'black_jack_quiz': 'blackjack', 'target_game': 'target',
        }.get(match.app_name, match.app_name)
        room = (view_kwargs.get('room_code') or view_kwargs.get('room')) if play else request.GET.get('room_code')
        nickname = view_kwargs.get('participant_name') or view_kwargs.get('nickname')
        if not room or (play and not nickname) or game_key not in dict(HubGameStep.GAME_CHOICES):
            return None
        try:
            at = parse_datetime(entered)
        except ValueError:
            return None
        if not at or is_naive(at):
            return None
        if not HubSession.objects.filter(
            code=session_code, last_lobby_recall_at__gt=at, steps__game_key=game_key, steps__room_code=room,
        ).exists():
            return None
        if join:
            return JsonResponse({'success': False, 'error': 'Der Host hat die Teilnehmer in die Lobby zurückgerufen.'}, status=409)
        lobby = reverse('games_hub:lobby', args=[session_code])
        return redirect(f"{lobby}?{urlencode({'nickname': nickname, 'return': '1', 'from_game': game_key, 'from_room': room})}")
