import hashlib
import json
import logging
import random
from uuid import UUID
from urllib.parse import quote

logger = logging.getLogger(__name__)

from django.db.models import Avg, Count
from django.shortcuts import render, get_object_or_404, redirect
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.http import urlencode
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.ratelimit import rate_limit

from .models import AIExplanation, Quiz, Question
from .scoring import (
    build_quiz_peer_stats,
    clear_attempt_responses,
    finalize_attempt,
    parse_selected_option_ids,
    question_has_multiple_correct_answers,
    question_max_marks,
    responses_to_answers_dict,
    sync_responses_from_answers,
    upsert_response,
)
from .timing import attempt_has_timed_out, attempt_seconds_remaining, quiz_time_limit_seconds
from subjects.models import GradeLevel


def landing_page(request):
    """Render the Soma Smart CBC landing page."""
    from subscriptions.models import SubscriptionPlan
    from subscriptions.services import get_active_subscription

    active_subscription = None
    if request.user.is_authenticated:
        active_subscription = get_active_subscription(request.user)

    plans = list(
        SubscriptionPlan.objects.filter(is_active=True).order_by('sort_order', 'price_kes'),
    )
    monthly_price = weekly_price = exam_price = None
    for plan in plans:
        if weekly_price is None and plan.duration_days == 7:
            weekly_price = plan.price_kes
        if exam_price is None and plan.duration_days == 1 and not plan.grade_band:
            exam_price = plan.price_kes
        if exam_price is None and plan.slug == 'daily-pass':
            exam_price = plan.price_kes
        if monthly_price is None and plan.duration_days >= 28:
            monthly_price = plan.price_kes
    if monthly_price is None and plans:
        monthly_price = plans[0].price_kes

    from core.landing_assistant import assistant_is_enabled
    support_number = (getattr(settings, 'WHATSAPP_DISPLAY_NUMBER', '') or '').strip()
    support_number_digits = ''.join(character for character in support_number if character.isdigit())

    return render(request, 'core/landing.html', {
        'subscription_plans': plans,
        'active_subscription': active_subscription,
        'landing_monthly_price': monthly_price,
        'landing_weekly_price': weekly_price,
        'landing_exam_price': exam_price,
        'landing_assistant_enabled': assistant_is_enabled(),
        'support_whatsapp_number': support_number_digits,
        'support_whatsapp_display': support_number,
    })


@require_POST
@rate_limit(
    key='landing_assistant_burst',
    limit=12,
    window=60,
    by='ip',
    methods=['POST'],
    json_error='Too many messages. Please wait a moment and try again.',
)
@rate_limit(
    key='landing_assistant_hour',
    limit=80,
    window=3600,
    by='ip',
    methods=['POST'],
    json_error='Assistant limit reached for this hour. Try again later or use WhatsApp support.',
)
def landing_assistant_chat_api(request):
    """JSON API for the public landing-page AI assistant."""
    from core.ai.exceptions import AIConfigurationError, AITaskError
    from core.landing_assistant import (
        assistant_is_enabled,
        ensure_assistant_thread,
        fallback_reply_no_ai,
        generate_landing_assistant_reply,
        record_assistant_exchange,
    )

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid JSON.'}, status=400)

    message = (payload.get('message') or '').strip()
    if not message:
        return JsonResponse({'ok': False, 'error': 'Message is required.'}, status=400)

    thread = ensure_assistant_thread(request)

    if not assistant_is_enabled():
        reply = fallback_reply_no_ai()
        record_assistant_exchange(thread, message, reply, ai_enabled=False)
        return JsonResponse({
            'ok': True,
            'reply': reply,
            'assistant_enabled': False,
        })

    try:
        reply = generate_landing_assistant_reply(request, message)
    except AIConfigurationError:
        reply = fallback_reply_no_ai()
        record_assistant_exchange(thread, message, reply, ai_enabled=False)
        return JsonResponse({
            'ok': True,
            'reply': reply,
            'assistant_enabled': False,
        })
    except AITaskError as exc:
        err_text = str(exc)
        record_assistant_exchange(thread, message, err_text, ai_enabled=False)
        return JsonResponse({'ok': False, 'error': err_text}, status=503)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    record_assistant_exchange(thread, message, reply, ai_enabled=True)
    return JsonResponse({'ok': True, 'reply': reply, 'assistant_enabled': True})


def privacy_policy_view(request):
    """Public privacy policy page (required for Google Sign-In / OAuth)."""
    from django.conf import settings

    return render(request, 'core/privacy_policy.html', {
        'privacy_contact_email': getattr(
            settings,
            'PRIVACY_CONTACT_EMAIL',
            'privacy@somasmartassesments.com',
        ),
        'site_name': 'Soma Smart',
        'policy_effective_date': '22 July 2026',
    })


def _resolve_next_url(next_param):
    """Return a safe redirect target from ?next= or fall back to exams list."""
    if next_param and next_param.startswith('/'):
        return next_param
    if next_param:
        return next_param
    return reverse('core:exams_list')


def _staff_exams_browse(user, selected_student):
    """Teachers/admins browse exams by grade/subject without a learner context."""
    if selected_student:
        return False
    return user.is_admin_role or user.is_staff or user.is_teacher


def _exams_browse_flow_active(selected_student, learner_grade_missing, staff_exams_browse):
    return (selected_student and not learner_grade_missing) or staff_exams_browse


def _can_access_learner(user, student):
    from accounts.learner_access import user_can_view_learner

    return user_can_view_learner(user, student)


def _get_learner_or_redirect(request, student_uuid):
    from accounts.models import Student

    student = get_object_or_404(Student.objects.select_related('grade_level'), uuid=student_uuid)
    if not _can_access_learner(request.user, student):
        messages.error(request, "You don't have permission to manage exams for this learner.")
        return None
    return student


EXAM_RESUME_NOTICE_KEY = 'exam_resume_notice'


def _quiz_exam_label(quiz):
    if quiz.subject_id:
        return f'{quiz.subject.name} — {quiz.title}'
    return quiz.title


def _other_in_progress_attempt(student, quiz):
    from core.models import UserAttempts

    return (
        UserAttempts.objects
        .filter(student=student, is_active=True, is_complete=False)
        .exclude(quiz=quiz)
        .select_related('quiz', 'quiz__subject')
        .order_by('-started_at', '-created_at')
        .first()
    )


def _redirect_to_other_in_progress(request, student, other_attempt, *, quiz):
    in_progress_label = _quiz_exam_label(other_attempt.quiz)
    requested_label = _quiz_exam_label(quiz)
    messages.warning(
        request,
        f'{student.first_name} still has «{in_progress_label}» in progress. '
        f'We opened that exam instead of starting «{requested_label}».',
    )
    request.session[EXAM_RESUME_NOTICE_KEY] = {
        'in_progress_label': in_progress_label,
        'requested_label': requested_label,
    }
    request.session.modified = True
    return redirect(
        'core:test_take',
        quiz_uuid=other_attempt.quiz.uuid,
        student_uuid=student.uuid,
    )


def _pop_exam_resume_notice(request):
    notice = request.session.pop(EXAM_RESUME_NOTICE_KEY, None)
    if notice is not None:
        request.session.modified = True
    return notice


def _celebrate_new_achievements(request, student):
    from achievements.services import evaluate_student_achievements

    for achievement in evaluate_student_achievements(student):
        messages.success(
            request,
            f"Achievement unlocked: {achievement.icon} {achievement.title}!",
        )


@login_required(login_url='accounts:signin')
def test_info_view(request, quiz_uuid, student_uuid):
    """
    Test info / lobby for a learner about to take a quiz.
    Each retake creates a NEW UserAttempts row instead of overwriting the old one,
    so the full attempt history is preserved.
    """
    from core.models import UserAttempts

    student = _get_learner_or_redirect(request, student_uuid)
    if not student:
        return redirect('core:exams_list')

    quiz = get_object_or_404(
        Quiz.objects.select_related('subject', 'subject__grade_level'),
        uuid=quiz_uuid,
        is_active=True,
    )

    from django.conf import settings as django_settings
    from subscriptions.models import SubscriptionPlan
    from subscriptions.services import (
        consume_test_credit,
        get_active_subscription,
        user_can_start_exam,
    )

    subscription_required = (
        django_settings.SUBSCRIPTION_REQUIRED and request.user.is_guardian
    )
    active_subscription = None
    can_start_exam = True
    checkout_plan = None
    if subscription_required:
        active_subscription = get_active_subscription(request.user, student)
        can_start_exam = user_can_start_exam(request.user, student)
        if not can_start_exam:
            checkout_plan = SubscriptionPlan.objects.filter(
                is_active=True,
                slug='daily-pass',
            ).first()
            if not checkout_plan:
                checkout_plan = SubscriptionPlan.objects.filter(
                    is_active=True,
                    duration_days=1,
                    grade_band='',
                ).order_by('sort_order').first()

    next_param = request.GET.get('next', '').strip()
    cancel_url = _resolve_next_url(next_param)
    if f'student={student.uuid}' not in cancel_url:
        sep = '&' if '?' in cancel_url else '?'
        cancel_url = f"{cancel_url}{sep}student={student.uuid}"

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'start':
            # The active attempt is the most recent one that isn't complete yet.
            active_attempt = (
                UserAttempts.objects
                .filter(student=student, quiz=quiz, is_active=True, is_complete=False)
                .order_by('-created_at')
                .first()
            )
            all_count = UserAttempts.objects.filter(student=student, quiz=quiz).count()

            if active_attempt:
                # Continue an in-progress attempt (same session or resumed from DB).
                attempt = active_attempt
                if not attempt.started_at:
                    attempt.started_at = attempt.created_at or timezone.now()
                    attempt.save(update_fields=['started_at'])
                messages.info(
                    request,
                    f"Continuing {student.first_name}'s «{quiz.title}» — pick up where they left off.",
                )
            else:
                if _exam_question_count(quiz) == 0:
                    messages.error(
                        request,
                        'This test has no questions with complete answer data, so it cannot be started yet.',
                    )
                    return redirect('core:test_info', quiz_uuid=quiz.uuid, student_uuid=student.uuid)
                other_attempt = _other_in_progress_attempt(student, quiz)
                if other_attempt:
                    return _redirect_to_other_in_progress(
                        request, student, other_attempt, quiz=quiz,
                    )
                can_start_exam = user_can_start_exam(request.user, student)
                if subscription_required and all_count >= 1 and not can_start_exam:
                    messages.warning(
                        request,
                        'An active subscription is required to retake this exam.',
                    )
                    return redirect('core:test_info', quiz_uuid=quiz.uuid, student_uuid=student.uuid)
                if subscription_required and not can_start_exam:
                    if not checkout_plan:
                        messages.warning(
                            request,
                            'Daily access pricing is not configured yet. Please contact support.',
                        )
                        return redirect('core:test_info', quiz_uuid=quiz.uuid, student_uuid=student.uuid)
                    messages.warning(
                        request,
                        f'Get daily access for {student.first_name} — '
                        f'KES {checkout_plan.price_kes:.0f} for unlimited exams that day.',
                    )
                    subscribe_url = reverse(
                        'subscriptions:subscribe',
                        kwargs={'plan_slug': checkout_plan.slug},
                    )
                    return redirect(
                        f'{subscribe_url}?student={student.uuid}'
                        f'&next={quote(request.get_full_path(), safe="")}'
                    )

                # Fresh start or retake — always create a NEW row.
                attempt = UserAttempts.objects.create(
                    student=student,
                    quiz=quiz,
                    user=request.user,
                    attempt_number=all_count + 1,
                    started_at=timezone.now(),
                    is_active=True,
                    is_complete=False,
                )
                clear_attempt_answers(request, attempt.uuid)

                if subscription_required:
                    try:
                        consume_test_credit(request.user, attempt)
                    except ValueError:
                        attempt.delete()
                        messages.error(
                            request,
                            'Could not start the exam — no test credits remaining.',
                        )
                        return redirect(
                            'core:test_info',
                            quiz_uuid=quiz.uuid,
                            student_uuid=student.uuid,
                        )

                if all_count == 0:
                    messages.success(request, f"Test started for {student.first_name}: {quiz.title}")
                else:
                    messages.info(request, f"Retake #{attempt.attempt_number} started for {student.first_name}.")

            from core.exam_strict_mode import activate_strict_mode, strict_mode_from_post

            activate_strict_mode(
                request,
                scope_type='attempt',
                scope_id=attempt.uuid,
                enabled=strict_mode_from_post(request),
            )
            return redirect('core:test_take', quiz_uuid=quiz.uuid, student_uuid=student.uuid)

        messages.error(request, "Invalid action.")
        return redirect('core:test_info', quiz_uuid=quiz.uuid, student_uuid=student.uuid)

    # GET — show the info page.
    # "existing_attempt" for the template = current active (in-progress or most recent completed).
    existing_attempt = (
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_active=True)
        .order_by('is_complete', '-created_at')   # False(0) < True(1) → in-progress first
        .first()
    )
    # All completed attempts for the history table (most recent first).
    past_attempts = list(
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_complete=True)
        .order_by('-created_at')
    )

    question_count = _exam_question_count(quiz)

    if existing_attempt and not existing_attempt.is_complete:
        attempt_status = 'in_progress'
        can_start_exam = True
    elif past_attempts:
        attempt_status = 'completed'
    else:
        attempt_status = 'ready'

    other_in_progress = None
    if not (existing_attempt and not existing_attempt.is_complete):
        other = _other_in_progress_attempt(student, quiz)
        if other:
            other_in_progress = {
                'attempt': other,
                'label': _quiz_exam_label(other.quiz),
                'continue_url': reverse(
                    'core:test_take',
                    kwargs={'quiz_uuid': other.quiz.uuid, 'student_uuid': student.uuid},
                ),
            }

    needs_credit = (
        subscription_required
        and attempt_status != 'in_progress'
        and not can_start_exam
    )

    return render(
        request,
        'core/test_info.html',
        {
            'quiz': quiz,
            'student': student,
            'cancel_url': cancel_url,
            'existing_attempt': existing_attempt,
            'past_attempts': past_attempts,
            'attempt_status': attempt_status,
            'question_count': question_count,
            'no_eligible_questions': question_count == 0,
            'active_subscription': active_subscription,
            'can_start_exam': can_start_exam,
            'needs_credit': needs_credit,
            'checkout_plan': checkout_plan,
            'single_test_plan': checkout_plan,
            'subscription_required': subscription_required,
            'other_in_progress': other_in_progress,
        },
    )


def _answers_session_key(attempt_uuid):
    return f'attempt_answers_{attempt_uuid}'


def clear_attempt_answers(request, attempt_uuid):
    key = _answers_session_key(attempt_uuid)
    if key in request.session:
        del request.session[key]
        request.session.modified = True


def _get_attempt_answers(request, attempt_uuid):
    return request.session.get(_answers_session_key(attempt_uuid), {})


def _save_attempt_answer(request, attempt_uuid, question_uuid, answer):
    key = _answers_session_key(attempt_uuid)
    answers = dict(request.session.get(key, {}))
    answers[str(question_uuid)] = answer.strip()
    request.session[key] = answers
    request.session.modified = True


def _sync_attempt_answers(attempt, request):
    """Mirror in-progress answers from session onto the attempt record."""
    session_answers = _get_attempt_answers(request, attempt.uuid)
    if session_answers:
        attempt.answers = session_answers
    else:
        attempt.answers = responses_to_answers_dict(attempt)
    attempt.save(update_fields=['answers', 'updated_at'])


def _exam_take_feedback_key(attempt_uuid):
    return f'exam_take_feedback_{attempt_uuid}'


def _build_take_answer_feedback(question, response):
    """Session-serializable feedback snapshot after each answer submission."""
    from core.scoring import parse_selected_option_ids, question_max_marks
    from core.presentation import active_options_for_question

    feedback = {
        'question_uuid': str(question.uuid),
        'is_correct': response.is_correct,
        'graded_by': response.graded_by,
        'marks_awarded': response.marks_awarded if response.marks_awarded is not None else 0,
        'max_marks': response.max_marks or question_max_marks(question),
        'selected_option_uuid': '',
        'selected_option_uuids': [],
        'selected_text': '—',
        'correct_text': '',
    }
    if response.selected_option_id:
        option = response.selected_option
        feedback['selected_option_uuid'] = str(option.uuid)
        feedback['selected_text'] = option.option or ''
    elif response.text_answer and question.quiz_type in ('Multiple Choice', 'True or False'):
        selected_ids = parse_selected_option_ids(response.text_answer)
        feedback['selected_option_uuids'] = selected_ids
        if selected_ids:
            options = [
                option for option in active_options_for_question(question)
                if str(option.uuid) in selected_ids
            ]
            feedback['selected_text'] = (
                ', '.join(o.option for o in options if o.option) or response.text_answer
            )
        else:
            feedback['selected_text'] = response.text_answer
    elif response.text_answer:
        feedback['selected_text'] = response.text_answer

    correct_options = [
        option for option in active_options_for_question(question) if option.is_correct
    ]
    if correct_options:
        feedback['correct_text'] = ', '.join(o.option for o in correct_options if o.option)

    return feedback


def _build_exam_take_nav_states(questions, responses, display_index, showing_feedback):
    responses = {str(r.question_id): r for r in responses}
    states = []
    for index, question in enumerate(questions):
        q_uuid = str(question.uuid)
        response = responses.get(q_uuid)
        if response is not None and response.is_correct is True:
            state = 'correct'
        elif response is not None and response.is_correct is False:
            state = 'incorrect'
        elif response is not None:
            state = 'answered'
        elif index == display_index and not showing_feedback:
            state = 'current'
        else:
            state = 'unanswered'
        states.append(state)
    return states


def _load_attempt_answers(request, attempt):
    """
    Load in-progress answers for the current session.

    Always merges the authoritative DB state (AttemptResponse rows) on top of
    whatever is in the session so that a stale session from Device A correctly
    picks up answers that were submitted from Device B.
    """
    session_answers = _get_attempt_answers(request, attempt.uuid)
    response_rows = list(
        attempt.responses.only(
            'question_id', 'selected_option_id', 'text_answer', 'is_correct', 'answered_at',
        )
    )

    if response_rows:
        # DB responses are the ground truth — they were written on every POST.
        db_answers = responses_to_answers_dict(attempt, responses=response_rows)
        # Merge: session extras (typed but not yet saved) + DB (authoritative).
        # DB wins on overlap so cross-device progress is never lost.
        merged = {**session_answers, **db_answers}
        if merged != session_answers:
            request.session[_answers_session_key(attempt.uuid)] = merged
            request.session.modified = True
        return merged, response_rows

    if session_answers:
        return session_answers, response_rows

    # Last-resort fallback: legacy answers JSON field.
    if attempt.answers:
        request.session[_answers_session_key(attempt.uuid)] = dict(attempt.answers)
        request.session.modified = True
        return attempt.answers, response_rows

    return {}, response_rows


def _complete_attempt(request, attempt, student, quiz, saved_answers, take_url_kwargs, *, timed_out=False):
    from core.scoring import ensure_text_responses_graded

    ensure_text_responses_graded(attempt)
    score, marks_earned, marks_possible, correct, total = finalize_attempt(attempt)
    attempt.answers = saved_answers or responses_to_answers_dict(attempt)
    attempt.score = score
    attempt.marks_earned = marks_earned
    attempt.marks_possible = marks_possible
    attempt.is_complete = True
    attempt.save(update_fields=[
        'answers', 'score', 'marks_earned', 'marks_possible',
        'is_complete', 'updated_at',
    ])
    clear_attempt_answers(request, attempt.uuid)
    if timed_out:
        messages.warning(
            request,
            f"Time's up! {student.first_name}'s exam was submitted automatically "
            f"with a score of {score}% ({marks_earned}/{marks_possible} marks).",
        )
    else:
        messages.success(
            request,
            f"{student.first_name} scored {score}% "
            f"({marks_earned}/{marks_possible} marks, {correct}/{total} correct).",
        )
    _celebrate_new_achievements(request, student)
    return redirect('core:attempt_detail', **take_url_kwargs)


def _can_view_attempt(user, attempt):
    if attempt.student_id:
        return _can_access_learner(user, attempt.student)
    return False


def _build_attempt_breakdown(attempt):
    """Build per-question rows for attempt detail."""
    responses = {
        str(r.question_id): r
        for r in attempt.responses.select_related('selected_option').order_by('answered_at')
    }
    from core.presentation import options_for_attempt, questions_for_attempt

    questions = questions_for_attempt(attempt, attempt.quiz)
    rows = []
    for index, question in enumerate(questions, start=1):
        response = responses.get(str(question.uuid))
        selected_ids = set()
        if response:
            if response.selected_option_id:
                selected_ids = {str(response.selected_option_id)}
            elif response.text_answer:
                if question.quiz_type == 'Multiple Choice':
                    selected_ids = parse_selected_option_ids(response.text_answer)
                else:
                    selected_ids = {response.text_answer}

        options_list = []
        for opt in options_for_attempt(attempt, question):
            options_list.append({
                'uuid': str(opt.uuid),
                'option': opt.option,
                'option_image_url': opt.option_image_url,
                'option_audio_url': opt.option_audio_url,
                'is_correct': opt.is_correct,
                'is_selected': str(opt.uuid) in selected_ids,
            })

        use_matching_review = False
        matching_review = []
        if question.quiz_type == 'Matching' and response and response.text_answer:
            from core.matching import build_matching_review_rows, format_matching_submission_summary

            matching_review = build_matching_review_rows(question, response.text_answer)
            if matching_review:
                use_matching_review = True
                options_list = []

        row = {
            'number': index,
            'question': question,
            'question_uuid': str(question.uuid),
            'question_text': question.quiz,
            'answer_text': '—',
            'is_correct': response.is_correct if response else None,
            'answered': bool(response),
            'marks_awarded': response.marks_awarded if response else 0,
            'max_marks': response.max_marks if response else question_max_marks(question),
            'options': options_list,
            'quiz_type': question.quiz_type,
            'matching_review': matching_review,
            'use_matching_review': use_matching_review,
        }
        if question.quiz_type in ('Multiple Choice', 'True or False'):
            if selected_ids:
                selected_labels = [
                    opt.option
                    for opt in question.options.filter(uuid__in=selected_ids, is_active=True)
                ]
                row['answer_text'] = ', '.join(selected_labels) if selected_labels else '—'
            else:
                row['answer_text'] = '—'
        elif question.quiz_type == 'Matching' and use_matching_review:
            from core.matching import format_matching_submission_summary

            row['answer_text'] = format_matching_submission_summary(response.text_answer) or '—'
        elif response and response.text_answer:
            row['answer_text'] = response.text_answer
        rows.append(row)

    correct_count = sum(1 for row in rows if row['is_correct'] is True)
    return rows, correct_count, len(questions)


@login_required(login_url='accounts:signin')
def test_take_view(request, quiz_uuid, student_uuid):
    """Learner takes a quiz one question at a time."""
    from core.models import UserAttempts

    student = _get_learner_or_redirect(request, student_uuid)
    if not student:
        return redirect('core:exams_list')

    quiz = get_object_or_404(
        Quiz.objects.select_related('subject', 'subject__grade_level'),
        uuid=quiz_uuid,
        is_active=True,
    )

    attempt = (
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_active=True, is_complete=False)
        .select_related('student', 'user')
        .order_by('-created_at')
        .first()
    )

    if not attempt:
        messages.info(request, "Start the exam before answering questions.")
        return redirect('core:test_info', quiz_uuid=quiz.uuid, student_uuid=student.uuid)

    if not _can_view_attempt(request.user, attempt):
        messages.error(request, "You don't have permission to take this exam.")
        return redirect('core:exams_list')

    from core.presentation import options_for_attempt, questions_for_attempt

    questions = questions_for_attempt(attempt, quiz)
    question_count = len(questions)

    if attempt.is_complete:
        clear_attempt_answers(request, attempt.uuid)
        return redirect(
            'core:attempt_detail',
            quiz_uuid=quiz.uuid,
            student_uuid=student.uuid,
        )

    saved_answers, response_rows = _load_attempt_answers(request, attempt)
    response_rows.extend(sync_responses_from_answers(
        attempt,
        saved_answers,
        questions,
        existing_question_ids={response.question_id for response in response_rows},
    ))
    current_index = len(response_rows)

    take_url_kwargs = {'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid}
    time_remaining_seconds = attempt_seconds_remaining(attempt, quiz)
    has_time_limit = quiz_time_limit_seconds(quiz) > 0

    if attempt_has_timed_out(attempt, quiz):
        return _complete_attempt(
            request, attempt, student, quiz, saved_answers, take_url_kwargs, timed_out=True,
        )

    feedback_key = _exam_take_feedback_key(attempt.uuid)

    if request.method == 'POST':
        if request.POST.get('action') == 'time_up':
            return _complete_attempt(
                request, attempt, student, quiz, saved_answers, take_url_kwargs, timed_out=True,
            )

        if request.POST.get('action') == 'continue':
            request.session.pop(feedback_key, None)
            request.session.modified = True
            if current_index >= question_count:
                saved_answers = _get_attempt_answers(request, attempt.uuid)
                return _complete_attempt(
                    request, attempt, student, quiz, saved_answers, take_url_kwargs,
                )
            return redirect('core:test_take', **take_url_kwargs)

        if current_index >= question_count:
            return redirect('core:test_take', **take_url_kwargs)

        question = questions[current_index]
        if question_has_multiple_correct_answers(question):
            selected_answers = [
                value.strip()
                for value in request.POST.getlist('answer')
                if value.strip()
            ]
            if not selected_answers:
                messages.error(request, "Please select at least one answer.")
                return redirect('core:test_take', **take_url_kwargs)
            answer = ','.join(sorted(set(selected_answers)))
        elif question.quiz_type == 'Matching':
            from core.matching import compose_matching_answer

            answer = compose_matching_answer(request.POST)
            if not answer:
                answer = request.POST.get('answer', '').strip()
            if not answer:
                messages.error(request, "Please complete all matches before continuing.")
                return redirect('core:test_take', **take_url_kwargs)
        else:
            answer = request.POST.get('answer', '').strip()
            if not answer:
                messages.error(request, "Please select or enter an answer.")
                return redirect('core:test_take', **take_url_kwargs)

        _save_attempt_answer(request, attempt.uuid, question.uuid, answer)
        response = upsert_response(attempt, question, answer)
        _sync_attempt_answers(attempt, request)

        request.session[feedback_key] = _build_take_answer_feedback(question, response)
        request.session.modified = True
        return redirect('core:test_take', **take_url_kwargs)

    if not questions:
        return render(
            request,
            'core/demo/take.html',
            {
                'attempt': attempt,
                'quiz': quiz,
                'student': student,
                'question_count': 0,
                'no_questions': True,
                'resume_notice': _pop_exam_resume_notice(request),
            },
        )

    feedback = request.session.get(feedback_key)
    showing_feedback = bool(feedback)
    display_index = current_index
    if showing_feedback:
        try:
            display_index = next(
                i for i, q in enumerate(questions)
                if str(q.uuid) == str(feedback.get('question_uuid', ''))
            )
        except StopIteration:
            request.session.pop(feedback_key, None)
            request.session.modified = True
            showing_feedback = False
            feedback = None

    if not showing_feedback and current_index >= question_count:
        return _complete_attempt(
            request, attempt, student, quiz, saved_answers, take_url_kwargs,
        )

    current_question = questions[display_index]
    saved_answer = saved_answers.get(str(current_question.uuid), '')
    allows_multiple_answers = question_has_multiple_correct_answers(current_question)
    saved_answer_ids = (
        parse_selected_option_ids(saved_answer)
        if allows_multiple_answers else set()
    )
    answered_count = current_index
    progress_pct = int(((display_index + 1) / question_count) * 100)

    matching_rows = []
    matching_choices = []
    saved_matching = {}
    matching_ui_mode = ''
    matching_options = []
    if current_question.quiz_type == 'Matching':
        from core.presentation import active_options_for_question
        from core.matching import (
            matching_choice_pool,
            matching_rows_for_display,
            parse_matching_submission,
        )

        presentation_seed = attempt.uuid
        matching_rows = matching_rows_for_display(
            current_question,
            presentation_seed=presentation_seed,
        )
        matching_choices = matching_choice_pool(
            current_question,
            presentation_seed=presentation_seed,
        )
        saved_matching = parse_matching_submission(saved_answer)
        for row in matching_rows:
            row['saved_right'] = saved_matching.get(row['left'], '')
        if matching_rows and matching_choices:
            matching_ui_mode = 'rows'
        elif active_options_for_question(current_question):
            matching_ui_mode = 'pick_option'
            matching_options = options_for_attempt(attempt, current_question)
        else:
            matching_ui_mode = 'unconfigured'

    choice_options = options_for_attempt(attempt, current_question)

    nav_states = _build_exam_take_nav_states(
        questions, response_rows, display_index, showing_feedback,
    )
    correct_count = sum(1 for response in response_rows if response.is_correct is True)
    incorrect_count = sum(1 for response in response_rows if response.is_correct is False)
    unanswered_count = max(0, question_count - answered_count)

    from core.exam_strict_mode import strict_mode_template_context

    strict_ctx = strict_mode_template_context(
        request,
        scope_type='attempt',
        scope_id=attempt.uuid,
    )

    return render(
        request,
        'core/demo/take.html',
        {
            'attempt': attempt,
            'quiz': quiz,
            'student': student,
            'question': current_question,
            'max_question_marks': question_max_marks(current_question),
            'question_uuid': current_question.uuid,
            'choice_options': choice_options,
            'question_number': display_index + 1,
            'question_count': question_count,
            'saved_answer': saved_answer,
            'saved_answer_ids': saved_answer_ids,
            'allows_multiple_answers': allows_multiple_answers,
            'progress_pct': progress_pct,
            'is_last_question': display_index + 1 == question_count,
            'has_time_limit': has_time_limit,
            'time_remaining_seconds': time_remaining_seconds,
            'time_limit_minutes': quiz.time_limit_minutes,
            'matching_ui_mode': matching_ui_mode,
            'matching_rows': matching_rows,
            'matching_choices': matching_choices,
            'saved_matching': saved_matching,
            'matching_options': matching_options,
            'showing_feedback': showing_feedback,
            'feedback': feedback if showing_feedback else None,
            'nav_states': nav_states,
            'answered_count': answered_count,
            'correct_count': correct_count,
            'incorrect_count': incorrect_count,
            'unanswered_count': unanswered_count,
            'question_uuid': str(current_question.uuid),
            'resume_notice': _pop_exam_resume_notice(request),
            **strict_ctx,
        },
    )


@login_required(login_url='accounts:signin')
def attempt_detail_view(request, quiz_uuid, student_uuid):
    """
    View the most recent completed attempt for a student+quiz pair.
    For historical attempts use attempt_by_uuid_view.
    """
    from core.models import UserAttempts

    student = _get_learner_or_redirect(request, student_uuid)
    if not student:
        return redirect('core:exams_list')

    quiz = get_object_or_404(
        Quiz.objects.select_related('subject', 'subject__grade_level'),
        uuid=quiz_uuid,
        is_active=True,
    )

    # Most recent completed attempt for this student+quiz.
    attempt = (
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_active=True, is_complete=True)
        .select_related('student', 'user')
        .order_by('-created_at')
        .first()
    )
    if not attempt:
        messages.info(request, "No completed attempt found for this exam.")
        return redirect('core:test_info', quiz_uuid=quiz_uuid, student_uuid=student_uuid)

    if not _can_view_attempt(request.user, attempt):
        messages.error(request, "You don't have permission to view this attempt.")
        return redirect('core:exams_list')

    breakdown, correct_count, question_count = _build_attempt_breakdown(attempt)
    answered_count = sum(1 for row in breakdown if row['answered'])
    peer_stats = build_quiz_peer_stats(quiz, attempt)

    all_attempts = list(
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_complete=True)
        .order_by('-created_at')
    )

    return render(
        request,
        'core/attempt_detail.html',
        {
            'attempt': attempt,
            'quiz': quiz,
            'student': student,
            'breakdown': breakdown,
            'correct_count': correct_count,
            'question_count': question_count,
            'answered_count': answered_count,
            'peer_stats': peer_stats,
            'all_attempts': all_attempts,
        },
    )


@login_required(login_url='accounts:signin')
def attempt_by_uuid_view(request, attempt_uuid):
    """
    View any historical attempt directly by its UUID.
    Linked from the attempt history on the test_info page.
    """
    from core.models import UserAttempts

    attempt = get_object_or_404(
        UserAttempts.objects.select_related(
            'student', 'user', 'quiz', 'quiz__subject', 'quiz__subject__grade_level',
        ),
        uuid=attempt_uuid,
    )

    if not _can_view_attempt(request.user, attempt):
        messages.error(request, "You don't have permission to view this attempt.")
        return redirect('core:exams_list')

    quiz = attempt.quiz
    student = attempt.student

    breakdown, correct_count, question_count = _build_attempt_breakdown(attempt)
    answered_count = sum(1 for row in breakdown if row['answered'])
    peer_stats = build_quiz_peer_stats(quiz, attempt)

    all_attempts = list(
        UserAttempts.objects
        .filter(student=student, quiz=quiz, is_complete=True)
        .order_by('-created_at')
    )

    return render(
        request,
        'core/attempt_detail.html',
        {
            'attempt': attempt,
            'quiz': quiz,
            'student': student,
            'breakdown': breakdown,
            'correct_count': correct_count,
            'question_count': question_count,
            'answered_count': answered_count,
            'peer_stats': peer_stats,
            'all_attempts': all_attempts,
        },
    )


@login_required(login_url='accounts:signin')
@require_POST
@rate_limit(
    key='ai_explain_burst',
    limit=5,
    window=60,
    by='user',
    methods=['POST'],
    json_error='Too many AI requests. Please wait a minute and try again.',
)
@rate_limit(
    key='ai_explain_hour',
    limit=30,
    window=3600,
    by='user',
    methods=['POST'],
    json_error='AI explain limit reached for this hour. Please try again later.',
)
def ai_explain_answer_view(request):
    """AI task: explain why the correct answer to a question is correct."""
    from core.ai import EXPLAIN_ANSWER_TASK, ai_service
    from core.ai.exceptions import AIServiceError
    from core.models import UserAttempts

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    attempt_uuid = str(payload.get('attempt_uuid', '')).strip()
    question_uuid = str(payload.get('question_uuid', '')).strip()
    if not attempt_uuid or not question_uuid:
        return JsonResponse({'error': 'attempt_uuid and question_uuid are required.'}, status=400)

    attempt = get_object_or_404(
        UserAttempts.objects.select_related(
            'quiz', 'quiz__subject', 'quiz__subject__grade_level',
        ),
        uuid=attempt_uuid,
        is_active=True,
    )
    if not _can_view_attempt(request.user, attempt):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    question = get_object_or_404(
        Question.objects.prefetch_related('options'),
        uuid=question_uuid,
        is_active=True,
    )
    if not (attempt.quiz.questions.filter(pk=question.pk).exists() or attempt.responses.filter(question=question).exists()):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    response = attempt.responses.filter(question=question).select_related('selected_option').first()
    selected_choice = ''
    selected_option = None

    if question.quiz_type == 'Matching':
        from core.matching import (
            build_matching_review_rows,
            format_matching_submission_summary,
            parse_matching_pairs,
        )

        if response and response.text_answer:
            selected_choice = format_matching_submission_summary(response.text_answer)
            pairs = parse_matching_pairs(question)
            choices = [
                {'text': f"{p['left']} → {p['right']}", 'is_correct': True}
                for p in pairs
            ]
        elif response and response.selected_option_id:
            selected_option = response.selected_option
            selected_choice = selected_option.option if selected_option else ''
            choices = [
                {'text': opt.option, 'is_correct': opt.is_correct}
                for opt in question.options.filter(is_active=True).order_by('created_at')
            ]
        else:
            choices = []
        if not choices:
            choices = [
                {'text': opt.option, 'is_correct': opt.is_correct}
                for opt in question.options.filter(is_active=True).order_by('created_at')
            ]
    else:
        if response and response.selected_option_id:
            selected_option = response.selected_option
        else:
            answers = attempt.answers or {}
            selected_uuid = str(answers.get(str(question.uuid), '')).strip()
            selected_option = (
                question.options.filter(uuid=selected_uuid).first() if selected_uuid else None
            )
        selected_choice = selected_option.option if selected_option else ''
        if response and response.text_answer and not selected_choice:
            selected_choice = response.text_answer

        choices = [
            {'text': opt.option, 'is_correct': opt.is_correct}
            for opt in question.options.filter(is_active=True).order_by('created_at')
        ]

    if not choices:
        if question.quiz_type == 'Matching' and selected_choice:
            choices = [{'text': selected_choice, 'is_correct': False}]
        else:
            return JsonResponse({'error': 'This question has no choices to explain.'}, status=400)

    grade_level = ''
    subject = ''
    if attempt.quiz.subject:
        subject = attempt.quiz.subject.name
        if attempt.quiz.subject.grade_level:
            grade_level = attempt.quiz.subject.grade_level.name

    from core.ai.explanation_store import explanation_context, explanation_response, save_shared_explanation
    lookup_key, snapshot = explanation_context(
        question, choices, selected_choice, grade_level=grade_level, subject=subject,
    )
    saved_explanation = (
        AIExplanation.objects
        .select_related('selected_option')
        .filter(lookup_key=lookup_key)
        .first()
    )
    if saved_explanation:
        return JsonResponse(explanation_response(saved_explanation))

    try:
        result = ai_service.run(
            EXPLAIN_ANSWER_TASK,
            question=question.quiz,
            choices=choices,
            selected_choice=selected_choice,
            grade_level=grade_level,
            subject=subject,
        )
    except AIServiceError as exc:
        return JsonResponse({'error': str(exc)}, status=503)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception:
        logger.exception('AI explain failed for question %s attempt %s', question_uuid, attempt_uuid)
        return JsonResponse(
            {'error': 'Could not generate an explanation right now. Please try again.'},
            status=500,
        )

    result = save_shared_explanation(
        question=question,
        lookup_key=lookup_key,
        snapshot=snapshot,
        selected_answer=selected_choice,
        selected_option=selected_option,
        result=result,
    )
    return JsonResponse(result)


@require_POST
@rate_limit(
    key='ai_tts_burst',
    limit=15,
    window=60,
    by='ip',
    methods=['POST'],
    json_error='Too many read-aloud requests. Please wait a moment.',
)
@rate_limit(
    key='ai_tts_hour',
    limit=80,
    window=3600,
    by='ip',
    methods=['POST'],
    json_error='Read-aloud limit reached. Please try again later.',
)
@rate_limit(
    key='ai_tts_user_hour',
    limit=60,
    window=3600,
    by='user',
    methods=['POST'],
    json_error='Read-aloud limit reached for your account. Please try again later.',
)
def openai_tts_view(request):
    """Serve saved explanation audio or synthesize speech for a new explanation."""
    from core.ai.exceptions import AIConfigurationError, AIServiceError, AITaskError
    from core.ai.explanation_store import _audio_url
    from core.ai.tts import synthesize_speech
    from django.core.files.base import ContentFile
    from django.utils.html import strip_tags
    from .models import AIExplanation, Question

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    explanation = None
    question = None
    explanation_id = str(payload.get('explanation_uuid', '')).strip()
    question_id = str(payload.get('question_uuid', '')).strip()
    if explanation_id:
        try:
            explanation_uuid = UUID(explanation_id)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'error': 'Invalid explanation ID.'}, status=400)
        explanation = get_object_or_404(AIExplanation, uuid=explanation_uuid)
        if explanation.tts_audio and explanation.tts_audio.storage.exists(explanation.tts_audio.name):
            with explanation.tts_audio.open('rb') as saved_audio:
                response = HttpResponse(saved_audio.read(), content_type='audio/mpeg')
                response['X-Speech-Audio-Source'] = 'stored'
                response['X-Speech-Audio-Url'] = _audio_url(explanation.tts_audio)
                return response
        if explanation.tts_audio:
            explanation.tts_audio = ''
            explanation.save(update_fields=['tts_audio'])
        text = explanation.explanation.strip()
    elif question_id:
        try:
            question_uuid = UUID(question_id)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'error': 'Invalid question ID.'}, status=400)
        question = get_object_or_404(Question, uuid=question_uuid)
        text = strip_tags(question.quiz or '').strip()
        text_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if (
            question.tts_prompt_audio
            and question.tts_prompt_text_hash == text_hash
            and question.tts_prompt_audio.storage.exists(question.tts_prompt_audio.name)
        ):
            with question.tts_prompt_audio.open('rb') as saved_audio:
                response = HttpResponse(saved_audio.read(), content_type='audio/mpeg')
                response['X-Speech-Audio-Source'] = 'stored'
                response['X-Speech-Audio-Url'] = _audio_url(question.tts_prompt_audio)
                return response
    else:
        text = str(payload.get('text', '')).strip()
        if not text:
            return JsonResponse({'error': 'text is required.'}, status=400)
    if not text:
        return JsonResponse({'error': 'There is no question or explanation text to read aloud.'}, status=400)

    voice = payload.get('voice')
    if voice is not None:
        voice = str(voice).strip().lower() or None
    if explanation or question:
        voice = voice if voice in ('marin', 'sage') else random.choice(('marin', 'sage'))

    try:
        audio = synthesize_speech(text, voice=voice)
    except AIConfigurationError as exc:
        return JsonResponse({'error': str(exc)}, status=503)
    except AITaskError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except AIServiceError as exc:
        return JsonResponse({'error': str(exc)}, status=503)
    except Exception:
        logger.exception('OpenAI TTS failed')
        return JsonResponse(
            {'error': 'Could not generate speech right now. Please try again.'},
            status=500,
        )

    if explanation:
        explanation.tts_audio.save(
            f'{explanation.uuid}.mp3',
            ContentFile(audio),
            save=False,
        )
        explanation.tts_voice = voice
        explanation.save(update_fields=['tts_audio', 'tts_voice'])
    elif question:
        previous_audio_name = question.tts_prompt_audio.name if question.tts_prompt_audio else ''
        question.tts_prompt_audio.save(
            f'{question.uuid}_{text_hash[:12]}.mp3',
            ContentFile(audio),
            save=False,
        )
        question.tts_prompt_voice = voice
        question.tts_prompt_text_hash = text_hash
        question.save(update_fields=[
            'tts_prompt_audio', 'tts_prompt_voice', 'tts_prompt_text_hash',
        ])
        if previous_audio_name and previous_audio_name != question.tts_prompt_audio.name:
            question.tts_prompt_audio.storage.delete(previous_audio_name)

    response = HttpResponse(audio, content_type='audio/mpeg')
    response['X-Speech-Audio-Source'] = 'generated'
    if explanation and explanation.tts_audio:
        response['X-Speech-Audio-Url'] = _audio_url(explanation.tts_audio)
    elif question and question.tts_prompt_audio:
        response['X-Speech-Audio-Url'] = _audio_url(question.tts_prompt_audio)
    return response


@login_required(login_url='accounts:signin')
def exam_analytics_view(request, quiz_uuid):
    """Analytics dashboard for a single exam."""
    from core.analytics import build_exam_analytics, can_view_exam_analytics, get_quiz_attempts_queryset

    quiz = get_object_or_404(
        Quiz.objects.select_related(
            'subject', 'subject__grade_level', 'strand', 'sub_strand', 'created_by',
        ),
        uuid=quiz_uuid,
        is_active=True,
    )

    if not can_view_exam_analytics(request.user, quiz):
        messages.error(request, "You don't have permission to view analytics for this exam.")
        return redirect('core:exams_list')

    try:
        days = int(request.GET.get('days', '14'))
    except ValueError:
        days = 14
    days = max(7, min(days, 90))

    attempts_qs = get_quiz_attempts_queryset(request.user, quiz)
    analytics = build_exam_analytics(quiz, attempts_qs, days=days)

    return render(
        request,
        'core/exam_analytics.html',
        {
            'quiz': quiz,
            'analytics': analytics,
            'days': days,
            'can_manage': (
                request.user.is_admin_role
                or request.user.is_staff
                or (request.user.is_teacher and quiz.created_by_id == request.user.id)
            ),
        },
    )


def _is_quiz_builder_allowed(user):
    """Teachers, admins, and staff can access the quiz builder."""
    return user.is_admin_role or user.is_staff or user.is_teacher


def _parse_int_id(value):
    value = (value or '').strip()
    if not value:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _questions_queryset_for_scope(subject_id=None, strand_id=None, sub_strand_id=None):
    """
    Filter questions by curriculum scope (narrowest wins):
    subject only → all questions in subject;
    + strand → all questions under that strand;
    + sub-strand → questions in that sub-strand.
    """
    from subjects.models import Strand, SubStrand

    from core.question_eligibility import eligible_quiz_questions

    if not subject_id:
        return []

    base_qs = (
        Question.objects
        .filter(is_active=True)
        .select_related('sub_strand', 'sub_strand__strand', 'sub_strand__strand__subject')
        .order_by('sub_strand__strand__name', 'sub_strand__name', 'quiz')
    )

    if sub_strand_id:
        sub_strand = SubStrand.objects.filter(
            pk=sub_strand_id,
            strand__subject_id=subject_id,
        ).select_related('strand', 'strand__subject').first()
        if not sub_strand:
            return []
        if strand_id and sub_strand.strand_id != strand_id:
            return []
        return eligible_quiz_questions(base_qs.filter(sub_strand_id=sub_strand.pk))

    if strand_id:
        strand = Strand.objects.filter(pk=strand_id, subject_id=subject_id).first()
        if not strand:
            return []
        return eligible_quiz_questions(base_qs.filter(sub_strand__strand_id=strand.pk))

    return eligible_quiz_questions(base_qs.filter(sub_strand__strand__subject_id=subject_id))


def _quiz_scope_label(subject_id=None, strand_id=None, sub_strand_id=None):
    from subjects.models import Strand, Subject, SubStrand

    subject = Subject.objects.filter(pk=subject_id).select_related('grade_level').first()
    if not subject:
        return ''

    if sub_strand_id:
        sub_strand = SubStrand.objects.filter(
            pk=sub_strand_id,
            strand__subject_id=subject_id,
        ).select_related('strand').first()
        if sub_strand:
            return f'{subject.name} → {sub_strand.strand.name} → {sub_strand.name}'

    if strand_id:
        strand = Strand.objects.filter(pk=strand_id, subject_id=subject_id).first()
        if strand:
            return f'{subject.name} → {strand.name} (all sub-strands)'

    return f'{subject.name} (all strands)'


def _serialize_questions_for_picker(questions_qs):
    data = []
    for question in questions_qs:
        correct_labels = [
            opt.option
            for opt in question.options.filter(is_correct=True, is_active=True)
        ]
        data.append({
            'uuid': str(question.uuid),
            'text': question.quiz,
            'difficulty': question.difficulty,
            'quiz_type': question.quiz_type,
            'score': question.score,
            'correct_answers': correct_labels,
            'option_count': question.options.filter(is_active=True).count(),
            'has_image': bool(question.prompt_image),
            'has_audio': bool(question.prompt_audio),
            'sub_strand_name': question.sub_strand.name if question.sub_strand_id else '',
        })
    return data


def _quiz_scope_from_request(request, quiz=None):
    if request.method == 'POST':
        subject_id = _parse_int_id(request.POST.get('subject'))
        strand_id = _parse_int_id(request.POST.get('strand'))
        sub_strand_id = _parse_int_id(request.POST.get('sub_strand'))
    else:
        subject_id = _parse_int_id(request.GET.get('subject'))
        strand_id = _parse_int_id(request.GET.get('strand'))
        sub_strand_id = _parse_int_id(request.GET.get('sub_strand'))
        if quiz and not subject_id:
            subject_id = quiz.subject_id
            strand_id = quiz.strand_id
            sub_strand_id = quiz.sub_strand_id
    return subject_id, strand_id, sub_strand_id


@login_required(login_url='accounts:signin')
def quiz_builder_list_view(request):
    """List quizzes for teachers/admin to manage."""
    if not _is_quiz_builder_allowed(request.user):
        messages.error(request, "You don't have permission to access the Quiz Builder.")
        return redirect('core:exams_list')

    quizzes = (
        Quiz.objects
        .select_related('subject', 'subject__grade_level', 'strand', 'sub_strand', 'created_by')
        .prefetch_related('questions')
        .annotate(attempt_count=Count('attempts'), question_count=Count('questions'))
    )

    if request.user.is_teacher and not (request.user.is_admin_role or request.user.is_staff):
        quizzes = quizzes.filter(created_by=request.user)

    search = request.GET.get('q', '').strip()
    if search:
        quizzes = quizzes.filter(title__icontains=search)

    status_filter = request.GET.get('status', '').strip()
    if status_filter == 'active':
        quizzes = quizzes.filter(is_active=True)
    elif status_filter == 'inactive':
        quizzes = quizzes.filter(is_active=False)

    quizzes = list(quizzes.order_by('-created_at'))

    return render(request, 'core/quiz_builder_list.html', {
        'quizzes': quizzes,
        'search': search,
        'status_filter': status_filter,
    })


@login_required(login_url='accounts:signin')
def quiz_create_view(request):
    """Create a new quiz and add questions to it."""
    from core.forms import QuizForm
    from subjects.models import Subject, Strand, SubStrand

    if not _is_quiz_builder_allowed(request.user):
        messages.error(request, "You don't have permission to create quizzes.")
        return redirect('core:exams_list')

    if request.method == 'POST':
        form = QuizForm(request.POST)
        if form.is_valid():
            quiz = form.save(commit=False)
            quiz.created_by = request.user
            quiz.save()
            selected_ids = set(request.POST.getlist('questions'))
            eligible_questions = _questions_queryset_for_scope(
                quiz.subject_id, quiz.strand_id, quiz.sub_strand_id,
            )
            quiz.questions.set(
                question for question in eligible_questions
                if str(question.uuid) in selected_ids
            )
            messages.success(request, f'Quiz "{quiz.title}" created. You can now add more questions.')
            return redirect('core:quiz_edit', quiz_uuid=quiz.uuid)
    else:
        form = QuizForm()

    subjects = list(Subject.objects.filter(is_active=True).select_related('grade_level').order_by('grade_level__name', 'name'))
    strands = list(Strand.objects.all().select_related('subject').order_by('subject__name', 'name'))
    sub_strands = list(SubStrand.objects.all().select_related('strand__subject').order_by('name'))

    subject_id, strand_id, sub_strand_id = _quiz_scope_from_request(request)
    available_questions = list(_questions_queryset_for_scope(subject_id, strand_id, sub_strand_id))
    scope_label = _quiz_scope_label(subject_id, strand_id, sub_strand_id)

    available_ids = {str(question.uuid) for question in available_questions}
    selected_question_ids = (
        set(request.POST.getlist('questions')) & available_ids
        if request.method == 'POST' else set()
    )

    return render(request, 'core/quiz_builder_form.html', {
        'form': form,
        'action': 'Create',
        'quiz': None,
        'subjects': subjects,
        'strands': strands,
        'sub_strands': sub_strands,
        'available_questions': available_questions,
        'scope_label': scope_label,
        'selected_question_ids': selected_question_ids,
        'quiz_edit_mode': False,
    })


@login_required(login_url='accounts:signin')
def quiz_edit_view(request, quiz_uuid):
    """Edit an existing quiz's details and question set."""
    from core.forms import QuizEditForm

    if not _is_quiz_builder_allowed(request.user):
        messages.error(request, "You don't have permission to edit quizzes.")
        return redirect('core:exams_list')

    quiz = get_object_or_404(
        Quiz.objects.select_related(
            'subject', 'subject__grade_level', 'strand', 'sub_strand', 'created_by',
        ),
        uuid=quiz_uuid,
    )

    if request.user.is_teacher and not (request.user.is_admin_role or request.user.is_staff):
        if quiz.created_by_id != request.user.id:
            messages.error(request, "You can only edit quizzes you created.")
            return redirect('core:quiz_builder_list')

    if request.method == 'POST':
        form = QuizEditForm(request.POST, instance=quiz)
        if form.is_valid():
            form.save()
            selected_ids = set(request.POST.getlist('questions'))
            eligible_questions = _questions_queryset_for_scope(
                quiz.subject_id, quiz.strand_id, quiz.sub_strand_id,
            )
            quiz.questions.set(
                question for question in eligible_questions
                if str(question.uuid) in selected_ids
            )
            messages.success(request, f'Quiz "{quiz.title}" updated successfully.')
            return redirect('core:quiz_edit', quiz_uuid=quiz.uuid)
    else:
        form = QuizEditForm(instance=quiz)

    subject_id = quiz.subject_id
    strand_id = quiz.strand_id
    sub_strand_id = quiz.sub_strand_id
    available_questions = list(_questions_queryset_for_scope(subject_id, strand_id, sub_strand_id))
    scope_label = _quiz_scope_label(subject_id, strand_id, sub_strand_id)

    if request.method == 'POST':
        selected_question_ids = set(request.POST.getlist('questions'))
    else:
        selected_question_ids = set(str(q.uuid) for q in quiz.questions.all())
    selected_question_ids &= {str(question.uuid) for question in available_questions}

    return render(request, 'core/quiz_builder_form.html', {
        'form': form,
        'action': 'Update',
        'quiz': quiz,
        'subjects': [],
        'strands': [],
        'sub_strands': [],
        'available_questions': available_questions,
        'scope_label': scope_label,
        'selected_question_ids': selected_question_ids,
        'quiz_edit_mode': True,
    })


@login_required(login_url='accounts:signin')
@require_POST
def quiz_delete_view(request, quiz_uuid):
    """Delete a quiz (admin/creator only)."""
    if not _is_quiz_builder_allowed(request.user):
        messages.error(request, "You don't have permission to delete quizzes.")
        return redirect('core:exams_list')

    quiz = get_object_or_404(Quiz, uuid=quiz_uuid)

    if request.user.is_teacher and not (request.user.is_admin_role or request.user.is_staff):
        if quiz.created_by_id != request.user.id:
            messages.error(request, "You can only delete quizzes you created.")
            return redirect('core:quiz_builder_list')

    title = quiz.title
    quiz.delete()
    messages.success(request, f'Quiz "{title}" deleted.')
    return redirect('core:quiz_builder_list')


@login_required(login_url='accounts:signin')
def bulk_question_import_view(request):
    """UI for pasting JSON and bulk-creating questions."""
    if not request.user.is_superuser:
        raise PermissionDenied

    example_payload = {
        'questions': [
            {
                'quiz': 'What is the value of $2 + 3$?',
                'sub_strand_slug': 'addition-g4',
                'difficulty': 'Easy',
                'quiz_type': 'Multiple Choice',
                'score': 1,
                'choices': [
                    {'option': '4', 'is_correct': False},
                    {'option': '5', 'is_correct': True},
                    {'option': '6', 'is_correct': False},
                ],
            },
        ],
    }

    from core.question_import import QUESTION_IMPORT_UI_GUIDE

    return render(request, 'core/bulk_question_import.html', {
        'example_payload': example_payload,
        'example_json': json.dumps(example_payload, indent=2),
        'api_url': reverse('core:bulk_create_questions_api'),
        'question_import_format_guide': QUESTION_IMPORT_UI_GUIDE,
    })


@login_required(login_url='accounts:signin')
@require_POST
def bulk_create_questions_api_view(request):
    """Bulk-create questions (+ choices) from JSON. New questions are active unless is_active is false."""
    if not request.user.is_superuser:
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    if payload.get('preview'):
        from core.question_import import preview_questions_import

        try:
            result = preview_questions_import(payload)
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return JsonResponse(result)

    from core.question_import import bulk_create_questions

    try:
        result = bulk_create_questions(payload, created_by=request.user)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    status = 201 if result['failed'] == 0 else 200
    return JsonResponse(result, status=status)


@login_required(login_url='accounts:signin')
@require_POST
@rate_limit(
    key='ai_reformat_burst',
    limit=8,
    window=60,
    by='user',
    methods=['POST'],
    json_error='Too many reformat requests. Please wait a minute.',
)
@rate_limit(
    key='ai_reformat_hour',
    limit=40,
    window=3600,
    by='user',
    methods=['POST'],
    json_error='Reformat limit reached for this hour. Try again later.',
)
def question_reformat_math_api_view(request, question_uuid):
    """Preview or apply AI LaTeX reformatting for a question stem and choices."""
    from core.question_reformat import apply_question_math_reformat, question_option_payload
    from subjects.views import _user_can_reformat_question

    if not request.user.is_superuser:
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    question = get_object_or_404(
        Question.objects.select_related(
            'sub_strand',
            'sub_strand__strand',
            'sub_strand__strand__subject',
            'sub_strand__strand__subject__grade_level',
        ).prefetch_related('options'),
        uuid=question_uuid,
    )
    if not _user_can_reformat_question(request.user, question):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    action = (payload.get('action') or 'preview').strip().lower()
    subject = question.sub_strand.strand.subject
    grade_name = ''
    if subject.grade_level_id:
        grade_name = subject.grade_level.name

    if action == 'apply':
        quiz = (payload.get('quiz') or '').strip()
        options = payload.get('options')
        if not quiz or not isinstance(options, list):
            return JsonResponse({'error': 'quiz and options are required to apply.'}, status=400)
        from core.question_reformat_ai import sanitize_manual_apply

        cleaned = sanitize_manual_apply(quiz=quiz, options=options)
        try:
            apply_question_math_reformat(
                question,
                quiz=cleaned['quiz'],
                options=cleaned['options'],
            )
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return JsonResponse({'ok': True, 'question_uuid': str(question.uuid)})

    option_payload = question_option_payload(question)
    from core.question_reformat_ai import build_original_payload, reformat_question_math_with_fallback

    result = reformat_question_math_with_fallback(
        quiz=question.quiz,
        quiz_type=question.quiz_type,
        options=option_payload,
        grade_level=grade_name,
        subject=subject.name,
    )
    return JsonResponse(_reformat_math_response(question, result, option_payload, result_meta=result))


def _reformat_math_response(question, result, option_payload, result_meta=None):
    meta = result_meta or result
    body = {
        'ok': True,
        'question_uuid': str(question.uuid),
        'original': {
            'quiz': question.quiz,
            'options': [
                {'uuid': str(row['uuid']), 'option': row['option']}
                for row in option_payload
            ],
        },
        'reformatted': {
            'quiz': result['quiz'],
            'options': result['options'],
        },
        'used_fallback': bool(meta.get('used_fallback')),
    }
    return body


@login_required(login_url='accounts:signin')
@require_POST
@rate_limit(
    key='ai_reformat_burst',
    limit=8,
    window=60,
    by='user',
    methods=['POST'],
    json_error='Too many reformat requests. Please wait a minute.',
)
@rate_limit(
    key='ai_reformat_hour',
    limit=40,
    window=3600,
    by='user',
    methods=['POST'],
    json_error='Reformat limit reached for this hour. Try again later.',
)
def question_reformat_math_draft_api_view(request):
    """AI LaTeX reformat for unsaved questions in the import review UI."""
    from core.question_math_normalize import normalize_question_item_math
    from core.question_reformat_ai import reformat_question_math_with_fallback

    if not request.user.is_superuser:
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    question = normalize_question_item_math(payload.get('question') or {})
    quiz = (question.get('quiz') or '').strip()
    if not quiz:
        return JsonResponse({'error': 'question.quiz is required.'}, status=400)

    option_payload = []
    for idx, row in enumerate(question.get('choices') or []):
        if not isinstance(row, dict):
            continue
        option_payload.append({
            'uuid': str(row.get('uuid') or f'draft-{idx}'),
            'option': (row.get('option') or '').strip(),
            'is_correct': bool(row.get('is_correct')),
        })

    grade_level = (payload.get('grade_level') or '').strip()
    subject = (payload.get('subject') or '').strip()

    result = reformat_question_math_with_fallback(
        quiz=quiz,
        quiz_type=(question.get('quiz_type') or 'Multiple Choice').strip(),
        options=option_payload,
        grade_level=grade_level,
        subject=subject,
    )

    return JsonResponse({
        'ok': True,
        'original': {
            'quiz': quiz,
            'options': [{'uuid': r['uuid'], 'option': r['option']} for r in option_payload],
        },
        'reformatted': {
            'quiz': result['quiz'],
            'options': [
                {
                    'uuid': row['uuid'],
                    'option': row['option'],
                }
                for row in result['options']
            ],
        },
        'used_fallback': result.get('used_fallback', False),
    })


@login_required(login_url='accounts:signin')
def question_bank_list_view(request):
    """Browse and manage questions with curriculum filters."""
    from core.models import Question
    from core.question_bank import (
        apply_question_bank_filters,
        base_questions_queryset,
        paginate_question_bank,
        resolve_bank_filters,
        serialize_question_bank_row,
    )
    from subjects.views import _user_can_toggle_question

    if not request.user.is_superuser:
        raise PermissionDenied

    if request.method == 'POST' and request.POST.get('action') == 'toggle_question_active':
        question = get_object_or_404(Question, uuid=request.POST.get('question_uuid'))
        if not _user_can_toggle_question(request.user, question):
            messages.error(request, "You don't have permission to change this question's status.")
        else:
            question.is_active = not question.is_active
            question.save(update_fields=['is_active', 'updated_at'])
            verb = 'activated' if question.is_active else 'deactivated'
            messages.success(request, f'Question {verb}.')
        redirect_url = request.POST.get('return_to') or reverse('core:question_bank_list')
        return redirect(redirect_url)

    grade_slug = request.GET.get('grade', '').strip()
    subject_slug = request.GET.get('subject', '').strip()
    strand_slug = request.GET.get('strand', '').strip()
    sub_strand_slug = request.GET.get('sub_strand', '').strip()
    difficulty = request.GET.get('difficulty', '').strip()
    quiz_type = request.GET.get('quiz_type', '').strip()
    status = request.GET.get('status', '').strip()
    search = request.GET.get('q', '').strip()

    filter_ctx = resolve_bank_filters(
        request.user,
        grade_slug=grade_slug,
        subject_slug=subject_slug,
        strand_slug=strand_slug,
        sub_strand_slug=sub_strand_slug,
    )

    qs = base_questions_queryset(request.user)
    if grade_slug and not filter_ctx['grade']:
        qs = qs.none()
    elif subject_slug and not filter_ctx['subject']:
        qs = qs.none()
    elif strand_slug and not filter_ctx['strand']:
        qs = qs.none()
    elif sub_strand_slug and not filter_ctx['sub_strand']:
        qs = qs.none()
    qs = apply_question_bank_filters(
        qs,
        grade=filter_ctx['grade'],
        subject=filter_ctx['subject'],
        strand=filter_ctx['strand'],
        sub_strand=filter_ctx['sub_strand'],
        difficulty=difficulty,
        quiz_type=quiz_type,
        status=status,
        search=search,
    )

    page = paginate_question_bank(qs, request.GET.get('page'))
    question_rows = [serialize_question_bank_row(q, request.user) for q in page.object_list]

    create_question_url = ''
    if filter_ctx['subject']:
        create_question_url = reverse(
            'subjects:create_question',
            kwargs={'subject_id': filter_ctx['subject'].pk},
        )
        if filter_ctx['sub_strand']:
            create_question_url += f'?sub_strand={filter_ctx["sub_strand"].pk}'

    return render(request, 'core/question_bank_list.html', {
        'question_rows': question_rows,
        'page': page,
        'grade_slug': grade_slug,
        'subject_slug': subject_slug,
        'strand_slug': strand_slug,
        'sub_strand_slug': sub_strand_slug,
        'difficulty': difficulty,
        'quiz_type': quiz_type,
        'status': status,
        'search': search,
        'difficulty_choices': Question.DIFFICULTY_CHOICES,
        'quiz_type_choices': Question.QUIZ_TYPE_CHOICES,
        'create_question_url': create_question_url,
        **filter_ctx,
    })


@login_required(login_url='accounts:signin')
def question_media_view(request, question_uuid):
    """Upload prompt, explanation, and option audio for a question."""
    from core.forms import OptionMediaForm, QuestionMediaForm
    from subjects.views import _user_can_reformat_question

    if not request.user.is_superuser:
        raise PermissionDenied

    question = get_object_or_404(
        Question.objects.select_related(
            'sub_strand',
            'sub_strand__strand',
            'sub_strand__strand__subject',
            'sub_strand__strand__subject__grade_level',
        ).prefetch_related('options'),
        uuid=question_uuid,
    )
    if not _user_can_reformat_question(request.user, question):
        messages.error(request, "You don't have permission to edit this question.")
        return redirect('core:question_bank_list')

    options = list(question.options.filter(is_active=True).order_by('created_at'))
    return_to = request.GET.get('next') or request.POST.get('return_to') or reverse('core:question_bank_list')

    if request.method == 'POST':
        question_form = QuestionMediaForm(
            request.POST,
            request.FILES,
            instance=question,
        )
        option_forms = [
            OptionMediaForm(
                request.POST,
                request.FILES,
                instance=opt,
                prefix=f'opt_{opt.pk}',
            )
            for opt in options
        ]
        forms_ok = question_form.is_valid() and all(f.is_valid() for f in option_forms)
        if forms_ok:
            question_form.save()
            for opt_form in option_forms:
                opt_form.save()
            messages.success(request, 'Audio files saved.')
            return redirect(return_to)
        messages.error(request, 'Could not save audio. Check file types (MP3, WAV, OGG, AAC).')
    else:
        question_form = QuestionMediaForm(instance=question)
        option_forms = [
            OptionMediaForm(instance=opt, prefix=f'opt_{opt.pk}')
            for opt in options
        ]

    subject = question.sub_strand.strand.subject
    option_pairs = list(zip(options, option_forms))

    return render(
        request,
        'core/question_media.html',
        {
            'question': question,
            'subject': subject,
            'question_form': question_form,
            'option_pairs': option_pairs,
            'return_to': return_to,
        },
    )


@login_required(login_url='accounts:signin')
def quiz_questions_api_view(request):
    """AJAX: Return questions filtered by subject and optional strand/sub-strand."""
    if not _is_quiz_builder_allowed(request.user):
        return JsonResponse({'error': 'Permission denied.'}, status=403)

    subject_id = _parse_int_id(request.GET.get('subject_id'))
    strand_id = _parse_int_id(request.GET.get('strand_id'))
    sub_strand_id = _parse_int_id(request.GET.get('sub_strand_id'))

    if not subject_id:
        return JsonResponse({'questions': [], 'scope_label': ''})

    questions_qs = _questions_queryset_for_scope(subject_id, strand_id, sub_strand_id)
    return JsonResponse({
        'questions': _serialize_questions_for_picker(questions_qs),
        'scope_label': _quiz_scope_label(subject_id, strand_id, sub_strand_id),
    })


def _exam_question_count(quiz):
    from core.question_eligibility import eligible_quiz_questions

    question_count = len(eligible_quiz_questions(quiz.questions.all()))
    if quiz.test_size:
        return min(quiz.test_size, question_count)
    return question_count


def _should_auto_create_custom_exam(
    *,
    wizard_phase,
    exam_entries,
    active_subject,
    selected_student,
    learner_grade_missing,
    require_learner_selection,
    show_subject_browser,
    show_scope_browser,
    show_strand_browser,
    show_sub_strand_browser,
):
    if wizard_phase != 'tests':
        return False
    if exam_entries:
        return False
    if not active_subject:
        return False
    if require_learner_selection or learner_grade_missing:
        return False
    if not selected_student:
        return False
    if any([
        show_subject_browser,
        show_scope_browser,
        show_strand_browser,
        show_sub_strand_browser,
    ]):
        return False
    return True


def _maybe_auto_create_custom_exam(
    request,
    *,
    wizard_phase,
    exam_entries,
    active_subject,
    active_strand,
    active_sub_strand,
    scope,
    difficulty,
    selected_student,
    learner_grade_missing,
    require_learner_selection,
    show_subject_browser,
    show_scope_browser,
    show_strand_browser,
    show_sub_strand_browser,
):
    if not _should_auto_create_custom_exam(
        wizard_phase=wizard_phase,
        exam_entries=exam_entries,
        active_subject=active_subject,
        selected_student=selected_student,
        learner_grade_missing=learner_grade_missing,
        require_learner_selection=require_learner_selection,
        show_subject_browser=show_subject_browser,
        show_scope_browser=show_scope_browser,
        show_strand_browser=show_strand_browser,
        show_sub_strand_browser=show_sub_strand_browser,
    ):
        return None

    from core.custom_quiz import find_or_create_custom_quiz, resolve_custom_quiz_scope

    strand, sub_strand = resolve_custom_quiz_scope(
        scope=scope,
        active_strand=active_strand,
        active_sub_strand=active_sub_strand,
    )
    quiz = find_or_create_custom_quiz(
        user=request.user,
        subject=active_subject,
        strand=strand,
        sub_strand=sub_strand,
        difficulty=difficulty,
    )
    if not quiz:
        messages.warning(
            request,
            f'No questions are available yet for {active_subject.name}. '
            'Try another subject or topic.',
        )
        return None

    messages.info(
        request,
        f'Created a custom test for {selected_student.first_name}: {quiz.title}.',
    )
    return redirect(
        'core:test_info',
        quiz_uuid=quiz.uuid,
        student_uuid=selected_student.uuid,
    )


def _exams_list_return_query(request, student=None):
    params = {}
    grade = request.GET.get('grade', '').strip()
    subject = request.GET.get('subject', '').strip()
    strand = request.GET.get('strand', '').strip()
    sub_strand = request.GET.get('sub_strand', '').strip()
    difficulty = request.GET.get('difficulty', '').strip()
    search = request.GET.get('q', '').strip()
    if grade:
        params['grade'] = grade
    if subject:
        params['subject'] = subject
    if strand:
        params['strand'] = strand
    if sub_strand:
        params['sub_strand'] = sub_strand
    if difficulty:
        params['difficulty'] = difficulty
    if search:
        params['q'] = search
    if student is not None:
        params['student'] = str(student.uuid)
    return urlencode(params)


def _build_exam_card_stat(attempt, quiz, student, question_count, return_query):
    return_path = reverse('core:exams_list')
    if return_query:
        return_path = f'{return_path}?{return_query}'
    test_info_url = (
        f"{reverse('core:test_info', kwargs={'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid})}"
        f"?next={quote(return_path, safe='')}"
    )

    if not attempt:
        return {
            'score_display': '—',
            'status_label': 'Not started',
            'status_key': 'not_started',
            'progress': 0,
            'action_label': f'Start for {student.first_name}',
            'action_url': test_info_url,
            'action_variant': 'primary',
        }

    answered_count = attempt.response_count
    if attempt.is_complete:
        if attempt.marks_possible:
            score_display = f'{attempt.marks_earned}/{attempt.marks_possible} ({attempt.score}%)'
        else:
            score_display = f'{attempt.score}%'
        return {
            'score_display': score_display,
            'status_label': 'Completed',
            'status_key': 'completed',
            'progress': 100,
            'action_label': 'View result',
            'action_url': reverse(
                'core:attempt_detail',
                kwargs={'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid},
            ),
            'action_variant': 'primary',
        }

    progress = 0
    if question_count and answered_count:
        progress = min(99, round((answered_count / question_count) * 100))
    return {
        'score_display': '—',
        'status_label': 'In progress',
        'status_key': 'ongoing',
        'progress': progress,
        'action_label': 'Continue exam',
        'action_url': reverse(
            'core:test_take',
            kwargs={'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid},
        ),
        'action_variant': 'primary',
    }


def _build_exam_card_stats_map(quizzes, linked_students, request):
    """Per-quiz, per-learner stats for exam cards (guardian exams list)."""
    from core.models import UserAttempts

    if not linked_students:
        return {}

    quiz_ids = [quiz.uuid for quiz in quizzes]
    student_ids = [student.uuid for student in linked_students]
    # Order so in-progress (is_complete=False) rows sort before completed ones;
    # then most-recent first. The first row we encounter per (quiz, student) pair wins.
    attempts = (
        UserAttempts.objects
        .filter(quiz_id__in=quiz_ids, student_id__in=student_ids, is_active=True)
        .annotate(response_count=Count('responses'))
        .order_by('is_complete', '-created_at')
    )
    attempt_map = {}
    for att in attempts:
        key = (att.quiz_id, att.student_id)
        if key not in attempt_map:
            attempt_map[key] = att

    stats_map = {}
    for quiz in quizzes:
        question_count = _exam_question_count(quiz)
        quiz_key = str(quiz.uuid)
        stats_map[quiz_key] = {}
        for student in linked_students:
            return_query = _exams_list_return_query(request, student=student)
            attempt = attempt_map.get((quiz.uuid, student.uuid))
            stats_map[quiz_key][str(student.uuid)] = _build_exam_card_stat(
                attempt,
                quiz,
                student,
                question_count,
                return_query,
            )
    return stats_map


def _group_exam_entries_by_grade(exam_entries):
    """Group exam card entries under grade level headings (preserves sort order)."""
    groups = []
    index_by_grade = {}
    for entry in exam_entries:
        quiz = entry['quiz']
        grade_level = quiz.subject.grade_level if quiz.subject_id else None
        grade_key = grade_level.pk if grade_level else 0
        if grade_key not in index_by_grade:
            index_by_grade[grade_key] = len(groups)
            groups.append({
                'grade_level': grade_level,
                'grade_name': grade_level.name if grade_level else 'Other',
                'entries': [],
            })
        groups[index_by_grade[grade_key]]['entries'].append(entry)
    return groups


def _enrich_browse_subject_item(item, student, base_quizzes):
    """Add performance and availability stats for subject course cards."""
    from core.models import UserAttempts

    subject = item['subject']
    subject_quizzes = list(base_quizzes.filter(subject=subject))
    quiz_ids = [quiz.uuid for quiz in subject_quizzes]

    question_count = 0
    duration_minutes = 0
    for quiz in subject_quizzes:
        qc = _exam_question_count(quiz)
        question_count += qc
        if quiz.time_limit_minutes:
            duration_minutes = max(duration_minutes, quiz.time_limit_minutes)

    if not duration_minutes and question_count:
        duration_minutes = min(60, max(15, round(question_count * 0.6)))

    item['question_count'] = question_count
    item['duration_minutes'] = duration_minutes
    item['avg_score'] = 0
    item['completed_count'] = 0
    item['status_label'] = 'Not started'
    item['status_key'] = 'not_started'

    if not student or not quiz_ids:
        return item

    attempts = UserAttempts.objects.filter(
        student=student,
        quiz_id__in=quiz_ids,
        is_active=True,
    )
    completed_qs = attempts.filter(is_complete=True)
    item['completed_count'] = completed_qs.count()
    avg = completed_qs.aggregate(v=Avg('score'))['v']
    item['avg_score'] = round(avg) if avg is not None else 0

    if attempts.filter(is_complete=False).exists():
        item['status_label'] = 'In progress'
        item['status_key'] = 'ongoing'
    elif item['completed_count']:
        item['status_label'] = 'Completed'
        item['status_key'] = 'completed'

    return item


def _exams_wizard_phase(
    show_subject_browser,
    show_scope_browser,
    show_strand_browser,
    show_sub_strand_browser,
    require_learner_selection,
):
    if require_learner_selection:
        return None
    if show_subject_browser:
        return 'subject'
    if show_scope_browser:
        return 'scope'
    if show_strand_browser:
        return 'strand'
    if show_sub_strand_browser:
        return 'sub_strand'
    return 'tests'


def _build_exams_wizard_trail(
    *,
    phase,
    prefix,
    exams_nav_grade,
    browse_all_grades,
    active_grade,
    active_subject,
    active_scope,
    active_strand,
    active_sub_strand,
    filterable_grade_levels,
    staff_exams_browse,
):
    """Build vertical wizard steps with progress for the exams browse flow."""
    scope_labels = {
        'general': 'Whole subject',
        'strand': 'Strand focus',
        'sub_strand': 'Sub-strand focus',
    }
    phase_labels = {
        'subject': ('Choose subject', 'Pick a subject to explore tests and practice areas.'),
        'scope': ('Test focus', 'Choose whether to test the whole subject or a specific topic.'),
        'strand': ('Choose strand', 'Select the CBE strand to practise.'),
        'sub_strand': ('Choose sub-strand', 'Narrow down to a specific sub-strand.'),
        'tests': ('Choose test', 'Pick an exam to start or continue.'),
    }

    grade_qs = filterable_grade_levels
    show_grade_step = staff_exams_browse or grade_qs.count() > 1 or browse_all_grades

    if browse_all_grades:
        grade_value = 'All grades'
        grade_edit_url = reverse('core:exams_list') + '?' + prefix + 'grade=all'
    elif active_grade:
        grade_value = active_grade.name
        grade_edit_url = reverse('core:exams_list') + '?' + prefix + f'grade={active_grade.slug}'
    else:
        grade_value = None
        grade_edit_url = reverse('core:exams_list') + ('?' + prefix.rstrip('&') if prefix else '')

    subject_edit_url = grade_edit_url
    if active_subject:
        subject_edit_url = (
            reverse('core:exams_list') + '?' + prefix + f'subject={active_subject.slug}'
            + (f'&{exams_nav_grade}' if exams_nav_grade else '')
        )

    focus_edit_url = None
    focus_value = None
    if active_subject:
        focus_edit_url = (
            reverse('core:exams_list') + '?' + prefix
            + f'subject={active_subject.slug}'
            + (f'&{exams_nav_grade}' if exams_nav_grade else '')
        )
        if active_scope:
            focus_value = scope_labels.get(active_scope, active_scope.replace('_', ' ').title())

    topic_edit_url = None
    topic_value = None
    show_topic_step = active_scope in ('strand', 'sub_strand') or phase in ('strand', 'sub_strand')
    if show_topic_step and active_subject:
        if active_scope == 'sub_strand':
            topic_edit_url = (
                reverse('core:exams_list') + '?' + prefix
                + f'subject={active_subject.slug}&scope=sub_strand'
                + (f'&{exams_nav_grade}' if exams_nav_grade else '')
            )
        elif active_scope == 'strand' or active_strand:
            topic_edit_url = (
                reverse('core:exams_list') + '?' + prefix
                + f'subject={active_subject.slug}&scope=strand'
                + (f'&{exams_nav_grade}' if exams_nav_grade else '')
            )
        if active_sub_strand:
            topic_value = active_sub_strand.name
        elif active_strand:
            topic_value = active_strand.name

    step_defs = []
    rank = 0
    if show_grade_step:
        step_defs.append({
            'key': 'grade',
            'label': 'Grade level',
            'icon': '🏫',
            'value': grade_value,
            'edit_url': grade_edit_url if grade_value else None,
            'rank': rank,
        })
        rank += 1
    step_defs.append({
        'key': 'subject',
        'label': 'Subject',
        'icon': '📚',
        'value': active_subject.name if active_subject else None,
        'edit_url': subject_edit_url if active_subject else None,
        'rank': rank,
    })
    rank += 1
    if active_subject or phase in ('scope', 'strand', 'sub_strand', 'tests'):
        step_defs.append({
            'key': 'focus',
            'label': 'Test focus',
            'icon': '🎯',
            'value': focus_value,
            'edit_url': focus_edit_url if focus_value else None,
            'rank': rank,
        })
        rank += 1
    if show_topic_step:
        step_defs.append({
            'key': 'topic',
            'label': 'Topic',
            'icon': '🧵',
            'value': topic_value,
            'edit_url': topic_edit_url if topic_value else None,
            'rank': rank,
        })
        rank += 1
    step_defs.append({
        'key': 'tests',
        'label': 'Tests',
        'icon': '✅',
        'value': None,
        'edit_url': None,
        'rank': rank,
    })

    phase_to_step_key = {
        'subject': 'subject',
        'scope': 'focus',
        'strand': 'topic',
        'sub_strand': 'topic',
        'tests': 'tests',
    }
    current_step_key = phase_to_step_key.get(phase, 'subject')
    current_rank = next(
        (item['rank'] for item in step_defs if item['key'] == current_step_key),
        0,
    )

    def _is_complete(defn):
        key = defn['key']
        if key == 'grade':
            return bool(grade_value)
        if key == 'subject':
            return bool(active_subject)
        if key == 'focus':
            return bool(focus_value)
        if key == 'topic':
            return bool(topic_value)
        return False

    steps = []
    for index, definition in enumerate(step_defs, start=1):
        if definition['key'] == current_step_key:
            state = 'current'
        elif definition['rank'] < current_rank and _is_complete(definition):
            state = 'complete'
        elif definition['rank'] < current_rank and definition['key'] == 'grade' and grade_value:
            state = 'complete'
        elif definition['rank'] > current_rank:
            continue
        else:
            continue

        steps.append({
            'number': index,
            'key': definition['key'],
            'label': definition['label'],
            'icon': definition['icon'],
            'value': definition['value'],
            'edit_url': definition['edit_url'],
            'state': state,
        })

    total = len(step_defs)
    completed = sum(1 for step in steps if step['state'] == 'complete')
    current = sum(1 for step in steps if step['state'] == 'current')
    progress_pct = round(((completed + 0.35 * current) / total) * 100) if total else 0
    progress_pct = max(8, min(progress_pct, 100))

    current_label, current_hint = phase_labels.get(phase, ('Continue', ''))
    current_step_number = next(
        (step['number'] for step in steps if step['state'] == 'current'),
        len(steps) or 1,
    )

    return {
        'steps': steps,
        'progress_pct': progress_pct,
        'current_phase': phase,
        'current_label': current_label,
        'current_hint': current_hint,
        'current_step_number': current_step_number,
        'total_steps': total,
    }


def _group_browse_subjects_by_grade(browse_subjects):
    """Group subject browser cards under grade level headings."""
    groups = []
    index_by_grade = {}
    for item in browse_subjects:
        grade_level = item['subject'].grade_level
        grade_key = grade_level.pk
        if grade_key not in index_by_grade:
            index_by_grade[grade_key] = len(groups)
            groups.append({
                'grade_level': grade_level,
                'subjects': [],
            })
        groups[index_by_grade[grade_key]]['subjects'].append(item)
    return groups


@login_required(login_url='accounts:signin')
def exam_filter_options_api_view(request):
    """AJAX: cascading subject / strand / sub-strand options for the exams filter bar."""
    from accounts.models import Student
    from subjects.models import Strand, Subject
    from subjects.grade_utils import eligible_grade_levels_for_student
    from core.exam_filters import (
        active_quizzes_queryset,
        resolve_grade_from_slug,
        serialize_wizard_options,
    )

    student_uuid = request.GET.get('student', '').strip()
    grade_slug = request.GET.get('grade', '').strip()
    subject_slug = request.GET.get('subject', '').strip()
    strand_slug = request.GET.get('strand', '').strip()

    filterable_grade_levels = GradeLevel.objects.none()
    selected_student = None
    if student_uuid:
        candidate = Student.objects.filter(uuid=student_uuid).select_related('grade_level').first()
        if candidate and _can_access_learner(request.user, candidate):
            selected_student = candidate
            if candidate.grade_level_id:
                filterable_grade_levels = eligible_grade_levels_for_student(candidate)

    quizzes = active_quizzes_queryset()
    active_grade = None

    if selected_student and selected_student.grade_level_id:
        eligible_ids = list(filterable_grade_levels.values_list('pk', flat=True))
        if eligible_ids:
            quizzes = quizzes.filter(subject__grade_level_id__in=eligible_ids)
        else:
            quizzes = quizzes.none()
        if grade_slug:
            active_grade = resolve_grade_from_slug(grade_slug, filterable_grade_levels)
            if active_grade:
                quizzes = quizzes.filter(subject__grade_level=active_grade)
    elif grade_slug:
        active_grade = resolve_grade_from_slug(grade_slug, filterable_grade_levels)
        if active_grade:
            quizzes = quizzes.filter(subject__grade_level=active_grade)

    subject = None
    if subject_slug:
        subject = Subject.objects.filter(slug=subject_slug, is_active=True).first()
        if subject and quizzes.filter(subject=subject).exists():
            quizzes = quizzes.filter(subject=subject)
        else:
            subject = None

    strand = None
    if strand_slug and subject:
        strand = Strand.objects.filter(slug=strand_slug, subject=subject, is_active=True).first()
        if strand and quizzes.filter(strand=strand).exists():
            quizzes = quizzes.filter(strand=strand)
        else:
            strand = None

    include_grades = request.GET.get('include_grades', '').strip() in ('1', 'true', 'yes')

    return JsonResponse(serialize_wizard_options(
        quizzes,
        filterable_grade_levels,
        subject=subject,
        strand=strand,
        grade_level=active_grade,
        student=selected_student,
        include_grades=include_grades,
    ))


@login_required(login_url='accounts:signin')
def exams_list_view(request):
    """
    Exams page. Lists all active quizzes.

    Guardian flow (?student=): learner grade band, subject → test type → exams.
    Teacher/admin flow (/exams/): defaults to Grade 6, same browse steps without a learner.
    """
    from accounts.models import Student
    from subjects.grade_utils import (
        band_slug_for_level,
        eligible_grade_levels_for_student,
        resolve_band_slug,
    )

    all_grade_levels = GradeLevel.objects.all().order_by('name')

    # Determine which grade levels the guardian's students sit in
    student_grade_levels = GradeLevel.objects.none()
    linked_students = []
    if request.user.is_guardian:
        for link in request.user.linked_students.prefetch_related('students__grade_level'):
            linked_students.extend(link.students.all())
        gl_ids = {
            s.grade_level_id for s in linked_students if s.grade_level_id
        }
        student_grade_levels = GradeLevel.objects.filter(pk__in=gl_ids)

    # --- Filters from GET params ---
    grade_slug      = request.GET.get('grade', '').strip()
    band_slug       = resolve_band_slug(request.GET.get('band', '').strip())
    subject_slug    = request.GET.get('subject', '').strip()
    scope           = request.GET.get('scope', '').strip()
    strand_slug     = request.GET.get('strand', '').strip()
    sub_strand_slug = request.GET.get('sub_strand', '').strip()
    difficulty      = request.GET.get('difficulty', '').strip()
    search          = request.GET.get('q', '').strip()
    student_uuid    = request.GET.get('student', '').strip()

    selected_student = None
    if student_uuid:
        candidate = Student.objects.filter(uuid=student_uuid).select_related('grade_level').first()
        if candidate and _can_access_learner(request.user, candidate):
            selected_student = candidate

    require_learner_selection = (
        request.user.is_guardian
        and bool(linked_students)
        and selected_student is None
    )

    if (
        require_learner_selection
        and len(linked_students) == 1
        and not any([
            subject_slug, scope, strand_slug, sub_strand_slug, difficulty, search,
        ])
    ):
        return redirect(
            reverse('core:exams_list') + '?' + urlencode({'student': str(linked_students[0].uuid)})
        )

    staff_exams_browse = _staff_exams_browse(request.user, selected_student)

    filterable_grade_levels = GradeLevel.objects.none()
    student_grade_band = None
    student_band_slug = None
    learner_grade_missing = False

    if selected_student:
        if selected_student.grade_level_id:
            filterable_grade_levels = eligible_grade_levels_for_student(selected_student)
            student_grade_band = selected_student.grade_level.level
            student_band_slug = band_slug_for_level(student_grade_band)
        else:
            learner_grade_missing = True
    elif staff_exams_browse:
        filterable_grade_levels = all_grade_levels

    exams_browse_active = _exams_browse_flow_active(
        selected_student, learner_grade_missing, staff_exams_browse,
    )

    active_grade = None
    active_band = None
    active_subject = None
    active_strand = None
    active_sub_strand = None

    from subjects.models import Strand, Subject, SubStrand
    from core.exam_filters import (
        DEFAULT_EXAMS_GRADE_SLUG,
        active_quizzes_queryset,
        quiz_count_for_strand,
        quiz_count_for_subject,
        quiz_count_for_subject_only,
        quiz_count_for_sub_strand,
        resolve_grade_from_slug,
        strands_for_wizard,
        sub_strands_for_wizard,
        subjects_for_quizzes,
        strands_for_quizzes,
        sub_strands_for_quizzes,
    )

    quizzes = active_quizzes_queryset()
    browse_all_grades = False

    if selected_student:
        if selected_student.grade_level_id:
            eligible_ids = list(filterable_grade_levels.values_list('pk', flat=True))
            if eligible_ids:
                quizzes = quizzes.filter(subject__grade_level_id__in=eligible_ids)
            else:
                quizzes = quizzes.none()

            browse_all_grades = grade_slug == 'all'
            if grade_slug and not browse_all_grades:
                active_grade = resolve_grade_from_slug(grade_slug, filterable_grade_levels)
                if active_grade:
                    quizzes = quizzes.filter(subject__grade_level=active_grade)
                elif GradeLevel.objects.filter(slug=grade_slug).exists():
                    messages.warning(
                        request,
                        f'Exams above {selected_student.grade_level.name} are not shown for this learner.',
                    )
            elif not browse_all_grades:
                active_grade = selected_student.grade_level
                quizzes = quizzes.filter(subject__grade_level=active_grade)

            if band_slug and student_band_slug and band_slug == student_band_slug:
                active_band = student_grade_band
            elif band_slug:
                messages.warning(request, 'That school band is not available for this learner.')
        else:
            quizzes = quizzes.none()
    elif staff_exams_browse:
        browse_all_grades = grade_slug == 'all'
        if grade_slug and not browse_all_grades:
            active_grade = resolve_grade_from_slug(grade_slug, filterable_grade_levels)
            if active_grade:
                quizzes = quizzes.filter(subject__grade_level=active_grade)
        elif not browse_all_grades:
            active_grade = GradeLevel.objects.filter(slug=DEFAULT_EXAMS_GRADE_SLUG).first()
            if active_grade:
                quizzes = quizzes.filter(subject__grade_level=active_grade)
    elif grade_slug:
        if not filterable_grade_levels.exists():
            filterable_grade_levels = all_grade_levels
        active_grade = resolve_grade_from_slug(grade_slug, filterable_grade_levels)
        if active_grade:
            quizzes = quizzes.filter(subject__grade_level=active_grade)

    if request.user.is_guardian and not selected_student:
        quizzes = quizzes.none()

    base_quizzes = quizzes
    filter_subjects = subjects_for_quizzes(base_quizzes, grade_level=active_grade)

    show_subject_browser = (
        exams_browse_active
        and not subject_slug
        and not strand_slug
        and not sub_strand_slug
        and not difficulty
        and not search
    )

    browse_subjects = []
    if exams_browse_active:
        grades_for_browse = filterable_grade_levels
        if active_grade:
            grades_for_browse = GradeLevel.objects.filter(pk=active_grade.pk)
        for s in Subject.objects.filter(
            is_active=True,
            grade_level__in=grades_for_browse,
        ).select_related('grade_level').order_by('grade_level__name', 'name'):
            browse_subjects.append({
                'subject': s,
                'count': quiz_count_for_subject(base_quizzes, s),
            })
        for item in browse_subjects:
            _enrich_browse_subject_item(item, selected_student, base_quizzes)
        if browse_subjects:
            from subjects.curriculum_progress import build_curriculum_progress_by_subject

            bank_progress = build_curriculum_progress_by_subject(
                [entry['subject'].pk for entry in browse_subjects],
            )
            empty_bank = {
                'coverage_pct': 0,
                'substrand_count': 0,
                'ready_substrands_at_exams_min': 0,
                'exams_ready_min_questions': 10,
            }
            for entry in browse_subjects:
                stats = bank_progress.get(entry['subject'].pk, empty_bank)
                entry['bank_coverage_pct'] = stats['coverage_pct']
                entry['bank_substrand_count'] = stats['substrand_count']
                entry['bank_ready_substrands'] = stats['ready_substrands_at_exams_min']
                entry['bank_exams_ready_min'] = stats['exams_ready_min_questions']

    if subject_slug:
        active_subject = Subject.objects.filter(
            slug=subject_slug, is_active=True,
        ).select_related('grade_level').first()
        if active_subject:
            if selected_student and filterable_grade_levels.exists():
                if filterable_grade_levels.filter(pk=active_subject.grade_level_id).exists():
                    quizzes = quizzes.filter(subject=active_subject)
                else:
                    active_subject = None
                    messages.warning(
                        request,
                        'That subject is not available for this learner.',
                    )
            else:
                quizzes = quizzes.filter(subject=active_subject)

    if active_subject:
        filter_strands = strands_for_quizzes(
            base_quizzes.filter(subject=active_subject),
            subject=active_subject,
        )
        subject_quizzes = base_quizzes.filter(subject=active_subject)
        general_test_count = quiz_count_for_subject_only(subject_quizzes, active_subject)
        browse_strands = [
            {
                'strand': st,
                'count': quiz_count_for_strand(subject_quizzes, st),
            }
            for st in strands_for_wizard(subject_quizzes, subject=active_subject)
        ]
        browse_sub_strands = []
        for st in strands_for_wizard(subject_quizzes, subject=active_subject):
            for ss in sub_strands_for_wizard(subject_quizzes, strand=st):
                browse_sub_strands.append({
                    'sub_strand': ss,
                    'strand': st,
                    'count': quiz_count_for_sub_strand(subject_quizzes, ss),
                })
    else:
        filter_strands = Strand.objects.none()
        subject_quizzes = base_quizzes.none()
        general_test_count = 0
        browse_strands = []
        browse_sub_strands = []

    show_scope_browser = (
        exams_browse_active
        and active_subject
        and not scope
        and not strand_slug
        and not sub_strand_slug
        and not difficulty
        and not search
    )
    show_strand_browser = (
        exams_browse_active
        and active_subject
        and scope == 'strand'
        and not strand_slug
        and not sub_strand_slug
        and not difficulty
        and not search
    )
    show_sub_strand_browser = (
        exams_browse_active
        and active_subject
        and scope == 'sub_strand'
        and not sub_strand_slug
        and not difficulty
        and not search
    )
    show_test_type_browser = (
        show_scope_browser or show_strand_browser or show_sub_strand_browser
    )

    if scope != 'general' and strand_slug and active_subject:
        active_strand = Strand.objects.filter(
            slug=strand_slug, subject=active_subject, is_active=True,
        ).first()
        if active_strand:
            quizzes = quizzes.filter(strand=active_strand)
        else:
            active_strand = None

    if active_strand and scope != 'general':
        filter_sub_strands = sub_strands_for_quizzes(
            base_quizzes.filter(subject=active_subject, strand=active_strand),
            strand=active_strand,
        )
    else:
        filter_sub_strands = SubStrand.objects.none()

    if scope != 'general' and sub_strand_slug and active_subject:
        active_sub_strand = SubStrand.objects.filter(
            slug=sub_strand_slug,
            strand__subject=active_subject,
            is_active=True,
        ).select_related('strand').first()
        if active_sub_strand:
            active_strand = active_sub_strand.strand
            quizzes = quizzes.filter(sub_strand=active_sub_strand)
        else:
            active_sub_strand = None

    if scope == 'general' and active_subject:
        active_strand = None
        active_sub_strand = None
        quizzes = quizzes.filter(strand__isnull=True, sub_strand__isnull=True)

    if difficulty:
        quizzes = quizzes.filter(difficulty=difficulty)

    if search:
        quizzes = quizzes.filter(title__icontains=search)

    quizzes = list(quizzes.order_by('subject__grade_level__name', 'subject__name', 'title'))

    general_exam_entries = []
    if show_scope_browser and active_subject:
        general_qs = list(
            subject_quizzes.filter(
                strand__isnull=True,
                sub_strand__isnull=True,
            ).order_by('title')
        )
        general_stats = (
            _build_exam_card_stats_map(general_qs, linked_students, request)
            if general_qs and linked_students else {}
        )
        for quiz in general_qs:
            question_count = _exam_question_count(quiz)
            initial_stat = None
            if selected_student:
                initial_stat = general_stats.get(str(quiz.uuid), {}).get(str(selected_student.uuid))
            general_exam_entries.append({
                'quiz': quiz,
                'question_count': question_count,
                'initial_stat': initial_stat,
            })

    if show_subject_browser or show_test_type_browser or require_learner_selection:
        quizzes = []
        exam_entries = []
        exam_card_stats = {}
    else:
        exam_card_stats = _build_exam_card_stats_map(quizzes, linked_students, request)
        exam_entries = []
        for quiz in quizzes:
            question_count = _exam_question_count(quiz)
            initial_stat = None
            if selected_student:
                initial_stat = exam_card_stats.get(str(quiz.uuid), {}).get(str(selected_student.uuid))
            exam_entries.append({
                'quiz': quiz,
                'question_count': question_count,
                'initial_stat': initial_stat,
            })

    exam_entries_by_grade = _group_exam_entries_by_grade(exam_entries)
    browse_subjects_by_grade = _group_browse_subjects_by_grade(browse_subjects)

    wizard_phase = _exams_wizard_phase(
        show_subject_browser,
        show_scope_browser,
        show_strand_browser,
        show_sub_strand_browser,
        require_learner_selection,
    )
    exams_wizard = None
    if exams_browse_active and wizard_phase:
        exams_wizard = _build_exams_wizard_trail(
            phase=wizard_phase,
            prefix=(
                f'student={selected_student.uuid}&' if selected_student else ''
            ),
            exams_nav_grade=(
                'grade=all' if browse_all_grades
                else f'grade={active_grade.slug}' if active_grade else ''
            ),
            browse_all_grades=browse_all_grades,
            active_grade=active_grade,
            active_subject=active_subject,
            active_scope=scope,
            active_strand=active_strand,
            active_sub_strand=active_sub_strand,
            filterable_grade_levels=filterable_grade_levels,
            staff_exams_browse=staff_exams_browse,
        )

    auto_create_response = _maybe_auto_create_custom_exam(
        request,
        wizard_phase=wizard_phase,
        exam_entries=exam_entries,
        active_subject=active_subject,
        active_strand=active_strand,
        active_sub_strand=active_sub_strand,
        scope=scope,
        difficulty=difficulty,
        selected_student=selected_student,
        learner_grade_missing=learner_grade_missing,
        require_learner_selection=require_learner_selection,
        show_subject_browser=show_subject_browser,
        show_scope_browser=show_scope_browser,
        show_strand_browser=show_strand_browser,
        show_sub_strand_browser=show_sub_strand_browser,
    )
    if auto_create_response:
        return auto_create_response

    context = {
        'quizzes': quizzes,
        'exam_entries': exam_entries,
        'exam_entries_by_grade': exam_entries_by_grade,
        'exam_card_stats': exam_card_stats,
        'all_grade_levels': all_grade_levels,
        'filterable_grade_levels': filterable_grade_levels,
        'student_grade_band': student_grade_band,
        'student_band_slug': student_band_slug,
        'active_band': active_band,
        'learner_grade_missing': learner_grade_missing,
        'student_grade_levels': student_grade_levels,
        'linked_students': linked_students,
        'selected_student': selected_student,
        'require_learner_selection': require_learner_selection,
        'active_grade': active_grade,
        'active_subject': active_subject,
        'active_strand': active_strand,
        'active_sub_strand': active_sub_strand,
        'filter_subjects': filter_subjects,
        'filter_strands': filter_strands,
        'filter_sub_strands': filter_sub_strands,
        'subject_options': [
            (s, quiz_count_for_subject(base_quizzes, s)) for s in filter_subjects
        ],
        'strand_options': [
            (st, quiz_count_for_strand(base_quizzes.filter(subject=active_subject), st))
            for st in filter_strands
        ] if active_subject else [],
        'sub_strand_options': [
            (ss, quiz_count_for_sub_strand(
                base_quizzes.filter(subject=active_subject, strand=active_strand), ss,
            ))
            for ss in filter_sub_strands
        ] if active_strand else [],
        'active_difficulty': difficulty,
        'search': search,
        'difficulty_choices': Quiz.difficulty_choice,
        'staff_exams_browse': staff_exams_browse,
        'exams_nav_student_prefix': (
            f'student={selected_student.uuid}&' if selected_student else ''
        ),
        'show_subject_browser': show_subject_browser,
        'show_scope_browser': show_scope_browser,
        'show_strand_browser': show_strand_browser,
        'show_sub_strand_browser': show_sub_strand_browser,
        'show_test_type_browser': show_test_type_browser,
        'browse_subjects': browse_subjects,
        'browse_subjects_by_grade': browse_subjects_by_grade,
        'browse_strands': browse_strands,
        'browse_sub_strands': browse_sub_strands,
        'general_test_count': general_test_count,
        'general_exam_entries': general_exam_entries,
        'active_scope': scope,
        'browse_all_grades': browse_all_grades,
        'exams_nav_grade': (
            'grade=all' if browse_all_grades
            else f'grade={active_grade.slug}' if active_grade else ''
        ),
        'has_finder_selection': any([
            grade_slug, subject_slug, scope, strand_slug, sub_strand_slug, difficulty,
        ]),
        'open_exam_wizard': (
            request.GET.get('guide') == '1'
            and bool(selected_student)
            and not learner_grade_missing
            and not require_learner_selection
        ),
        'exams_wizard': exams_wizard,
    }
    return render(request, 'core/exams_list.html', context)
