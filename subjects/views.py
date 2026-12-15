import json
import re
from datetime import datetime, time, timedelta
from functools import wraps

from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django import forms
from django.db import DataError, IntegrityError, transaction
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST
from django.core.paginator import Paginator
from django.template.loader import render_to_string

from core.ai.exceptions import AIServiceError
from core.forms import QuestionCreateForm
from core.models import Option, Question, Quiz

from .curriculum_import import (
    CurriculumImportError,
    create_curriculum,
    generate_curriculum_for_subject,
    load_curriculum_preview,
    parse_curriculum_paste,
    parse_curriculum_text,
    sign_curriculum_preview,
)
from .objectives_import import (
    SUBSTRAND_OBJECTIVE_NAME_MAX,
    ObjectivesImportError,
    create_subject_objectives,
    generate_subject_objectives,
    load_subject_objectives_preview,
    parse_subject_objectives_text,
    sign_subject_objectives_preview,
)
from .curriculum_progress import (
    SUBSTRAND_QUESTION_TARGET,
    build_curriculum_progress_by_subject,
)
from .subject_import import (
    SubjectImportError,
    create_subjects,
    load_subject_preview,
    parse_subject_text,
    sign_subject_preview,
)
from .models import (
    GradeLevel, Discipline, Subject, Strand, 
    SubStrand, StrandObjective, SubStrandObjective
)
from .forms import (
    GradeLevelForm, DisciplineForm, SubjectForm,
    StrandForm, SubStrandForm, StrandObjectiveForm,
    SubStrandObjectiveForm, SubjectNameForm, StrandNameForm,
    SubStrandNameForm,
)
from .subject_impact import build_subject_deletion_impact
from .curriculum_sync import (
    CurriculumSyncError,
    approve_subject_sync,
    grade_curriculum_sync_candidates,
    prepare_subject_sync,
)
from .kicd_source import get_kicd_curriculum_source

STRANDS_PER_PAGE = 20


def _build_curriculum_cleanup_preview(selected_grade, cutoff):
    """Candidate strands, sub-strands, and objectives for the cleanup preview."""
    strand_ids = list(Strand.objects.filter(
        subject__grade_level=selected_grade, created_at__gt=cutoff,
    ).values_list('pk', flat=True))
    sub_strand_ids = list(SubStrand.objects.filter(
        strand__subject__grade_level=selected_grade,
    ).filter(
        Q(created_at__gt=cutoff) | Q(strand_id__in=strand_ids)
    ).values_list('pk', flat=True))
    strand_obj_ids = list(StrandObjective.objects.filter(
        strand__subject__grade_level=selected_grade,
    ).filter(
        Q(created_at__gt=cutoff) | Q(strand_id__in=strand_ids)
    ).values_list('pk', flat=True))
    substrand_obj_ids = list(SubStrandObjective.objects.filter(
        sub_strand__strand__subject__grade_level=selected_grade,
    ).filter(
        Q(created_at__gt=cutoff) | Q(sub_strand_id__in=sub_strand_ids)
    ).values_list('pk', flat=True))
    objective_sub_ids = list(SubStrandObjective.objects.filter(
        pk__in=substrand_obj_ids,
    ).values_list('sub_strand_id', flat=True))
    impacted_sub_ids = set(sub_strand_ids) | set(objective_sub_ids)
    questions = list(Question.objects.filter(sub_strand_id__in=sub_strand_ids)
                     .select_related('sub_strand', 'sub_strand__strand', 'sub_strand__strand__subject')
                     .order_by('sub_strand__strand__subject__name', 'sub_strand__strand__name', 'sub_strand__name', 'created_at'))
    quizzes = list(Quiz.objects.filter(
        Q(strand_id__in=strand_ids) | Q(sub_strand_id__in=sub_strand_ids)
    ).order_by('title'))

    strand_rows = []
    for strand in Strand.objects.filter(
        Q(pk__in=strand_ids) |
        Q(pk__in=strand_obj_ids) |
        Q(sub_strands__pk__in=impacted_sub_ids),
        subject__grade_level=selected_grade,
    ).select_related('subject').distinct().order_by('subject__name', 'name'):
        strand_deleted = strand.pk in strand_ids
        sub_rows = []
        for sub in SubStrand.objects.filter(strand=strand, pk__in=impacted_sub_ids).order_by('name'):
            sub_rows.append({
                'sub_strand': sub,
                'deleted': sub.pk in sub_strand_ids,
                'selectable': sub.pk in sub_strand_ids and not strand_deleted,
                'objectives': list(SubStrandObjective.objects.filter(pk__in=substrand_obj_ids, sub_strand=sub).order_by('name')),
                'questions': [question for question in questions if question.sub_strand_id == sub.pk],
            })
        strand_rows.append({
            'strand': strand,
            'deleted': strand_deleted,
            'selectable': strand_deleted,
            'strand_objectives': list(StrandObjective.objects.filter(pk__in=strand_obj_ids, strand=strand).order_by('name')),
            'doomed_sub_rows': sub_rows,
        })

    return {
        'strands': strand_rows,
        'strand_ids': strand_ids,
        'sub_strand_ids': sub_strand_ids,
        'strand_obj_ids': strand_obj_ids,
        'substrand_obj_ids': substrand_obj_ids,
        'strand_count': len(strand_ids),
        'sub_strand_count': len(sub_strand_ids),
        'objective_count': len(strand_obj_ids) + len(substrand_obj_ids),
        'strand_objective_count': len(strand_obj_ids),
        'sub_strand_objective_count': len(substrand_obj_ids),
        'question_count': len(questions),
        'quiz_count': len(quizzes),
        'quizzes': quizzes,
        'has_records': bool(strand_ids or sub_strand_ids or strand_obj_ids or substrand_obj_ids),
    }


def _parse_cleanup_selection(post_data, preview_data):
    """Read checked strand/sub-strand ids and restrict to preview candidates."""
    allowed_strands = set(preview_data['strand_ids'])
    allowed_subs = set(preview_data['sub_strand_ids'])

    def _int_ids(name):
        values = set()
        for raw in post_data.getlist(name):
            try:
                values.add(int(raw))
            except (TypeError, ValueError):
                continue
        return values

    selected_strands = _int_ids('delete_strands') & allowed_strands
    selected_subs = _int_ids('delete_sub_strands') & allowed_subs

    cascade_sub_ids = set()
    if selected_strands:
        cascade_sub_ids = set(SubStrand.objects.filter(
            strand_id__in=selected_strands,
        ).values_list('pk', flat=True))

    subs_to_delete = cascade_sub_ids | (selected_subs & allowed_subs)
    return selected_strands, subs_to_delete


def _delete_selected_curriculum_cleanup(preview_data, selected_strands, subs_to_delete):
    strand_obj_ids = set(preview_data['strand_obj_ids'])
    substrand_obj_ids = set(preview_data['substrand_obj_ids'])

    with transaction.atomic():
        SubStrandObjective.objects.filter(
            pk__in=substrand_obj_ids,
            sub_strand_id__in=subs_to_delete,
        ).delete()
        StrandObjective.objects.filter(
            pk__in=strand_obj_ids,
            strand_id__in=selected_strands,
        ).delete()
        if subs_to_delete:
            SubStrand.objects.filter(pk__in=subs_to_delete).delete()
        if selected_strands:
            Strand.objects.filter(pk__in=selected_strands).delete()


def curriculum_cleanup_view(request):
    """Preview and remove curriculum records after a selected cutoff for one grade."""
    from django.core.exceptions import ValidationError

    if not _is_curriculum_admin(request.user):
        raise PermissionDenied

    current_tz = timezone.get_current_timezone()
    now_local = timezone.localtime(timezone.now(), current_tz)
    default_cutoff = datetime.combine(
        now_local.date() - timedelta(days=1), time(22, 0), tzinfo=current_tz
    )
    grades = GradeLevel.objects.order_by('name')
    grade_id = request.POST.get('grade') or request.GET.get('grade', '')
    cutoff_text = request.POST.get('cutoff') or request.GET.get('cutoff', '')
    action = request.POST.get('action', '')
    error = ''
    try:
        selected_grade = GradeLevel.objects.filter(pk=grade_id).first() if grade_id else None
    except (ValueError, TypeError):
        selected_grade = None
        error = 'Choose a valid grade.'
    if not selected_grade and grade_id and not error:
        selected_grade = GradeLevel.objects.filter(slug=grade_id).first()
        if selected_grade is None:
            slug_match = re.search(r'(\d+)', str(grade_id))
            if slug_match:
                selected_grade = GradeLevel.objects.filter(
                    slug=f'grade-{slug_match.group(1)}',
                ).first()
    cutoff = default_cutoff

    if cutoff_text:
        try:
            cutoff_naive = datetime.strptime(cutoff_text, '%Y-%m-%dT%H:%M')
            cutoff = timezone.make_aware(cutoff_naive, current_tz)
        except (ValueError, ValidationError):
            error = 'Enter a valid cutoff date and time.'

    preview = None
    if selected_grade and not error and (action in ('preview', 'delete')):
        preview_data = _build_curriculum_cleanup_preview(selected_grade, cutoff)
        preview = {
            'strands': preview_data['strands'],
            'strand_count': preview_data['strand_count'],
            'sub_strand_count': preview_data['sub_strand_count'],
            'objective_count': preview_data['objective_count'],
            'strand_objective_count': preview_data['strand_objective_count'],
            'sub_strand_objective_count': preview_data['sub_strand_objective_count'],
            'question_count': preview_data['question_count'],
            'quiz_count': preview_data['quiz_count'],
            'quizzes': preview_data['quizzes'],
            'has_records': preview_data['has_records'],
        }

        if action == 'delete':
            if request.POST.get('confirm_delete') != 'yes':
                error = 'Tick the confirmation box before deleting.'
            elif not preview['has_records']:
                error = 'There are no matching curriculum records to delete.'
            else:
                selected_strands, subs_to_delete = _parse_cleanup_selection(request.POST, preview_data)
                if not selected_strands and not subs_to_delete:
                    error = 'Select at least one strand or sub-strand to delete.'
                else:
                    _delete_selected_curriculum_cleanup(preview_data, selected_strands, subs_to_delete)
                    messages.success(request, 'The selected curriculum records were deleted.')
                    query = f'?grade={selected_grade.pk}&cutoff={timezone.localtime(cutoff, current_tz).strftime("%Y-%m-%dT%H:%M")}'
                    return redirect(f"{reverse('subjects:curriculum_cleanup')}{query}")

    cutoff_value = timezone.localtime(cutoff, current_tz).strftime('%Y-%m-%dT%H:%M')
    return render(request, 'subjects/curriculum_cleanup.html', {
        'grades': grades,
        'selected_grade': selected_grade,
        'cutoff_value': cutoff_value,
        'cutoff_display': timezone.localtime(cutoff, current_tz),
        'server_timezone': str(current_tz),
        'preview': preview,
        'error': error,
    })


def _subject_strands_queryset(subject):
    return subject.strands.annotate(
        sub_strand_count=Count('sub_strands'),
    ).order_by('order', 'name')


def _subject_curriculum_stats(subject):
    """Aggregate strand, sub-strand, objective, and question counts for one subject."""
    return {
        'strand_count': Strand.objects.filter(subject=subject).count(),
        'sub_strand_count': SubStrand.objects.filter(strand__subject=subject).count(),
        'objective_count': (
            StrandObjective.objects.filter(strand__subject=subject).count()
            + SubStrandObjective.objects.filter(sub_strand__strand__subject=subject).count()
        ),
        'question_count': Question.objects.filter(sub_strand__strand__subject=subject).count(),
    }


def _is_curriculum_admin(user):
    return user.is_authenticated and (user.is_admin_role or user.is_staff)


def _user_can_toggle_question(user, question):
    """Only platform superusers may change question availability."""
    return bool(user.is_authenticated and user.is_superuser)


def _user_can_reformat_question(user, question):
    """Only platform superusers may inspect or change question formatting."""
    return bool(user.is_authenticated and user.is_superuser)


def admin_curriculum_required(view_func):
    """Restrict curriculum configuration views to platform admins."""
    @login_required(login_url='accounts:signin')
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = request.user
        if not _is_curriculum_admin(user):
            messages.error(request, "You don't have permission to access curriculum configuration.")
            if user.is_guardian:
                return redirect('accounts:guardian_dashboard')
            return redirect('core:landing')
        return view_func(request, *args, **kwargs)
    return wrapper


# ═══════════════ GRADE LEVEL VIEWS ═══════════════

@admin_curriculum_required
def grade_level_list(request):
    """List all Grade Levels and handle creation of a new Grade Level."""
    from .grade_analytics import build_grade_level_cards

    grade_levels = GradeLevel.objects.all()
    if request.method == 'POST':
        form = GradeLevelForm(request.POST)
        if form.is_valid():
            grade_level = form.save()
            messages.success(request, f"Grade Level '{grade_level.name}' created successfully!")
            return redirect('subjects:grade_level_list')
        else:
            messages.error(request, "Failed to create Grade Level. Please correct the errors below.")
    else:
        form = GradeLevelForm()

    return render(request, 'subjects/grade_level_list.html', {
        'grade_levels': grade_levels,
        'grade_cards': build_grade_level_cards(grade_levels),
        'form': form,
    })


@admin_curriculum_required
def grade_level_detail(request, slug):
    """View details of a Grade Level and handle creation of a child Subject."""
    from .grade_analytics import build_grade_detail_summary, build_subject_analytics_rows

    grade_level = get_object_or_404(GradeLevel, slug=slug)

    if request.method == 'POST':
        form = SubjectForm(request.POST)
        if form.is_valid():
            subject = form.save(commit=False)
            subject.grade_level = grade_level
            subject.save()
            messages.success(request, f"Subject '{subject.name}' added to {grade_level.name}!")
            return redirect('subjects:grade_level_detail', slug=grade_level.slug)
        else:
            messages.error(request, "Failed to add Subject. Please check the form errors.")
    else:
        form = SubjectForm(initial={'grade_level': grade_level})
        form.fields['grade_level'].widget = forms.HiddenInput()

    return render(request, 'subjects/grade_level_detail.html', {
        'grade_level': grade_level,
        'summary': build_grade_detail_summary(grade_level),
        'subject_rows': build_subject_analytics_rows(grade_level),
        'form': form,
    })


# ═══════════════ DISCIPLINE VIEWS ═══════════════

@admin_curriculum_required
def discipline_list(request):
    """List all Disciplines and handle creation of a new Discipline."""
    disciplines = Discipline.objects.all()
    if request.method == 'POST':
        form = DisciplineForm(request.POST)
        if form.is_valid():
            discipline = form.save()
            messages.success(request, f"Discipline '{discipline.name}' created successfully!")
            return redirect('subjects:discipline_list')
        else:
            messages.error(request, "Failed to create Discipline. Please correct the errors below.")
    else:
        form = DisciplineForm()
        
    return render(request, 'subjects/discipline_list.html', {
        'disciplines': disciplines,
        'form': form
    })

@admin_curriculum_required
def discipline_detail(request, slug):
    """View details of a Discipline and handle creation of a child Subject."""
    discipline = get_object_or_404(Discipline, slug=slug)
    subjects = discipline.subjects.all()
    
    if request.method == 'POST':
        # Create a Subject under this Discipline
        form = SubjectForm(request.POST)
        if form.is_valid():
            subject = form.save(commit=False)
            subject.discipline = discipline
            subject.save()
            messages.success(request, f"Subject '{subject.name}' added to {discipline.name}!")
            return redirect('subjects:discipline_detail', slug=discipline.slug)
        else:
            messages.error(request, "Failed to add Subject. Please check the form errors.")
    else:
        form = SubjectForm(initial={'discipline': discipline})
        form.fields['discipline'].widget = forms.HiddenInput()

    return render(request, 'subjects/discipline_detail.html', {
        'discipline': discipline,
        'subjects': subjects,
        'form': form
    })


# ═══════════════ SUBJECT VIEWS ═══════════════

DEFAULT_SUBJECT_LIST_GRADE_SLUG = 'grade-6'


def _subject_list_redirect(request):
    """Preserve grade filter when redirecting after POST."""
    grade_param = request.GET.get('grade')
    if grade_param:
        return redirect(f"{reverse('subjects:subject_list')}?grade={grade_param}")
    return redirect('subjects:subject_list')


def _subject_manage_modal_context():
    return {
        'grade_levels_json': json.dumps(
            list(GradeLevel.objects.order_by('name').values('id', 'name')),
        ),
        'disciplines_json': json.dumps(
            list(Discipline.objects.order_by('name').values('id', 'name')),
        ),
    }


def _subject_list_post_action(request):
    action = request.POST.get('action')
    if action == 'update_subject':
        subject = get_object_or_404(Subject, pk=request.POST.get('subject_id'))
        form = SubjectForm(request.POST, instance=subject)
        if form.is_valid():
            subject = form.save()
            messages.success(request, f"Subject '{subject.name}' updated successfully.")
            return redirect('subjects:subject_detail', slug=subject.slug)
        messages.error(request, 'Failed to update subject. Please correct the errors below.')
        return _subject_list_redirect(request), form, subject
    if action == 'delete_subject':
        subject = get_object_or_404(Subject, pk=request.POST.get('subject_id'))
        grade_slug = subject.grade_level.slug
        subject_name = subject.name
        impact = build_subject_deletion_impact(subject)
        subject.delete()
        messages.success(
            request,
            f"Subject '{subject_name}' deleted"
            + (
                f" along with {impact['total_dependent_records']} linked record(s)."
                if impact['total_dependent_records']
                else '.'
            ),
        )
        return redirect(f"{reverse('subjects:subject_list')}?grade={grade_slug}")
    return None, None, None


@admin_curriculum_required
@require_GET
def subject_manage_meta(request, slug):
    """Load subject editor choices and deletion impact only when a modal opens."""
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        slug=slug,
    )
    payload = {
        'id': subject.pk,
        'name': subject.name,
        'slug': subject.slug,
        'grade_level': subject.grade_level.name,
        'grade_level_id': subject.grade_level_id,
        'discipline': subject.discipline.name,
        'discipline_id': subject.discipline_id,
        'is_active': subject.is_active,
    }
    if request.GET.get('include_choices') == '1':
        payload['grade_levels'] = list(GradeLevel.objects.order_by('name').values('id', 'name'))
        payload['disciplines'] = list(Discipline.objects.order_by('name').values('id', 'name'))
    if request.GET.get('include_impact', '1') != '0':
        payload['impact'] = build_subject_deletion_impact(subject)
    return JsonResponse(payload)


@admin_curriculum_required
def subject_list(request):
    """List subjects with grade-level filtering (defaults to Grade 6)."""
    grade_param = request.GET.get('grade')
    show_all_grades = grade_param == 'all'
    if show_all_grades:
        grade_slug = ''
    elif grade_param is None:
        grade_slug = DEFAULT_SUBJECT_LIST_GRADE_SLUG
    else:
        grade_slug = grade_param.strip()

    all_grade_levels = GradeLevel.objects.all().order_by('name')
    subjects = Subject.objects.all().select_related('grade_level', 'discipline')

    active_grade = None
    if not show_all_grades and grade_slug:
        active_grade = GradeLevel.objects.filter(slug=grade_slug).first()
        if active_grade:
            subjects = subjects.filter(grade_level=active_grade)
        elif grade_param is None:
            active_grade = GradeLevel.objects.filter(
                slug=DEFAULT_SUBJECT_LIST_GRADE_SLUG,
            ).first()
            if active_grade:
                subjects = subjects.filter(grade_level=active_grade)

    subjects = list(subjects.order_by('-is_active', 'grade_level__name', 'name'))
    curriculum_progress = build_curriculum_progress_by_subject([s.pk for s in subjects])
    subject_entries = [
        {
            'subject': subject,
            **curriculum_progress.get(
                subject.pk,
                {
                    'progress_pct': 0,
                    'substrand_count': 0,
                    'ready_count': 0,
                    'question_count': 0,
                },
            ),
        }
        for subject in subjects
    ]
    subject_import_text = ''
    subject_preview = None
    subject_preview_token = ''

    subject_edit_form = None
    if request.method == 'POST':
        action = request.POST.get('action', 'create_subject')
        redirect_response, subject_edit_form, _ = _subject_list_post_action(request)
        if redirect_response:
            return redirect_response
        if action == 'parse_subjects':
            subject_import_text = request.POST.get('subject_text', '')
            form = SubjectForm(initial={'grade_level': active_grade} if active_grade else None)
            if not active_grade:
                messages.error(request, 'Select one grade before parsing subjects.')
            else:
                try:
                    subject_preview = parse_subject_text(subject_import_text)
                    subject_preview_token = sign_subject_preview(active_grade, subject_preview)
                except (AIServiceError, SubjectImportError) as exc:
                    messages.error(request, str(exc))
        elif action == 'import_subjects':
            form = SubjectForm(initial={'grade_level': active_grade} if active_grade else None)
            if not active_grade:
                messages.error(request, 'Select one grade before creating imported subjects.')
            else:
                try:
                    preview = load_subject_preview(
                        request.POST.get('preview_token', ''),
                        active_grade,
                    )
                    created, already_existing = create_subjects(active_grade, preview)
                except (AIServiceError, SubjectImportError, IntegrityError) as exc:
                    messages.error(request, f'Subject import failed: {exc}')
                else:
                    messages.success(
                        request,
                        f'{created} subject(s) created for {active_grade.name}; '
                        f'{already_existing} already existed.',
                    )
                    return _subject_list_redirect(request)
        else:
            form = SubjectForm(request.POST)
            if form.is_valid():
                subject = form.save()
                messages.success(request, f"Subject '{subject.name}' created successfully!")
                return _subject_list_redirect(request)
            messages.error(request, "Failed to create Subject. Please correct the errors below.")
    else:
        initial = {}
        if active_grade:
            initial['grade_level'] = active_grade
        form = SubjectForm(initial=initial)

    list_post_url = reverse('subjects:subject_list')
    if show_all_grades:
        list_post_url = f'{list_post_url}?grade=all'
    elif active_grade:
        list_post_url = f'{list_post_url}?grade={active_grade.slug}'

    sync_candidate_count = (
        len(grade_curriculum_sync_candidates(active_grade))
        if active_grade else 0
    )

    return render(request, 'subjects/subject_list.html', {
        'subjects': subjects,
        'subject_entries': subject_entries,
        'substrand_question_target': SUBSTRAND_QUESTION_TARGET,
        'form': form,
        'subject_edit_form': subject_edit_form,
        'all_grade_levels': all_grade_levels,
        'active_grade': active_grade,
        'show_all_grades': show_all_grades,
        'sync_candidate_count': sync_candidate_count,
        'subject_import_text': subject_import_text,
        'subject_preview': subject_preview,
        'subject_preview_token': subject_preview_token,
        'subject_list_post_url': list_post_url,
        **_subject_manage_modal_context(),
    })

@admin_curriculum_required
def subject_detail(request, slug):
    """Subject detail: all strands for this subject + add strand form."""
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        slug=slug,
    )
    strand_paginator = Paginator(_subject_strands_queryset(subject), STRANDS_PER_PAGE)
    strands_page = strand_paginator.get_page(1)
    strands = strands_page.object_list

    action = request.POST.get('action', 'create_strand') if request.method == 'POST' else None
    subject_name_form = SubjectNameForm(instance=subject)
    curriculum_text = ''
    curriculum_preview = None
    curriculum_preview_token = ''
    curriculum_preview_source = ''
    curriculum_source = None
    curriculum_import_warnings = []
    objectives_text = ''
    objectives_preview = None
    objectives_preview_token = ''
    objectives_preview_source = ''
    objectives_source = None
    objectives_import_warnings = []

    subject_edit_form = SubjectForm(instance=subject)

    if request.method == 'POST' and action == 'rename_subject':
        subject_name_form = SubjectNameForm(request.POST, instance=subject)
        if subject_name_form.is_valid():
            subject_name_form.save()
            messages.success(request, 'Subject name updated successfully.')
            return redirect('subjects:subject_detail', slug=subject.slug)
        messages.error(request, 'Failed to update subject name. Please correct the error below.')
        form = StrandForm(initial={'subject': subject})
    elif request.method == 'POST' and action == 'update_subject':
        subject_edit_form = SubjectForm(request.POST, instance=subject)
        if subject_edit_form.is_valid():
            subject = subject_edit_form.save()
            messages.success(request, f"Subject '{subject.name}' updated successfully.")
            return redirect('subjects:subject_detail', slug=subject.slug)
        messages.error(request, 'Failed to update subject. Please correct the errors below.')
        form = StrandForm(initial={'subject': subject})
    elif request.method == 'POST' and action == 'toggle_subject_status':
        subject.is_active = not subject.is_active
        subject.save(update_fields=['is_active', 'updated_at'])
        status_label = 'activated' if subject.is_active else 'deactivated'
        messages.success(request, f'{subject.name} was {status_label}.')
        return redirect('subjects:subject_detail', slug=subject.slug)
    elif request.method == 'POST' and action == 'delete_subject':
        if request.POST.get('subject_id') and str(request.POST.get('subject_id')) != str(subject.pk):
            messages.error(request, 'Subject mismatch. Delete cancelled.')
            return redirect('subjects:subject_detail', slug=subject.slug)
        grade_slug = subject.grade_level.slug
        subject_name = subject.name
        impact = build_subject_deletion_impact(subject)
        subject.delete()
        messages.success(
            request,
            f"Subject '{subject_name}' deleted"
            + (
                f" along with {impact['total_dependent_records']} linked record(s)."
                if impact['total_dependent_records']
                else '.'
            ),
        )
        return redirect(f"{reverse('subjects:subject_list')}?grade={grade_slug}")
    elif request.method == 'POST' and action == 'delete_strand':
        strand = get_object_or_404(
            Strand,
            pk=request.POST.get('strand_id'),
            subject=subject,
        )
        strand_name = strand.name
        strand.delete()
        messages.success(
            request,
            f"Strand '{strand_name}' and its sub-strands and objectives were deleted.",
        )
        return redirect('subjects:subject_detail', slug=subject.slug)
    elif request.method == 'POST' and action == 'parse_curriculum':
        curriculum_text = request.POST.get('curriculum_text', '')
        form = StrandForm(initial={'subject': subject})
        try:
            curriculum_preview, curriculum_import_warnings = parse_curriculum_paste(
                curriculum_text,
                subject,
            )
            curriculum_preview_token = sign_curriculum_preview(curriculum_preview)
            for warning in curriculum_import_warnings:
                messages.warning(request, warning)
        except (AIServiceError, CurriculumImportError) as exc:
            messages.error(request, str(exc))
    elif request.method == 'POST' and action == 'generate_curriculum':
        form = StrandForm(initial={'subject': subject})
        try:
            source = get_kicd_curriculum_source(subject)
            curriculum_preview, curriculum_import_warnings = generate_curriculum_for_subject(
                subject,
                source=source,
            )
            curriculum_preview_token = sign_curriculum_preview(curriculum_preview)
            curriculum_preview_source = 'generated'
            curriculum_source = source.metadata()
            for warning in curriculum_import_warnings:
                messages.warning(request, warning)
        except (AIServiceError, CurriculumImportError) as exc:
            messages.error(request, str(exc))
    elif request.method == 'POST' and action == 'import_curriculum':
        form = StrandForm(initial={'subject': subject})
        try:
            curriculum = load_curriculum_preview(request.POST.get('preview_token', ''))
            created_strands, created_sub_strands, created_objectives, import_warnings = create_curriculum(
                subject,
                curriculum,
            )
        except (AIServiceError, CurriculumImportError, IntegrityError, DataError) as exc:
            messages.error(request, f'Curriculum import failed: {exc}')
        else:
            messages.success(
                request,
                f'Curriculum imported: {created_strands} strand(s), '
                f'{created_sub_strands} sub-strand(s), and {created_objectives} outcome(s) created. '
                f'Existing entries were kept.',
            )
            for warning in import_warnings:
                messages.warning(request, warning)
            return redirect('subjects:subject_detail', slug=subject.slug)
    elif request.method == 'POST' and action == 'parse_objectives':
        objectives_text = request.POST.get('objectives_text', '')
        form = StrandForm(initial={'subject': subject})
        try:
            objectives_preview, objectives_import_warnings = parse_subject_objectives_text(
                objectives_text,
                subject,
            )
            objectives_preview_token = sign_subject_objectives_preview(objectives_preview)
            for warning in objectives_import_warnings:
                messages.warning(request, warning)
        except (AIServiceError, ObjectivesImportError) as exc:
            messages.error(request, str(exc))
    elif request.method == 'POST' and action == 'generate_objectives':
        form = StrandForm(initial={'subject': subject})
        try:
            source = get_kicd_curriculum_source(subject)
            objectives_preview, objectives_import_warnings = generate_subject_objectives(
                subject,
                source=source,
            )
            objectives_preview_token = sign_subject_objectives_preview(objectives_preview)
            objectives_preview_source = 'generated'
            objectives_source = source.metadata()
            for warning in objectives_import_warnings:
                messages.warning(request, warning)
        except (AIServiceError, ObjectivesImportError, CurriculumImportError) as exc:
            messages.error(request, str(exc))
    elif request.method == 'POST' and action == 'import_objectives':
        form = StrandForm(initial={'subject': subject})
        try:
            preview, import_warnings = load_subject_objectives_preview(
                request.POST.get('preview_token', ''),
                subject=subject,
                max_name_length=SUBSTRAND_OBJECTIVE_NAME_MAX,
            )
            created_total, section_count, create_warnings = create_subject_objectives(
                subject,
                preview,
            )
        except ObjectivesImportError as exc:
            messages.error(request, f'Objective import failed: {exc}')
        else:
            messages.success(
                request,
                f'Imported {created_total} objective(s) across {section_count} sub-strand(s). '
                'Existing objectives were kept.',
            )
            for warning in import_warnings + create_warnings:
                messages.warning(request, warning)
            return redirect('subjects:subject_detail', slug=subject.slug)
    elif request.method == 'POST':
        form = StrandForm(request.POST)
        if form.is_valid():
            strand = form.save(commit=False)
            strand.subject = subject
            strand.save()
            messages.success(request, f"Strand '{strand.name}' created under {subject.name}!")
            return redirect('subjects:subject_detail', slug=subject.slug)
        messages.error(request, "Failed to create Strand. Please check the form errors.")
    else:
        form = StrandForm(initial={'subject': subject})

    form.fields['subject'].widget = forms.HiddenInput()

    detail_post_url = reverse('subjects:subject_detail', kwargs={'slug': subject.slug})
    curriculum_stats = _subject_curriculum_stats(subject)

    return render(request, 'subjects/subject_detail.html', {
        'subject': subject,
        'strands': strands,
        'strand_count': curriculum_stats['strand_count'],
        'sub_strand_count': curriculum_stats['sub_strand_count'],
        'objective_count': curriculum_stats['objective_count'],
        'question_count': curriculum_stats['question_count'],
        'strands_has_more': strands_page.has_next(),
        'strands_next_page': strands_page.next_page_number() if strands_page.has_next() else None,
        'form': form,
        'subject_name_form': subject_name_form,
        'subject_edit_form': subject_edit_form,
        'curriculum_text': curriculum_text,
        'curriculum_preview': curriculum_preview,
        'curriculum_preview_token': curriculum_preview_token,
        'curriculum_preview_source': curriculum_preview_source,
        'curriculum_source': curriculum_source,
        'curriculum_import_warnings': curriculum_import_warnings,
        'objectives_text': objectives_text,
        'objectives_preview': objectives_preview,
        'objectives_preview_token': objectives_preview_token,
        'objectives_preview_source': objectives_preview_source,
        'objectives_source': objectives_source,
        'objectives_import_warnings': objectives_import_warnings,
        'objectives_import_scope': 'subject',
        'subject_detail_post_url': detail_post_url,
    })


@admin_curriculum_required
@require_GET
def subject_strands_page_view(request, slug):
    subject = get_object_or_404(Subject, slug=slug)
    try:
        page_number = max(1, int(request.GET.get('page', 1)))
    except (TypeError, ValueError):
        page_number = 1
    offset = (page_number - 1) * STRANDS_PER_PAGE
    rows = list(_subject_strands_queryset(subject)[offset:offset + STRANDS_PER_PAGE + 1])
    has_more = len(rows) > STRANDS_PER_PAGE
    strands = rows[:STRANDS_PER_PAGE]
    html = render_to_string(
        'subjects/partials/strand_list_items.html',
        {'strands': strands},
        request=request,
    )
    return JsonResponse({
        'html': html,
        'has_more': has_more,
        'next_page': page_number + 1 if has_more else None,
    })


@admin_curriculum_required
@require_GET
def grade_curriculum_sync_candidates_view(request, grade_slug):
    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    return JsonResponse({
        'grade': grade.name,
        'subjects': grade_curriculum_sync_candidates(grade),
    })


@admin_curriculum_required
@require_POST
def prepare_grade_curriculum_sync_subject_view(request, grade_slug):
    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level', 'discipline'),
        pk=request.POST.get('subject_id'),
        grade_level=grade,
        is_active=True,
    )
    try:
        preview = prepare_subject_sync(
            subject,
            request.POST.get('curriculum_text', ''),
        )
    except (AIServiceError, CurriculumImportError, ObjectivesImportError, CurriculumSyncError) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse({'preview': preview})


@admin_curriculum_required
@require_POST
def approve_grade_curriculum_sync_subject_view(request, grade_slug):
    grade = get_object_or_404(GradeLevel, slug=grade_slug)
    subject = get_object_or_404(
        Subject.objects.select_related('grade_level'),
        pk=request.POST.get('subject_id'),
        grade_level=grade,
        is_active=True,
    )
    try:
        result = approve_subject_sync(subject, request.POST.get('preview_token', ''))
    except (AIServiceError, CurriculumImportError, ObjectivesImportError, CurriculumSyncError, IntegrityError, DataError) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse({'result': result})


# ═══════════════ STRAND VIEWS ═══════════════

def strand_detail(request, slug):
    """Strand detail: all sub-strands under this strand + add sub-strand form."""
    strand = get_object_or_404(
        Strand.objects.select_related('subject', 'subject__grade_level', 'subject__discipline'),
        slug=slug,
    )
    sub_strands = strand.sub_strands.all().order_by('order', 'name')
    objectives = strand.strand_objectives.all().order_by('order', 'name')

    action = request.POST.get('action') if request.method == 'POST' else None
    strand_name_form = StrandNameForm(instance=strand)
    substrand_form = SubStrandForm(prefix='substrand', initial={'strand': strand})
    objective_form = StrandObjectiveForm(prefix='objective', initial={'strand': strand})

    if request.method == 'POST' and action == 'clear_strand_questions':
        if not request.user.is_authenticated or not request.user.is_superuser:
            raise PermissionDenied
        question_qs = Question.objects.filter(sub_strand__strand=strand)
        question_count = question_qs.count()
        with transaction.atomic():
            question_qs.delete()
        messages.success(request, f'Permanently deleted {question_count} question(s) from this strand.')
        return redirect('subjects:strand_detail', slug=strand.slug)
    elif request.method == 'POST' and action == 'rename_strand':
        if not _is_curriculum_admin(request.user):
            messages.error(request, "You don't have permission to edit curriculum names.")
            return redirect('subjects:strand_detail', slug=strand.slug)
        strand_name_form = StrandNameForm(request.POST, instance=strand)
        if strand_name_form.is_valid():
            strand_name_form.save()
            messages.success(request, 'Strand name updated successfully.')
            return redirect('subjects:strand_detail', slug=strand.slug)
        messages.error(request, 'Failed to update strand name. Please correct the error below.')
    elif request.method == 'POST' and action == 'create_substrand':
        substrand_form = SubStrandForm(request.POST, prefix='substrand')
        if substrand_form.is_valid():
            sub_strand = substrand_form.save(commit=False)
            sub_strand.strand = strand
            sub_strand.save()
            messages.success(request, f"Sub-strand '{sub_strand.name}' created!")
            return redirect('subjects:strand_detail', slug=strand.slug)
        messages.error(request, "Failed to create Sub-strand.")
    elif request.method == 'POST' and action == 'create_objective':
        objective_form = StrandObjectiveForm(request.POST, prefix='objective')
        if objective_form.is_valid():
            objective = objective_form.save(commit=False)
            objective.strand = strand
            objective.save()
            messages.success(request, f"Objective '{objective.name}' added to Strand!")
            return redirect('subjects:strand_detail', slug=strand.slug)
        messages.error(request, "Failed to add Objective.")

    substrand_form.fields['strand'].widget = forms.HiddenInput()
    objective_form.fields['strand'].widget = forms.HiddenInput()

    return render(request, 'subjects/strand_detail.html', {
        'strand': strand,
        'sub_strands': sub_strands,
        'sub_strand_count': sub_strands.count(),
        'question_count': Question.objects.filter(sub_strand__strand=strand).count(),
        'objectives': objectives,
        'strand_name_form': strand_name_form,
        'substrand_form': substrand_form,
        'objective_form': objective_form,
        'can_edit_curriculum': _is_curriculum_admin(request.user),
    })


# ═══════════════ SUB-STRAND VIEWS ═══════════════

def sub_strand_detail(request, slug):
    """Sub-strand detail: objectives under this sub-strand."""
    sub_strand = get_object_or_404(
        SubStrand.objects.select_related(
            'strand', 'strand__subject', 'strand__subject__grade_level',
        ),
        slug=slug,
    )
    objectives = sub_strand.sub_strand_objectives.all().order_by('order', 'name')
    can_manage_questions = bool(request.user.is_authenticated and request.user.is_superuser)
    questions = list(
        sub_strand.questions.prefetch_related('options').order_by('-created_at')
    ) if can_manage_questions else []

    action = request.POST.get('action') if request.method == 'POST' else None
    sub_strand_name_form = SubStrandNameForm(instance=sub_strand)
    if request.method == 'POST' and action == 'clear_substrand_questions':
        if not request.user.is_authenticated or not request.user.is_superuser:
            raise PermissionDenied
        question_qs = Question.objects.filter(sub_strand=sub_strand)
        question_count = question_qs.count()
        with transaction.atomic():
            question_qs.delete()
        messages.success(request, f'Permanently deleted {question_count} question(s) from this sub-strand.')
        return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
    elif request.method == 'POST' and action == 'toggle_question_active':
        question = get_object_or_404(
            Question,
            uuid=request.POST.get('question_uuid'),
            sub_strand=sub_strand,
        )
        if not _user_can_toggle_question(request.user, question):
            messages.error(request, "You don't have permission to change this question's status.")
            return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
        question.is_active = not question.is_active
        question.save(update_fields=['is_active', 'updated_at'])
        verb = 'activated' if question.is_active else 'deactivated'
        messages.success(request, f'Question {verb}.')
        return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
    elif request.method == 'POST' and action == 'rename_substrand':
        if not _is_curriculum_admin(request.user):
            messages.error(request, "You don't have permission to edit curriculum names.")
            return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
        sub_strand_name_form = SubStrandNameForm(request.POST, instance=sub_strand)
        if sub_strand_name_form.is_valid():
            sub_strand_name_form.save()
            messages.success(request, 'Sub-strand name updated successfully.')
            return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
        messages.error(request, 'Failed to update sub-strand name. Please correct the error below.')
        form = SubStrandObjectiveForm(initial={'sub_strand': sub_strand})
    elif request.method == 'POST' and action == 'create_objective':
        form = SubStrandObjectiveForm(request.POST)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.sub_strand = sub_strand
            obj.save()
            messages.success(request, f"Sub-strand Objective '{obj.name}' added!")
            return redirect('subjects:sub_strand_detail', slug=sub_strand.slug)
        messages.error(request, "Failed to add Objective.")
    else:
        form = SubStrandObjectiveForm(initial={'sub_strand': sub_strand})
    form.fields['sub_strand'].widget = forms.HiddenInput()

    user = request.user
    for question in questions:
        question.user_can_toggle = _user_can_toggle_question(user, question)
        question.user_can_reformat = _user_can_reformat_question(user, question)

    ai_prompt_generate_url = ''
    question_quiz_types = []
    if user.is_authenticated and (
        user.is_admin_role or user.is_staff or user.is_teacher
    ):
        from accounts.teacher_curriculum import QUESTION_QUIZ_TYPES

        ai_prompt_generate_url = reverse('accounts:teacher_ai_question_prompt_generate')
        question_quiz_types = QUESTION_QUIZ_TYPES

    return render(request, 'subjects/sub_strand_detail.html', {
        'sub_strand': sub_strand,
        'objectives': objectives,
        'questions': questions,
        'question_count': len(questions),
        'can_manage_questions': can_manage_questions,
        'form': form,
        'sub_strand_name_form': sub_strand_name_form,
        'can_edit_curriculum': _is_curriculum_admin(request.user),
        'ai_prompt_generate_url': ai_prompt_generate_url,
        'question_quiz_types': question_quiz_types,
    })


# ═══════════════ QUESTION CREATION (SUBJECT-LEVEL) ═══════════════

def _resolve_question_sub_strand(request, subject):
    """Return a sub-strand scoped to this subject from GET or POST params."""
    raw = request.POST.get('sub_strand_id') if request.method == 'POST' else request.GET.get('sub_strand')
    if not raw:
        return None
    try:
        sub_strand_pk = int(raw)
    except (TypeError, ValueError):
        return None
    return SubStrand.objects.filter(pk=sub_strand_pk, strand__subject_id=subject.pk).first()


@login_required(login_url='accounts:signin')
def create_question_for_subject(request, subject_id):
    """
    Create a Question associated with any SubStrand under the given Subject.

    URL param: `subject_id`.
    """
    user = request.user
    if not user.is_superuser:
        raise PermissionDenied

    subject = get_object_or_404(Subject, pk=subject_id)
    return_sub_strand = _resolve_question_sub_strand(request, subject)

    if request.method == 'POST':
        form = QuestionCreateForm(
            request.POST,
            request.FILES,
            subject_id=subject.pk,
            sub_strand_id=return_sub_strand.pk if return_sub_strand else None,
        )
        if form.is_valid():
            quiz = form.cleaned_data['quiz'].strip()
            difficulty = form.cleaned_data['difficulty']
            quiz_type = form.cleaned_data['quiz_type']
            sub_strand = form.cleaned_data['sub_strand']

            try:
                question = Question.objects.create(
                    quiz=quiz,
                    difficulty=difficulty,
                    quiz_type=quiz_type,
                    sub_strand=sub_strand,
                    score=0,
                    metadata=[],
                    is_active=True,
                    created_by=user,
                    prompt_image=form.cleaned_data.get('prompt_image'),
                    prompt_svg=form.cleaned_data.get('prompt_svg', ''),
                    prompt_audio=form.cleaned_data.get('prompt_audio'),
                    image_alt_text=(form.cleaned_data.get('image_alt_text') or '').strip(),
                )
            except Exception as e:
                messages.error(request, f"Failed to create question: {e}")
                return render(request, 'subjects/create_question.html', {
                    'subject': subject,
                    'form': form,
                    'return_sub_strand': return_sub_strand,
                })

            # Create Options when required by quiz_type
            if quiz_type == "Multiple Choice":
                for idx in range(1, 5):
                    txt = (form.cleaned_data.get(f"option_{idx}") or "").strip()
                    option_image = form.cleaned_data.get(f"option_{idx}_image")
                    if not txt and not option_image:
                        continue
                    Option.objects.create(
                        question=question,
                        option=txt,
                        option_image=option_image,
                        is_correct=form.cleaned_data.get(f"correct_{idx}") is True,
                        is_active=True,
                    )

            elif quiz_type == "True or False":
                true_txt = (form.cleaned_data.get("option_1") or "True").strip() or "True"
                false_txt = (form.cleaned_data.get("option_2") or "False").strip() or "False"
                try:
                    Option.objects.create(
                        question=question,
                        option=true_txt,
                        is_correct=form.cleaned_data.get("correct_1") is True,
                        is_active=True,
                    )
                    Option.objects.create(
                        question=question,
                        option=false_txt,
                        is_correct=form.cleaned_data.get("correct_2") is True,
                        is_active=True,
                    )
                except Exception as e:
                    messages.error(request, f"Question created, but failed to create options: {e}")
                    if return_sub_strand:
                        return redirect('subjects:sub_strand_detail', slug=return_sub_strand.slug)
                    return redirect('subjects:subject_detail', slug=subject.slug)

            messages.success(request, "Question created successfully!")
            if return_sub_strand:
                return redirect('subjects:sub_strand_detail', slug=return_sub_strand.slug)
            return redirect('subjects:subject_detail', slug=subject.slug)
    else:
        form = QuestionCreateForm(
            subject_id=subject.pk,
            sub_strand_id=return_sub_strand.pk if return_sub_strand else None,
        )

    return render(request, 'subjects/create_question.html', {
        'subject': subject,
        'form': form,
        'return_sub_strand': return_sub_strand,
    })
