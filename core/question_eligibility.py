"""Eligibility rules for questions that can be added to learner quizzes."""


def question_meets_quiz_requirements(question):
    """Return whether a question has the content required by its answer format."""
    if not question.is_active or not (question.quiz or '').strip():
        return False

    from core.presentation import active_options_for_question

    options = active_options_for_question(question)
    quiz_type = question.quiz_type

    if quiz_type == 'Multiple Choice':
        return bool(options) and any(option.is_correct for option in options)

    if quiz_type == 'True or False':
        return len(options) == 2 and sum(option.is_correct for option in options) == 1

    if quiz_type == 'Fill in the Blank':
        return any(
            option.is_correct and (option.option or '').strip()
            for option in options
        )

    if quiz_type == 'Matching':
        from core.matching import parse_matching_pairs

        return bool(parse_matching_pairs(question))

    if quiz_type == 'OpenEnded':
        return True

    return False


def eligible_quiz_questions(queryset):
    """Return active questions with valid answer data, prefetching active options."""
    from django.db.models import Prefetch

    from core.models import Option

    prepared = queryset.filter(is_active=True).prefetch_related(
        Prefetch(
            'options',
            queryset=Option.objects.filter(is_active=True).order_by('created_at'),
            to_attr='active_options',
        ),
    )
    return [question for question in prepared if question_meets_quiz_requirements(question)]
