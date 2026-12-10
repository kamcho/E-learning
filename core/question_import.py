"""Validate and bulk-create questions (+ options) from JSON payloads."""

from django.db import IntegrityError, transaction

from core.models import Option, Question
from core.question_math_normalize import normalize_question_item_math, normalize_question_math_text
from core.svg_sanitizer import sanitize_question_svg
from subjects.models import SubStrand

VALID_DIFFICULTIES = {choice[0] for choice in Question.DIFFICULTY_CHOICES}
VALID_QUIZ_TYPES = {choice[0] for choice in Question.QUIZ_TYPE_CHOICES}


def _resolve_sub_strand(data):
    """Return SubStrand from sub_strand_id or sub_strand_slug."""
    sub_strand_id = data.get('sub_strand_id')
    sub_strand_slug = (data.get('sub_strand_slug') or '').strip()

    if sub_strand_id is not None:
        try:
            pk = int(sub_strand_id)
        except (TypeError, ValueError):
            raise ValueError('sub_strand_id must be an integer.')
        sub_strand = SubStrand.objects.filter(pk=pk).first()
        if sub_strand:
            return sub_strand
        if not sub_strand_slug:
            raise ValueError(f'Sub-strand with id {pk} was not found.')

    if sub_strand_slug:
        sub_strand = SubStrand.objects.filter(slug=sub_strand_slug).first()
        if not sub_strand:
            raise ValueError(f'Sub-strand with slug "{sub_strand_slug}" was not found.')
        return sub_strand

    raise ValueError('Either sub_strand_id or sub_strand_slug is required.')


def _normalize_choices(raw_choices):
    if raw_choices is None:
        return []
    if not isinstance(raw_choices, list):
        raise ValueError('choices must be a list.')
    normalized = []
    for idx, item in enumerate(raw_choices):
        if not isinstance(item, dict):
            raise ValueError(f'choices[{idx}] must be an object.')
        option_text = normalize_question_math_text((item.get('option') or '').strip())
        if not option_text:
            raise ValueError(f'choices[{idx}].option is required.')
        normalized.append({
            'option': option_text,
            'is_correct': bool(item.get('is_correct', False)),
            'is_active': bool(item.get('is_active', True)),
        })
    return normalized


def _validate_choices_for_quiz_type(quiz_type, choices):
    correct_count = sum(1 for choice in choices if choice['is_correct'])

    if quiz_type == 'Multiple Choice':
        if len(choices) < 2:
            raise ValueError('Multiple Choice questions require at least 2 choices.')
        if correct_count < 1:
            raise ValueError('Multiple Choice questions require at least one correct choice.')

    elif quiz_type == 'True or False':
        if len(choices) != 2:
            raise ValueError('True or False questions require exactly 2 choices.')
        if correct_count != 1:
            raise ValueError('True or False questions require exactly one correct choice.')

    elif quiz_type == 'Fill in the Blank':
        if correct_count < 1:
            raise ValueError('Fill in the Blank questions require at least one correct choice.')

    elif quiz_type in ('OpenEnded', 'Matching'):
        return

    else:
        raise ValueError(f'Unsupported quiz_type "{quiz_type}".')


def validate_question_item(data, index=0):
    """Validate one question object; return cleaned dict ready for create."""
    if not isinstance(data, dict):
        raise ValueError(f'questions[{index}] must be an object.')

    quiz = normalize_question_math_text((data.get('quiz') or '').strip())
    if not quiz:
        raise ValueError(f'questions[{index}].quiz is required.')
    try:
        prompt_svg = sanitize_question_svg(data.get('prompt_svg') or '')
    except ValueError as exc:
        raise ValueError(f'questions[{index}].prompt_svg: {exc}') from exc

    difficulty = (data.get('difficulty') or '').strip()
    if difficulty not in VALID_DIFFICULTIES:
        raise ValueError(
            f'questions[{index}].difficulty must be one of: {", ".join(sorted(VALID_DIFFICULTIES))}.'
        )

    quiz_type = (data.get('quiz_type') or '').strip()
    if quiz_type not in VALID_QUIZ_TYPES:
        raise ValueError(
            f'questions[{index}].quiz_type must be one of: {", ".join(sorted(VALID_QUIZ_TYPES))}.'
        )

    sub_strand = _resolve_sub_strand(data)
    choices = _normalize_choices(data.get('choices'))
    _validate_choices_for_quiz_type(quiz_type, choices)

    metadata = data.get('metadata', [])
    if metadata is None:
        metadata = []
    if not isinstance(metadata, list):
        raise ValueError(f'questions[{index}].metadata must be a list.')
    if quiz_type == 'Matching':
        from core.matching import pairs_from_metadata, split_matching_pair

        has_metadata_pairs = bool(pairs_from_metadata(metadata))
        has_option_pairs = any(
            split_matching_pair(choice['option'])[0]
            and split_matching_pair(choice['option'])[1]
            for choice in choices
        )
        has_choice_answers = len(choices) >= 2
        if not (has_metadata_pairs or has_option_pairs or has_choice_answers):
            raise ValueError(
                'Matching questions need matching pairs in metadata or at least two answer choices.'
            )

    score = data.get('score', 0)
    try:
        score = int(score)
    except (TypeError, ValueError):
        raise ValueError(f'questions[{index}].score must be an integer.')

    is_active = data.get('is_active', True)
    if not isinstance(is_active, bool):
        raise ValueError(f'questions[{index}].is_active must be true or false.')

    return {
        'quiz': quiz,
        'prompt_svg': prompt_svg,
        'difficulty': difficulty,
        'quiz_type': quiz_type,
        'sub_strand': sub_strand,
        'choices': choices,
        'metadata': metadata,
        'score': score,
        'image_alt_text': (data.get('image_alt_text') or '').strip(),
        'is_active': is_active,
    }


def _question_dict_for_client(*, cleaned=None, raw=None):
    """Serializable question payload for the teacher review UI."""
    if cleaned:
        return {
            'quiz': cleaned['quiz'],
            'prompt_svg': cleaned['prompt_svg'],
            'difficulty': cleaned['difficulty'],
            'quiz_type': cleaned['quiz_type'],
            'sub_strand_id': cleaned['sub_strand'].pk,
            'sub_strand_slug': cleaned['sub_strand'].slug,
            'score': cleaned['score'],
            'metadata': cleaned['metadata'],
            'image_alt_text': cleaned['image_alt_text'],
            'is_active': cleaned['is_active'],
            'choices': [dict(choice) for choice in cleaned['choices']],
        }
    if isinstance(raw, dict):
        choices = []
        for item in raw.get('choices') or []:
            if not isinstance(item, dict):
                continue
            choices.append({
                'option': (item.get('option') or '').strip(),
                'is_correct': bool(item.get('is_correct', False)),
                'is_active': bool(item.get('is_active', True)),
            })
        is_active = raw.get('is_active', True)
        if not isinstance(is_active, bool):
            is_active = True
        return {
            'quiz': (raw.get('quiz') or '').strip(),
            'prompt_svg': raw.get('prompt_svg') or '',
            'difficulty': (raw.get('difficulty') or 'Easy').strip() or 'Easy',
            'quiz_type': (raw.get('quiz_type') or 'Multiple Choice').strip() or 'Multiple Choice',
            'sub_strand_id': raw.get('sub_strand_id'),
            'sub_strand_slug': (raw.get('sub_strand_slug') or '').strip(),
            'score': raw.get('score', 1),
            'metadata': raw.get('metadata') if isinstance(raw.get('metadata'), list) else [],
            'image_alt_text': (raw.get('image_alt_text') or '').strip(),
            'is_active': is_active,
            'choices': choices,
        }
    return {
        'quiz': '',
        'prompt_svg': '',
        'difficulty': 'Easy',
        'quiz_type': 'Multiple Choice',
        'sub_strand_id': None,
        'sub_strand_slug': '',
        'score': 1,
        'metadata': [],
        'image_alt_text': '',
        'is_active': True,
        'choices': [],
    }


def preview_questions_import(payload):
    """Validate questions without saving; return review rows for the teacher UI."""
    if not isinstance(payload, dict):
        raise ValueError('Request body must be a JSON object.')

    raw_questions = payload.get('questions')
    if raw_questions is None:
        raise ValueError('"questions" is required.')
    if not isinstance(raw_questions, list):
        raise ValueError('"questions" must be a list.')

    items = []
    valid_count = 0
    for index, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            items.append({
                'index': index,
                'status': 'invalid',
                'error': f'questions[{index}] must be an object.',
                'question': _question_dict_for_client(),
            })
            continue
        try:
            item = normalize_question_item_math(item)
            cleaned = validate_question_item(item, index=index)
            valid_count += 1
            items.append({
                'index': index,
                'status': 'valid',
                'question': _question_dict_for_client(cleaned=cleaned),
            })
        except ValueError as exc:
            items.append({
                'index': index,
                'status': 'invalid',
                'error': str(exc),
                'question': _question_dict_for_client(raw=item),
            })

    return {
        'preview': True,
        'total': len(items),
        'valid': valid_count,
        'invalid': len(items) - valid_count,
        'items': items,
    }


def create_question_from_item(cleaned, created_by):
    """Create one question and its options; return uuids."""
    with transaction.atomic():
        question = Question.objects.create(
            quiz=cleaned['quiz'],
            prompt_svg=cleaned['prompt_svg'],
            difficulty=cleaned['difficulty'],
            quiz_type=cleaned['quiz_type'],
            sub_strand=cleaned['sub_strand'],
            score=cleaned['score'],
            metadata=cleaned['metadata'],
            image_alt_text=cleaned['image_alt_text'],
            is_active=cleaned['is_active'],
            created_by=created_by,
        )

        choice_uuids = []
        for choice in cleaned['choices']:
            option = Option.objects.create(
                question=question,
                option=choice['option'],
                is_correct=choice['is_correct'],
                is_active=choice['is_active'],
            )
            choice_uuids.append(str(option.uuid))

    return str(question.uuid), choice_uuids


def bulk_create_questions(payload, created_by):
    """
    Create questions from a payload like {"questions": [...]}.
    Returns summary dict with per-item results.
    """
    if not isinstance(payload, dict):
        raise ValueError('Request body must be a JSON object.')

    raw_questions = payload.get('questions')
    if raw_questions is None:
        raise ValueError('"questions" is required.')
    if not isinstance(raw_questions, list):
        raise ValueError('"questions" must be a list.')
    if not raw_questions:
        raise ValueError('"questions" must not be empty.')

    results = []
    created_count = 0
    failed_count = 0

    for index, item in enumerate(raw_questions):
        try:
            cleaned = validate_question_item(item, index=index)
            question_uuid, choice_uuids = create_question_from_item(cleaned, created_by)
            results.append({
                'index': index,
                'status': 'created',
                'question_uuid': question_uuid,
                'choice_uuids': choice_uuids,
            })
            created_count += 1
        except IntegrityError:
            failed_count += 1
            results.append({
                'index': index,
                'status': 'failed',
                'error': (
                    'A question with the same prompt already exists in this sub-strand, '
                    'or a duplicate choice was provided.'
                ),
            })
        except ValueError as exc:
            failed_count += 1
            results.append({
                'index': index,
                'status': 'failed',
                'error': str(exc),
            })

    return {
        'created': created_count,
        'failed': failed_count,
        'results': results,
    }


# --- Copy/paste guidance (UI + AI prompts) ---------------------------------

QUESTION_IMPORT_UI_GUIDE = [
    {
        'title': 'Root shape',
        'detail': 'A single JSON object: {"questions": [ ... ]} (not a bare array).',
    },
    {
        'title': 'Each question',
        'detail': (
            'quiz, difficulty (Easy | Medium | Hard), quiz_type, sub_strand_id or sub_strand_slug, '
            'score (integer), and choices where required.'
        ),
    },
    {
        'title': 'quiz_type values',
        'detail': 'Multiple Choice, True or False, Fill in the Blank, OpenEnded, or Matching (exact spelling).',
    },
    {
        'title': 'choices',
        'detail': 'Array of {"option": "text", "is_correct": true|false}. Required for MC, T/F, and fill-in.',
    },
    {
        'title': 'Matching pairs',
        'detail': 'Matching questions need metadata as a list of {"left": "item", "right": "match"} pairs so learners can use the interactive matching controls.',
    },
    {
        'title': 'Quotes (important)',
        'detail': 'Use straight ASCII quotes " only — not curly “ ”. WhatsApp/messages often break JSON.',
    },
    {
        'title': 'Paste path',
        'detail': 'Copy from the AI chat in your browser and paste here. Avoid forwarding JSON via WhatsApp/SMS.',
    },
    {
        'title': 'No markdown',
        'detail': (
            'Do not wrap in ```json fences. No \\ at the end of lines. No \\[ or \\] around arrays. '
            'For LaTeX/math, every backslash in text must be doubled in JSON (e.g. \\\\frac not \\frac).'
        ),
    },
    {
        'title': 'Activation',
        'detail': 'Imported questions are active by default. Set "is_active": false on a question to import it as inactive.',
    },
]


def question_import_ai_delivery_rules():
    """
    Instructions appended to teacher AI prompts so the model returns paste-safe JSON.
    """
    types = ', '.join(sorted(VALID_QUIZ_TYPES))
    difficulties = ', '.join(sorted(VALID_DIFFICULTIES))
    return [
        '## Critical — JSON must paste into Soma Smart without editing',
        '',
        'Return ONE raw JSON object. Do not include explanations before or after.',
        '',
        'Character rules:',
        '- Use ONLY the straight ASCII double-quote character (") for all keys and string values.',
        '- NEVER use curly/smart quotes (“ ” ‘ ’) or typographic quotes — they break the importer.',
        '- Use lowercase JSON literals true and false (not "true" strings).',
        '',
        'Formatting rules:',
        '- Do NOT wrap the JSON in markdown code fences (no ```json).',
        '- Do NOT add backslashes before line breaks, brackets, or braces (no \\, no \\[, no \\{).',
        '- In string values, every literal backslash must be written twice in JSON (\\\\frac not \\frac; \\\\( not \\().',
        '- Pretty-printed JSON with normal newlines is fine; compact single-line JSON is also fine.',
        '',
        '## Mathematics display (MathJax on Soma Smart)',
        '- Wrap all math in $...$ (inline). Use \\\\frac{n}{d} for fractions, never leave bare 1/3 in final JSON.',
        '- Mixed numbers: $1\\\\frac{3}{4}$. Inequalities: $x \\\\geq 5$, $n < 10$. Algebra: $2x$, $x + 4 < 9$.',
        '- Choice lists of fractions: $\\frac{1}{3}$, $\\frac{1}{2}$, $\\frac{2}{3}$ (comma-separated inside or outside $ as needed).',
        '- Blanks: $\\underline{\\quad\\quad\\quad}$ — not \\_\\_\\_ or raw underscores.',
        '- Do not use \\(...\\) delimiters; only $...$.',
        '',
        'Schema reminder:',
        f'- difficulty: one of {difficulties}',
        f'- quiz_type: one of {types}',
        '- choices: array of objects with option (string) and is_correct (boolean).',
        '- OpenEnded: use "choices": [] or omit choices.',
        '- Matching: use "choices": [] and put every correct pair in metadata as [{"left": "item", "right": "match"}, ...].',
        '- Do not repeat the same quiz text twice for this sub-strand.',
        '- Do not duplicate the same option text twice on one question.',
    ]
