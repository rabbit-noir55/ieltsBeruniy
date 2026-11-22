"""Savol darajasidagi xatolarni tahlil qilish va AI coach report.

`TestResult.answers` ichida Reading/Listening savollarining javoblari saqlanadi.
Bu modul ularni birlashtirib, deterministik xulosa va (so'rov bo'lsa) AI izohini
qaytaradi. AI faqat noto'g'ri savollarni ko'radi; to'g'ri javoblar serverda.
"""

import hashlib
import json
import logging

from django.utils import timezone

from .ai_gateway import call_ai
from .gemini import parse_json_response
from .models import AIUsage, CoachReport, TestResult, User
from .study_analyzer import (
    SKILL_LABELS,
    _local_iso,
    _round_band,
    _type_label,
    _tashkent_day_bounds,
    get_profile,
    is_roundup_student,
)

logger = logging.getLogger(__name__)

COACH_DAILY_LIMIT = 3
EXPECTED_PART_MINUTES = {
    'reading': 20,
    'listening': 10,
}


def _attempt_rows(user, skill, series_id, test_num):
    return list(
        TestResult.objects.filter(
            student=user,
            skill=skill,
            series_id=series_id,
            test_num=test_num,
        ).order_by('part_num', 'task_part', 'updated_at')
    )


def _test_band(rows):
    bands = [row.band for row in rows if row.band is not None]
    if not bands:
        return None
    if rows and rows[0].skill in ('listening', 'reading'):
        return max(bands)
    return _round_band(sum(bands) / len(bands))


def _merge_questions(rows):
    merged = {}
    source = 'unknown'
    for row in rows:
        answers = row.answers if isinstance(row.answers, dict) else None
        if not answers:
            continue
        source = answers.get('source') or source
        part = row.part_num or answers.get('part')
        for item in answers.get('questions') or []:
            if not isinstance(item, dict):
                continue
            qid = str(item.get('qid') or item.get('number') or '')
            if not qid:
                continue
            entry = dict(item)
            entry['qid'] = qid
            entry['part'] = part
            merged[qid] = entry
    questions = sorted(
        merged.values(),
        key=lambda item: int(item.get('number') or item.get('qid') or 0),
    )
    return questions, source


def _summary(questions, rows):
    total = len(questions)
    correct = sum(1 for item in questions if item.get('isCorrect'))
    wrong = total - correct
    by_part = {}
    by_type = {}
    unanswered = 0
    for item in questions:
        key = str(item.get('part') or '—')
        part = by_part.setdefault(key, {'total': 0, 'correct': 0})
        part['total'] += 1
        if item.get('isCorrect'):
            part['correct'] += 1
        qtype = item.get('type') or 'unknown'
        bucket = by_type.setdefault(qtype, {'total': 0, 'correct': 0})
        bucket['total'] += 1
        if item.get('isCorrect'):
            bucket['correct'] += 1
        if not str(item.get('userAns') or '').strip() or item.get('userAns') == 'No answer':
            unanswered += 1

    for bucket in by_part.values():
        bucket['percent'] = int(round(bucket['correct'] / bucket['total'] * 100))
    for bucket in by_type.values():
        bucket['percent'] = int(round(bucket['correct'] / bucket['total'] * 100))

    clusters = []
    run = []
    for item in questions:
        if item.get('isCorrect'):
            if len(run) >= 3:
                clusters.append({
                    'from': run[0].get('number') or run[0].get('qid'),
                    'to': run[-1].get('number') or run[-1].get('qid'),
                    'count': len(run),
                })
            run = []
        else:
            run.append(item)
    if len(run) >= 3:
        clusters.append({
            'from': run[0].get('number') or run[0].get('qid'),
            'to': run[-1].get('number') or run[-1].get('qid'),
            'count': len(run),
        })

    pacing = []
    for row in rows:
        if not isinstance(row.answers, dict):
            continue
        duration = int(row.answers.get('duration_seconds') or 0)
        if not duration or not row.part_num:
            continue
        expected = EXPECTED_PART_MINUTES.get(row.skill, 20) * 60
        pacing.append({
            'part': row.part_num,
            'seconds': duration,
            'expected_seconds': expected,
            'flag': (
                'slow' if duration > expected * 1.3 else
                'rushed' if duration < expected * 0.5 else
                'ok'
            ),
        })

    return {
        'total': total,
        'correct': correct,
        'wrong': wrong,
        'accuracy': int(round(correct / total * 100)) if total else 0,
        'unanswered': unanswered,
        'by_part': by_part,
        'by_type': by_type,
        'clusters': clusters,
        'pacing': pacing,
    }


def attempt_key(skill, series_id, test_num):
    return f'{skill}:{series_id}:{test_num}'


def collect_attempt(user, skill, series_id, test_num):
    rows = _attempt_rows(user, skill, series_id, test_num)
    if not rows:
        raise ValueError('Natija topilmadi.')
    questions, source = _merge_questions(rows)
    summary = _summary(questions, rows)
    band = _test_band(rows)
    wrong = [
        {
            'qid': item.get('qid'),
            'number': item.get('number'),
            'part': item.get('part'),
            'type': item.get('type'),
            'type_label': _type_label(item.get('type')),
            'prompt': item.get('prompt') or '',
            'context': item.get('context') or '',
            'options': item.get('options') or [],
            'userAns': item.get('userAns') or '',
            'correctAns': item.get('correctAns') or '',
        }
        for item in questions if not item.get('isCorrect')
    ]
    attempts = [
        {
            'part': row.part_num,
            'band': row.band,
            'raw': row.raw_score,
            'duration_seconds': (
                (row.answers or {}).get('duration_seconds')
                if isinstance(row.answers, dict) else None
            ),
            'date': _local_iso(row.updated_at),
        }
        for row in rows
    ]
    current_hash = hashlib.sha256(
        json.dumps(
            [
                [item.get('qid'), item.get('userAns'), item.get('correctAns'),
                 bool(item.get('isCorrect'))]
                for item in questions
            ],
            ensure_ascii=False,
        ).encode('utf-8')
    ).hexdigest()
    report = CoachReport.objects.filter(
        user=user, skill=skill, series_id=series_id, test_num=test_num
    ).first()
    report_data = None
    if report and report.report and report.source_hash == current_hash:
        report_data = report.report
    profile = get_profile(user)
    return {
        'key': attempt_key(skill, series_id, test_num),
        'skill': skill,
        'skill_label': SKILL_LABELS.get(skill, skill),
        'series_id': series_id,
        'test_num': test_num,
        'source': source,
        'band': band,
        'parts': attempts,
        'questions': questions,
        'wrong': wrong,
        'summary': summary,
        'has_details': bool(questions),
        'report': report_data,
        'report_generated_at': _local_iso(report.generated_at) if report else None,
        'can_generate': bool(questions),
        'target_band': profile.target_band,
    }


def list_attempts(user):
    rows = list(
        TestResult.objects.filter(student=user)
        .order_by('-updated_at', '-id')
    )
    groups = {}
    for row in rows:
        key = attempt_key(row.skill, row.series_id, row.test_num)
        group = groups.setdefault(key, {
            'key': key,
            'skill': row.skill,
            'skill_label': SKILL_LABELS.get(row.skill, row.skill),
            'series_id': row.series_id,
            'test_num': row.test_num,
            'bands': [],
            'questions': {},
            'date': None,
        })
        if row.band is not None:
            group['bands'].append(row.band)
        if isinstance(row.answers, dict):
            for item in row.answers.get('questions') or []:
                if isinstance(item, dict):
                    qid = str(item.get('qid') or item.get('number') or '')
                    if qid:
                        group['questions'][qid] = bool(item.get('isCorrect'))
        group['date'] = group['date'] or _local_iso(row.updated_at)

    out = []
    for group in groups.values():
        bands = group.pop('bands')
        questions = group.pop('questions')
        group['band'] = max(bands) if bands else None
        group['has_details'] = bool(questions)
        group['total'] = len(questions)
        group['wrong_count'] = sum(1 for value in questions.values() if not value)
        out.append(group)
    out.sort(key=lambda item: item['date'] or '', reverse=True)
    return out[:20]


# ── AI coach ────────────────────────────────────────────────────────────────


COACH_SCHEMA = {
    'type': 'object',
    'properties': {
        'headline': {'type': 'string'},
        'verdict': {'type': 'string'},
        'strengths': {'type': 'array', 'items': {'type': 'string'}},
        'mistakes': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'qid': {'type': 'string'},
                    'category': {'type': 'string'},
                    'why': {'type': 'string'},
                    'fix': {'type': 'string'},
                },
                'required': ['qid', 'why', 'fix'],
            },
        },
        'patterns': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string'},
                    'evidence': {'type': 'string'},
                    'advice': {'type': 'string'},
                },
                'required': ['title', 'advice'],
            },
        },
        'lost_control': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'from': {'type': 'string'},
                    'to': {'type': 'string'},
                    'reason': {'type': 'string'},
                },
                'required': ['reason'],
            },
        },
        'next_actions': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'title': {'type': 'string'},
                    'how': {'type': 'string'},
                    'minutes': {'type': 'integer'},
                },
                'required': ['title', 'how'],
            },
        },
        'note': {'type': 'string'},
    },
    'required': ['headline', 'verdict', 'mistakes', 'patterns', 'next_actions'],
}


def _coach_prompt(attempt):
    summary = attempt['summary']
    wrong = attempt['wrong'][:20]
    payload = {
        'skill': attempt['skill'],
        'test': f"{attempt['series_id']}/{attempt['test_num']}",
        'band': attempt['band'],
        'target_band': attempt['target_band'],
        'summary': summary,
        'wrong_questions': wrong,
        'has_more_wrong': len(attempt['wrong']) > len(wrong),
    }
    return (
        "You are a strict but supportive IELTS coach. Analyse this student's "
        "actual mistakes and explain them in Uzbek (Latin). Do not invent facts. "
        "For every wrong question, explain the likely reason (paraphrase, "
        "distractor, vocabulary, grammar, instruction, time, spelling) and give "
        "a concrete fix. Identify patterns and moments where the student lost "
        "control (clusters of wrong answers). Keep each explanation 1-3 sentences. "
        "Return JSON only, matching the schema.\n\n"
        f"DATA:\n{json.dumps(payload, ensure_ascii=False)}\n"
    )


def _today_coach_calls(user):
    start, end = _tashkent_day_bounds()
    return AIUsage.objects.filter(
        user=user,
        feature='study_coach',
        success=True,
        created_at__gte=start,
        created_at__lte=end,
    ).count()


def coach_report(user, skill, series_id, test_num, force=False):
    if user.role != User.ROLE_STUDENT or is_roundup_student(user):
        raise PermissionError('Coach faqat IELTS o\'quvchilari uchun.')
    attempt = collect_attempt(user, skill, series_id, test_num)
    if not attempt['has_details']:
        raise ValueError(
            'Bu test uchun savol darajasidagi ma\'lumot yo\'q. Keyingi mockdan '
            'boshlab to\'liq tahlil ishlaydi.'
        )
    current_hash = hashlib.sha256(
        json.dumps(
            [
                [item.get('qid'), item.get('userAns'), item.get('correctAns'),
                 bool(item.get('isCorrect'))]
                for item in attempt['questions']
            ],
            ensure_ascii=False,
        ).encode('utf-8')
    ).hexdigest()
    cached = CoachReport.objects.filter(
        user=user, skill=skill, series_id=series_id, test_num=test_num
    ).first()
    if cached and cached.report and cached.source_hash == current_hash and not force:
        return {
            'report': cached.report,
            'cached': True,
            'generated_at': _local_iso(cached.generated_at),
            'tier': cached.tier or 'smart',
        }
    if _today_coach_calls(user) >= COACH_DAILY_LIMIT:
        raise RuntimeError(
            'Bugun uchun AI coach limiti tugadi. Ertaga qayta urinib ko\'ring.'
        )
    result = call_ai(
        _coach_prompt(attempt),
        'study_coach',
        user=user,
        tier='smart',
        tool='boost',
        temperature=0.3,
        max_tokens=4000,
        response_schema=COACH_SCHEMA,
        timeout=150,
        meta={'attempt': attempt['key']},
    )
    if not result.get('success'):
        raise RuntimeError(result.get('error') or 'AI coach javob bermadi.')
    report = parse_json_response(result.get('text') or '')
    if not isinstance(report, dict) or not report.get('headline'):
        raise RuntimeError('AI coach javobi formati noto\'g\'ri.')
    report['mistakes'] = (report.get('mistakes') or [])[:20]
    report['patterns'] = (report.get('patterns') or [])[:8]
    report['next_actions'] = (report.get('next_actions') or [])[:6]
    CoachReport.objects.update_or_create(
        user=user, skill=skill, series_id=series_id, test_num=test_num,
        defaults={
            'report': report,
            'source_hash': current_hash,
            'model': result.get('model') or '',
            'tier': 'smart',
            'generated_at': timezone.now(),
        },
    )
    return {
        'report': report,
        'cached': False,
        'generated_at': _local_iso(timezone.now()),
        'tier': 'smart',
    }
