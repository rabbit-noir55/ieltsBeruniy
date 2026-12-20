"""Competition (English Learning League) API.

Model: har hafta 5 ta task. Ptichka bor = 20 ball. Kech qo'yilgan ptichka
(`is_late`) ko'rinadi, lekin ball hisoblanmaydi.
"""


from django.db import IntegrityError
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from . import pin_guard, webauthn
from .models import ExaminerLink, TaskCheck, User, Week, WebAuthnCredential

SKILLS = [c[0] for c in TaskCheck.SKILL_CHOICES]
POINTS = TaskCheck.POINTS


def _today():
    return timezone.localtime(timezone.now()).date()


def _active_week():
    return Week.objects.filter(is_active=True).first()


def _is_late(week, today=None):
    """Late: faol hafta emas yoki hafta tugagan."""
    today = today or _today()
    return (not week.is_active) or (today > week.end_date)


def _get_week(request):
    """?week=<id> | ?week=active | ?week=all"""
    raw = request.query_params.get('week', 'active')
    if raw == 'all':
        return None, 'all'
    if raw in ('', 'active'):
        return _active_week(), 'active'
    try:
        return get_object_or_404(Week, pk=int(raw)), 'id'
    except (ValueError, TypeError):
        return _active_week(), 'active'


def _can_edit(user, student_id):
    if user.role == User.ROLE_TEACHER:
        return True
    if not getattr(user, 'is_examiner', False):
        return False
    link = (
        ExaminerLink.objects.filter(examiner=user, student_id=student_id)
        .select_related('student')
        .first()
    )
    if not link:
        return False
    # Faqat guruhdoshlar bir-biriga ptichka qo'ya oladi.
    return bool(user.group_id) and link.student.group_id == user.group_id


def _editable_ids(user):
    """Ro'yxat uchun: qaysi o'quvchilarga ruxsat bor (N+1 so'rovsiz).

    None — hamma o'quvchi (ustoz), aks holda ruxsat etilgan id'lar to'plami.
    """
    if user.role == User.ROLE_TEACHER:
        return None
    if not getattr(user, 'is_examiner', False) or not user.group_id:
        return set()
    return set(
        ExaminerLink.objects.filter(
            examiner=user, student__group_id=user.group_id
        ).values_list('student_id', flat=True)
    )


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def leaderboard(request):
    """Reyting jadvali: o'quvchilar × 5 ta task + ball."""
    week, mode = _get_week(request)
    today = _today()

    # Faqat kerakli ustunlar — guruhning logo_data (base64) kabi og'ir
    # maydonlari bu yerga tortilmasin, aks holda javob juda sekinlashadi.
    student_rows = list(
        User.objects.filter(role=User.ROLE_STUDENT, group__isnull=False)
        .values('id', 'first_name', 'last_name', 'username', 'group__name')
        .order_by('first_name', 'last_name')
    )
    student_ids = [s['id'] for s in student_rows]

    if mode == 'all':
        checks = TaskCheck.objects.filter(student_id__in=student_ids)
    elif week is None:
        checks = TaskCheck.objects.none()
    else:
        checks = TaskCheck.objects.filter(student_id__in=student_ids, week=week)

    # student_id -> {skill: is_late}
    mark_map = {}
    for c in checks:
        mark_map.setdefault(c.student_id, {})[c.skill] = c.is_late

    rows = []
    editable_ids = _editable_ids(request.user)
    for s in student_rows:
        sid = s['id']
        marks = mark_map.get(sid, {})
        checks_out = {}
        score = 0
        late_count = 0
        for skill in SKILLS:
            if skill not in marks:
                checks_out[skill] = None
            elif marks[skill]:
                checks_out[skill] = 'late'
                late_count += 1
            else:
                checks_out[skill] = 'done'
                score += POINTS
        full_name = f"{s['first_name']} {s['last_name']}".strip()
        rows.append({
            'student_id': sid,
            'name': full_name or s['username'],
            'group': s['group__name'] or '',
            'checks': checks_out,
            'score': score,
            'late_count': late_count,
            'is_me': sid == request.user.id,
            'can_edit': editable_ids is None or sid in editable_ids,
        })

    rows.sort(key=lambda r: (-r['score'], r['name'].lower()))

    return Response({
        'week': None if week is None else {
            'id': week.id,
            'label': week.label,
            'start_date': str(week.start_date),
            'end_date': str(week.end_date),
            'is_active': week.is_active,
        },
        'mode': mode,
        'max_score': POINTS * len(SKILLS),
        'points_per_task': POINTS,
        'skills': SKILLS,
        'today': str(today),
        'is_teacher': request.user.role == User.ROLE_TEACHER,
        'is_examiner': bool(getattr(request.user, 'is_examiner', False)),
        'has_pin': request.user.has_pin,
        'has_biometric': request.user.webauthn_credentials.exists(),
        'rows': rows,
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def my_progress(request):
    """O'quvchining barcha haftalar bo'yicha ptichkalari."""
    if request.user.role != User.ROLE_STUDENT:
        return Response({'weeks': [], 'total': 0})

    weeks = Week.objects.all()
    checks = TaskCheck.objects.filter(student=request.user)
    by_week = {}
    for c in checks:
        by_week.setdefault(c.week_id, []).append(c)

    out = []
    total = 0
    for w in weeks:
        rows = by_week.get(w.id, [])
        done = [c for c in rows if not c.is_late]
        late = [c for c in rows if c.is_late]
        score = len(done) * POINTS
        total += score
        out.append({
            'week': {
                'id': w.id,
                'label': w.label,
                'start_date': str(w.start_date),
                'end_date': str(w.end_date),
                'is_active': w.is_active,
            },
            'checks': {c.skill: ('late' if c.is_late else 'done') for c in rows},
            'score': score,
            'late_count': len(late),
        })

    return Response({
        'weeks': out,
        'total': total,
        'max_score': POINTS * len(SKILLS),
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def toggle_check(request):
    """Ptichkani qo'yish / qaytarish.

    Body: {"student": <id>, "skill": "writing", "week": <id> (ixtiyoriy)}
    """
    user = request.user
    student_id = request.data.get('student')
    skill = (request.data.get('skill') or '').strip()

    if skill not in SKILLS:
        return Response(
            {'detail': 'Notogri task.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    student = User.objects.filter(pk=student_id, role=User.ROLE_STUDENT).first()
    if not student:
        return Response(
            {'detail': "O'quvchi topilmadi."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not _can_edit(user, student.id):
        return Response(
            {'detail': 'Ruxsat yo\'q.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    # Examiner tasdiqlash — biometrik (WebAuthn) yoki 4 xonali PIN.
    if user.role != User.ROLE_TEACHER and getattr(user, 'is_examiner', False):
        method = (request.data.get('auth_method') or 'pin').strip()
        if method == 'biometric':
            payload = request.data.get('webauthn') or {}
            credential = WebAuthnCredential.objects.filter(
                user=user,
                credential_id=str(payload.get('credential_id') or ''),
            ).first()
            if not credential:
                return Response(
                    {'detail': 'Biometrik qurilma topilmadi.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            try:
                sign_count = webauthn.verify_assertion(payload, user, credential)
            except webauthn.WebAuthnError as exc:
                return Response(
                    {'detail': f'Biometrik tasdiqlash amalga oshmadi: {exc}'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if sign_count > credential.sign_count:
                credential.sign_count = sign_count
            credential.last_used_at = timezone.now()
            credential.save(update_fields=['sign_count', 'last_used_at'])
        else:
            if not user.has_pin:
                return Response(
                    {
                        'detail': (
                            "Avval 4 xonali PIN o'rnating yoki biometrik "
                            'tasdiqlashni yoqing: Sozlamalar.'
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pin = str(request.data.get('pin') or '').strip()
            if pin_guard.is_locked(user):
                return Response(
                    {'detail': pin_guard.LOCKED_MESSAGE},
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            if not user.check_pin(pin):
                pin_guard.record_failure(user)
                return Response(
                    {'detail': "PIN noto'g'ri."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            pin_guard.reset(user)

    week_id = request.data.get('week')
    if week_id:
        week = get_object_or_404(Week, pk=week_id)
    else:
        week = _active_week()
        if week is None:
            return Response(
                {'detail': 'Faol hafta yo\'q.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    existing = TaskCheck.objects.filter(
        student=student, week=week, skill=skill
    ).first()

    # Qaytarish (examiner ham, ustoz ham)
    if existing:
        existing.delete()
        return Response({
            'checked': False,
            'is_late': False,
            'student': student.id,
            'skill': skill,
            'week': week.id,
        })

    late = _is_late(week)
    try:
        TaskCheck.objects.create(
            student=student,
            week=week,
            skill=skill,
            checked_by=user,
            is_late=late,
        )
    except IntegrityError:
        pass

    return Response({
        'checked': True,
        'is_late': late,
        'student': student.id,
        'skill': skill,
        'week': week.id,
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def weeks(request):
    """Haftalar ro'yxati (selector uchun)."""
    data = [
        {
            'id': w.id,
            'label': w.label,
            'start_date': str(w.start_date),
            'end_date': str(w.end_date),
            'is_active': w.is_active,
        }
        for w in Week.objects.all()
    ]
    return Response({'weeks': data})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def my_students(request):
    """Examiner uchun: bog'langan o'quvchilar."""
    is_teacher = request.user.role == User.ROLE_TEACHER
    if is_teacher:
        links = ExaminerLink.objects.select_related('student').all()
    else:
        links = ExaminerLink.objects.filter(
            examiner=request.user
        ).select_related('student')

    return Response({
        'students': [
            {'id': link.student_id, 'name': link.student.full_name}
            for link in links
        ],
        'is_teacher': is_teacher,
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def league_table(request):
    """Guruhning Competition Excel/Google Sheet jadvali.

    O'quvchi o'z guruhining jadvalini ko'radi. Ustoz `?group=<id>` bilan
    istalgan guruhni tanlashi mumkin. Admin guruh sozlamasida kiritgan
    `competition_url` Google Sheets havolasi CSV sifatida o'qiladi.
    """
    from .league_sheet import fetch_league_table
    from .models import UserGroup

    user = request.user
    is_teacher = user.role == User.ROLE_TEACHER
    groups_meta = None
    group = None

    if is_teacher:
        all_groups = list(UserGroup.objects.order_by('name'))
        groups_meta = [
            {
                'id': g.id,
                'name': g.name,
                'has_table': bool(g.competition_url),
            }
            for g in all_groups
        ]
        group_id = request.query_params.get('group')
        if group_id:
            try:
                group = UserGroup.objects.filter(pk=int(group_id)).first()
            except (TypeError, ValueError):
                group = None
        if group is None and getattr(user, 'group_id', None):
            group = user.group
        if group is None:
            group = next((g for g in all_groups if g.competition_url), None)
    else:
        group = user.group

    if group is None:
        return Response({
            'configured': False,
            'group': None,
            'groups': groups_meta,
            'message': "Siz guruhga biriktirilmagansiz.",
        })

    group_meta = {'id': group.id, 'name': group.name, 'has_table': bool(group.competition_url)}
    if not group.competition_url:
        return Response({
            'configured': False,
            'group': group_meta,
            'groups': groups_meta,
            'message': "Bu guruh uchun Competition jadvali hali kiritilmagan.",
        })

    try:
        table = fetch_league_table(group.competition_url)
    except ValueError as exc:
        return Response({
            'configured': True,
            'group': group_meta,
            'groups': groups_meta,
            'error': str(exc),
        })

    table.update({
        'configured': True,
        'group': group_meta,
        'groups': groups_meta,
    })
    return Response(table)
