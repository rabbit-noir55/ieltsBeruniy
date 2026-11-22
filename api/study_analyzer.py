"""Band Booster: o'quv natijalarini tahlil qilish, diagnostika va AI reja.

Bu modul faqat o'qish/analitika bilan shug'ullanadi; HTTP qatlami `views.py`da.
Barcha hisoblar foydalanuvchining o'z `TestResult` yozuvlariga asoslanadi.
"""

import json
import logging
from datetime import datetime, time
from statistics import mean
from zoneinfo import ZoneInfo

from django.utils import timezone

from .ai_gateway import call_ai
from .gemini import parse_json_response
from .models import (
    AIUsage,
    CambridgeMock,
    MockTest,
    StudyProfile,
    TestResult,
    User,
    UserGroup,
)

logger = logging.getLogger(__name__)

TASHKENT_TZ = ZoneInfo('Asia/Tashkent')
SKILLS = ('listening', 'reading', 'writing', 'speaking')
SKILL_LABELS = {
    'listening': 'Listening',
    'reading': 'Reading',
    'writing': 'Writing',
    'speaking': 'Speaking',
}
ROUNDUP_BLOCKED_MESSAGE = 'Band Booster faqat IELTS guruhlari uchun.'


# ── Yordamchilar ────────────────────────────────────────────────────────────


def is_roundup_student(user):
    return (
        getattr(user, 'is_authenticated', False)
        and getattr(user, 'role', '') == User.ROLE_STUDENT
        and getattr(user, 'group_id', None)
        and user.group.group_type == UserGroup.GROUP_TYPE_ROUNDUP
    )


def _round_band(value):
    if value is None:
        return None
    whole = int(value)
    frac = value - whole
    if frac < 0.25:
        return float(whole)
    if frac < 0.75:
        return whole + 0.5
    return float(whole + 1)


def _tashkent_day_bounds():
    now = timezone.now().astimezone(TASHKENT_TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start.replace(hour=23, minute=59, second=59, microsecond=999999)


def _local_iso(value):
    return timezone.localtime(value).isoformat() if value else None


def get_profile(user):
    profile, _ = StudyProfile.objects.get_or_create(user=user)
    return profile


def _profile_payload(profile):
    return {
        'target_band': profile.target_band,
        'exam_date': profile.exam_date.isoformat() if profile.exam_date else None,
        'weekly_hours': profile.weekly_hours,
        'focus_skills': profile.focus_skills or [],
        'has_plan': bool(profile.plan),
        'plan_generated_at': _local_iso(profile.plan_generated_at),
    }


def profile_payload(profile):
    return _profile_payload(profile)


def _test_band(skill, rows):
    bands = [row.band for row in rows if row.band is not None]
    if not bands:
        return None
    if skill in ('listening', 'reading'):
        # L/R qatorlari cumulative: eng katta qiymat — eng to'liq natija.
        return max(bands)
    if skill == 'writing':
        tasks = {row.task_part: row.band for row in rows if row.task_part}
        if tasks.get(1) is not None and tasks.get(2) is not None:
            return _round_band(tasks[1] / 3 + tasks[2] * 2 / 3)
        return tasks.get(2, tasks.get(1, max(bands)))
    if skill == 'speaking':
        return _round_band(mean(bands))
    return max(bands)


def _collect_tests(user):
    rows = list(
        TestResult.objects.filter(student=user).order_by('-updated_at', '-id')
    )
    grouped = {}
    for row in rows:
        key = (row.skill, row.series_id, row.test_num)
        grouped.setdefault(key, []).append(row)

    tests = []
    for (skill, series_id, test_num), items in grouped.items():
        parts = {}
        for row in items:
            part_key = row.part_num if row.part_num is not None else row.task_part
            if part_key is not None and row.band is not None:
                parts[str(part_key)] = row.band
        updated = max((row.updated_at for row in items), default=None)
        tests.append({
            'skill': skill,
            'series_id': series_id,
            'test_num': test_num,
            'band': _test_band(skill, items),
            'parts': parts,
            'updated_at': updated,
            'submitted_at': min((row.submitted_at for row in items), default=None),
        })
    tests.sort(key=lambda item: item['updated_at'] or item['submitted_at'], reverse=True)
    return tests


def _skill_stats(tests, skill):
    skill_tests = [item for item in tests if item['skill'] == skill]
    bands = [item['band'] for item in skill_tests if item['band'] is not None]
    parts = {}
    for item in skill_tests:
        for key, value in item['parts'].items():
            parts.setdefault(key, []).append(value)
    part_stats = {
        key: round(mean(values), 2)
        for key, values in parts.items() if values
    }
    return {
        'attempts': len(skill_tests),
        'avg_band': round(mean(bands), 2) if bands else None,
        'best_band': max(bands) if bands else None,
        'latest_band': skill_tests[0]['band'] if skill_tests else None,
        'trend': [item['band'] for item in skill_tests[:3] if item['band'] is not None][::-1],
        'parts': part_stats,
        'has_data': bool(skill_tests),
    }


def _build_weak(skills, target_band, diagnostic):
    weak = []
    target = target_band or None

    available = [
        (skill, data) for skill, data in skills.items()
        if data['avg_band'] is not None
    ]
    available.sort(key=lambda item: item[1]['avg_band'])
    for skill, data in available[:2]:
        gap = round(target - data['avg_band'], 2) if target else None
        weak.append({
            'kind': 'skill',
            'skill': skill,
            'label': SKILL_LABELS[skill],
            'value': data['avg_band'],
            'gap': gap,
            'severity': 'high' if (target and data['avg_band'] < target - 1) else 'medium',
            'advice': (
                f"{SKILL_LABELS[skill]} o'rtacha {data['avg_band']} — "
                f"eng past ko'rsatkich. Haftada kamida 2 marta mashq qiling."
            ),
        })

    for skill, data in skills.items():
        parts = data.get('parts') or {}
        if not parts:
            continue
        part, band = min(parts.items(), key=lambda item: item[1])
        if target and band >= target - 0.5:
            continue
        weak.append({
            'kind': 'part',
            'skill': skill,
            'label': f"{SKILL_LABELS[skill]} · {'Part' if skill in ('listening', 'reading') else 'Task'} {part}",
            'value': band,
            'gap': round(target - band, 2) if target else None,
            'severity': 'high' if (target and band < target - 1) else 'medium',
            'advice': f"Shu qism eng past ({band}). Avval shu qismdan mashq qiling.",
        })

    by_type = (diagnostic or {}).get('by_type') or {}
    low_types = [
        (key, value) for key, value in by_type.items()
        if value.get('percent') is not None and value['percent'] < 70
    ]
    low_types.sort(key=lambda item: item[1]['percent'])
    for key, value in low_types[:2]:
        weak.append({
            'kind': 'question_type',
            'skill': (diagnostic or {}).get('skill', ''),
            'label': _type_label(key),
            'value': value['percent'],
            'gap': None,
            'severity': 'medium',
            'advice': f"Savol turi bo'yicha aniqlik {value['percent']}% — qo'shimcha mashq kerak.",
        })

    return weak[:6]


def _type_label(raw):
    labels = {
        'input': 'Gap to‘ldirish',
        'single_choice': 'Bitta variant',
        'multiple_choice': 'Bir nechta variant',
        'true_false_not_given': 'True/False/Not Given',
        'yes_no_not_given': 'Yes/No/Not Given',
        'matching': 'Matching',
        'summary': 'Summary',
        'select': 'Word bank',
        'table': 'Jadval',
    }
    return labels.get(raw, raw or 'Savol')


def build_snapshot(user):
    profile = get_profile(user)
    tests = _collect_tests(user)
    skills = {skill: _skill_stats(tests, skill) for skill in SKILLS}
    target = profile.target_band
    weak = _build_weak(skills, target, profile.diagnostic)
    recent = [
        {
            'skill': item['skill'],
            'series_id': item['series_id'],
            'test_num': item['test_num'],
            'band': item['band'],
            'date': _local_iso(item['updated_at'] or item['submitted_at']),
        }
        for item in tests[:10]
    ]

    plan = profile.plan or {}
    tasks = []
    for week in plan.get('weeks', []) if isinstance(plan, dict) else []:
        for task in week.get('tasks', []) or []:
            if task.get('id'):
                tasks.append(task['id'])
    done = [task_id for task_id in tasks if profile.task_state.get(task_id)]
    progress = int(round(len(done) / len(tasks) * 100)) if tasks else 0

    return {
        'profile': _profile_payload(profile),
        'skills': skills,
        'weak': weak,
        'recent': recent,
        'diagnostic': profile.diagnostic or {},
        'plan': plan,
        'task_state': profile.task_state or {},
        'progress': progress,
        'needs_diagnostic': not any(data['has_data'] for data in skills.values()),
    }


def sanitize_context(user):
    """HTML tool'lar uchun PII'siz, yengil o'quv konteksti."""
    snapshot = build_snapshot(user)
    profile = snapshot['profile']
    plan = snapshot['plan'] or {}
    return {
        'user': {
            'id': user.id,
            'name': user.full_name or '',
            'group': user.group.name if user.group_id else '',
            'group_type': user.group.group_type if user.group_id else '',
            'target_band': profile['target_band'],
            'exam_date': profile['exam_date'],
        },
        'skills': snapshot['skills'],
        'weak': snapshot['weak'][:5],
        'recent': snapshot['recent'][:5],
        'plan_summary': {
            'generated_at': profile['plan_generated_at'],
            'weeks': len(plan.get('weeks', [])) if isinstance(plan, dict) else 0,
            'progress': snapshot['progress'],
        },
    }


# ── Diagnostika ─────────────────────────────────────────────────────────────


def _candidate_mocks(skill):
    sources = [('our', MockTest), ('cambridge', CambridgeMock)]
    items = []
    for source, model in sources:
        queryset = model.objects.filter(skill=skill, is_published=True)
        for mock in queryset[:5]:
            parts = (mock.payload or {}).get('parts') or []
            if parts:
                items.append((source, mock, parts))
    return items


def diagnostic_start(user, skill):
    if skill not in ('reading', 'listening'):
        raise ValueError("Diagnostika faqat Reading/Listening uchun.")
    from django.core.cache import cache

    day_key = timezone.now().astimezone(TASHKENT_TZ).date().isoformat()
    limit_key = f'boost-diag:{user.id}:{skill}:{day_key}'
    try:
        used = int(cache.get(limit_key) or 0)
    except (TypeError, ValueError):
        used = 0
    if used >= 5:
        raise ValueError('Bugun uchun diagnostika limiti tugadi.')
    candidates = _candidate_mocks(skill)
    if not candidates:
        raise ValueError('Diagnostika uchun mock test topilmadi.')

    source, mock, parts = candidates[0]
    try:
        cache.set(limit_key, used + 1, 86400)
    except Exception:
        pass
    part_index = 1
    part = parts[0] or {}
    for index, candidate in enumerate(parts, start=1):
        if candidate and candidate.get('questions'):
            part_index = index
            part = candidate
            break

    questions = []
    for question in part.get('questions') or []:
        questions.append({
            key: question.get(key)
            for key in ('type', 'inputs', 'number', 'prompt', 'context', 'options', 'instruction')
            if key in question
        })
    clean_part = {
        'part': part.get('part') or part_index,
        'title': part.get('title') or '',
        'instruction': part.get('instruction') or '',
        'passages': part.get('passages') or [],
        'audio_url': part.get('audio_url') or '',
        'questions': questions,
    }
    return {
        'session': {
            'skill': skill,
            'source': source,
            'series_id': mock.series_id,
            'test_num': mock.test_num,
            'part_index': part_index,
        },
        'part': clean_part,
        'total': len(questions),
    }


def _normalize_answer(value):
    if isinstance(value, (list, tuple)):
        return {str(item).strip().lower() for item in value if str(item).strip()}
    text = str(value or '').strip().lower()
    return {text} if text else set()


def diagnostic_submit(user, data):
    skill = (data.get('skill') or '').strip()
    source = (data.get('source') or 'our').strip()
    try:
        series_id = int(data.get('series_id'))
        test_num = int(data.get('test_num'))
        part_index = int(data.get('part_index') or 1)
    except (TypeError, ValueError) as exc:
        raise ValueError('Diagnostika ma\'lumotlari noto\'g\'ri.') from exc

    model = CambridgeMock if source == 'cambridge' else MockTest
    mock = model.objects.filter(
        skill=skill, series_id=series_id, test_num=test_num, is_published=True
    ).first()
    if not mock:
        raise ValueError('Diagnostika testi topilmadi.')

    parts = (mock.payload or {}).get('parts') or []
    if part_index < 1 or part_index > len(parts):
        raise ValueError('Diagnostika qismi topilmadi.')
    part = parts[part_index - 1] or {}
    answer_key = (mock.payload or {}).get('answer_key') or {}

    answers = data.get('answers') or {}
    by_type = {}
    wrong = []
    correct_answers = {}
    score = 0
    total = 0

    for question in part.get('questions') or []:
        number = question.get('number')
        if number is None:
            continue
        total += 1
        qtype = question.get('type') or 'input'
        accepted = answer_key.get(str(number)) or answer_key.get(number) or []
        accepted_set = _normalize_answer(accepted)
        user_set = _normalize_answer(answers.get(str(number), answers.get(number)))
        is_correct = bool(user_set) and user_set == accepted_set
        if is_correct:
            score += 1
        bucket = by_type.setdefault(qtype, {'total': 0, 'correct': 0})
        bucket['total'] += 1
        if is_correct:
            bucket['correct'] += 1
        else:
            wrong.append({
                'number': number,
                'type': qtype,
                'prompt': (question.get('prompt') or '')[:300],
                'context': (question.get('context') or '')[:300],
                'options': question.get('options') or [],
                'user': sorted(user_set),
                'correct': accepted,
            })
        correct_answers[str(number)] = accepted

    for bucket in by_type.values():
        bucket['percent'] = int(round(bucket['correct'] / bucket['total'] * 100)) if bucket['total'] else 0

    percent = int(round(score / total * 100)) if total else 0
    summary = {
        'skill': skill,
        'source': source,
        'series_id': series_id,
        'test_num': test_num,
        'part_index': part_index,
        'score': score,
        'total': total,
        'percent': percent,
        'by_type': by_type,
        'wrong': wrong,
        'at': timezone.now().isoformat(),
    }
    profile = get_profile(user)
    profile.diagnostic = summary
    profile.diagnostic_at = timezone.now()
    profile.save(update_fields=['diagnostic', 'diagnostic_at', 'updated_at'])

    return {
        'score': score,
        'total': total,
        'percent': percent,
        'by_type': by_type,
        'wrong': wrong,
        'correct_answers': correct_answers,
    }


# ── AI reja ─────────────────────────────────────────────────────────────────


PLAN_SCHEMA = {
    'type': 'object',
    'properties': {
        'summary': {'type': 'string'},
        'focus_areas': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'skill': {'type': 'string'},
                    'why': {'type': 'string'},
                    'target': {'type': 'string'},
                },
                'required': ['skill', 'why'],
            },
        },
        'weeks': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'week': {'type': 'integer'},
                    'goal': {'type': 'string'},
                    'tasks': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'day': {'type': 'string'},
                                'title': {'type': 'string'},
                                'description': {'type': 'string'},
                                'minutes': {'type': 'integer'},
                                'type': {'type': 'string'},
                            },
                            'required': ['day', 'title', 'minutes'],
                        },
                    },
                },
                'required': ['week', 'goal', 'tasks'],
            },
        },
        'daily_routine': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string'},
                    'minutes': {'type': 'integer'},
                },
                'required': ['title', 'minutes'],
            },
        },
        'milestones': {'type': 'array', 'items': {'type': 'string'}},
        'tips': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['summary', 'weeks'],
}


def _plan_prompt(snapshot):
    profile = snapshot['profile']
    compact = {
        'target_band': profile['target_band'],
        'exam_date': profile['exam_date'],
        'weekly_hours': profile['weekly_hours'],
        'focus_skills': profile['focus_skills'],
        'skills': {
            skill: {
                'attempts': data['attempts'],
                'avg_band': data['avg_band'],
                'best_band': data['best_band'],
                'latest_band': data['latest_band'],
                'parts': data['parts'],
            }
            for skill, data in snapshot['skills'].items()
        },
        'weak': snapshot['weak'],
        'diagnostic': {
            'skill': (snapshot['diagnostic'] or {}).get('skill'),
            'percent': (snapshot['diagnostic'] or {}).get('percent'),
            'by_type': (snapshot['diagnostic'] or {}).get('by_type'),
        },
    }
    return (
        "You are an experienced IELTS coach. Build a realistic weekly study plan "
        "in Uzbek for this student. Use only the provided data. Be concrete: each "
        "task must name a skill, a part/question type and an action. The plan "
        "should fit the weekly hours. Return JSON only.\n\n"
        f"STUDENT DATA:\n{json.dumps(compact, ensure_ascii=False)}\n"
    )


def _assign_task_ids(plan):
    for week_index, week in enumerate(plan.get('weeks') or [], start=1):
        week['week'] = week.get('week') or week_index
        for task_index, task in enumerate(week.get('tasks') or [], start=1):
            task['id'] = f"w{week_index}-t{task_index}"
    return plan


def generate_plan(user):
    profile = get_profile(user)
    day_start, day_end = _tashkent_day_bounds()
    used = AIUsage.objects.filter(
        user=user,
        feature='study_plan',
        success=True,
        created_at__gte=day_start,
        created_at__lte=day_end,
    ).exists()
    if used and profile.plan:
        return {'plan': profile.plan, 'cached': True, 'generated_at': _local_iso(profile.plan_generated_at)}

    snapshot = build_snapshot(user)
    result = call_ai(
        _plan_prompt(snapshot),
        'study_plan',
        user=user,
        temperature=0.4,
        max_tokens=5000,
        response_schema=PLAN_SCHEMA,
        timeout=120,
    )
    if not result.get('success'):
        raise RuntimeError(result.get('error') or 'AI reja yaratilmadi.')
    plan = parse_json_response(result.get('text') or '')
    if not isinstance(plan, dict) or not plan.get('weeks'):
        raise RuntimeError('AI reja formati noto\'g\'ri.')
    plan = _assign_task_ids(plan)
    profile.plan = plan
    profile.plan_generated_at = timezone.now()
    profile.task_state = {}
    profile.save(update_fields=['plan', 'plan_generated_at', 'task_state', 'updated_at'])
    return {'plan': plan, 'cached': False, 'generated_at': _local_iso(profile.plan_generated_at)}


def toggle_task(user, task_id, done):
    task_id = str(task_id or '').strip()
    if not task_id or len(task_id) > 80:
        raise ValueError('Vazifa ID noto\'g\'ri.')
    profile = get_profile(user)
    state = dict(profile.task_state or {})
    if done:
        state[task_id] = True
    else:
        state.pop(task_id, None)
    profile.task_state = state
    profile.save(update_fields=['task_state', 'updated_at'])
    snapshot = build_snapshot(user)
    return {
        'task_state': snapshot['task_state'],
        'progress': snapshot['progress'],
    }
