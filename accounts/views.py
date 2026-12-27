import json
import logging
import sqlite3
import subprocess

from urllib.parse import urlencode

from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login as auth_login, logout as auth_logout, authenticate
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import FileResponse, Http404, JsonResponse
from django.views.decorators.http import require_http_methods, require_POST
from django.utils.http import url_has_allowed_host_and_scheme
from django.db import connections
from django.db.models import Avg, Count, Max, Min, Prefetch, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.urls import reverse
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.utils import timezone
from datetime import timedelta

ATTEMPTS_PAGE_SIZE = 10
ADMIN_LIST_PAGE_SIZE = 15
ADMIN_DASHBOARD_TABLE_PAGE_SIZE = 8
ADMIN_STUDENTS_LIST_PAGE_SIZE = 100

from .auth_utils import user_needs_phone_link
from .backups import create_database_backup
from .forms import SignUpForm, SignInForm, StudentForm, CompleteProfileForm
from .google_auth import GoogleAuthError, get_or_create_user_from_google, verify_google_credential
from .models import LinkedStudents, Student, MyUser, Role
from .ratelimit import throttle_google_auth, throttle_login_attempt

logger = logging.getLogger(__name__)


def _resolve_post_login_redirect(request, user, next_url=None):
    """Return a safe post-login redirect path for the given user."""
    next_url = next_url or request.GET.get('next') or request.POST.get('next')

    if user_needs_phone_link(user):
        profile_url = reverse('accounts:complete_profile')
        if next_url and next_url != 'core:landing' and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return f'{profile_url}?{urlencode({"next": next_url})}'
        return profile_url

    if next_url and next_url != 'core:landing' and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    if user.is_platform_admin:
        return reverse('accounts:admin_dashboard')
    if user.is_guardian:
        return reverse('accounts:guardian_dashboard')
    if user.is_referral:
        return reverse('accounts:referral_dashboard')
    if user.is_partner:
        return reverse('accounts:partner_dashboard')
    if user.is_teacher:
        return reverse('accounts:teacher_dashboard')
    if user.is_staff:
        return reverse('accounts:admin_dashboard')
    return reverse('core:landing')


def _auth_page_context(**extra):
    client_id = ''
    ids = getattr(settings, 'GOOGLE_CLIENT_IDS', None) or []
    if ids:
        client_id = ids[0]
    else:
        client_id = getattr(settings, 'GOOGLE_CLIENT_ID', '') or ''
    return {
        'google_client_id': client_id,
        'google_signin_enabled': bool(client_id),
        **extra,
    }

def signup_view(request):
    """View to handle user registration (Sign Up)."""
    from .referrals import (
        apply_referral_to_user,
        pop_referral_code_from_session,
        resolve_referrer,
        store_referral_code_in_session,
    )

    if request.user.is_authenticated:
        return redirect('core:landing')

    next_url = request.GET.get('next', '')
    ref_from_query = request.GET.get('ref', '').strip()
    if ref_from_query:
        store_referral_code_in_session(request, ref_from_query)

    referral_code = (
        request.POST.get('referral_code', '').strip().upper()
        or request.session.get('referral_code', '').strip().upper()
    )
    referral_agent = resolve_referrer(referral_code) if referral_code else None

    if request.method == 'POST':
        form = SignUpForm(request.POST)
        if form.is_valid():
            user = form.save()
            ref_code = form.cleaned_data.get('referral_code') or pop_referral_code_from_session(request)
            if ref_code:
                apply_referral_to_user(user, ref_code)
            # Automatically authenticate and log in the user
            raw_pin = form.cleaned_data.get('password')
            authenticated_user = authenticate(
                request, 
                phone=user.phone, 
                password=raw_pin
            )
            if authenticated_user:
                auth_login(request, authenticated_user)
                messages.success(request, f"Welcome to Soma Smart, {user.first_name}! Your account has been created.")
                return redirect(_resolve_post_login_redirect(request, authenticated_user))
            else:
                messages.warning(request, "Registration successful. Please log in.")
                return redirect('accounts:signin')
        else:
            messages.error(request, "Please correct the errors in the signup form.")
    else:
        initial = {}
        if referral_code:
            initial['referral_code'] = referral_code
        role_param = (request.GET.get('role') or '').strip().lower()
        if role_param in {Role.GUARDIAN, Role.TEACHER, Role.PARTNER, Role.REFERRAL}:
            initial['role'] = role_param
        form = SignUpForm(initial=initial or None)

    return render(request, 'accounts/signup.html', _auth_page_context(
        form=form,
        next=next_url,
        referral_code=referral_code,
        referral_agent=referral_agent,
    ))

def signin_view(request):
    """View to handle user authentication (Sign In)."""
    from .referrals import store_referral_code_in_session

    if request.user.is_authenticated:
        return redirect(_resolve_post_login_redirect(request, request.user))

    ref_from_query = request.GET.get('ref', '').strip()
    if ref_from_query:
        store_referral_code_in_session(request, ref_from_query)
        
    next_url = request.GET.get('next', 'core:landing')
    
    if request.method == 'POST':
        phone = (request.POST.get('phone') or '').strip()
        throttle_msg = throttle_login_attempt(request, phone)
        if throttle_msg:
            messages.error(request, throttle_msg)
            form = SignInForm(request.POST)
            return render(request, 'accounts/signin.html', _auth_page_context(form=form, next=next_url))

        form = SignInForm(request.POST)
        if form.is_valid():
            phone = form.cleaned_data.get('phone')
            password = form.cleaned_data.get('password')

            user = authenticate(request, phone=phone, password=password)
            if user is not None:
                from .totp import begin_pending_2fa, user_has_totp_enabled

                if user_has_totp_enabled(user):
                    begin_pending_2fa(request, user, next_url)
                    messages.info(
                        request,
                        'Enter the 6-digit code from your authenticator app.',
                    )
                    return redirect('accounts:totp_verify')
                auth_login(request, user)
                messages.success(request, f"Welcome back, {user.first_name}!")
                return redirect(_resolve_post_login_redirect(request, user, next_url))
            else:
                messages.error(request, "Invalid phone number or PIN. Please try again.")
        else:
            messages.error(request, "Please enter both phone number and PIN.")
    else:
        form = SignInForm()
        
    return render(request, 'accounts/signin.html', _auth_page_context(form=form, next=next_url))


@require_POST
def google_auth_view(request):
    """Verify a Google ID token and sign the user in."""
    if request.user.is_authenticated:
        return JsonResponse({
            'ok': True,
            'redirect': _resolve_post_login_redirect(request, request.user),
        })

    throttle_msg = throttle_google_auth(request)
    if throttle_msg:
        return JsonResponse({'ok': False, 'error': throttle_msg}, status=429)

    try:
        payload = json.loads(request.body.decode('utf-8')) if request.body else {}
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'Invalid request payload.'}, status=400)

    credential = payload.get('credential') or request.POST.get('credential')
    if not credential:
        return JsonResponse({'ok': False, 'error': 'Missing Google credential.'}, status=400)

    try:
        idinfo = verify_google_credential(credential)
        user, created = get_or_create_user_from_google(idinfo)
    except GoogleAuthError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    if created:
        from .referrals import apply_referral_to_user, pop_referral_code_from_session
        ref_code = pop_referral_code_from_session(request)
        if ref_code:
            apply_referral_to_user(user, ref_code)

    if not user.is_active:
        return JsonResponse({'ok': False, 'error': 'This account is inactive.'}, status=403)

    from .totp import begin_pending_2fa, user_has_totp_enabled

    next_url = payload.get('next')
    if user_has_totp_enabled(user):
        begin_pending_2fa(request, user, next_url or '')
        return JsonResponse({
            'ok': True,
            'redirect': reverse('accounts:totp_verify'),
        })

    auth_login(
        request,
        user,
        backend='django.contrib.auth.backends.ModelBackend',
    )
    if created:
        messages.success(request, f"Welcome to Soma Smart, {user.first_name}!")
    else:
        messages.success(request, f"Welcome back, {user.first_name}!")

    return JsonResponse({
        'ok': True,
        'redirect': _resolve_post_login_redirect(request, user, next_url),
    })


@login_required(login_url='accounts:signin')
def complete_profile_view(request):
    """Link phone + PIN after Google sign-in for backup login."""
    from django.contrib.auth import update_session_auth_hash

    if not user_needs_phone_link(request.user):
        return redirect(_resolve_post_login_redirect(request, request.user))

    next_url = request.GET.get('next', '')

    if request.method == 'POST':
        form = CompleteProfileForm(request.POST, user=request.user)
        if form.is_valid():
            user = request.user
            user.phone = form.cleaned_data['phone']
            user.set_password(form.cleaned_data['password'])
            user.save(update_fields=['phone', 'password'])
            # Keep the Google session alive after setting a PIN hash.
            update_session_auth_hash(request, user)
            messages.success(
                request,
                'Your phone number is linked. You can sign in with Google or your PIN anytime.',
            )
            return redirect(
                _resolve_post_login_redirect(
                    request,
                    user,
                    request.POST.get('next') or next_url,
                )
            )
    else:
        form = CompleteProfileForm(user=request.user)

    return render(request, 'accounts/complete_profile.html', {
        'form': form,
        'next': next_url,
        'user': request.user,
    })


def signout_view(request):
    """View to handle log out."""
    from .totp import clear_2fa_session

    clear_2fa_session(request)
    auth_logout(request)
    messages.success(request, "You have been logged out successfully.")
    return redirect('core:landing')


def _finish_login_after_2fa(request, user, next_url=''):
    from .totp import mark_2fa_verified, pop_pending_2fa_user_id

    if not request.user.is_authenticated:
        auth_login(
            request,
            user,
            backend='django.contrib.auth.backends.ModelBackend',
        )
    pop_pending_2fa_user_id(request)
    request.session.pop('pending_2fa_next', None)
    mark_2fa_verified(request, user)
    messages.success(request, f"Welcome back, {user.first_name}!")
    return redirect(_resolve_post_login_redirect(request, user, next_url))


@require_http_methods(['GET', 'POST'])
def totp_verify_view(request):
    """Second step after phone/PIN or Google when authenticator 2FA is enabled."""
    from .totp import (
        PENDING_2FA_USER_KEY,
        pending_2fa_next,
        user_has_totp_enabled,
        verify_user_totp,
    )

    user = None
    if request.user.is_authenticated:
        user = request.user
    else:
        raw = request.session.get(PENDING_2FA_USER_KEY)
        if raw:
            user = MyUser.objects.filter(pk=int(raw), is_active=True).first()

    if not user or not user_has_totp_enabled(user):
        messages.info(request, 'Sign in with your phone and PIN first.')
        return redirect('accounts:signin')

    if request.method == 'POST':
        code = (request.POST.get('code') or '').strip()
        if verify_user_totp(user, code):
            next_url = (
                pending_2fa_next(request)
                or request.POST.get('next', '')
                or request.GET.get('next', '')
            )
            return _finish_login_after_2fa(request, user, next_url)
        messages.error(request, 'Invalid or expired code. Try again.')

    return render(request, 'accounts/totp_verify.html', {
        'next': pending_2fa_next(request) or request.GET.get('next', ''),
    })


@login_required(login_url='accounts:signin')
def account_security_view(request):
    """Enable or disable authenticator app 2FA."""
    from .totp import (
        SESSION_SETUP_SECRET,
        encrypt_totp_secret,
        generate_totp_secret,
        provisioning_uri,
        qrcode_data_url,
        user_has_totp_enabled,
        verify_totp_code,
    )

    user = request.user
    setup_secret = request.session.get(SESSION_SETUP_SECRET)

    if request.method == 'POST':
        from .totp import verify_user_totp

        action = request.POST.get('action', '')
        if action == 'start_setup' and not user_has_totp_enabled(user):
            setup_secret = generate_totp_secret()
            request.session[SESSION_SETUP_SECRET] = setup_secret
            request.session.modified = True
            messages.info(request, 'Scan the QR code, then enter a code to confirm.')
        elif action == 'confirm_setup':
            setup_secret = request.session.get(SESSION_SETUP_SECRET, '')
            code = (request.POST.get('code') or '').strip()
            if not setup_secret or not verify_totp_code(setup_secret, code):
                messages.error(request, 'Could not verify that code. Try again.')
            else:
                user.totp_secret = encrypt_totp_secret(setup_secret)
                user.totp_enabled = True
                user.save(update_fields=['totp_secret', 'totp_enabled', 'updated_at'])
                request.session.pop(SESSION_SETUP_SECRET, None)
                from .totp import mark_2fa_verified

                mark_2fa_verified(request, user)
                messages.success(request, 'Authenticator app 2FA is now enabled.')
                return redirect('accounts:account_security')
        elif action == 'disable' and user_has_totp_enabled(user):
            pin = (request.POST.get('pin') or '').strip()
            code = (request.POST.get('code') or '').strip()
            if not user.check_password(pin):
                messages.error(request, 'Incorrect PIN.')
            elif not verify_user_totp(user, code):
                messages.error(request, 'Invalid authenticator code.')
            else:
                user.totp_enabled = False
                user.totp_secret = ''
                user.save(update_fields=['totp_enabled', 'totp_secret', 'updated_at'])
                request.session.pop(SESSION_SETUP_SECRET, None)
                from .totp import mark_2fa_verified

                mark_2fa_verified(request, user)
                messages.success(request, 'Two-factor authentication has been turned off.')
                return redirect('accounts:account_security')

    qr_data_url = ''
    manual_secret = ''
    if setup_secret and not user_has_totp_enabled(user):
        uri = provisioning_uri(user, setup_secret)
        qr_data_url = qrcode_data_url(uri)
        manual_secret = setup_secret

    return render(request, 'accounts/account_security.html', {
        'totp_enabled': user_has_totp_enabled(user),
        'qr_data_url': qr_data_url,
        'manual_secret': manual_secret,
        'setup_pending': bool(setup_secret and not user_has_totp_enabled(user)),
    })


@login_required(login_url='accounts:signin')
@require_POST
def save_county_view(request):
    """Save the user's Kenyan county from the post-signup location modal."""
    from .counties import KENYA_COUNTY_LABELS, KENYA_COUNTY_SLUGS

    try:
        payload = json.loads(request.body.decode('utf-8')) if request.body else {}
    except json.JSONDecodeError:
        payload = {}

    county = (payload.get('county') or request.POST.get('county') or '').strip().lower()
    if county not in KENYA_COUNTY_SLUGS:
        return JsonResponse({'ok': False, 'error': 'Please select a valid Kenyan county.'}, status=400)

    user = request.user
    user.county = county
    user.save(update_fields=['county', 'updated_at'])
    return JsonResponse({
        'ok': True,
        'county': county,
        'county_label': KENYA_COUNTY_LABELS.get(county, county),
        'message': f'Location saved: {KENYA_COUNTY_LABELS.get(county, county)}.',
    })


def _get_guardian_students(user):
    """Return all learners linked to a guardian account with attempt stats."""
    students = []
    seen = set()
    for link in user.linked_students.prefetch_related('students__grade_level', 'students__attempts'):
        for student in link.students.filter(is_active=True):
            if student.pk not in seen:
                seen.add(student.pk)
                attempts = [a for a in student.attempts.all() if a.is_active]
                student.total_attempts_count = len(attempts)
                student.completed_attempts_count = sum(1 for a in attempts if a.is_complete)
                completed_scores = [a.score for a in attempts if a.is_complete and a.score is not None]
                student.avg_score_display = (
                    round(sum(completed_scores) / len(completed_scores))
                    if completed_scores else None
                )
                students.append(student)
    return students


def _student_attempts_qs(student):
    from core.models import UserAttempts

    return (
        UserAttempts.objects
        .filter(student=student, is_active=True)
        .select_related('quiz', 'quiz__subject', 'quiz__strand')
        .prefetch_related('quiz__questions', 'responses')
        .order_by('-updated_at')
    )


def _build_attempt_course_row(attempt, student):
    quiz = attempt.quiz
    from core.question_eligibility import eligible_quiz_questions

    question_count = len(eligible_quiz_questions(quiz.questions.all()))
    answered_count = attempt.responses.count()
    if attempt.is_complete:
        progress = 100
        status = 'completed'
        status_label = 'Completed'
    elif answered_count and question_count:
        progress = min(99, round((answered_count / question_count) * 100))
        status = 'ongoing'
        status_label = 'Ongoing'
    else:
        progress = 0
        status = 'ongoing'
        status_label = 'Ongoing'

    if attempt.marks_possible:
        score_display = f'{attempt.marks_earned}/{attempt.marks_possible} ({attempt.score}%)'
    elif attempt.is_complete:
        score_display = f'{attempt.score}%'
    else:
        score_display = '—'

    return {
        'attempt': attempt,
        'title': quiz.title,
        'subject': quiz.subject.name if quiz.subject_id else 'General',
        'strand': quiz.strand.name if quiz.strand_id else '—',
        'difficulty': quiz.difficulty,
        'question_count': question_count,
        'progress': progress,
        'status': status,
        'status_label': status_label,
        'score_display': score_display,
        'score_percent': attempt.score if attempt.is_complete else None,
        'attempt_date': attempt.created_at,
        'detail_url': reverse(
            'core:attempt_detail',
            kwargs={'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid},
        ) if attempt.is_complete else reverse(
            'core:test_info',
            kwargs={'quiz_uuid': quiz.uuid, 'student_uuid': student.uuid},
        ),
    }


def _paginate_attempt_courses(student, page_number, status='all'):
    from .dashboard_filters import filter_attempts_by_status

    qs = filter_attempts_by_status(_student_attempts_qs(student), status)
    paginator = Paginator(qs, ATTEMPTS_PAGE_SIZE)
    page = paginator.get_page(page_number)
    courses = [_build_attempt_course_row(attempt, student) for attempt in page.object_list]
    return page, courses


def _build_learner_dashboard_data(student, filters=None):
    """Build student-detail dashboard metrics from quiz attempts."""
    from .dashboard_filters import (
        build_activity_chart,
        build_performance_summary,
        chart_days_for_filters,
        parse_dashboard_filters,
    )

    if filters is None:
        filters = parse_dashboard_filters(type('R', (), {'GET': {}})())

    attempts_qs = _student_attempts_qs(student)

    activity = build_activity_chart(attempts_qs, filters)
    performance = build_performance_summary(attempts_qs, filters)

    first_attempt = attempts_qs.order_by('created_at').first()
    enrolled_on = first_attempt.created_at if first_attempt else None

    from achievements.services import build_achievements_context, evaluate_student_achievements

    evaluate_student_achievements(student)
    achievements = build_achievements_context(student)

    chart_days = chart_days_for_filters(filters)
    chart_range = None
    if filters.get('month'):
        from .dashboard_filters import month_date_range
        chart_range = month_date_range(filters['month'])

    return {
        'weekly_bars': activity['weekly_bars'],
        'max_bar': activity['max_bar'],
        'week_total': activity['week_total'],
        'subject_activity': activity['subject_activity'],
        'activity_period_label': activity['period_label'],
        'performance_breakdown': performance['performance_breakdown'],
        'performance_period_label': performance['period_label'],
        'performance_avg_score': performance['avg_score'],
        'enrolled_on': enrolled_on,
        'achievements': achievements,
        'attempt_chart': _build_attempt_score_chart(
            days=chart_days,
            student=student,
            date_range=chart_range,
        ),
    }


@login_required(login_url='accounts:signin')
def guardian_dashboard_view(request):
    """
    Guardian dashboard styled as a student-details view for the selected learner.
    """
    user = request.user
    if not user.is_guardian:
        messages.error(request, "The guardian dashboard is only available to guardian accounts.")
        return redirect('core:landing')

    from .counties import KENYA_COUNTIES

    students = _get_guardian_students(user)
    active_student = None
    student_uuid = request.GET.get('student', '').strip()
    viewing_learner = False

    if students and student_uuid:
        active_student = next(
            (student for student in students if str(student.uuid) == student_uuid),
            None,
        )
        if active_student:
            viewing_learner = True
            request.session['active_student_uuid'] = str(active_student.uuid)

    # Calculate aggregate metrics across all linked learners for the guardian dashboard
    all_completed_scores = []
    learners_total_attempts = 0
    learners_total_completed = 0
    for s in students:
        learners_total_attempts += getattr(s, 'total_attempts_count', 0)
        learners_total_completed += getattr(s, 'completed_attempts_count', 0)
        for a in s.attempts.all():
            if a.is_active and a.is_complete and a.score is not None:
                all_completed_scores.append(a.score)

    learners_avg_score = (
        round(sum(all_completed_scores) / len(all_completed_scores))
        if all_completed_scores else None
    )
    learners_avg_score_display = f"{learners_avg_score}%" if learners_avg_score is not None else "—"

    # Subscription info for the guardian dashboard
    from subscriptions.models import Subscription
    active_sub = (
        user.subscriptions
        .filter(status=Subscription.Status.ACTIVE, ends_at__gt=timezone.now())
        .select_related('plan')
        .first()
    )
    if active_sub:
        subscription_info = {
            'is_active': True,
            'plan_name': active_sub.plan.name,
            'status_label': 'Active Subscription',
            'footer_note': (
                'Unlimited tests' if active_sub.is_unlimited
                else f'{active_sub.tests_remaining} tests left'
            ),
            'ends_at': active_sub.ends_at,
            'plan': active_sub.plan,
        }
    else:
        latest_sub = user.subscriptions.select_related('plan').first()
        if latest_sub:
            subscription_info = {
                'is_active': False,
                'plan_name': f'{latest_sub.plan.name}',
                'status_label': 'Plan Expired',
                'footer_note': 'Renew subscription',
                'ends_at': latest_sub.ends_at,
                'plan': latest_sub.plan,
            }
        else:
            subscription_info = {
                'is_active': False,
                'plan_name': 'Free Plan',
                'status_label': 'No Active Plan',
                'footer_note': 'Upgrade for full access',
                'ends_at': None,
                'plan': None,
            }

    require_learner_selection = False
    require_county_selection = user.needs_county

    student_index = 0
    if active_student:
        for index, student in enumerate(students, start=1):
            if student.uuid == active_student.uuid:
                student_index = index
                break

    grade_slug = request.GET.get('grade', '').strip() or None
    attempts_page_number = request.GET.get('attempts_page', '1')

    from .dashboard_filters import (
        ACTIVITY_PERIOD_CHOICES,
        ANALYTICS_PERIOD_CHOICES,
        CHART_PERIOD_CHOICES,
        PERFORMANCE_PERIOD_CHOICES,
        STATUS_CHOICES,
        build_dashboard_query_params,
        parse_dashboard_filters,
    )
    from urllib.parse import urlencode

    dashboard_filters = parse_dashboard_filters(request)

    if active_student:
        dashboard = _build_learner_dashboard_data(active_student, filters=dashboard_filters)
        analytics_ctx = _build_student_analytics_context(
            active_student,
            grade_slug=dashboard_filters.get('grade') or grade_slug,
            filters=dashboard_filters,
            calendar_month=request.GET.get('cal_month', '').strip() or None,
        )
        attempts_page, attempt_courses = _paginate_attempt_courses(
            active_student,
            attempts_page_number,
            status=dashboard_filters['status'],
        )
        dashboard_query = urlencode(
            build_dashboard_query_params(dashboard_filters, active_student.uuid)
        )
        cal_nav = build_dashboard_query_params(dashboard_filters, active_student.uuid)
        cal_nav.pop('cal_month', None)
        guardian_calendar_query_base = urlencode(cal_nav)
    else:
        dashboard = {
            'analytics': {
                'total_attempts': learners_total_attempts,
                'completed': learners_total_completed,
                'completion_rate': round((learners_total_completed / learners_total_attempts * 100)) if learners_total_attempts else 0,
                'avg_score': learners_avg_score or 0,
                'best_score': max(all_completed_scores) if all_completed_scores else 0,
            },
            'weekly_bars': [],
            'max_bar': 1,
            'week_total': 0,
            'subject_activity': [],
            'performance_breakdown': [],
            'enrolled_on': None,
            'achievements': {'earned': [], 'locked': [], 'earned_count': 0, 'total_count': 0},
            'attempt_chart': _build_attempt_score_chart(),
        }
        analytics_ctx = {}
        attempts_page = None
        attempt_courses = []
        dashboard_query = ''
        guardian_calendar_query_base = ''

    # Pre-build stat card link URLs
    first_learner_report_url = (
        f"{reverse('accounts:guardian_dashboard')}?{urlencode({'student': str(students[0].uuid)})}"
        if students else '#'
    )

    context = {
        'guardian': user,
        'students': students,
        'student_count': len(students),
        'active_student': active_student,
        'student': active_student,
        'student_code': f'STU-{student_index:03d}' if active_student else '',
        'dashboard': dashboard,
        'analytics': analytics_ctx.get('analytics', dashboard.get('analytics', {})),
        'subject_breakdown': analytics_ctx.get('subject_breakdown', []),
        'subject_perf_cards': analytics_ctx.get('subject_perf_cards', []),
        'exam_activity_calendar': analytics_ctx.get('exam_activity_calendar'),
        'calendar_query_base': guardian_calendar_query_base or analytics_ctx.get('calendar_query_base', ''),
        'selected_grade': analytics_ctx.get('selected_grade'),
        'grade_filter_options': analytics_ctx.get('grade_filter_options', []),
        'subject_score_chart': analytics_ctx.get('subject_score_chart'),
        'recent_attempts': analytics_ctx.get('recent_attempts', []),
        'preserve_student_in_grade_filter': True,
        'grade_filter_action': reverse('accounts:guardian_dashboard'),
        'attempts_page': attempts_page,
        'attempt_courses': attempt_courses,
        'achievements': analytics_ctx.get('achievements', dashboard.get('achievements')),
        'pathway_suggestions': analytics_ctx.get('pathway_suggestions'),
        'discipline_cluster_cards': analytics_ctx.get('discipline_cluster_cards', []),
        'require_learner_selection': require_learner_selection,
        'require_county_selection': require_county_selection,
        'needs_county': require_county_selection,
        'kenya_counties': KENYA_COUNTIES,
        'dashboard_filters': dashboard_filters,
        'dashboard_query': dashboard_query,
        'dashboard_hidden_params': build_dashboard_query_params(
            dashboard_filters,
            active_student.uuid if active_student else None,
        ),
        'activity_period_choices': ACTIVITY_PERIOD_CHOICES,
        'performance_period_choices': PERFORMANCE_PERIOD_CHOICES,
        'chart_period_choices': CHART_PERIOD_CHOICES,
        'analytics_period_choices': ANALYTICS_PERIOD_CHOICES,
        'status_choices': STATUS_CHOICES,
        'analytics_period_label': analytics_ctx.get('analytics_period_label', ''),
        'viewing_learner': viewing_learner,
        'learners_avg_score': learners_avg_score,
        'learners_avg_score_display': learners_avg_score_display,
        'learners_total_completed': learners_total_completed,
        'learners_total_attempts': learners_total_attempts,
        'subscription_info': subscription_info,
        'first_learner_report_url': first_learner_report_url,
        'exam_center_url': reverse('core:exams_list'),
        'plans_url': reverse('subscriptions:plans'),
    }
    return render(request, 'accounts/guardian_dashboard.html', context)


@login_required(login_url='accounts:signin')
def referral_dashboard_view(request):
    """Dashboard for referral agents — share link, track signups and points."""
    from .referrals import build_referral_dashboard_context

    user = request.user
    if not user.is_referral:
        messages.error(request, 'The referral dashboard is only available to referral agents.')
        return redirect('core:landing')

    context = build_referral_dashboard_context(user, request)
    context['agent'] = user
    return render(request, 'accounts/referral_dashboard.html', context)


@login_required(login_url='accounts:signin')
def partner_dashboard_view(request):
    """Dashboard for school/teacher partners — onboard families, track rewards."""
    from .partners import build_partner_dashboard_context

    if not request.user.is_partner:
        messages.error(request, 'The partner dashboard is only available to partner accounts.')
        return redirect('core:landing')

    from .models import MyUser

    user = MyUser.objects.get(pk=request.user.pk)
    context = build_partner_dashboard_context(user, request)
    return render(request, 'accounts/partner_dashboard.html', context)


@login_required(login_url='accounts:signin')
def add_learner_view(request):
    """Allow a guardian to create a new learner and link them to their account."""
    user = request.user
    if not user.is_guardian:
        messages.error(request, "Only guardian accounts can add learners.")
        return redirect('core:landing')

    if request.method == 'POST':
        form = StudentForm(request.POST)
        if form.is_valid():
            student = form.save()
            link, _ = LinkedStudents.objects.get_or_create(user=user)
            link.students.add(student)
            messages.success(
                request,
                f"{student.first_name} {student.last_name} has been added and linked to your account.",
            )
            return redirect(
                f"{reverse('accounts:guardian_dashboard')}?{urlencode({'student': str(student.uuid)})}"
            )
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = StudentForm()

    return render(request, 'accounts/add_learner.html', {'form': form})


def _is_admin(user):
    return user.is_authenticated and user.is_platform_admin


def _admin_access_or_redirect(request):
    user = request.user
    if user.is_guardian and not user.is_superuser:
        messages.error(request, "Admin pages aren't available for guardian accounts.")
        return redirect('accounts:guardian_dashboard')
    if not _is_admin(user):
        messages.error(request, "You don't have permission to view this page.")
        return redirect('core:landing')
    return None


def _teacher_access_or_redirect(request):
    user = request.user
    if user.is_guardian and not user.is_superuser:
        messages.error(request, "The teacher dashboard isn't available for guardian accounts.")
        return redirect('accounts:guardian_dashboard')
    if not (user.is_teacher or user.is_superuser):
        messages.error(request, "The teacher dashboard is only available to teacher accounts.")
        return redirect('core:landing')
    return None


def _pagination_extra_params(request, exclude_keys):
    params = request.GET.copy()
    for key in exclude_keys:
        params.pop(key, None)
    return params.urlencode()


def _parse_admin_user_list_filters(request):
    status = (request.GET.get('status') or 'all').strip()
    if status not in ('all', 'active', 'inactive'):
        status = 'all'
    return {
        'search': request.GET.get('q', '').strip(),
        'status': status,
    }


def _get_admin_users_queryset(*, search='', status='all'):
    from accounts.member_lifecycle import users_for_directory_qs

    qs = users_for_directory_qs(status=status)
    if search:
        qs = qs.filter(
            Q(first_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(phone__icontains=search)
            | Q(email__icontains=search)
            | Q(role__icontains=search)
            | Q(linked_students__students__first_name__icontains=search)
            | Q(linked_students__students__last_name__icontains=search)
        ).distinct()
    return qs


def _prefetch_admin_users_for_list(qs):
    return qs.prefetch_related(
        Prefetch(
            'linked_students',
            queryset=LinkedStudents.objects.prefetch_related(
                Prefetch(
                    'students',
                    queryset=Student.objects.select_related('grade_level').order_by(
                        'first_name',
                        'last_name',
                    ),
                ),
            ),
        ),
    )


def _parse_admin_student_list_filters(request):
    """Read learner-directory filters from the query string."""
    grade = request.GET.get('grade', '').strip()
    gender = request.GET.get('gender', '').strip()
    linked = request.GET.get('linked', '').strip()
    status = (request.GET.get('status') or 'active').strip()
    if status not in ('active', 'inactive', 'all'):
        status = 'active'
    if gender not in ('Male', 'Female'):
        gender = ''
    if linked not in ('linked', 'unlinked'):
        linked = ''
    if grade and grade != 'none':
        try:
            int(grade)
        except (TypeError, ValueError):
            grade = ''
    return {
        'search': request.GET.get('q', '').strip(),
        'grade': grade,
        'gender': gender,
        'linked': linked,
        'status': status,
    }


def _get_admin_students_queryset(*, search='', grade='', gender='', linked='', status='active'):
    from accounts.member_lifecycle import students_for_directory_qs

    qs = students_for_directory_qs(status=status).order_by('first_name', 'last_name')
    if search:
        qs = qs.filter(
            Q(first_name__icontains=search)
            | Q(last_name__icontains=search)
            | Q(middle_name__icontains=search)
            | Q(gender__icontains=search)
            | Q(grade_level__name__icontains=search)
        )
    if grade == 'none':
        qs = qs.filter(grade_level__isnull=True)
    elif grade:
        qs = qs.filter(grade_level_id=int(grade))
    if gender:
        qs = qs.filter(gender=gender)
    if linked == 'linked':
        qs = qs.filter(linked_students__isnull=False).distinct()
    elif linked == 'unlinked':
        qs = qs.annotate(_guardian_link_count=Count('linked_students')).filter(
            _guardian_link_count=0,
        )
    return qs


def _admin_student_grade_choices():
    from subjects.models import GradeLevel

    grades = sorted(GradeLevel.objects.all(), key=_grade_sort_key)
    return grades


def _build_admin_user_stats():
    users_by_role = {
        role.value: MyUser.objects.filter(role=role.value, is_active=True).count()
        for role in Role
    }
    return {
        'total': MyUser.objects.filter(is_active=True).count(),
        'active': MyUser.objects.filter(is_active=True).count(),
        'inactive': MyUser.objects.filter(is_active=False).count(),
        'guardians': users_by_role.get(Role.GUARDIAN.value, 0),
        'teachers': users_by_role.get(Role.TEACHER.value, 0),
        'admins': users_by_role.get(Role.ADMIN.value, 0),
    }


def _build_admin_student_stats():
    active_qs = Student.objects.filter(is_active=True)
    total = active_qs.count()
    graded = active_qs.filter(grade_level__isnull=False).count()
    return {
        'total': total,
        'male': active_qs.filter(gender='Male').count(),
        'female': active_qs.filter(gender='Female').count(),
        'graded': graded,
        'ungraded': total - graded,
        'linked': active_qs.filter(linked_students__isnull=False).distinct().count(),
        'inactive': Student.objects.filter(is_active=False).count(),
    }


def _build_attempt_score_chart(days=7, student=None, date_range=None):
    """Daily average & best scores from attempts (optionally for one learner)."""
    from core.models import UserAttempts

    today = timezone.localdate()
    if date_range:
        start, end = date_range
        days = (end - start).days + 1
    else:
        start = today - timedelta(days=days - 1)
        end = today

    prev_days = days
    prev_start = start - timedelta(days=prev_days)
    prev_end = start - timedelta(days=1)

    attempts_qs = UserAttempts.objects.filter(is_active=True)
    if student is not None:
        attempts_qs = attempts_qs.filter(student=student)

    daily_stats = {
        row['day']: row
        for row in (
            attempts_qs
            .filter(created_at__date__gte=start, created_at__date__lte=end)
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(
                avg_score=Avg('score'),
                best_score=Max('score'),
                count=Count('uuid'),
            )
        )
    }

    labels, avg_scores, best_scores, counts = [], [], [], []
    span = (end - start).days + 1
    use_weekly = span > 31

    if use_weekly:
        cursor = start
        while cursor <= end:
            bucket_end = min(cursor + timedelta(days=6), end)
            bucket_attempts = attempts_qs.filter(
                created_at__date__gte=cursor,
                created_at__date__lte=bucket_end,
            )
            agg = bucket_attempts.aggregate(
                avg_score=Avg('score'),
                best_score=Max('score'),
                count=Count('uuid'),
            )
            labels.append(cursor.strftime('%d %b'))
            avg_scores.append(round(agg['avg_score'] or 0, 1))
            best_scores.append(agg['best_score'] or 0)
            counts.append(agg['count'] or 0)
            cursor = bucket_end + timedelta(days=1)
    else:
        for i in range(span):
            d = start + timedelta(days=i)
            labels.append(d.strftime('%a') if span <= 14 else d.strftime('%d %b'))
            row = daily_stats.get(d)
            if row:
                avg_scores.append(round(row['avg_score'] or 0, 1))
                best_scores.append(row['best_score'] or 0)
                counts.append(row['count'])
            else:
                avg_scores.append(0)
                best_scores.append(0)
                counts.append(0)

    current_avg = attempts_qs.filter(
        created_at__date__gte=start,
        created_at__date__lte=end,
    ).aggregate(v=Avg('score'))['v'] or 0
    prev_avg = attempts_qs.filter(
        created_at__date__gte=prev_start,
        created_at__date__lte=prev_end,
    ).aggregate(v=Avg('score'))['v'] or 0

    if prev_avg:
        trend_pct = round(((current_avg - prev_avg) / prev_avg) * 100, 1)
    elif current_avg:
        trend_pct = 100.0
    else:
        trend_pct = 0.0

    return {
        'labels': labels,
        'avg_scores': avg_scores,
        'best_scores': best_scores,
        'counts': counts,
        'trend_pct': abs(trend_pct),
        'trend_up': trend_pct >= 0,
        'period_label': f'{start.strftime("%b %d")} – {end.strftime("%b %d, %Y")}',
    }


GRADE_SLUG_ORDER = [
    'play-group', 'pp1', 'pp2',
    'grade-1', 'grade-2', 'grade-3', 'grade-4', 'grade-5', 'grade-6',
    'grade-7', 'grade-8', 'grade-9', 'grade-10', 'grade-11', 'grade-12',
]


def _grade_sort_key(grade):
    try:
        return GRADE_SLUG_ORDER.index(grade.slug)
    except ValueError:
        return 999


def _get_grade_filter_options(student):
    """Grades the learner can view: current grade and all previous grades."""
    from subjects.models import GradeLevel

    all_grades = sorted(GradeLevel.objects.all(), key=_grade_sort_key)
    if not student.grade_level_id:
        return all_grades

    student_index = _grade_sort_key(student.grade_level)
    return [grade for grade in all_grades if _grade_sort_key(grade) <= student_index]


def _resolve_subject_grade_filter(student, grade_slug):
    """Pick the grade for the subject breakdown (defaults to learner's grade)."""
    from subjects.models import GradeLevel

    options = _get_grade_filter_options(student)
    if not options:
        return None, options

    by_slug = {grade.slug: grade for grade in options}
    if grade_slug and grade_slug in by_slug:
        return by_slug[grade_slug], options

    if student.grade_level_id:
        for grade in options:
            if grade.pk == student.grade_level_id:
                return grade, options

    return options[-1], options


def _build_grade_subject_breakdown(attempts_qs, grade_level):
    """List every subject in a grade with attempt stats (0 when none)."""
    from subjects.models import Subject

    if not grade_level:
        return []

    grade_attempts = attempts_qs.filter(
        quiz__subject__grade_level_id=grade_level.pk,
        quiz__subject__isnull=False,
    )

    stats_by_subject = {
        row['quiz__subject_id']: row
        for row in grade_attempts
        .values('quiz__subject_id', 'quiz__subject__name')
        .annotate(attempts=Count('uuid'), avg_score=Avg('score'), best_score=Max('score'))
    }

    breakdown = []
    for subject in Subject.objects.filter(
        grade_level=grade_level,
        is_active=True,
    ).order_by('name'):
        stats = stats_by_subject.get(subject.pk)
        breakdown.append({
            'subject_id': subject.pk,
            'quiz__subject__name': subject.name,
            'attempts': stats['attempts'] if stats else 0,
            'avg_score': stats['avg_score'] if stats and stats['avg_score'] is not None else 0,
            'best_score': stats['best_score'] if stats else 0,
        })

    breakdown.sort(key=lambda row: (-row['avg_score'], row['quiz__subject__name']))
    return breakdown


def _build_subject_score_chart(subject_breakdown, selected_grade):
    """Chart data: avg & best score per subject in the selected grade."""
    rows = sorted(subject_breakdown, key=lambda row: row['quiz__subject__name'])
    return {
        'labels': [row['quiz__subject__name'] for row in rows],
        'avg_scores': [round(row['avg_score'] or 0, 1) for row in rows],
        'best_scores': [row['best_score'] or 0 for row in rows],
        'counts': [row['attempts'] for row in rows],
        'period_label': selected_grade.name if selected_grade else 'No grade assigned',
    }


def _build_student_analytics_context(student, grade_slug=None, filters=None, calendar_month=None):
    """Shared analytics context for guardian and admin student views."""
    from core.models import UserAttempts

    from .dashboard_filters import (
        build_analytics_summary,
        chart_days_for_filters,
        parse_dashboard_filters,
    )

    if filters is None:
        filters = parse_dashboard_filters(type('R', (), {'GET': {}})())

    base_qs = (
        UserAttempts.objects
        .filter(student=student, is_active=True)
        .select_related('quiz', 'quiz__subject', 'quiz__strand', 'quiz__sub_strand')
    )

    analytics_summary = build_analytics_summary(base_qs, filters)
    attempts_qs = analytics_summary.pop('attempts_qs')
    period_label = analytics_summary.pop('period_label')

    selected_grade, grade_filter_options = _resolve_subject_grade_filter(student, grade_slug)
    subject_breakdown = _build_grade_subject_breakdown(attempts_qs, selected_grade)
    from .subject_perf_cards import build_subject_performance_cards

    subject_perf_cards = build_subject_performance_cards(attempts_qs, subject_breakdown)
    subject_score_chart = _build_subject_score_chart(subject_breakdown, selected_grade)
    subject_score_chart['period_label'] = (
        f'{selected_grade.name} · {period_label}' if selected_grade else period_label
    )

    from achievements.services import build_achievements_context, evaluate_student_achievements

    evaluate_student_achievements(student)
    achievements = build_achievements_context(student)

    from .learner_exam_calendar import build_exam_activity_calendar, parse_calendar_month

    cal_year, cal_month = parse_calendar_month(calendar_month)
    exam_activity_calendar = build_exam_activity_calendar(student, cal_year, cal_month)

    cal_nav_params = {}
    if grade_slug:
        cal_nav_params['grade'] = grade_slug
    calendar_query_base = urlencode(cal_nav_params)

    from .pathway_suggestions import build_pathway_suggestions

    pathway_suggestions = build_pathway_suggestions(student, grade_level=selected_grade)

    from .discipline_clusters import build_discipline_cluster_cards

    discipline_cluster_cards = build_discipline_cluster_cards(attempts_qs, selected_grade)

    chart_days = chart_days_for_filters(filters)
    chart_range = None
    if filters.get('month'):
        from .dashboard_filters import month_date_range
        chart_range = month_date_range(filters['month'])

    return {
        'student': student,
        'analytics': analytics_summary,
        'analytics_period_label': period_label,
        'subject_breakdown': subject_breakdown,
        'subject_perf_cards': subject_perf_cards,
        'selected_grade': selected_grade,
        'grade_filter_options': grade_filter_options,
        'subject_score_chart': subject_score_chart,
        'recent_attempts': attempts_qs.order_by('-created_at')[:10],
        'attempt_chart': _build_attempt_score_chart(
            days=chart_days,
            student=student,
            date_range=chart_range,
        ),
        'achievements': achievements,
        'exam_activity_calendar': exam_activity_calendar,
        'calendar_query_base': calendar_query_base,
        'pathway_suggestions': pathway_suggestions,
        'discipline_cluster_cards': discipline_cluster_cards,
    }


@login_required(login_url='accounts:signin')
def student_subject_progress_view(request, student_uuid, subject_id):
    """Strand and sub-strand test progress for a learner in one subject."""
    from subjects.models import Subject

    from .learner_access import user_can_view_learner
    from .progress import build_subject_strand_progress

    student = get_object_or_404(Student.objects.select_related('grade_level'), uuid=student_uuid)
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        pk=subject_id,
        is_active=True,
    )

    if not user_can_view_learner(request.user, student):
        messages.error(request, "You don't have permission to view this learner's progress.")
        return redirect('accounts:guardian_dashboard')

    progress = build_subject_strand_progress(student, subject)
    if request.user.is_superuser:
        back_url = reverse('accounts:student_analytics', kwargs={'student_uuid': student.uuid})
    else:
        back_url = f"{reverse('accounts:guardian_dashboard')}?{urlencode({'student': str(student.uuid)})}"
    context = {
        'student': student,
        'subject': subject,
        'progress': progress,
        'back_url': back_url,
    }
    return render(request, 'accounts/student_subject_progress.html', context)


@login_required(login_url='accounts:signin')
def student_analytics_view(request, student_uuid):
    """
    Detailed analytics for a student.
    Guardians may only view linked students; admins may view any student.
    """
    from .learner_access import user_can_view_learner

    student = get_object_or_404(Student.objects.select_related('grade_level'), uuid=student_uuid)

    grade_slug = request.GET.get('grade', '').strip() or None

    if not user_can_view_learner(request.user, student):
        messages.error(request, "You don't have permission to view this student's analytics.")
        return redirect('accounts:guardian_dashboard')

    if request.user.is_platform_admin:
        context = _build_student_analytics_context(
            student,
            grade_slug=grade_slug,
            calendar_month=request.GET.get('cal_month', '').strip() or None,
        )
        context['lifecycle_url'] = reverse(
            'accounts:admin_student_lifecycle',
            kwargs={'student_uuid': student.uuid},
        )
        context['can_manage_lifecycle'] = True
        context['student_inactive'] = not student.is_active
        context['student_deleted_at'] = student.deleted_at
        return render(request, 'accounts/admin_student_analytics.html', context)

    params = {'student': str(student.uuid)}
    if grade_slug:
        params['grade'] = grade_slug
    return redirect(f"{reverse('accounts:guardian_dashboard')}?{urlencode(params)}")


@login_required(login_url='accounts:signin')
def admin_dashboard_view(request):
    """
    Platform admin dashboard: user/student stats, curriculum counts,
    and quick links to manage all related models in Django admin.
    """
    from core.models import Quiz, Question, UserAttempts
    from subjects.models import (
        GradeLevel, Discipline, Subject, Strand, SubStrand,
        StrandObjective, SubStrandObjective,
    )

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    users_by_role = {
        role.value: MyUser.objects.filter(role=role.value).count()
        for role in Role
    }
    total_users = MyUser.objects.count()
    active_users = MyUser.objects.filter(is_active=True).count()
    total_students = Student.objects.count()
    linked_student_links = LinkedStudents.objects.count()

    curriculum_counts = {
        'grade_levels': GradeLevel.objects.count(),
        'disciplines': Discipline.objects.count(),
        'subjects': Subject.objects.filter(is_active=True).count(),
        'strands': Strand.objects.filter(is_active=True).count(),
        'sub_strands': SubStrand.objects.filter(is_active=True).count(),
        'strand_objectives': StrandObjective.objects.filter(is_active=True).count(),
        'sub_strand_objectives': SubStrandObjective.objects.filter(is_active=True).count(),
    }

    from subjects.curriculum_progress import build_subjects_exams_ready_summary

    active_subject_ids = list(
        Subject.objects.filter(is_active=True).values_list('pk', flat=True)
    )
    exams_ready_summary = build_subjects_exams_ready_summary(active_subject_ids)
    ready_total = exams_ready_summary['subjects_exams_ready_total']
    ready_count = exams_ready_summary['subjects_exams_ready_count']

    content_counts = {
        'quizzes': Quiz.objects.filter(is_active=True).count(),
        'questions': Question.objects.filter(is_active=True).count(),
        'attempts': UserAttempts.objects.filter(is_active=True).count(),
        'completed_attempts': UserAttempts.objects.filter(is_active=True, is_complete=True).count(),
        **exams_ready_summary,
        'subjects_exams_ready_display': f"{exams_ready_summary['subjects_exams_ready_pct']}%",
        'subjects_exams_ready_footer_unit': f'of {ready_total} subjects',
    }

    users_paginator = Paginator(
        _get_admin_users_queryset(),
        ADMIN_DASHBOARD_TABLE_PAGE_SIZE,
    )
    students_paginator = Paginator(
        _get_admin_students_queryset(),
        ADMIN_DASHBOARD_TABLE_PAGE_SIZE,
    )
    users_page = users_paginator.get_page(request.GET.get('users_page'))
    students_page = students_paginator.get_page(request.GET.get('students_page'))
    attempt_chart = _build_attempt_score_chart()

    context = {
        'admin_user': request.user,
        'user_stats': {
            'total': total_users,
            'active': active_users,
            'guardians': users_by_role.get(Role.GUARDIAN.value, 0),
            'teachers': users_by_role.get(Role.TEACHER.value, 0),
            'partners': users_by_role.get(Role.PARTNER.value, 0),
            'referrals': users_by_role.get(Role.REFERRAL.value, 0),
            'admins': users_by_role.get(Role.ADMIN.value, 0),
        },
        'student_stats': {
            'total': total_students,
            'linked': linked_student_links,
        },
        'curriculum_counts': curriculum_counts,
        'curriculum_max': max(
            curriculum_counts['grade_levels'],
            curriculum_counts['disciplines'],
            curriculum_counts['subjects'],
            curriculum_counts['strands'],
            curriculum_counts['sub_strands'],
            1,
        ),
        'activity_max': max(
            total_users,
            active_users,
            total_students,
            content_counts['subjects_exams_ready_total'],
            content_counts['attempts'],
            1,
        ),
        'content_counts': content_counts,
        'users_page': users_page,
        'students_page': students_page,
        'users_pagination_extra': _pagination_extra_params(request, ['users_page']),
        'students_pagination_extra': _pagination_extra_params(request, ['students_page']),
        'attempt_chart': attempt_chart,
        'django_admin_url': reverse('admin:index'),
        'curriculum_urls': {
            'grade_levels': reverse('subjects:grade_level_list'),
            'disciplines': reverse('subjects:discipline_list'),
            'subjects': reverse('subjects:subject_list'),
        },
    }
    return render(request, 'accounts/admin_dashboard.html', context)


@login_required(login_url='accounts:signin')
@require_http_methods(['GET', 'POST'])
def admin_database_backup_view(request):
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    if request.method == 'POST':
        try:
            backup_file, extension = create_database_backup()
        except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            logger.exception('Database backup failed for admin %s', request.user.pk)
            messages.error(
                request,
                'The database backup could not be created. Check the server logs and database backup tools.',
            )
        else:
            timestamp = timezone.now().strftime('%Y%m%d-%H%M%S')
            response = FileResponse(
                backup_file,
                as_attachment=True,
                filename=f'soma-smart-database-{timestamp}.{extension}',
            )
            response['Cache-Control'] = 'private, no-store'
            return response

    return render(request, 'accounts/admin_database_backup.html', {
        'database_engine': connections['default'].vendor,
    })


@login_required(login_url='accounts:signin')
def admin_action_logs_view(request):
    """Paginated audit log of user actions."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from datetime import datetime, time

    from django.utils.dateparse import parse_date

    from accounts.audit_display import LOG_CATEGORY_CHOICES, filter_queryset_by_category
    from accounts.audit_grouping import build_activity_display_items, detail_ids_query
    from accounts.models import MyUser, UserActionLog

    search = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    user_id = request.GET.get('user', '').strip()
    date_from = parse_date(request.GET.get('date_from', '').strip() or '')
    date_to = parse_date(request.GET.get('date_to', '').strip() or '')

    logs_qs = (
        UserActionLog.objects.select_related('user')
        .exclude(verb='request')
        .order_by('-created_at')
    )
    if search:
        logs_qs = logs_qs.filter(
            Q(actor_label__icontains=search)
            | Q(action__icontains=search)
            | Q(object_repr__icontains=search)
            | Q(object_id__icontains=search)
            | Q(object_type__icontains=search)
            | Q(request_path__icontains=search)
        )
    if user_id.isdigit():
        logs_qs = logs_qs.filter(user_id=int(user_id))
    if date_from:
        logs_qs = logs_qs.filter(created_at__gte=datetime.combine(date_from, time.min))
    if date_to:
        logs_qs = logs_qs.filter(created_at__lte=datetime.combine(date_to, time.max))
    logs_qs = filter_queryset_by_category(logs_qs, category)

    display_items = build_activity_display_items(logs_qs)
    page_obj = Paginator(display_items, 20).get_page(request.GET.get('page'))

    activity_rows = []
    for item in page_obj.object_list:
        row = dict(item['row'])
        row['is_batch'] = item['kind'] == 'batch'
        row['batch_count'] = item.get('count')
        if item['kind'] == 'batch':
            row['detail_url'] = (
                f"{reverse('accounts:admin_action_log_batch')}?ids={detail_ids_query(item['log_ids'])}"
            )
        else:
            row['detail_url'] = reverse(
                'accounts:admin_action_log_detail',
                kwargs={'log_id': item['log_id']},
            )
        activity_rows.append(row)

    performer_choices = (
        MyUser.objects.filter(action_logs__isnull=False)
        .distinct()
        .order_by('first_name', 'last_name')[:100]
    )

    return render(request, 'accounts/admin_action_logs.html', {
        'page_obj': page_obj,
        'activity_rows': activity_rows,
        'search': search,
        'category': category,
        'category_choices': LOG_CATEGORY_CHOICES,
        'user_id': user_id,
        'date_from': request.GET.get('date_from', '').strip(),
        'date_to': request.GET.get('date_to', '').strip(),
        'performer_choices': performer_choices,
        'pagination_extra': _pagination_extra_params(request, ['page']),
        'django_admin_url': reverse('admin:accounts_useractionlog_changelist'),
    })


@login_required(login_url='accounts:signin')
def admin_site_visits_view(request):
    """Platform admin view for site analytics: page visits, most visited pages, IP grouping, and bot exclusion."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from datetime import datetime, time
    from django.db.models import Min
    from django.utils.dateparse import parse_date

    from accounts.models import SiteVisit
    from accounts.visit_tracking import parse_browser_os, suspicious_request_reason

    search = request.GET.get('q', '').strip()
    ip_filter = request.GET.get('ip', '').strip()
    bot_filter = request.GET.get('bot', 'exclude').strip().lower()
    if bot_filter not in ('exclude', 'all', 'only'):
        bot_filter = 'exclude'

    staff_filter = request.GET.get('staff', 'exclude').strip().lower()
    if staff_filter not in ('exclude', 'all'):
        staff_filter = 'exclude'

    period = request.GET.get('period', 'all').strip().lower()
    date_from_str = request.GET.get('date_from', '').strip()
    date_to_str = request.GET.get('date_to', '').strip()
    active_tab = request.GET.get('tab', 'overview').strip().lower()
    if active_tab not in ('overview', 'pages', 'ips', 'ledger', 'security'):
        active_tab = 'overview'

    base_qs = SiteVisit.objects.all().select_related('user')
    if staff_filter == 'exclude':
        base_qs = base_qs.exclude(
            Q(user__is_staff=True) | Q(user__is_superuser=True)
        )

    now = timezone.now()
    date_from = parse_date(date_from_str) if date_from_str else None
    date_to = parse_date(date_to_str) if date_to_str else None

    if date_from and date_to:
        period_qs = base_qs.filter(
            created_at__gte=datetime.combine(date_from, time.min, tzinfo=timezone.get_current_timezone()),
            created_at__lte=datetime.combine(date_to, time.max, tzinfo=timezone.get_current_timezone()),
        )
    elif period == 'today':
        today_date = timezone.localdate()
        period_qs = base_qs.filter(created_at__date=today_date)
    elif period == '7d':
        period_qs = base_qs.filter(created_at__gte=now - timedelta(days=7))
    elif period == '30d':
        period_qs = base_qs.filter(created_at__gte=now - timedelta(days=30))
    else:
        period = 'all'
        period_qs = base_qs

    total_period_visits = period_qs.count()
    total_bot_visits = period_qs.filter(is_bot=True).count()
    total_human_visits = total_period_visits - total_bot_visits
    bot_pct = round((total_bot_visits / total_period_visits * 100), 1) if total_period_visits else 0

    if bot_filter == 'only':
        filtered_qs = period_qs.filter(is_bot=True)
    elif bot_filter == 'all':
        filtered_qs = period_qs
    else:
        filtered_qs = period_qs.filter(is_bot=False)

    if search:
        filtered_qs = filtered_qs.filter(
            Q(path__icontains=search)
            | Q(ip_address__icontains=search)
            | Q(bot_name__icontains=search)
            | Q(user__phone__icontains=search)
            | Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
        )

    if ip_filter:
        filtered_qs = filtered_qs.filter(ip_address=ip_filter)

    filtered_total_visits = filtered_qs.count()
    unique_ips_count = filtered_qs.values('ip_address').distinct().count()
    unique_pages_count = filtered_qs.values('path').distinct().count()

    pages_agg = (
        filtered_qs.values('path')
        .annotate(
            visits=Count('id'),
            unique_ips=Count('ip_address', distinct=True),
            last_visited=Max('created_at'),
        )
        .order_by('-visits')
    )
    pages_list = []
    for rank, p in enumerate(pages_agg[:100], start=1):
        share_pct = round((p['visits'] / filtered_total_visits * 100), 1) if filtered_total_visits else 0
        pages_list.append({
            'rank': rank,
            'path': p['path'],
            'visits': p['visits'],
            'unique_ips': p['unique_ips'],
            'share_pct': share_pct,
            'last_visited': p['last_visited'],
        })

    ip_agg = (
        filtered_qs.values('ip_address')
        .annotate(
            visits=Count('id'),
            unique_pages=Count('path', distinct=True),
            first_seen=Min('created_at'),
            last_seen=Max('created_at'),
        )
        .order_by('-visits')
    )
    ip_page_obj = Paginator(ip_agg, 25).get_page(request.GET.get('ip_page') or 1)

    ip_list_enriched = []
    for row in ip_page_obj.object_list:
        ip_addr = row['ip_address']
        latest_visit = (
            filtered_qs.filter(ip_address=ip_addr)
            .select_related('user')
            .order_by('-created_at')
            .first()
        )
        user_label = (
            (getattr(latest_visit.user, 'full_name', '') or getattr(latest_visit.user, 'phone', ''))
            if (latest_visit and latest_visit.user)
            else 'Guest'
        )
        device_label = parse_browser_os(latest_visit.user_agent) if latest_visit else 'Unknown'
        bot_label = latest_visit.bot_name if (latest_visit and latest_visit.is_bot) else ''

        ip_list_enriched.append({
            'ip_address': ip_addr or 'Unknown',
            'visits': row['visits'],
            'unique_pages': row['unique_pages'],
            'first_seen': row['first_seen'],
            'last_seen': row['last_seen'],
            'user_label': user_label,
            'user_obj': latest_visit.user if latest_visit else None,
            'device_label': device_label,
            'bot_label': bot_label,
            'share_pct': round((row['visits'] / filtered_total_visits * 100), 1) if filtered_total_visits else 0,
        })

    ledger_qs = filtered_qs.select_related('user').order_by('-created_at')
    ledger_page_obj = Paginator(ledger_qs, 30).get_page(request.GET.get('page') or 1)

    for item in ledger_page_obj.object_list:
        item.device_display = parse_browser_os(item.user_agent)

    # Surface likely scanner probes and access-denied requests. Include bots here
    # by design; scanner user agents are usually bots. This is a heuristic view.
    security_events = []
    for visit in period_qs.select_related('user').order_by('-created_at')[:5000]:
        reason = suspicious_request_reason(visit.path, visit.method, visit.status_code)
        if reason and (not search or any(search.lower() in str(value or '').lower() for value in (
            visit.path, visit.ip_address, visit.bot_name,
            getattr(visit.user, 'phone', ''),
        ))) and (not ip_filter or visit.ip_address == ip_filter):
            visit.security_reason = reason
            visit.device_display = parse_browser_os(visit.user_agent)
            security_events.append(visit)
    security_page_obj = Paginator(security_events, 30).get_page(request.GET.get('security_page') or 1)

    return render(request, 'accounts/admin_site_visits.html', {
        'filtered_total_visits': filtered_total_visits,
        'unique_ips_count': unique_ips_count,
        'unique_pages_count': unique_pages_count,
        'total_period_visits': total_period_visits,
        'total_bot_visits': total_bot_visits,
        'total_human_visits': total_human_visits,
        'bot_pct': bot_pct,
        'search': search,
        'ip_filter': ip_filter,
        'bot_filter': bot_filter,
        'staff_filter': staff_filter,
        'period': period,
        'date_from': date_from_str,
        'date_to': date_to_str,
        'active_tab': active_tab,
        'pages_list': pages_list,
        'top_pages_preview': pages_list[:8],
        'ip_page_obj': ip_page_obj,
        'ip_list_enriched': ip_list_enriched,
        'top_ips_preview': ip_list_enriched[:8],
        'ledger_page_obj': ledger_page_obj,
        'security_page_obj': security_page_obj,
        'security_events_count': len(security_events),
        'pagination_extra': _pagination_extra_params(request, ['page']),
        'ip_pagination_extra': _pagination_extra_params(request, ['ip_page']),
        'django_admin_url': reverse('admin:accounts_sitevisit_changelist'),
    })


@login_required(login_url='accounts:signin')
def admin_ssh_attempts_view(request):
    """Platform admin dashboard for SSH authentication attempts on this VPS."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from collections import Counter
    from .ssh_audit import SSHAuditUnavailable, load_ssh_events

    period = request.GET.get('period', '7d').strip().lower()
    if period not in ('24h', '7d', '30d'):
        period = '7d'
    search = request.GET.get('q', '').strip()[:100]
    outcome_filter = request.GET.get('outcome', 'all').strip().lower()
    if outcome_filter not in ('all', 'failed', 'accepted'):
        outcome_filter = 'all'

    events = []
    unavailable_message = ''
    try:
        all_events = load_ssh_events()
    except SSHAuditUnavailable as exc:
        all_events = []
        unavailable_message = str(exc)

    now = timezone.now()
    cutoff = now - timedelta(hours=24) if period == '24h' else now - timedelta(days=int(period[:-1]))
    for event in all_events:
        if event['timestamp'] < cutoff:
            continue
        if outcome_filter != 'all' and event['outcome'] != outcome_filter:
            continue
        if search and not any(search.lower() in str(event[key]).lower() for key in (
            'ip_address', 'username', 'method', 'outcome', 'message',
        )):
            continue
        events.append(event)

    failures = [event for event in events if event['outcome'] == 'failed']
    accepted = [event for event in events if event['outcome'] == 'accepted']
    top_ips = Counter(event['ip_address'] for event in failures).most_common(10)
    top_users = Counter(event['username'] for event in failures).most_common(10)
    return render(request, 'accounts/admin_ssh_attempts.html', {
        'period': period,
        'search': search,
        'outcome_filter': outcome_filter,
        'failed_count': len(failures),
        'accepted_count': len(accepted),
        'unique_failed_ips': len({event['ip_address'] for event in failures}),
        'invalid_user_count': sum(1 for event in failures if event['invalid_user']),
        'top_ips': top_ips,
        'top_users': top_users,
        'events': events[:200],
        'total_events': len(events),
        'unavailable_message': unavailable_message,
    })


@login_required(login_url='accounts:signin')
def admin_errors_view(request):
    """Search, inspect, resolve, reopen, and remove persisted application errors."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from datetime import datetime, time
    from django.utils.dateparse import parse_date
    from core.models import ApplicationErrorLog

    if request.method == 'POST':
        action = request.POST.get('action', '')
        ids = request.POST.getlist('selected_errors')[:100]
        queryset = ApplicationErrorLog.objects.filter(reference__in=ids)
        if action == 'resolve':
            updated = queryset.update(is_resolved=True, resolved_at=timezone.now(), resolved_by=request.user)
            messages.success(request, f'Marked {updated} error log(s) resolved.')
        elif action == 'reopen':
            updated = queryset.update(is_resolved=False, resolved_at=None, resolved_by=None)
            messages.success(request, f'Reopened {updated} error log(s).')
        elif action == 'delete':
            deleted, _ = queryset.delete()
            messages.success(request, f'Deleted {deleted} selected error log(s).')
        else:
            messages.error(request, 'Choose a valid action and at least one error log.')
        query = request.GET.urlencode()
        return redirect(f'{reverse("accounts:admin_errors")}?{query}' if query else 'accounts:admin_errors')

    search = request.GET.get('q', '').strip()[:160]
    status_filter = request.GET.get('status', 'all').strip()
    resolved_filter = request.GET.get('resolved', 'open').strip()
    date_from_str = request.GET.get('date_from', '').strip()
    date_to_str = request.GET.get('date_to', '').strip()
    logs = ApplicationErrorLog.objects.select_related('user', 'resolved_by')
    if status_filter == '5xx':
        logs = logs.filter(status_code__gte=500)
    elif status_filter == '4xx':
        logs = logs.filter(status_code__gte=400, status_code__lt=500)
    else:
        status_filter = 'all'
    if resolved_filter == 'open':
        logs = logs.filter(is_resolved=False)
    elif resolved_filter == 'resolved':
        logs = logs.filter(is_resolved=True)
    else:
        resolved_filter = 'all'
    if search:
        search_filter = (
            Q(path__icontains=search)
            | Q(source__icontains=search)
            | Q(exception_type__icontains=search)
            | Q(message__icontains=search)
            | Q(user_label__icontains=search)
            | Q(user__phone__icontains=search)
            | Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
        )
        from uuid import UUID
        try:
            search_filter |= Q(reference=UUID(search))
        except (ValueError, TypeError, AttributeError):
            pass
        logs = logs.filter(search_filter)
    date_from = parse_date(date_from_str) if date_from_str else None
    date_to = parse_date(date_to_str) if date_to_str else None
    if date_from:
        logs = logs.filter(created_at__gte=datetime.combine(
            date_from, time.min, tzinfo=timezone.get_current_timezone(),
        ))
    if date_to:
        logs = logs.filter(created_at__lte=datetime.combine(
            date_to, time.max, tzinfo=timezone.get_current_timezone(),
        ))

    all_logs = ApplicationErrorLog.objects.all()
    page_obj = Paginator(logs.order_by('-created_at'), 30).get_page(request.GET.get('page'))
    today = timezone.localdate()
    context = {
        'page_obj': page_obj,
        'search': search,
        'status_filter': status_filter,
        'resolved_filter': resolved_filter,
        'date_from': date_from_str,
        'date_to': date_to_str,
        'pagination_extra': _pagination_extra_params(request, ['page']),
        'total_errors': all_logs.count(),
        'open_errors': all_logs.filter(is_resolved=False).count(),
        'errors_today': all_logs.filter(created_at__date=today).count(),
        'server_errors': all_logs.filter(status_code__gte=500).count(),
    }
    return render(request, 'accounts/admin_errors.html', context)


@login_required(login_url='accounts:signin')
def admin_error_detail_view(request, error_reference):
    """View one error's diagnostic record and update its resolution state."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import ApplicationErrorLog
    error_log = get_object_or_404(
        ApplicationErrorLog.objects.select_related('user', 'resolved_by'),
        reference=error_reference,
    )
    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'resolve':
            error_log.is_resolved = True
            error_log.resolved_at = timezone.now()
            error_log.resolved_by = request.user
            error_log.resolution_note = request.POST.get('resolution_note', '').strip()[:5000]
            error_log.save(update_fields=[
                'is_resolved', 'resolved_at', 'resolved_by', 'resolution_note',
            ])
            messages.success(request, 'Error marked as resolved.')
        elif action == 'reopen':
            error_log.is_resolved = False
            error_log.resolved_at = None
            error_log.resolved_by = None
            error_log.save(update_fields=['is_resolved', 'resolved_at', 'resolved_by'])
            messages.success(request, 'Error reopened.')
        elif action == 'delete':
            error_log.delete()
            messages.success(request, 'Error log deleted.')
            return redirect('accounts:admin_errors')
        return redirect('accounts:admin_error_detail', error_reference=error_reference)
    return render(request, 'accounts/admin_error_detail.html', {'error_log': error_log})


@login_required(login_url='accounts:signin')
def admin_finance_view(request):
    """Financial overview restricted to Django staff superusers."""
    if not (request.user.is_authenticated and request.user.is_staff and request.user.is_superuser):
        messages.error(request, "You don't have permission to view the finance dashboard.")
        return redirect('core:landing')

    from decimal import Decimal
    from subscriptions.models import GuestDemoPayment, Payment

    period = request.GET.get('period', '12m').strip().lower()
    if period not in {'30d', '90d', '12m', 'all'}:
        period = '12m'

    now = timezone.now()
    if period == '30d':
        start = now - timedelta(days=29)
    elif period == '90d':
        start = now - timedelta(days=89)
    elif period == '12m':
        start = now - timedelta(days=365)
    else:
        start = None

    subscription_qs = Payment.objects.all()
    guest_qs = GuestDemoPayment.objects.all()
    if start:
        subscription_qs = subscription_qs.filter(created_at__gte=start)
        guest_qs = guest_qs.filter(created_at__gte=start)

    success = Payment.Status.SUCCESS
    pending = Payment.Status.PENDING
    failed_statuses = [Payment.Status.FAILED, Payment.Status.CANCELLED]

    def summarize(queryset):
        data = queryset.aggregate(
            total=Count('pk'),
            successful=Count('pk', filter=Q(status=success)),
            pending=Count('pk', filter=Q(status=pending)),
            failed=Count('pk', filter=Q(status__in=failed_statuses)),
            revenue=Sum('amount_kes', filter=Q(status=success)),
            average=Avg('amount_kes', filter=Q(status=success)),
        )
        data['revenue'] = data['revenue'] or Decimal('0.00')
        data['average'] = data['average'] or Decimal('0.00')
        return data

    subscription_stats = summarize(subscription_qs)
    guest_stats = summarize(guest_qs)
    stats = {
        key: subscription_stats[key] + guest_stats[key]
        for key in ('total', 'successful', 'pending', 'failed', 'revenue')
    }
    stats['average'] = (
        stats['revenue'] / stats['successful'] if stats['successful'] else Decimal('0.00')
    )
    stats['success_rate'] = round(stats['successful'] / stats['total'] * 100, 1) if stats['total'] else 0

    source_total_revenue = stats['revenue'] or Decimal('0.00')
    source_rows = [
        {
            'label': 'Subscriptions',
            'count': subscription_stats['successful'],
            'revenue': subscription_stats['revenue'],
            'share': round(float(subscription_stats['revenue'] / source_total_revenue * 100), 1)
            if source_total_revenue else 0,
            'tone': 'blue',
        },
        {
            'label': 'Guest exams',
            'count': guest_stats['successful'],
            'revenue': guest_stats['revenue'],
            'share': round(float(guest_stats['revenue'] / source_total_revenue * 100), 1)
            if source_total_revenue else 0,
            'tone': 'green',
        },
    ]

    plan_totals = {}
    for queryset in (subscription_qs, guest_qs):
        rows = queryset.values('plan_id', 'plan__name').annotate(
            attempts=Count('pk'),
            successful=Count('pk', filter=Q(status=success)),
            pending_count=Count('pk', filter=Q(status=pending)),
            failed_count=Count('pk', filter=Q(status__in=failed_statuses)),
            revenue=Sum('amount_kes', filter=Q(status=success)),
        )
        for row in rows:
            item = plan_totals.setdefault(row['plan_id'], {
                'name': row['plan__name'], 'attempts': 0, 'successful': 0,
                'pending': 0, 'failed': 0, 'revenue': Decimal('0.00'),
            })
            item['attempts'] += row['attempts']
            item['successful'] += row['successful']
            item['pending'] += row['pending_count']
            item['failed'] += row['failed_count']
            item['revenue'] += row['revenue'] or Decimal('0.00')
    plan_rows = sorted(plan_totals.values(), key=lambda item: item['revenue'], reverse=True)[:8]
    top_plan_revenue = max((row['revenue'] for row in plan_rows), default=Decimal('0.00'))
    for row in plan_rows:
        row['bar_pct'] = round(float(row['revenue'] / top_plan_revenue * 100), 1) if top_plan_revenue else 0

    daily = period in {'30d', '90d'}
    bucket_start = start or (now - timedelta(days=365))
    truncation = TruncDate('created_at') if daily else TruncMonth('created_at')
    trend_totals = {}
    for queryset in (subscription_qs, guest_qs):
        trend_qs = queryset.filter(
            created_at__gte=bucket_start,
            status=success,
        ).annotate(bucket=truncation).values('bucket').annotate(
            revenue=Sum('amount_kes'), count=Count('pk'),
        )
        for row in trend_qs:
            bucket = row['bucket']
            if hasattr(bucket, 'date'):
                bucket = bucket.date()
            item = trend_totals.setdefault(bucket, {'revenue': Decimal('0.00'), 'count': 0})
            item['revenue'] += row['revenue'] or Decimal('0.00')
            item['count'] += row['count']

    if daily:
        start_date = timezone.localtime(bucket_start).date()
        date_keys = [start_date + timedelta(days=index) for index in range((timezone.localdate() - start_date).days + 1)]
    else:
        local_today = timezone.localdate()
        current_month = local_today.replace(day=1)
        first_month = timezone.localtime(bucket_start).date().replace(day=1)
        month_keys = []
        cursor = first_month
        while cursor <= current_month:
            month_keys.append(cursor)
            cursor = cursor.replace(year=cursor.year + (cursor.month == 12), month=(cursor.month % 12) + 1)
        date_keys = month_keys

    max_revenue = max((trend_totals.get(key, {}).get('revenue', Decimal('0.00')) for key in date_keys), default=Decimal('0.00'))
    max_count = max((trend_totals.get(key, {}).get('count', 0) for key in date_keys), default=0)
    trend = []
    for index, key in enumerate(date_keys):
        item = trend_totals.get(key, {'revenue': Decimal('0.00'), 'count': 0})
        x = 48 + (index * (704 / max(len(date_keys) - 1, 1)))
        revenue = item['revenue']
        bar_height = (item['count'] / max_count * 125) if max_count else 0
        revenue_y = 160 - (float(revenue / max_revenue) * 125) if max_revenue else 160
        trend.append({
            'label': key.strftime('%d %b' if daily else '%b %y'),
            'revenue': revenue,
            'count': item['count'],
            'x': round(x, 1),
            'bar_x': round(x - 7, 1),
            'bar_y': round(160 - bar_height, 1),
            'bar_height': round(bar_height, 1),
            'revenue_y': round(revenue_y, 1),
        })
    trend_points = ' '.join(f"{point['x']},{point['revenue_y']}" for point in trend)

    recent = []
    for payment in subscription_qs.select_related('user', 'plan').order_by('-created_at')[:8]:
        recent.append({'kind': 'Subscription', 'payment': payment, 'payer': payment.user.get_full_name() or payment.user.phone})
    for payment in guest_qs.select_related('plan').order_by('-created_at')[:8]:
        recent.append({'kind': 'Guest exam', 'payment': payment, 'payer': f'Guest · {payment.phone_number}'})
    recent.sort(key=lambda row: row['payment'].created_at, reverse=True)

    return render(request, 'accounts/admin_finance.html', {
        'period': period,
        'stats': stats,
        'subscription_stats': subscription_stats,
        'guest_stats': guest_stats,
        'source_rows': source_rows,
        'plan_rows': plan_rows,
        'trend': trend,
        'trend_points': trend_points,
        'trend_max_count': max_count,
        'trend_max_revenue': max_revenue,
        'recent_payments': recent[:10],
        'trend_label': 'Daily' if daily else ('Monthly · last 12 months' if period == 'all' else 'Monthly'),
        'payments_url': reverse('subscriptions:admin_payments_list'),
    })


@login_required(login_url='accounts:signin')
def admin_action_log_detail_view(request, log_id=None):
    """Single audit entry or grouped batch (same DB rows, one screen)."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from django.core.paginator import Paginator as DjPaginator

    from accounts.audit_display import (
        action_label_for_log,
        affected_object_summary,
        category_for_log,
        description_for_log,
        enrich_log_row,
    )
    from accounts.audit_grouping import description_for_batch
    from accounts.models import UserActionLog

    ids_param = request.GET.get('ids', '').strip()
    id_list = []
    if ids_param:
        id_list = [int(part) for part in ids_param.split(',') if part.isdigit()][:500]
    elif log_id is not None:
        id_list = [log_id]

    if not id_list:
        messages.error(request, 'No activity log entry specified.')
        return redirect('accounts:admin_action_logs')

    logs = list(
        UserActionLog.objects.select_related('user')
        .filter(pk__in=id_list)
        .order_by('-created_at')
    )
    if not logs:
        raise Http404('Activity log entries not found.')

    is_batch = len(logs) > 1
    primary = logs[0]
    category_label, category_slug = category_for_log(primary)
    summary = enrich_log_row(primary)
    if is_batch:
        summary['description'] = description_for_batch(logs)

    affected_rows = [affected_object_summary(entry) for entry in logs]
    affected_page = DjPaginator(affected_rows, 50).get_page(request.GET.get('affected_page'))

    metadata_pretty = ''
    if not is_batch and isinstance(primary.metadata, dict) and primary.metadata:
        metadata_pretty = json.dumps(primary.metadata, indent=2, default=str)

    return render(request, 'accounts/admin_action_log_detail.html', {
        'logs': logs,
        'primary': primary,
        'is_batch': is_batch,
        'batch_count': len(logs),
        'category_label': category_label,
        'category_slug': category_slug,
        'action_label': action_label_for_log(primary),
        'description': summary['description'] if is_batch else description_for_log(primary),
        'summary_row': summary,
        'affected_page': affected_page,
        'affected_pagination_extra': _pagination_extra_params(request, ['affected_page']),
        'list_url': reverse('accounts:admin_action_logs'),
        'metadata_pretty': metadata_pretty,
    })


@login_required(login_url='accounts:signin')
def admin_users_list_view(request):
    """Paginated list of all platform users."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    filters = _parse_admin_user_list_filters(request)
    users_qs = _prefetch_admin_users_for_list(
        _get_admin_users_queryset(search=filters['search'], status=filters['status']),
    )
    page_obj = Paginator(
        users_qs,
        ADMIN_LIST_PAGE_SIZE,
    ).get_page(request.GET.get('page'))

    return render(request, 'accounts/admin_users_list.html', {
        'page_obj': page_obj,
        'search': filters['search'],
        'filter_status': filters['status'],
        'stats': _build_admin_user_stats(),
        'pagination_extra': _pagination_extra_params(request, ['page']),
        'django_admin_url': reverse('admin:accounts_myuser_changelist'),
    })


@login_required(login_url='accounts:signin')
def admin_students_list_view(request):
    """Paginated list of all learners."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    filters = _parse_admin_student_list_filters(request)
    page_obj = Paginator(
        _get_admin_students_queryset(**filters),
        ADMIN_STUDENTS_LIST_PAGE_SIZE,
    ).get_page(request.GET.get('page'))

    has_filters = any(
        [
            filters['search'],
            filters['grade'],
            filters['gender'],
            filters['linked'],
            filters['status'] != 'active',
        ],
    )

    return render(request, 'accounts/admin_students_list.html', {
        'page_obj': page_obj,
        'search': filters['search'],
        'filter_grade': filters['grade'],
        'filter_gender': filters['gender'],
        'filter_linked': filters['linked'],
        'filter_status': filters['status'],
        'has_filters': has_filters,
        'grade_choices': _admin_student_grade_choices(),
        'stats': _build_admin_student_stats(),
        'pagination_extra': _pagination_extra_params(request, ['page']),
        'django_admin_url': reverse('admin:accounts_student_changelist'),
        'page_size': ADMIN_STUDENTS_LIST_PAGE_SIZE,
    })


@login_required(login_url='accounts:signin')
def admin_assistant_chats_view(request):
    """Landing assistant conversations grouped by signed-in user or anonymous visitor."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import LandingAssistantThread

    search = request.GET.get('q', '').strip()
    groups_qs = (
        LandingAssistantThread.objects.values('user_id')
        .annotate(
            thread_count=Count('uuid', distinct=True),
            message_count=Count('messages'),
            last_activity=Max('updated_at'),
            first_activity=Min('created_at'),
        )
        .order_by('-last_activity')
    )
    if search:
        matched_user_ids = list(
            MyUser.objects.filter(
                Q(phone__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
            ).values_list('pk', flat=True)
        )
        anonymous_match = 'anonymous' in search.lower()
        filter_q = Q()
        if matched_user_ids:
            filter_q |= Q(user_id__in=matched_user_ids)
        if anonymous_match:
            filter_q |= Q(user_id__isnull=True)
        if filter_q:
            groups_qs = groups_qs.filter(filter_q)
        else:
            groups_qs = groups_qs.none()

    page_obj = Paginator(groups_qs, 25).get_page(request.GET.get('page'))
    user_ids = [row['user_id'] for row in page_obj.object_list if row['user_id']]
    users_by_id = {user.pk: user for user in MyUser.objects.filter(pk__in=user_ids)}

    visitor_groups = []
    for row in page_obj.object_list:
        user = users_by_id.get(row['user_id']) if row['user_id'] else None
        if user:
            label = user.get_full_name() or user.phone or f'User #{user.pk}'
            sublabel = user.phone or user.email or user.get_role_display()
        else:
            label = 'Anonymous visitors'
            sublabel = 'Not signed in during chat'
        visitor_groups.append({
            **row,
            'user': user,
            'label': label,
            'sublabel': sublabel,
        })

    return render(request, 'accounts/admin_assistant_chats.html', {
        'page_obj': page_obj,
        'visitor_groups': visitor_groups,
        'search': search,
        'pagination_extra': _pagination_extra_params(request, ['page']),
    })


@login_required(login_url='accounts:signin')
def admin_assistant_chats_user_view(request, user_id):
    """All assistant chat sessions for one registered user."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import LandingAssistantThread

    profile_user = get_object_or_404(MyUser, pk=user_id)
    threads = (
        LandingAssistantThread.objects.filter(user_id=user_id)
        .annotate(message_count=Count('messages'))
        .order_by('-updated_at')
    )
    page_obj = Paginator(threads, 25).get_page(request.GET.get('page'))
    return render(request, 'accounts/admin_assistant_chats_user.html', {
        'profile_user': profile_user,
        'page_obj': page_obj,
        'pagination_extra': _pagination_extra_params(request, ['page']),
    })


@login_required(login_url='accounts:signin')
def admin_assistant_chats_anonymous_view(request):
    """All assistant chat sessions from visitors who were not signed in."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import LandingAssistantThread

    threads = (
        LandingAssistantThread.objects.filter(user__isnull=True)
        .annotate(message_count=Count('messages'))
        .order_by('-updated_at')
    )
    page_obj = Paginator(threads, 25).get_page(request.GET.get('page'))
    return render(request, 'accounts/admin_assistant_chats_user.html', {
        'profile_user': None,
        'page_obj': page_obj,
        'pagination_extra': _pagination_extra_params(request, ['page']),
    })


@login_required(login_url='accounts:signin')
def admin_assistant_chat_detail_view(request, thread_uuid):
    """Full transcript for one landing assistant chat session."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import LandingAssistantThread

    thread = get_object_or_404(
        LandingAssistantThread.objects.select_related('user'),
        uuid=thread_uuid,
    )
    messages = list(thread.messages.order_by('created_at'))
    return render(request, 'accounts/admin_assistant_chat_detail.html', {
        'thread': thread,
        'chat_messages': messages,
    })


@login_required(login_url='accounts:signin')
def admin_guest_attempts_view(request):
    """Paginated guest practice exam history for platform administrators."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import GuestDemoAttempt

    search = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    valid_statuses = {choice[0] for choice in GuestDemoAttempt.Status.choices}
    if status not in valid_statuses:
        status = ''

    attempts = GuestDemoAttempt.objects.all()
    if search:
        attempts = attempts.filter(
            Q(phone_number__icontains=search)
            | Q(demo_id__icontains=search)
            | Q(grade_name__icontains=search)
            | Q(subject_name__icontains=search)
            | Q(topic_label__icontains=search)
        )
    if status:
        attempts = attempts.filter(status=status)

    page_obj = Paginator(attempts, 25).get_page(request.GET.get('page'))
    return render(request, 'accounts/admin_guest_attempts.html', {
        'page_obj': page_obj,
        'search': search,
        'status_filter': status,
        'status_choices': GuestDemoAttempt.Status.choices,
        'pagination_extra': _pagination_extra_params(request, ['page']),
    })


@login_required(login_url='accounts:signin')
def admin_guest_attempt_detail_view(request, attempt_uuid):
    """Readable question-by-question review of a guest practice exam."""
    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    from core.models import GuestDemoAttempt, Option, Question
    from core.scoring import parse_option_uuid
    from subscriptions.models import GuestDemoPayment

    attempt = get_object_or_404(GuestDemoAttempt, uuid=attempt_uuid)
    question_ids = attempt.question_ids or []
    questions_by_id = {
        str(question.uuid): question
        for question in Question.objects.filter(uuid__in=question_ids)
    }
    # Guest answers can be option UUIDs or free text (including older attempts).
    selected_ids = [
        parsed_id
        for answer in (attempt.answers or {}).values()
        if (parsed_id := parse_option_uuid(answer)) is not None
    ]
    options_by_id = {
        str(option.uuid): option
        for option in Option.objects.filter(uuid__in=selected_ids)
    }
    correct_options_by_question = {
        str(question_id): option_text
        for question_id, option_text in Option.objects.filter(
            question_id__in=question_ids,
            is_active=True,
            is_correct=True,
        ).values_list('question_id', 'option')
    }

    answer_rows = []
    for index, question_id in enumerate(question_ids, start=1):
        question_id = str(question_id)
        feedback = (attempt.feedback or {}).get(question_id, {})
        selected_id = (attempt.answers or {}).get(question_id, '')
        selected_uuid = parse_option_uuid(selected_id)
        selected_option = options_by_id.get(str(selected_uuid)) if selected_uuid else None
        selected_text = selected_option.option if selected_option else (
            str(selected_id) if selected_id and selected_uuid is None else ''
        )
        answer_rows.append({
            'number': index,
            'question_id': question_id,
            'question': questions_by_id.get(question_id),
            'selected_text': feedback.get('selected_text') or selected_text,
            'correct_text': feedback.get('correct_text') or (
                correct_options_by_question.get(question_id, '')
            ),
            'is_correct': feedback.get('is_correct'),
            'marks_awarded': feedback.get('marks_awarded', 0),
            'max_marks': feedback.get('max_marks', 1),
            'answered': bool(selected_id),
        })

    payment = GuestDemoPayment.objects.filter(demo_id=attempt.demo_id).select_related(
        'plan',
    ).order_by('-created_at').first()
    return render(request, 'accounts/admin_guest_attempt_detail.html', {
        'attempt': attempt,
        'answer_rows': answer_rows,
        'payment': payment,
    })


@login_required(login_url='accounts:signin')
def admin_user_detail_view(request, user_id):
    """Admin view of a single platform user."""
    from core.models import UserAttempts

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    profile_user = get_object_or_404(MyUser, pk=user_id)

    linked_students = []
    for link in profile_user.linked_students.prefetch_related('students__grade_level'):
        linked_students.extend(link.students.all())

    attempts_qs = (
        UserAttempts.objects
        .filter(user=profile_user, is_active=True)
        .select_related('quiz', 'student')
    )

    summary = attempts_qs.aggregate(
        total=Count('uuid'),
        completed=Count('uuid', filter=Q(is_complete=True)),
        avg_score=Avg('score'),
    )
    total = summary['total'] or 0
    completed = summary['completed'] or 0

    referral_commission = None
    if profile_user.is_referral or profile_user.is_partner:
        from decimal import Decimal

        from .referrals import REFERRAL_COMMISSION_RATE, commission_rate_for_referrer, summarize_referral_commissions

        earned, paid, balance = summarize_referral_commissions(profile_user)
        from .models import ReferralPayout

        rate = commission_rate_for_referrer(profile_user)
        referral_commission = {
            'earned_kes': earned,
            'paid_kes': paid,
            'balance_kes': balance,
            'commission_rate': rate,
            'commission_rate_percent': (rate * 100).quantize(Decimal('0.01')),
            'platform_default_percent': (REFERRAL_COMMISSION_RATE * 100).quantize(Decimal('0.01')),
            'uses_custom_rate': profile_user.referral_commission_percent is not None,
            'payouts': (
                ReferralPayout.objects.filter(referrer=profile_user)
                .select_related('recorded_by')
                .order_by('-created_at')[:20]
            ),
            'record_payout_url': reverse(
                'accounts:admin_record_referral_payout',
                kwargs={'user_id': profile_user.pk},
            ),
            'set_commission_url': reverse(
                'accounts:admin_set_referral_commission',
                kwargs={'user_id': profile_user.pk},
            ),
        }

    context = {
        'profile_user': profile_user,
        'linked_students': linked_students,
        'analytics': {
            'total_attempts': total,
            'completed': completed,
            'avg_score': round(summary['avg_score'], 1) if summary['avg_score'] is not None else 0,
        },
        'recent_attempts': attempts_qs.order_by('-created_at')[:10],
        'django_admin_url': reverse('admin:accounts_myuser_change', args=[profile_user.pk]),
        'lifecycle_url': reverse('accounts:admin_user_lifecycle', kwargs={'user_id': profile_user.pk}),
        'can_manage_lifecycle': profile_user.pk != request.user.pk,
        'user_inactive': not profile_user.is_active,
        'referral_commission': referral_commission,
    }
    return render(request, 'accounts/admin_user_detail.html', context)


@login_required(login_url='accounts:signin')
@require_POST
def admin_record_referral_payout_view(request, user_id):
    from decimal import Decimal, InvalidOperation

    from .models import ReferralPayout

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    referrer = get_object_or_404(MyUser, pk=user_id)
    if not (referrer.is_referral or referrer.is_partner):
        messages.error(request, 'Payouts apply only to referral agents and partners.')
        return redirect('accounts:admin_user_detail', user_id=referrer.pk)

    raw_amount = (request.POST.get('amount_kes') or '').strip().replace(',', '')
    try:
        amount_kes = Decimal(raw_amount)
        if amount_kes <= 0:
            raise InvalidOperation
        amount_kes = amount_kes.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        messages.error(request, 'Enter a valid payout amount in KES.')
        return redirect('accounts:admin_user_detail', user_id=referrer.pk)

    receipt = (request.POST.get('mpesa_receipt_number') or '').strip()[:32]
    note = (request.POST.get('note') or '').strip()[:255]

    ReferralPayout.objects.create(
        referrer=referrer,
        amount_kes=amount_kes,
        mpesa_receipt_number=receipt,
        note=note,
        recorded_by=request.user,
    )
    messages.success(
        request,
        f'Recorded KES {amount_kes:.2f} payout for {referrer.full_name}.',
    )
    return redirect('accounts:admin_user_detail', user_id=referrer.pk)


@login_required(login_url='accounts:signin')
@require_POST
def admin_set_referral_commission_view(request, user_id):
    from decimal import Decimal, InvalidOperation

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    profile_user = get_object_or_404(MyUser, pk=user_id)
    if not (profile_user.is_referral or profile_user.is_partner):
        messages.error(request, 'Commission applies only to referral agents and partners.')
        return redirect('accounts:admin_user_detail', user_id=profile_user.pk)

    use_default = request.POST.get('use_platform_default') == '1'
    if use_default:
        profile_user.referral_commission_percent = None
        profile_user.save(update_fields=['referral_commission_percent', 'updated_at'])
        messages.success(request, 'Commission rate reset to platform default.')
        return redirect('accounts:admin_user_detail', user_id=profile_user.pk)

    raw = (request.POST.get('commission_percent') or '').strip().replace(',', '')
    from .referrals import REFERRAL_COMMISSION_MAX_PERCENT

    try:
        percent = Decimal(raw)
        if percent < 0 or percent > REFERRAL_COMMISSION_MAX_PERCENT:
            raise InvalidOperation
        percent = percent.quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        messages.error(
            request,
            f'Enter a commission percentage between 0 and {REFERRAL_COMMISSION_MAX_PERCENT}.',
        )
        return redirect('accounts:admin_user_detail', user_id=profile_user.pk)

    profile_user.referral_commission_percent = percent
    profile_user.save(update_fields=['referral_commission_percent', 'updated_at'])
    messages.success(
        request,
        f'Commission rate for {profile_user.full_name} set to {percent:.2f}%.',
    )
    return redirect('accounts:admin_user_detail', user_id=profile_user.pk)


@login_required(login_url='accounts:signin')
@require_POST
def admin_user_lifecycle_view(request, user_id):
    """Soft delete, restore, or permanently delete a platform user."""
    from accounts.member_lifecycle import (
        MemberLifecycleError,
        hard_delete_user,
        restore_user,
        soft_delete_user,
    )

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    profile_user = get_object_or_404(MyUser, pk=user_id)
    action = (request.POST.get('action') or '').strip()
    return_to = (request.POST.get('return_to') or '').strip()
    if not return_to:
        return_to = reverse('accounts:admin_user_detail', kwargs={'user_id': profile_user.pk})

    def _redirect(kind, message):
        if kind == 'success':
            messages.success(request, message)
        elif kind == 'warning':
            messages.warning(request, message)
        else:
            messages.error(request, message)
        return redirect(return_to)

    try:
        if action == 'soft_delete':
            soft_delete_user(user=profile_user, actor=request.user)
            return _redirect('success', f'User {profile_user.full_name} deactivated (soft delete).')
        if action == 'restore':
            restore_user(user=profile_user, actor=request.user)
            return _redirect('success', f'User {profile_user.full_name} restored.')
        if action == 'hard_delete':
            confirm = (request.POST.get('confirm') or '').strip()
            if confirm != 'DELETE':
                return _redirect('error', 'Type DELETE in the confirmation box to permanently remove this user.')
            hard_delete_user(user=profile_user, actor=request.user)
            messages.success(request, 'User permanently deleted.')
            return redirect('accounts:admin_users_list')
        return _redirect('error', 'Unknown action.')
    except MemberLifecycleError as exc:
        return _redirect('error', str(exc))


@login_required(login_url='accounts:signin')
@require_POST
def admin_student_lifecycle_view(request, student_uuid):
    """Soft delete, restore, or permanently delete a learner."""
    from accounts.member_lifecycle import (
        MemberLifecycleError,
        hard_delete_student,
        restore_student,
        soft_delete_student,
    )

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied

    student = get_object_or_404(Student, uuid=student_uuid)
    action = (request.POST.get('action') or '').strip()
    return_to = (request.POST.get('return_to') or '').strip()
    if not return_to:
        return_to = reverse('accounts:student_analytics', kwargs={'student_uuid': student.uuid})

    def _redirect(kind, message):
        if kind == 'success':
            messages.success(request, message)
        elif kind == 'warning':
            messages.warning(request, message)
        else:
            messages.error(request, message)
        return redirect(return_to)

    try:
        if action == 'soft_delete':
            soft_delete_student(student=student, actor=request.user)
            name = f'{student.first_name} {student.last_name}'
            return _redirect('success', f'Learner {name} deactivated (soft delete).')
        if action == 'restore':
            restore_student(student=student, actor=request.user)
            name = f'{student.first_name} {student.last_name}'
            return _redirect('success', f'Learner {name} restored.')
        if action == 'hard_delete':
            confirm = (request.POST.get('confirm') or '').strip()
            if confirm != 'DELETE':
                return _redirect('error', 'Type DELETE in the confirmation box to permanently remove this learner.')
            hard_delete_student(student=student, actor=request.user)
            messages.success(request, 'Learner permanently deleted.')
            return redirect('accounts:admin_students_list')
        return _redirect('error', 'Unknown action.')
    except MemberLifecycleError as exc:
        return _redirect('error', str(exc))


@login_required(login_url='accounts:signin')
def admin_profile_view(request):
    """Admin profile page."""
    from core.models import Quiz, UserAttempts
    from django.utils import timezone

    denied = _admin_access_or_redirect(request)
    if denied:
        return denied
    user = request.user

    days_member = (timezone.now() - user.date_joined).days
    quizzes_created = Quiz.objects.filter(created_by=user).count()
    quiz_attempts = UserAttempts.objects.filter(user=user, is_active=True).count()

    context = {
        'user': user,
        'days_member': days_member,
        'quizzes_created': quizzes_created,
        'quiz_attempts': quiz_attempts,
        'django_admin_url': reverse('admin:accounts_myuser_change', args=[user.pk]),
    }
    return render(request, 'accounts/admin_profile.html', context)


@login_required(login_url='accounts:signin')
@require_POST
def switch_role_view(request):
    """Superusers can change their own platform role in the database."""
    if not request.user.is_superuser:
        messages.error(request, 'Only superusers can switch roles.')
        return redirect('core:landing')

    from .role_utils import VALID_ROLES, redirect_path_for_role, role_label

    role = request.POST.get('role', '').strip()
    if role not in VALID_ROLES:
        messages.error(request, 'Invalid role selected.')
        return redirect(request.META.get('HTTP_REFERER', reverse('core:landing')))

    user = request.user
    if user.role != role:
        user.role = role
        user.save(update_fields=['role', 'updated_at'])
        messages.success(request, f'Your role is now {role_label(role)}.')

    return redirect(redirect_path_for_role(user))


@login_required(login_url='accounts:signin')
def teacher_dashboard_view(request):
    """Teacher overview: subjects taught, question bank, and quiz attempt analytics."""
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied

    from .teacher_analytics import (
        build_teacher_question_rows,
        build_teacher_subject_rows,
        build_teacher_summary,
    )

    from .teacher_curriculum import build_teacher_grade_cards

    teacher = request.user
    context = {
        'teacher': teacher,
        'summary': build_teacher_summary(teacher),
        'subject_rows': build_teacher_subject_rows(teacher),
        'question_rows': build_teacher_question_rows(teacher),
        'grade_cards': build_teacher_grade_cards(teacher),
    }
    return render(request, 'accounts/teacher_dashboard.html', context)


@login_required(login_url='accounts:signin')
def teacher_subject_detail_view(request, subject_id):
    """Detailed analytics for one subject the teacher teaches."""
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied

    from subjects.models import Subject

    from .teacher_analytics import build_teacher_subject_detail, teacher_can_access_subject

    teacher = request.user
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        pk=subject_id,
        is_active=True,
    )
    if not teacher_can_access_subject(teacher, subject):
        messages.error(request, "You don't have permission to view this subject.")
        return redirect('accounts:teacher_dashboard')

    detail = build_teacher_subject_detail(teacher, subject)
    context = {
        'teacher': teacher,
        'detail': detail,
        **detail,
    }
    return render(request, 'accounts/teacher_subject_detail.html', context)


@login_required(login_url='accounts:signin')
def teacher_question_detail_view(request, question_uuid):
    """Full detail for one question added by the teacher."""
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        raise PermissionDenied

    from core.models import Question

    from .teacher_analytics import build_teacher_question_detail

    teacher = request.user
    question = get_object_or_404(
        Question.objects.select_related(
            'sub_strand',
            'sub_strand__strand',
            'sub_strand__strand__subject',
            'sub_strand__strand__subject__grade_level',
            'created_by',
        ).prefetch_related('options'),
        uuid=question_uuid,
        created_by=teacher,
    )
    from subjects.views import _user_can_reformat_question

    detail = build_teacher_question_detail(teacher, question)
    context = {
        'teacher': teacher,
        'detail': detail,
        'can_manage_media': _user_can_reformat_question(request.user, question),
        **detail,
    }
    return render(request, 'accounts/teacher_question_detail.html', context)


@login_required(login_url='accounts:signin')
def teacher_curriculum_grade_view(request, grade_slug):
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied

    from subjects.models import GradeLevel

    from .teacher_curriculum import build_teacher_subjects_for_grade

    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    teacher = request.user
    context = {
        'teacher': teacher,
        'grade': grade,
        'subject_rows': build_teacher_subjects_for_grade(grade, teacher),
        'dashboard_url': reverse('accounts:teacher_dashboard'),
    }
    return render(request, 'accounts/teacher_curriculum_grade.html', context)


@login_required(login_url='accounts:signin')
def teacher_curriculum_subject_view(request, grade_slug, subject_slug):
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied

    from subjects.models import GradeLevel, Subject

    from .teacher_curriculum import build_teacher_strands_for_subject

    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        slug=subject_slug,
        grade_level=grade,
        is_active=True,
    )
    teacher = request.user
    context = {
        'teacher': teacher,
        'grade': grade,
        'subject': subject,
        'strand_rows': build_teacher_strands_for_subject(subject, teacher),
        'grade_url': reverse('accounts:teacher_curriculum_grade', kwargs={'grade_slug': grade.slug}),
        'dashboard_url': reverse('accounts:teacher_dashboard'),
        'create_question_url': reverse('subjects:create_question', kwargs={'subject_id': subject.pk}),
    }
    return render(request, 'accounts/teacher_curriculum_subject.html', context)


@login_required(login_url='accounts:signin')
def teacher_curriculum_strand_view(request, grade_slug, subject_slug, strand_slug):
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied

    from subjects.models import GradeLevel, Strand, Subject

    from .teacher_curriculum import build_teacher_sub_strands_for_strand

    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    subject = get_object_or_404(Subject, slug=subject_slug, grade_level=grade, is_active=True)
    strand = get_object_or_404(
        Strand.objects.select_related('subject', 'subject__grade_level'),
        slug=strand_slug,
        subject=subject,
        is_active=True,
    )
    teacher = request.user
    context = {
        'teacher': teacher,
        'grade': grade,
        'subject': subject,
        'strand': strand,
        'sub_strand_rows': build_teacher_sub_strands_for_strand(strand, teacher),
        'grade_url': reverse('accounts:teacher_curriculum_grade', kwargs={'grade_slug': grade.slug}),
        'subject_url': reverse(
            'accounts:teacher_curriculum_subject',
            kwargs={'grade_slug': grade.slug, 'subject_slug': subject.slug},
        ),
        'dashboard_url': reverse('accounts:teacher_dashboard'),
    }
    return render(request, 'accounts/teacher_curriculum_strand.html', context)


@login_required(login_url='accounts:signin')
def teacher_curriculum_sub_strand_view(request, grade_slug, subject_slug, strand_slug, sub_strand_slug):
    denied = _teacher_access_or_redirect(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        raise PermissionDenied

    from subjects.models import GradeLevel, Strand, Subject, SubStrand

    from .teacher_curriculum import (
        QUESTION_QUIZ_TYPES,
        build_example_import_payload,
    )

    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    subject = get_object_or_404(Subject, slug=subject_slug, grade_level=grade, is_active=True)
    strand = get_object_or_404(Strand, slug=strand_slug, subject=subject, is_active=True)
    sub_strand = get_object_or_404(
        SubStrand.objects.select_related('strand', 'strand__subject', 'strand__subject__grade_level'),
        slug=sub_strand_slug,
        strand=strand,
        is_active=True,
    )
    example_payload = build_example_import_payload(sub_strand)
    teacher = request.user
    context = {
        'teacher': teacher,
        'grade': grade,
        'subject': subject,
        'strand': strand,
        'sub_strand': sub_strand,
        'ai_prompt_generate_url': reverse('accounts:teacher_ai_question_prompt_generate'),
        'question_quiz_types': QUESTION_QUIZ_TYPES,
        'example_json': json.dumps(example_payload, indent=2),
        'example_payload': example_payload,
        'import_api_url': reverse('core:bulk_create_questions_api'),
        'reformat_draft_api_url': reverse('core:question_reformat_math_draft'),
        'strand_url': reverse(
            'accounts:teacher_curriculum_strand',
            kwargs={
                'grade_slug': grade.slug,
                'subject_slug': subject.slug,
                'strand_slug': strand.slug,
            },
        ),
        'dashboard_url': reverse('accounts:teacher_dashboard'),
    }
    return render(request, 'accounts/teacher_curriculum_sub_strand.html', context)


@login_required(login_url='accounts:signin')
@require_POST
def teacher_ai_question_prompt_generate(request):
    user = request.user
    if not user.is_superuser:
        return JsonResponse({'ok': False, 'error': 'Not allowed.'}, status=403)

    try:
        data = json.loads(request.body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Invalid request payload.'}, status=400)

    sub_strand_id = data.get('sub_strand_id')
    if sub_strand_id is None:
        return JsonResponse({'ok': False, 'error': 'Missing sub_strand_id.'}, status=400)

    from subjects.models import SubStrand

    from .teacher_curriculum import build_ai_question_prompt

    sub_strand = get_object_or_404(
        SubStrand.objects.select_related('strand', 'strand__subject', 'strand__subject__grade_level'),
        pk=sub_strand_id,
        is_active=True,
    )

    total_count = data.get('total_count', 8)
    type_counts = data.get('type_counts')

    try:
        prompt = build_ai_question_prompt(
            sub_strand,
            total_count=total_count,
            type_counts=type_counts,
        )
    except ValueError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    return JsonResponse({'ok': True, 'prompt': prompt})
