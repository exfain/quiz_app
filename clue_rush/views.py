from games_hub.team_names import validate_join_name
from games_hub.lobby_join import restore_hub_game_participant
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.db import IntegrityError, transaction
import json
from .models import ClueRushGame, ClueRushParticipant, ClueAnswer, ClueRushSession
from .runtime import reconcile_clue_schedule, submission_position
from .progress import current_round as clue_round, question_progress, score_history
from .public import visible_score
from games_hub.authoritative_state import validate_and_reserve_action
from games_hub.unit_tutorial_runtime import (
    get_scorebox_excluded_tutorial_question_ids,
    is_current_unit_tutorial_question,
    is_unit_tutorial_question,
)


@validate_join_name('clue_rush', 'clue_rush/join.html')
def join_view(request):
    """Combined view for Clue Rush join page (GET) and join action (POST)."""
    if request.method == 'GET':
        return render(request, 'clue_rush/join.html')

    elif request.method == 'POST':
        try:
            data = json.loads(request.body)
            print("data ", data)
            participant_name = data.get('participant_name', '').strip()
            room_code = data.get('room_code', '').strip()
            hub_session = (data.get('hub_session') or '').strip() or None

            if not participant_name or not room_code:
                return JsonResponse({'success': False, 'error': 'Name and room code are required.'})

            if len(participant_name) > 50:
                return JsonResponse({'success': False, 'error': 'Name must be 50 characters or less.'})

            if len(room_code) != 4 or not room_code.isdigit():
                return JsonResponse({'success': False, 'error': 'Room code must be exactly 4 digits.'})

            try:
                quiz = ClueRushGame.objects.get(room_code=room_code)
            except ClueRushGame.DoesNotExist:
                return JsonResponse({'success': False, 'error': 'Game not found. Please check the room code.'})

            if quiz.status not in ['waiting', 'active', 'inactive']:
                return JsonResponse({'success': False, 'error': 'This quiz is no longer accepting participants.'})

            restored = restore_hub_game_participant(request, quiz, hub_session, participant_name)
            if restored:
                return JsonResponse({'success': True, 'participant_id': restored.pk, 'game_status': quiz.status})
            if quiz.participants.filter(name__iexact=participant_name, hub_session_code=hub_session).exists():
                return JsonResponse({'success': False, 'error': 'This name is already taken in this quiz.'})

            if hub_session:
                current_count = quiz.participants.filter(hub_session_code=hub_session).count()
            else:
                current_count = quiz.participants.count()
            if current_count >= quiz.max_participants:
                return JsonResponse({'success': False, 'error': 'This quiz is full. Maximum participants reached.'})

            if hub_session:
                participant, created = ClueRushParticipant.objects.get_or_create(
                    quiz=quiz,
                    name=participant_name,
                    hub_session_code=hub_session,
                    defaults={'is_active': True}
                )
            else:
                participant, created = ClueRushParticipant.objects.get_or_create(
                    quiz=quiz,
                    name=participant_name,
                    hub_session_code=None,
                    defaults={'is_active': True}
                )

            if not created:
                participant.is_active = True
                if hub_session and not participant.hub_session_code:
                    participant.hub_session_code = hub_session
                participant.save()

            return JsonResponse({'success': True, 'participant_id': participant.id, 'game_status': quiz.status})

        except json.JSONDecodeError:
            return JsonResponse({'success': False, 'error': 'Invalid request format.'})
        except Exception as e:
            print(e)
            return JsonResponse({'success': False, 'error': 'An error occurred. Please try again.'})


def check_room_code(request, room_code):
    """Check if room code is valid and return quiz info."""
    try:
        quiz = ClueRushGame.objects.get(room_code=room_code)
        if quiz.status not in ['waiting', 'active', 'inactive']:
            return JsonResponse({'success': False, 'error': 'This quiz is no longer accepting participants.'})
        return JsonResponse({
            'success': True,
            'quiz': {
                'id': quiz.id,
                'title': quiz.title,
                'room_code': quiz.room_code,
                'status': quiz.get_status_display(),
                'participant_count': quiz.participants.count(),
                'max_participants': quiz.max_participants,
            }
        })
    except ClueRushGame.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Invalid room code. Please check and try again.'})


def play(request, room_code, participant_name):
    """Clue Rush play page for participants."""
    try:
        session_code = request.GET.get('hub_session')
        reconcile_clue_schedule(room_code)
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participant = get_object_or_404(
            ClueRushParticipant,
            quiz=quiz,
            name=participant_name,
            hub_session_code=session_code
        )

        participant.is_active = True
        participant.last_activity = timezone.now()
        participant.save()

        progress = question_progress(quiz, session_code, quiz.current_question_id)
        current_question_number, total_question_count = progress['current'] or 0, progress['total'] or 0

        context = {
            'quiz': quiz,
            'participant': participant,
            'hub_session': session_code,
            'participant_count': quiz.participants.filter(hub_session_code=session_code, is_active=True).count(),
            'current_question_number': current_question_number,
            'total_question_count': total_question_count,
            'current_unit_is_tutorial': is_current_unit_tutorial_question('clue_rush', quiz.room_code, session_code, quiz.current_question_id),
        }
        return render(request, 'clue_rush/play.html', context)
    except (ClueRushGame.DoesNotExist, ClueRushParticipant.DoesNotExist):
        return redirect('clue_rush:join')


def result(request, room_code, participant_name):
    try:
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participant = get_object_or_404(ClueRushParticipant, quiz=quiz, name=participant_name, hub_session_code=request.GET.get('hub_session') or None)
        context = {
            'quiz': quiz,
            'participant': participant,
            'history': score_history(quiz, participant),
        }
        return render(request, 'clue_rush/result.html', context)
    except (ClueRushGame.DoesNotExist, ClueRushParticipant.DoesNotExist):
        return redirect('clue_rush:join')


@require_POST
@csrf_exempt
def submit_guess(request, room_code, participant_name):
    """Submit a single guess for the current active question."""
    try:
        session_code = request.GET.get('hub_session')
        data = json.loads(request.body)
        guess_text = data.get('guess', '').strip()
        if len(guess_text) > 200:
            return JsonResponse({'success': False, 'error': 'invalid_answer'}, status=400)
        if not guess_text:
            return JsonResponse({'success': False, 'error': 'Guess cannot be empty.'})
        decision = validate_and_reserve_action(
            game_key='clue_rush',
            room_code=room_code,
            session_code=session_code,
            participant_name=participant_name,
            action_type='participant_submit_answer',
            action=data,
        )
        if not decision.accepted:
            return JsonResponse({
                'success': False,
                'error': decision.code,
            }, status=409)

        with transaction.atomic():
            quiz = (
                ClueRushGame.objects
                .select_for_update()
                .select_related('current_question')
                .get(room_code=room_code)
            )
            session = ClueRushSession.objects.select_for_update().get(quiz=quiz)
            participant = ClueRushParticipant.objects.select_for_update().get(
                quiz=quiz,
                name=participant_name,
                hub_session_code=session_code,
            )
            if (
                quiz.status != 'active'
                or not quiz.current_question_id
                or not session.is_question_active
            ):
                return JsonResponse({'success': False, 'error': 'invalid_phase'}, status=409)
            if str(data.get('question_id')) != str(quiz.current_question_id):
                return JsonResponse({'success': False, 'error': 'stale_action'}, status=409)
            received_at = timezone.now()
            if not session.answer_deadline or received_at >= session.answer_deadline:
                return JsonResponse({'success': False, 'error': 'deadline_expired'}, status=409)

            try:
                answer = ClueAnswer.objects.create(
                    quiz=quiz,
                    participant=participant,
                    question=quiz.current_question,
                    round_number=clue_round(quiz),
                    is_tutorial=is_unit_tutorial_question('clue_rush', room_code, session_code, quiz.current_question_id),
                    submitted_clue_number=submission_position(quiz, at=received_at)[0],
                    total_clues_at_submission=submission_position(quiz, at=received_at)[1],
                    answer_text=guess_text,
                    time_taken=(
                        max(0, (received_at - quiz.question_start_time).total_seconds())
                        if quiz.question_start_time
                        else None
                    ),
                )
            except IntegrityError:
                return JsonResponse({'success': False, 'error': 'already_submitted'}, status=409)
        is_tutorial_answer = is_unit_tutorial_question(
            'clue_rush',
            quiz.room_code,
            session_code,
            quiz.current_question_id,
        )
        if is_tutorial_answer and answer.points_earned:
            answer.points_earned = 0
            answer.save()
        participant.last_activity = timezone.now()
        participant.save(update_fields=['last_activity'])

        return JsonResponse({
            'success': True,
            'answer_saved': True,
            'is_tutorial_round': is_tutorial_answer,
        })

    except json.JSONDecodeError:
        return JsonResponse({'success': False, 'error': 'Invalid request format.'})
    except Exception:
        return JsonResponse({'success': False, 'error': 'An error occurred while submitting your guess.'})


def get_game_status(request, room_code, participant_name):
    """Get current quiz status for participant."""
    try:
        session_code = request.GET.get('hub_session')
        reconcile_clue_schedule(room_code)
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participant = get_object_or_404(
            ClueRushParticipant,
            quiz=quiz,
            name=participant_name,
            hub_session_code=session_code
        )

        participant.last_activity = timezone.now()
        participant.save(update_fields=['last_activity'])

        current_question = quiz.current_question
        if current_question:
            has_guessed = ClueAnswer.objects.filter(
                quiz=quiz,
                participant=participant,
                question=current_question,
                round_number=clue_round(quiz),
            ).exists()
            total_clues = current_question.clues.count()
        else:
            has_guessed = False
            total_clues = 0

        current_round = 0
        try:
            session = quiz.session
            current_clue_order = session.current_clue_number if session and session.is_clue_active else None
        except Exception:
            current_clue_order = None

        if current_question:
            current_round = current_question.get_revealed_clue_count(
                current_clue=quiz.current_clue if quiz.current_clue_id else None,
                current_clue_order=current_clue_order,
            )

        status_data = {
            'game_status': quiz.status,
            'current_round': current_round,
            'total_clues': total_clues,
            'participant_score': visible_score(participant),
            'has_guessed': has_guessed,
        }

        return JsonResponse({'success': True, **status_data})

    except (ClueRushGame.DoesNotExist, ClueRushParticipant.DoesNotExist):
        return JsonResponse({'success': False, 'error': 'Participant not found.'})


def leave_game(request, room_code, participant_name):
    try:
        session_code = request.GET.get('hub_session')
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participant = get_object_or_404(
            ClueRushParticipant,
            quiz=quiz,
            name=participant_name,
            hub_session_code=session_code
        )
        participant.is_active = False
        participant.save()
        return JsonResponse({'success': True})
    except (ClueRushGame.DoesNotExist, ClueRushParticipant.DoesNotExist):
        return JsonResponse({'success': False, 'error': 'Participant not found.'})


def api_participants(request, room_code):
    try:
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participants = quiz.participants.filter(is_active=True, hub_session_code=request.GET.get('hub_session') or None).order_by('-total_score', 'name')
        current_question = quiz.current_question
        data = []
        for p in participants:
            latest_answer = None
            if current_question:
                latest_answer = ClueAnswer.objects.filter(
                    quiz=quiz,
                    participant=p,
                    question=current_question,
                round_number=clue_round(quiz),
                ).first()
            data.append({
                'name': p.name,
                'total_score': visible_score(p),
                'has_guessed': bool(latest_answer),
                'points_earned': None if current_question else (latest_answer.points_earned if latest_answer else 0),
            })
        return JsonResponse({'success': True, 'participants': data, 'count': len(data)})
    except ClueRushGame.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Game not found.'})


def api_leaderboard(request, room_code):
    try:
        quiz = get_object_or_404(ClueRushGame, room_code=room_code)
        participants = sorted(quiz.participants.filter(hub_session_code=request.GET.get('hub_session') or None),
            key=lambda p: (-visible_score(p), p.name))[:10]
        current_question = quiz.current_question
        data = []
        for idx, p in enumerate(participants, 1):
            latest_answer = None
            if current_question:
                latest_answer = ClueAnswer.objects.filter(
                    quiz=quiz,
                    participant=p,
                    question=current_question,
                round_number=clue_round(quiz),
                ).first()
            data.append({
                'rank': idx,
                'name': p.name,
                'total_score': visible_score(p),
                'has_guessed': bool(latest_answer),
                'points_earned': None if current_question else (latest_answer.points_earned if latest_answer else 0),
            })
        return JsonResponse({'success': True, 'leaderboard': data})
    except ClueRushGame.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Game not found.'})
