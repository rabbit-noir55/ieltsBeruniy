import json
import os
from datetime import timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth import authenticate
from django.db import IntegrityError
from django.db.models import Avg, Count, Max, Q
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response

import requests as http_requests

from django.conf import settings

from .attendance import distance_m, is_lesson_day, now_tashkent
from .permissions import BLOCKED_MESSAGE
from .throttles import AuthThrottle
from . import pin_guard, webauthn
from .devices import (
    account_summary,
    bind_device,
    device_conflict,
    new_account_conflict,
    release_device,
    resolve_device,
)
from .telegram_groups import sync_user_groups
from . import study_analyzer, study_coach
from .models import (
    AIUsage, Attendance, ScanEvent, TestResult, Tool, TypingResult, User,
    UserGroup, WebAuthnCredential,
)
from .serializers import (
    RegisterSerializer,
    StudyProfileSerializer,
    TestResultSerializer,
    TypingResultSerializer,
    UserSerializer,
    UserGroupSerializer,
)


TASHKENT_TZ = ZoneInfo('Asia/Tashkent')


def tashkent_day_bounds():
    """Joriy Toshkent kunining boshi va oxirini UTC'da qaytaradi."""
    now_tz = timezone.now().astimezone(TASHKENT_TZ)
    day_start = now_tz.replace(
        hour=0, minute=0, second=0, microsecond=0
    ).astimezone(dt_timezone.utc)
    return day_start, day_start + timedelta(days=1)


def health(request):
    # Render avtomatik beradigan commit — deploy versiyasini tekshirish uchun.
    commit = (os.environ.get('RENDER_GIT_COMMIT') or 'local')[:7]
    return JsonResponse({
        "status": "ok",
        "service": "EnthusiasticEnglish API",
        "commit": commit,
    })


def _device_blocked_response(user):
    return Response(
        {
            'detail': "Bu qurilma boshqa hisobga bog'langan. "
                      "Boshqa hisob bilan kirish uchun hisobni almashtiring.",
            'code': 'device_linked',
            'account': account_summary(user),
        },
        status=status.HTTP_409_CONFLICT,
    )


def _sync_user_groups_safe(user):
    try:
        sync_user_groups(user, reason='site_login')
    except Exception:
        pass


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def register(request):
    device = resolve_device(request)
    linked = new_account_conflict(device)
    if linked:
        return _device_blocked_response(linked)

    serializer = RegisterSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    user = serializer.save()
    bind_device(device, user)
    _sync_user_groups_safe(user)
    token, _ = Token.objects.get_or_create(user=user)
    return Response(
        {'token': token.key, 'user': UserSerializer(user).data},
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def login(request):
    email = request.data.get('email', '').strip().lower()
    password = request.data.get('password', '')
    if not email:
        return Response(
            {'detail': 'Email kiritilishi shart.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    user = authenticate(username=email, password=password)
    if user is None:
        return Response(
            {'detail': 'Email yoki parol notogri.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    if getattr(user, 'is_blocked', False):
        return Response(
            {'detail': BLOCKED_MESSAGE},
            status=status.HTTP_403_FORBIDDEN,
        )

    device = resolve_device(request)
    linked = device_conflict(device, user)
    if linked:
        return _device_blocked_response(linked)

    bind_device(device, user)
    _sync_user_groups_safe(user)
    token, _ = Token.objects.get_or_create(user=user)
    return Response({'token': token.key, 'user': UserSerializer(user).data})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def google_login(request):
    """Google ID token ni tekshiradi, user yaratadi/tapadi, token qaytaradi."""
    credential = request.data.get('credential')
    if not credential:
        return Response({'detail': 'Google token kiritilmadi.'}, status=status.HTTP_400_BAD_REQUEST)

    # Google tokeninfo endpoint orqali tekshirish
    try:
        resp = http_requests.get(
            'https://oauth2.googleapis.com/tokeninfo',
            params={'id_token': credential},
            timeout=10,
        )
        if resp.status_code != 200:
            return Response({'detail': 'Google token yaroqsiz.'}, status=status.HTTP_401_UNAUTHORIZED)
        google_data = resp.json()
    except Exception:
        return Response({'detail': 'Google bilan ulanishda xatolik.'}, status=status.HTTP_502_BAD_GATEWAY)

    email = google_data.get('email')
    if not email:
        return Response({'detail': 'Google hisobidan email olinmadi.'}, status=status.HTTP_400_BAD_REQUEST)
    email = email.strip().lower()

    verified = google_data.get('email_verified')
    if verified is not None and str(verified).lower() != 'true':
        return Response(
            {'detail': 'Google email tasdiqlanmagan.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    given_name = google_data.get('given_name', '')
    family_name = google_data.get('family_name', '')

    teacher_emails = {e.lower() for e in getattr(settings, 'TEACHER_EMAILS', [])}
    is_teacher_email = email in teacher_emails

    # Email bo'yicha user topish
    user = User.objects.filter(email__iexact=email).first()
    device = resolve_device(request)

    if user:
        # Ustoz allowlist'idagi email bo'lsa — rolni ustozga ko'taramiz.
        if is_teacher_email and user.role != User.ROLE_TEACHER:
            user.role = User.ROLE_TEACHER
            user.save(update_fields=['role'])
        linked = device_conflict(device, user)
        if linked:
            return _device_blocked_response(linked)
        bind_device(device, user)
        _sync_user_groups_safe(user)
        # Mavjud user — token qaytar
        token, _ = Token.objects.get_or_create(user=user)
        return Response({'token': token.key, 'user': UserSerializer(user).data})

    linked = new_account_conflict(device)
    if linked:
        return _device_blocked_response(linked)

    # Yangi user yaratish. Parol ataylab o'rnatilmaydi: foydalanuvchi Google
    # bilan kiradi, xohlasa Sozlamalarda o'z parolini qo'yadi.
    user = User(
        email=email,
        first_name=given_name,
        last_name=family_name,
        role=User.ROLE_TEACHER if is_teacher_email else User.ROLE_STUDENT,
    )
    user.set_unusable_password()
    user.save()  # save() will auto-generate unique username from email
    bind_device(device, user)

    token, _ = Token.objects.get_or_create(user=user)
    return Response(
        {'token': token.key, 'user': UserSerializer(user).data},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def device_status(request):
    """Qurilma qaysi hisobga bog'langanini qaytaradi (login ekrani uchun)."""
    device = resolve_device(request)
    if device and device.user_id:
        return Response({
            'linked': True,
            'account': account_summary(device.user),
            'platform': device.platform,
            'can_switch': True,
        })
    return Response({
        'linked': False,
        'account': None,
        'platform': device.platform if device else 'web',
        'can_switch': False,
    })


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def device_release(request):
    """Qurilma–hisob bog'lanishini uzadi (hisobni almashtirish)."""
    device = resolve_device(request)
    release_device(device)
    return Response({'ok': True})


def _clean_person_name(value):
    return ' '.join(str(value or '').split())


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def complete_name(request):
    """Telegram hisobida ism-familiyani majburiy tasdiqlash."""
    first_name = _clean_person_name(request.data.get('first_name'))
    last_name = _clean_person_name(request.data.get('last_name'))
    errors = {}
    for field, value in (('first_name', first_name), ('last_name', last_name)):
        if len(value) < 2:
            errors[field] = 'Kamida 2 ta harf kiriting.'
        elif len(value) > 150:
            errors[field] = 'Juda uzun.'
        elif any(char.isdigit() for char in value):
            errors[field] = "Raqam bo'lmasligi kerak."
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)

    user = request.user
    user.first_name = first_name
    user.last_name = last_name
    user.name_confirmed = True
    user.save(update_fields=['first_name', 'last_name', 'name_confirmed'])
    return Response(UserSerializer(user).data)


@api_view(['GET', 'PATCH'])
@permission_classes([permissions.IsAuthenticated])
def me(request):
    if request.method == 'PATCH':
        serializer = UserSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)
    return Response(UserSerializer(request.user).data)


def _google_credential_email(credential):
    """Google ID token'dan tasdiqlangan emailni qaytaradi.

    Token yaroqsiz, email tasdiqlanmagan yoki tarmoq xatosi bo'lsa — None.
    """
    if not credential:
        return None
    try:
        resp = http_requests.get(
            'https://oauth2.googleapis.com/tokeninfo',
            params={'id_token': credential},
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None
    if str(data.get('email_verified', 'true')).lower() != 'true':
        return None
    email = (data.get('email') or '').strip().lower()
    return email or None


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def change_password(request):
    old_password = request.data.get('old_password', '')
    new_password = request.data.get('new_password', '')
    credential = request.data.get('credential')

    # Paroli yo'q foydalanuvchi (Telegram/Google) eski parolni kiritmaydi.
    verified = not request.user.has_usable_password()
    if not verified and old_password:
        verified = request.user.check_password(old_password)
    # Google hisobi bilan tasdiqlash — paroli bor, lekin joriy parolni
    # bilmaydigan foydalanuvchi uchun (masalan, eski Google hisoblari).
    if not verified and credential:
        google_email = _google_credential_email(credential)
        if not google_email or google_email != (request.user.email or '').strip().lower():
            return Response(
                {'detail': 'Google hisobi mos kelmadi.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        verified = True
    if not verified:
        return Response(
            {'detail': 'Eski parol notogri.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(new_password) < 6:
        return Response(
            {'detail': 'Yangi parol kamida 6 belgidan iborat bolishi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    request.user.set_password(new_password)
    # O'quvchi o'z parolini o'rnatgach, ustoz panelida eski parol
    # ko'rinib qolmasligi uchun oddiy parolni tozalaymiz.
    request.user.password_plain = ''
    request.user.save(update_fields=['password', 'password_plain'])
    return Response({'detail': 'Parol muvaffaqiyatli ozgartirildi.'})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def set_pin(request):
    """Examiner 4 xonali PIN o'rnatadi yoki yangilaydi.

    PIN allaqachon mavjud bo'lsa, joriy PIN talab qilinadi — boshqa
    qurilmada ochiq qolgan sessiya PINni jimgina almashtira olmaydi.
    """
    pin = str(request.data.get('pin') or '').strip()
    if not pin.isdigit() or len(pin) != 4:
        return Response(
            {'detail': "PIN 4 xonali son bo'lishi kerak."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if request.user.has_pin:
        if pin_guard.is_locked(request.user):
            return Response(
                {'detail': pin_guard.LOCKED_MESSAGE},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        if not request.user.check_pin(request.data.get('old_pin') or ''):
            pin_guard.record_failure(request.user)
            return Response(
                {'detail': "Joriy PIN noto'g'ri."},
                status=status.HTTP_403_FORBIDDEN,
            )
        pin_guard.reset(request.user)
    request.user.set_pin(pin)
    request.user.save(update_fields=['pin_hash'])
    return Response({'ok': True, 'has_pin': True})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def webauthn_register_options(request):
    """Biometrik qurilmani ulash uchun WebAuthn parametrlari."""
    origin = request.headers.get('Origin', '')
    return Response({
        'challenge': webauthn.make_challenge(request.user, 'register'),
        'rp': {
            'id': webauthn.rp_id_for_origin(origin),
            'name': webauthn.rp_name(),
        },
        'user': {
            'id': webauthn.b64url_encode(str(request.user.pk).encode('utf-8')),
            'name': request.user.email or request.user.username,
            'displayName': request.user.full_name or request.user.username,
        },
        'pubKeyCredParams': [
            {'type': 'public-key', 'alg': -7},
            {'type': 'public-key', 'alg': -257},
        ],
        'timeout': 60000,
        'attestation': 'none',
        'authenticatorSelection': {
            'authenticatorAttachment': 'platform',
            'residentKey': 'preferred',
            'userVerification': 'required',
        },
        'excludeCredentials': [
            {
                'type': 'public-key',
                'id': credential.credential_id,
                'transports': credential.transport_list,
            }
            for credential in request.user.webauthn_credentials.all()
        ],
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def webauthn_register(request):
    """`navigator.credentials.create()` natijasini tekshirib saqlaydi."""
    try:
        data = webauthn.verify_registration(request.data, request.user)
    except webauthn.WebAuthnError as exc:
        return Response(
            {'detail': f'Biometrik qurilma ulanmadi: {exc}'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    credential = WebAuthnCredential.objects.filter(
        credential_id=data['credential_id']
    ).first()
    if credential and credential.user_id != request.user.pk:
        return Response(
            {'detail': "Bu qurilma boshqa hisobga bog'langan."},
            status=status.HTTP_409_CONFLICT,
        )

    transports = request.data.get('transports') or []
    if isinstance(transports, list):
        transports = ','.join(str(item) for item in transports if item)
    else:
        transports = str(transports)

    if credential:
        credential.public_key = data['public_key']
        credential.sign_count = data['sign_count']
        credential.transports = transports[:100]
        credential.save(update_fields=['public_key', 'sign_count', 'transports'])
    else:
        credential = WebAuthnCredential.objects.create(
            user=request.user,
            credential_id=data['credential_id'],
            public_key=data['public_key'],
            sign_count=data['sign_count'],
            transports=transports[:100],
            label=(request.data.get('label') or '')[:100],
        )
    return Response({
        'ok': True,
        'has_biometric': True,
        'credential_id': credential.credential_id,
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def webauthn_auth_options(request):
    """Biometrik tasdiqlash uchun challenge va ruxsat etilgan kalitlar."""
    credentials = list(request.user.webauthn_credentials.all())
    if not credentials:
        return Response(
            {'detail': 'Biometrik qurilma ulanmagan.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    origin = request.headers.get('Origin', '')
    return Response({
        'challenge': webauthn.make_challenge(request.user, 'auth'),
        'rpId': webauthn.rp_id_for_origin(origin),
        'timeout': 60000,
        'userVerification': 'required',
        'allowCredentials': [
            {
                'type': 'public-key',
                'id': credential.credential_id,
                'transports': credential.transport_list,
            }
            for credential in credentials
        ],
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def webauthn_remove(request):
    """Biometrik qurilmani o'chiradi (bittasi yoki hammasi)."""
    queryset = request.user.webauthn_credentials.all()
    credential_id = (request.data.get('credential_id') or '').strip()
    if credential_id:
        queryset = queryset.filter(credential_id=credential_id)
    removed, _ = queryset.delete()
    return Response({
        'ok': True,
        'removed': removed,
        'has_biometric': request.user.webauthn_credentials.exists(),
    })


class ResultViewSet(viewsets.ModelViewSet):
    queryset = TestResult.objects.select_related('student').all()
    serializer_class = TestResultSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = super().get_queryset()
        if self.request.user.role == User.ROLE_STUDENT:
            return qs.filter(student=self.request.user)
        return qs

    # ── Natija himoyasi ─────────────────────────────────────────────────────
    # O'quvchilar natijalarni o'zgartira (band/raw_score soxtalashtirish) yoki
    # o'chira olmasligi kerak. DELETE kunlik limitni chetlab o'tishga yordam
    # berardi; PATCH esa band'ni to'g'ridan-to'g'ri 9.0 qilib qo'yishga imkon
    # berardi. Frontend natijalarni faqat POST (yaratish) va GET (o'qish)
    # bilan ishlatadi — shuning uchun o'quvchi uchun boshqa yozish metodlari
    # butunlay yopiladi. O'qituvchilar/o'quvchilar paneli to'liq CRUD saqlaydi.
    def _student_deny_write(self, request):
        if request.user.role == User.ROLE_STUDENT:
            return Response(
                {'detail': "O'quvchilar natijalarni tahrirlay yoki o'chira olmaydi."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    def update(self, request, *args, **kwargs):
        denied = self._student_deny_write(request)
        if denied:
            return denied
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        denied = self._student_deny_write(request)
        if denied:
            return denied
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        denied = self._student_deny_write(request)
        if denied:
            return denied
        return super().destroy(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        data = request.data.copy()
        if request.user.role == User.ROLE_STUDENT:
            data['student_id'] = request.user.id
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        defaults = {
            k: serializer.validated_data[k]
            for k in ['raw_score', 'total_questions', 'band', 'answers']
            if k in serializer.validated_data
        }
        lookup = {
            'student': serializer.validated_data['student'],
            'skill': serializer.validated_data['skill'],
            'series_id': serializer.validated_data['series_id'],
            'test_num': serializer.validated_data['test_num'],
            'part_num': serializer.validated_data.get('part_num'),
            'task_part': serializer.validated_data.get('task_part'),
        }

        # ── Daily limit: students may submit only ONE speaking/writing test per
        #    Tashkent day. Reading/listening are unlimited. Within the single
        #    allowed test, all task/part submissions are permitted; a different
        #    test (other series/test_num) is rejected until the next day.
        if (
            request.user.role == User.ROLE_STUDENT
            and serializer.validated_data['skill'] in ("speaking", "writing")
        ):
            day_start, day_end = tashkent_day_bounds()
            prev_tests = (
                TestResult.objects.filter(
                    student=serializer.validated_data['student'],
                    skill=serializer.validated_data['skill'],
                    submitted_at__gte=day_start,
                    submitted_at__lt=day_end,
                )
                .values('series_id', 'test_num')
                .distinct()
            )
            if prev_tests.exists():
                allowed = {
                    (t['series_id'], t['test_num']) for t in prev_tests
                }
                if (lookup['series_id'], lookup['test_num']) not in allowed:
                    return Response(
                        {
                            'detail': (
                                "You've already submitted today's "
                                f"{lookup['skill']} test. A different test is "
                                "available again after midnight (Tashkent time)."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        obj, created = TestResult.objects.update_or_create(
            defaults=defaults, **lookup
        )
        out = self.get_serializer(obj).data
        return Response(out, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


# ── Typing test (Monkeytype uslubida) ───────────────────────────────────────

VALID_TYPING_MODES = dict(TypingResult.MODE_CHOICES)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def typing_results(request):
    if request.method == 'POST':
        serializer = TypingResultSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(student=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    qs = TypingResult.objects.filter(student=request.user)
    mode = request.query_params.get('mode')
    if mode and mode in VALID_TYPING_MODES:
        qs = qs.filter(mode=mode)
    data = TypingResultSerializer(qs[:50], many=True).data
    return Response({'results': data})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def typing_leaderboard(request):
    """
    Leaderboard: har bir mode uchun har o'quvchidan ENG YAXSHI WPM bo'yicha
    TOP-20. Javobda joriy foydalanuvchining ham o'rni va eng yaxshisi bor.
    """
    mode = request.query_params.get('mode') or 'mixed'
    if mode not in VALID_TYPING_MODES:
        return Response(
            {'detail': f'mode {list(VALID_TYPING_MODES.keys())} dan bo\'lishi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    qs = TypingResult.objects.filter(mode=mode)
    best_per_user = (
        qs.values('student_id')
        .annotate(best_wpm=Max('wpm'))
        .order_by('-best_wpm', 'student_id')[:20]
    )
    ids = [row['student_id'] for row in best_per_user]
    users = {u.id: u for u in User.objects.filter(id__in=ids)}
    meta = (
        qs.filter(student_id__in=ids)
        .values('student_id')
        .annotate(acc=Avg('accuracy'))
    )
    acc_by_user = {m['student_id']: m['acc'] for m in meta}

    entries = []
    for i, row in enumerate(best_per_user, start=1):
        user = users.get(row['student_id'])
        if not user:
            continue
        entries.append({
            'rank': i,
            'student_id': row['student_id'],
            'name': user.full_name,
            'wpm': round(row['best_wpm'], 1),
            'accuracy': round(acc_by_user.get(row['student_id'], 0) or 0, 1),
        })

    me = None
    mine = (
        TypingResult.objects.filter(student=request.user, mode=mode)
        .aggregate(best=Max('wpm'), avg_acc=Avg('accuracy'))
    )
    if mine['best'] is not None:
        better = (
            TypingResult.objects.filter(mode=mode, wpm__gt=mine['best'])
            .values('student_id').distinct().count()
        )
        me = {
            'rank': better + 1,
            'student_id': request.user.id,
            'wpm': round(mine['best'], 1),
            'accuracy': round(mine['avg_acc'] or 0, 1),
        }

    return Response({
        'mode': mode,
        'entries': entries,
        'me': me,
    })


# ── Groups (public API for frontend) ────────────────────────────────────────

@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def group_list(request):
    """Barcha guruhlar ro'yxati (frontend header uchun)."""
    groups = UserGroup.objects.annotate(
        user_count=Count('users', filter=Q(users__role=User.ROLE_STUDENT))
    )
    data = UserGroupSerializer(groups, many=True).data
    return Response(data)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def group_detail_by_slug(request, slug):
    """Bitta guruhning to'liq ma'lumotlari (students, schedule, ielts_date)."""
    group = UserGroup.objects.filter(slug=slug).first()
    if not group:
        return Response({'detail': 'Guruhi topilmadi.'}, status=status.HTTP_404_NOT_FOUND)
    students = group.users.filter(role=User.ROLE_STUDENT).order_by('first_name', 'username')
    student_data = [
        {'id': s.id, 'full_name': s.full_name, 'username': s.username}
        for s in students
    ]
    data = UserGroupSerializer(group, context={'request': request}).data
    data['students'] = student_data
    data['student_count'] = len(student_data)
    return Response(data)


# ── AI Tool endpoints ────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def ai_chat(request):
    """AI chat — prompt yuborish va javob olish."""
    prompt = (request.data.get('prompt') or '').strip()
    if not prompt:
        return Response({'detail': 'Prompt kiritilishi shart.'}, status=status.HTTP_400_BAD_REQUEST)

    from .ai_gateway import call_ai
    from .gemini import parse_json_response
    result = call_ai(prompt, 'tools', user=request.user)
    if not result['success']:
        return Response({'detail': result['error']}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    parsed = parse_json_response(result['text'])
    return Response({
        'data': parsed or result['text'],
        'raw': result['text'],
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def writing_feedback(request):
    """Writing baholash — admin panelda tanlangan AI model orqali."""
    task_part = request.data.get('task_part')
    essay_text = (request.data.get('essay_text') or '').strip()

    if task_part not in (1, 2):
        return Response({'detail': 'task_part 1 yoki 2 bo\'lishi kerak.'}, status=status.HTTP_400_BAD_REQUEST)
    if len(essay_text.split()) < 10:
        return Response({'detail': 'Essay juda qisqa (kamida 10 so\'z).'}, status=status.HTTP_400_BAD_REQUEST)

    from .ai_gateway import call_ai
    from .gemini import parse_json_response

    word_target = 150 if task_part == 1 else 250
    prompt = f"""You are an experienced IELTS examiner. Evaluate this Writing Task {task_part} response.
Criteria: Task Achievement, Coherence & Cohesion, Lexical Resource, Grammatical Range & Accuracy.

ESSAY:
\"\"\"
{essay_text}
\"\"\"

Target: ~{word_target} words. Return ONLY this JSON:
{{
  "taskAchievement": {{"band": <0-9, step 0.5>, "comment": "<short>"}},
  "coherenceCohesion": {{"band": <0-9, step 0.5>, "comment": "<short>"}},
  "lexicalResource": {{"band": <0-9, step 0.5>, "comment": "<short>"}},
  "grammaticalRange": {{"band": <0-9, step 0.5>, "comment": "<short>"}},
  "overallBand": <average rounded to 0.5>,
  "wordCount": <number>,
  "strengths": ["<strength>"],
  "improvements": ["<improvement>"],
  "summary": "<2-3 sentence summary>"
}}"""

    result = call_ai(prompt, 'writing', user=request.user, temperature=0.5)
    if not result['success']:
        return Response({'detail': result['error']}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    parsed = parse_json_response(result['text'])
    if not parsed:
        return Response({'detail': 'Javobni tushib bo\'lmadi.', 'raw': result['text']}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({'data': parsed})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def speaking_feedback(request):
    """Speaking baholash — admin panelda tanlangan AI model orqali."""
    prompt = (request.data.get('prompt') or '').strip()
    if not prompt:
        return Response({'detail': 'Prompt kiritilishi shart.'}, status=status.HTTP_400_BAD_REQUEST)

    from .ai_gateway import call_ai
    from .gemini import parse_json_response
    result = call_ai(prompt, 'speaking', user=request.user, temperature=0.5)
    if not result['success']:
        return Response({'detail': result['error']}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    parsed = parse_json_response(result['text'])
    if not parsed:
        return Response({'detail': 'Javobni tushib bo\'lmadi.', 'raw': result['text']}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({'data': parsed})



# ─────────────────────────────────────────────────────────────────────────────
#  Our Mock: ustoz qo'shgan testlar (frontend o'qiydi)
# ─────────────────────────────────────────────────────────────────────────────
def _mock_blocked(user):
    """Round Up o'quvchilari mock testlarga kira olmaydi."""
    if not getattr(user, 'is_authenticated', False):
        return False
    if getattr(user, 'role', '') != User.ROLE_STUDENT or not user.group_id:
        return False
    return user.group.group_type == UserGroup.GROUP_TYPE_ROUNDUP


MOCK_BLOCKED_MESSAGE = 'Mock testlar faqat IELTS guruhlari uchun.'


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def our_mocks_list(request):
    """Barcha chop etilgan mocklar: [{series, skills, titles}]."""
    if _mock_blocked(request.user):
        return Response(
            {'detail': MOCK_BLOCKED_MESSAGE},
            status=status.HTTP_403_FORBIDDEN,
        )
    from .models import MockTest

    items = {}
    # Faqat yengil ustunlar — `payload` (katta JSON) ro'yxat uchun kerak emas,
    # aks holda javob o'nlab sekundga cho'ziladi.
    for mock in MockTest.objects.filter(is_published=True).values(
        'series_id', 'skill', 'title'
    ).order_by('series_id', 'skill'):
        entry = items.setdefault(
            mock['series_id'],
            {'series': mock['series_id'], 'skills': [], 'titles': {}},
        )
        entry['skills'].append(mock['skill'])
        entry['titles'][mock['skill']] = mock['title']

    ordered = sorted(items.values(), key=lambda item: item['series'])
    return Response({'count': len(ordered), 'items': ordered})


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def our_mock_detail(request, series, skill):
    """Bitta mock (skill bo'yicha) — to'liq payload."""
    if _mock_blocked(request.user):
        return Response(
            {'detail': MOCK_BLOCKED_MESSAGE},
            status=status.HTTP_403_FORBIDDEN,
        )
    from .models import CambridgeMock, MockTest

    skill = 'reading' if str(skill).lower().startswith('read') else 'listening'
    source = (request.query_params.get('source') or 'our').strip()
    model = CambridgeMock if source == 'cambridge' else MockTest
    queryset = model.objects.filter(
        series_id=series, skill=skill, is_published=True
    )
    if source == 'cambridge':
        test = request.query_params.get('test')
        if test:
            try:
                queryset = queryset.filter(test_num=int(test))
            except (TypeError, ValueError):
                pass
    mock = queryset.order_by('-updated_at').first()
    if not mock:
        return Response(
            {'detail': "Test ma'lumotlari topilmadi."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return Response(mock.payload)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def our_mock_preview(request, token):
    """Saqlashdan oldingi preview (token bilan, 24 soat amal qiladi)."""
    from datetime import timedelta

    from django.utils import timezone as dj_timezone

    from .models import MockPreview

    preview = MockPreview.objects.filter(token=token).first()
    if not preview:
        return Response(
            {'detail': 'Preview topilmadi yoki muddati tugagan.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if preview.created_at < dj_timezone.now() - timedelta(hours=24):
        preview.delete()
        return Response(
            {'detail': 'Preview muddati tugagan.'},
            status=status.HTTP_410_GONE,
        )
    return Response(preview.payload)


# ─────────────────────────────────────────────────────────────────────────────
#  O'yinlar (ustoz qo'shadi) — server faqat saqlaydi
# ─────────────────────────────────────────────────────────────────────────────
def _display_name(user):
    first = (user.first_name or '').strip()
    last = (user.last_name or '').strip()
    if first and last:
        return f'{first} {last[:1]}.'
    if first:
        return first
    if user.username:
        return user.username
    return "O'quvchi"


def _game_payload(game):
    return {
        'id': game.id,
        'title': game.title,
        'description': game.description,
        'config': game.config or {},
        'icon': game.icon or '',
        'colors': game.colors or [],
        'device_type': game.device_type,
    }


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def games_list(request):
    from django.db.models import Count, Q

    from .models import Game, GameRating

    games = Game.objects.filter(is_active=True).annotate(stars=Count('ratings'))
    device = (request.query_params.get('device') or '').strip()
    if device in ('desktop', 'mobile'):
        games = games.filter(Q(device_type='both') | Q(device_type=device))

    starred_ids = set()
    if request.user.is_authenticated:
        starred_ids = set(
            GameRating.objects.filter(user=request.user).values_list('game_id', flat=True)
        )

    items = []
    for game in games:
        data = _game_payload(game)
        data['plays'] = game.results.count()
        data['stars'] = game.stars or 0
        data['starred'] = game.id in starred_ids
        items.append(data)
    return Response({'count': len(items), 'items': items})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def game_detail(request, game_id):
    from .models import Game

    game = Game.objects.filter(id=game_id, is_active=True).first()
    if not game:
        return Response({'detail': "O'yin topilmadi."}, status=status.HTTP_404_NOT_FOUND)

    data = _game_payload(game)
    data['html_code'] = game.html_code
    return Response(data)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def game_result(request, game_id):
    """O'yin natijalari.

    GET  — o'yin uchun saqlangan barcha ma'lumotlar (o'yin o'z leaderboard'ini
           shu ro'yxatdan o'zi tuzadi; server tartiblamaydi).
    POST — yangi ma'lumotni saqlash. Server uni tahlil qilmaydi.
    """
    from .models import Game, GameResult

    game = Game.objects.filter(id=game_id, is_active=True).first()
    if not game:
        return Response({'detail': "O'yin topilmadi."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        try:
            limit = min(max(int(request.GET.get('limit', 200)), 1), 500)
        except (TypeError, ValueError):
            limit = 200
        rows = (
            GameResult.objects.filter(game=game)
            .select_related('user', 'user__group')
            .order_by('-created_at')[:limit]
        )
        items = [
            {
                'name': _display_name(row.user),
                'group': row.user.group.name if row.user.group_id else '',
                'data': row.data,
                'at': row.created_at,
            }
            for row in rows
        ]
        return Response({'count': len(items), 'items': items})

    raw = request.data.get('data')
    if raw is None:
        raw = request.data.get('stats')
    if raw is None:
        raw = request.data.get('score', '')

    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    elif not isinstance(raw, str):
        raw = str(raw)

    raw = raw[:200_000]

    result = GameResult.objects.create(
        game=game,
        user=request.user,
        data=raw,
    )
    return Response({'ok': True, 'id': result.id}, status=status.HTTP_201_CREATED)


# ─────────────────────────────────────────────────────────────────────────────
#  Tools (ustoz qo'shadi) — sandbox HTML, bazada o'z xotirasi bilan
# ─────────────────────────────────────────────────────────────────────────────
def _tool_payload(tool):
    return {
        'id': tool.id,
        'title': tool.title,
        'description': tool.description,
        'config': tool.config or {},
        'icon': tool.icon or '',
        'colors': tool.colors or [],
        'device_type': tool.device_type,
    }


def _boost_blocked_response(user):
    if user.role != User.ROLE_STUDENT or study_analyzer.is_roundup_student(user):
        return Response(
            {'detail': study_analyzer.ROUNDUP_BLOCKED_MESSAGE},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def boost_attempts(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    return Response({'attempts': study_coach.list_attempts(request.user)})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def boost_attempt(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    try:
        skill = (request.query_params.get('skill') or '').strip()
        series_id = int(request.query_params.get('series') or 0)
        test_num = int(request.query_params.get('test') or 0)
        return Response(study_coach.collect_attempt(
            request.user, skill, series_id, test_num
        ))
    except (TypeError, ValueError) as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([AuthThrottle])
def boost_attempt_coach(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    try:
        skill = (request.data.get('skill') or '').strip()
        series_id = int(request.data.get('series') or 0)
        test_num = int(request.data.get('test') or 0)
        result = study_coach.coach_report(
            request.user, skill, series_id, test_num,
            force=bool(request.data.get('force')),
        )
        return Response(result)
    except PermissionError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_403_FORBIDDEN)
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except RuntimeError as exc:
        message = str(exc)
        code = (
            status.HTTP_429_TOO_MANY_REQUESTS
            if 'limit' in message.lower() else status.HTTP_502_BAD_GATEWAY
        )
        return Response({'detail': message}, status=code)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def boost_sync_local(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    items = request.data.get('items')
    if not isinstance(items, list) or len(items) > 50:
        return Response(
            {'detail': 'items ro\'yxati 1–50 ta bo\'lishi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    updated = 0
    skipped = 0
    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        result = TestResult.objects.filter(
            student=request.user,
            skill=item.get('skill'),
            series_id=item.get('series_id'),
            test_num=item.get('test_num'),
            part_num=item.get('part_num'),
        ).first()
        if not result or result.answers:
            skipped += 1
            continue
        serializer = TestResultSerializer(
            result, data={'answers': item.get('answers')}, partial=True
        )
        if serializer.is_valid():
            result.answers = serializer.validated_data['answers']
            result.save(update_fields=['answers', 'updated_at'])
            updated += 1
        else:
            skipped += 1
    return Response({'updated': updated, 'skipped': skipped})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def boost_snapshot(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    return Response(study_analyzer.build_snapshot(request.user))


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def boost_profile(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    profile = study_analyzer.get_profile(request.user)
    serializer = StudyProfileSerializer(profile, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response({'ok': True, 'profile': study_analyzer.profile_payload(profile)})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def boost_tasks(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    try:
        result = study_analyzer.toggle_task(
            request.user,
            request.data.get('task_id'),
            bool(request.data.get('done')),
        )
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'ok': True, **result})


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def boost_diagnostic(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    if request.method == 'GET':
        skill = (request.query_params.get('skill') or 'reading').strip()
        try:
            return Response(study_analyzer.diagnostic_start(request.user, skill))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    try:
        return Response(study_analyzer.diagnostic_submit(request.user, request.data))
    except ValueError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([AuthThrottle])
def boost_plan(request):
    blocked = _boost_blocked_response(request.user)
    if blocked:
        return blocked
    try:
        return Response(study_analyzer.generate_plan(request.user))
    except RuntimeError as exc:
        return Response(
            {'detail': str(exc)},
            status=status.HTTP_502_BAD_GATEWAY,
        )


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def tools_context(request):
    if (
        request.user.role != User.ROLE_STUDENT
        or study_analyzer.is_roundup_student(request.user)
    ):
        return Response(
            {'detail': 'Tool konteksti bu foydalanuvchi uchun ochiq emas.', 'code': 'not_allowed'},
            status=status.HTTP_403_FORBIDDEN,
        )
    return Response(study_analyzer.sanitize_context(request.user))


TOOL_AI_LIMITS = {'fast': 20, 'balanced': 10, 'smart': 3}
TOOL_AI_RANK = {'fast': 0, 'balanced': 1, 'smart': 2}
TOOL_AI_BUILTINS = {'boost': {'tier': 'smart'}}


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
@throttle_classes([AuthThrottle])
def tools_ai(request):
    """Tool sandbox uchun AI chaqiruvi. Modelni backend tier bo'yicha tanlaydi."""
    from .gemini import parse_json_response

    tool = None
    tool_key = (request.data.get('tool_key') or '').strip()
    tool_id = request.data.get('tool_id')
    if tool_id:
        tool = Tool.objects.filter(pk=tool_id, is_active=True).first()
        if not tool:
            return Response(
                {'detail': 'Tool topilmadi.', 'code': 'not_allowed'},
                status=status.HTTP_404_NOT_FOUND,
            )
        tool_ref = f'tool:{tool.id}'
        allowed_tier = (tool.config or {}).get('ai_tier') or 'balanced'
    elif tool_key:
        if tool_key not in TOOL_AI_BUILTINS:
            return Response(
                {'detail': 'Tool topilmadi.', 'code': 'not_allowed'},
                status=status.HTTP_404_NOT_FOUND,
            )
        tool_ref = tool_key[:40]
        allowed_tier = TOOL_AI_BUILTINS[tool_key]['tier']
    else:
        return Response(
            {'detail': 'tool_id yoki tool_key kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if allowed_tier not in TOOL_AI_RANK:
        allowed_tier = 'balanced'
    requested = (request.data.get('tier') or allowed_tier).strip()
    if requested not in TOOL_AI_RANK:
        requested = allowed_tier
    effective_tier = (
        requested
        if TOOL_AI_RANK[requested] <= TOOL_AI_RANK[allowed_tier]
        else allowed_tier
    )

    prompt = request.data.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        return Response(
            {'detail': 'prompt kerak.'}, status=status.HTTP_400_BAD_REQUEST
        )
    if len(prompt) > 12000:
        return Response(
            {'detail': 'prompt juda uzun (12 000 belgidan oshmasin).'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    schema = request.data.get('schema')
    if schema is not None:
        if not isinstance(schema, dict) or len(json.dumps(schema)) > 12000:
            return Response(
                {'detail': 'schema noto\'g\'ri yoki juda katta.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
    try:
        max_tokens = min(2048, max(64, int(request.data.get('max_tokens') or 1200)))
    except (TypeError, ValueError):
        max_tokens = 1200

    day_start, day_end = tashkent_day_bounds()
    used = AIUsage.objects.filter(
        user=request.user,
        feature='tools',
        tool=tool_ref,
        tier=effective_tier,
        success=True,
        created_at__gte=day_start,
        created_at__lte=day_end,
    ).count()
    limit = TOOL_AI_LIMITS.get(effective_tier, 10)
    if used >= limit:
        resets = day_end.astimezone(TASHKENT_TZ)
        return Response(
            {
                'detail': f'Bugun uchun {effective_tier} AI limiti tugadi.',
                'code': 'quota_exceeded',
                'resets_at': resets.isoformat(),
            },
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    from .ai_gateway import call_ai

    result = call_ai(
        prompt,
        'tools',
        user=request.user,
        tier=effective_tier,
        tool=tool_ref,
        max_tokens=max_tokens,
        response_schema=schema,
        timeout=120,
        meta={'tool_key': tool_key, 'tool_id': tool.id if tool else None},
    )
    if not result.get('success'):
        return Response(
            {'detail': result.get('error') or 'AI javob bermadi.', 'code': 'ai_error'},
            status=status.HTTP_502_BAD_GATEWAY,
        )
    data = parse_json_response(result.get('text') or '') if schema else None
    return Response({
        'ok': True,
        'data': data,
        'text': result.get('text') or '',
        'tier': effective_tier,
        'model': result.get('model') or '',
        'provider': result.get('provider') or '',
    })


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def tools_list(request):
    from django.db.models import Q

    from .models import Tool

    tools = Tool.objects.filter(is_active=True)
    device = (request.query_params.get('device') or '').strip()
    if device in ('desktop', 'mobile'):
        tools = tools.filter(Q(device_type='both') | Q(device_type=device))
    return Response({
        'count': tools.count(),
        'items': [_tool_payload(tool) for tool in tools],
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def tool_detail(request, tool_id):
    from .models import Tool

    tool = Tool.objects.filter(id=tool_id, is_active=True).first()
    if not tool:
        return Response({'detail': "Tool topilmadi."}, status=status.HTTP_404_NOT_FOUND)

    data = _tool_payload(tool)
    data['html_code'] = tool.html_code
    return Response(data)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def tool_state(request, tool_id):
    """Tool xotirasi: {key, value} — foydalanuvchi bo'yicha, bazada."""
    from .models import Tool, ToolState

    tool = Tool.objects.filter(id=tool_id, is_active=True).first()
    if not tool:
        return Response({'detail': "Tool topilmadi."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        key = (request.GET.get('key') or '').strip()
        if key:
            row = ToolState.objects.filter(tool=tool, user=request.user, key=key).first()
            return Response({'key': key, 'value': row.value if row else None})
        rows = ToolState.objects.filter(tool=tool, user=request.user)
        return Response({'items': {row.key: row.value for row in rows}})

    key = str(request.data.get('key') or '').strip()[:120]
    if not key:
        return Response({'detail': "Kalit (key) kiritilishi shart."}, status=status.HTTP_400_BAD_REQUEST)

    value = request.data.get('value')
    raw = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    if len(raw.encode('utf-8')) > 100_000:
        return Response({'detail': "Ma'lumot juda katta (100 KB)."}, status=status.HTTP_400_BAD_REQUEST)

    ToolState.objects.update_or_create(
        tool=tool,
        user=request.user,
        key=key,
        defaults={'value': value if not isinstance(value, str) else {'text': value}},
    )
    return Response({'ok': True, 'key': key})


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def game_rating(request, game_id):
    """Yulduzcha (like): har o'quvchi bitta o'yinga bitta yulduz qo'yadi."""
    from django.db.models import Count

    from .models import Game, GameRating

    game = Game.objects.filter(id=game_id, is_active=True).first()
    if not game:
        return Response({'detail': "O'yin topilmadi."}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'POST':
        starred = request.data.get('starred')
        if starred is None:
            starred = not GameRating.objects.filter(game=game, user=request.user).exists()
        if bool(starred):
            GameRating.objects.update_or_create(
                game=game, user=request.user, defaults={'rating': 1}
            )
        else:
            GameRating.objects.filter(game=game, user=request.user).delete()

    stats = game.ratings.aggregate(count=Count('id'))
    mine = GameRating.objects.filter(game=game, user=request.user).exists()
    return Response({'stars': stats['count'] or 0, 'starred': mine})


# ── Davomat (attendance) ────────────────────────────────────────────────────

def _today_tashkent():
    return now_tashkent().date()


def _log_scan_event(user, group, date, code, lat, lon, accuracy, distance_m_value, error_code):
    ScanEvent.objects.create(
        student=user,
        group=group,
        date=date,
        code=code,
        latitude=lat,
        longitude=lon,
        accuracy=accuracy,
        distance_m=distance_m_value,
        error_code=error_code,
    )


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def attendance_scan(request):
    """QR kod skan qilish orqali davomat belgilash."""
    user = request.user
    code = (request.data.get('code') or '').strip()
    latitude = request.data.get('latitude')
    longitude = request.data.get('longitude')
    accuracy = request.data.get('accuracy')

    today = _today_tashkent()
    group = user.group
    distance_value = None

    def error_response(message, code_key, extra=None):
        _log_scan_event(user, group, today, code, latitude, longitude, accuracy, distance_value, code_key)
        body = {'error': message, 'code': code_key}
        if extra:
            body.update(extra)
        status_map = {
            'external_user': status.HTTP_403_FORBIDDEN,
            'blocked': status.HTTP_403_FORBIDDEN,
            'already_marked': status.HTTP_409_CONFLICT,
        }
        status_code = status_map.get(code_key, status.HTTP_400_BAD_REQUEST)
        return Response(body, status=status_code)

    # 1. Kod tekshiruvi
    if code != settings.ATTENDANCE_CODE:
        return error_response('QR kod notogri.', 'invalid_code')

    # 2. Guruhga biriktirilganmi
    if not group:
        return error_response('Siz guruhga biriktirilmagansiz.', 'external_user')

    # 3. Bloklanganmi
    if user.is_blocked:
        return error_response(BLOCKED_MESSAGE, 'blocked')

    # 4. Lokatsiya kiritilganmi
    if latitude is None or longitude is None:
        return error_response('GPS aniqlanmadi.', 'no_location')

    try:
        latitude = float(latitude)
        longitude = float(longitude)
        accuracy = float(accuracy) if accuracy is not None else None
    except (ValueError, TypeError):
        return error_response('GPS aniqlanmadi.', 'no_location')

    # 5. Aniqlik yetarlimi
    max_accuracy = settings.MAX_GPS_ACCURACY_M
    if accuracy is None or accuracy > max_accuracy:
        return error_response('GPS aniqligi past.', 'low_accuracy')

    # 6. Markaz hududidami
    center_lat = settings.CENTER_LAT
    center_lng = settings.CENTER_LNG
    radius = settings.CENTER_RADIUS_M
    distance_value = distance_m(latitude, longitude, center_lat, center_lng)
    if distance_value > radius:
        return error_response('Siz markaz hududida emassiz.', 'too_far', {'distance_m': round(distance_value)})

    # 7. Bugun dars bormi
    if not is_lesson_day(group, today):
        return error_response('Bugun bu guruhda dars yoq.', 'no_lesson')

    # 8. Dars vaqti oynasidami
    #    Qoida: dars boshlanishidan boshlab, +ATTENDANCE_WINDOW_MIN daqiqa ichida.
    #    Oldinroq (masalan 15 daqiqa avval) ruxsat YO'Q.
    if not group.schedule_time:
        return error_response("Guruh jadvali to'liq emas.", 'no_schedule')

    now = now_tashkent()
    lesson_start = now.replace(
        hour=group.schedule_time.hour,
        minute=group.schedule_time.minute,
        second=0,
        microsecond=0,
    )
    window_end = lesson_start + timedelta(minutes=settings.ATTENDANCE_WINDOW_MIN)
    if now < lesson_start or now > window_end:
        return error_response('Dars vaqti oynasidan tashqarida.', 'out_of_window')

    # 9. Allaqachon belgilanganmi
    if Attendance.objects.filter(student=user, date=today).exists():
        return error_response('Bugun allaqachon belgilangan.', 'already_marked')

    # 10. Davomat yaratish
    try:
        attendance = Attendance.objects.create(
            student=user,
            group=group,
            date=today,
            source=Attendance.SOURCE_QR,
            distance_m=round(distance_value),
        )
    except IntegrityError:
        # Parallel ikki so'rov: unique (student, date) cheklovi
        return error_response('Bugun allaqachon belgilangan.', 'already_marked')
    _log_scan_event(user, group, today, code, latitude, longitude, accuracy, distance_value, '')

    return Response({
        'ok': True,
        'date': str(attendance.date),
        'distance_m': attendance.distance_m,
        'group': group.name,
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def attendance_my(request):
    """O'quvchining o'z davomat yozuvlari."""
    qs = Attendance.objects.filter(student=request.user).order_by('-date')
    results = [
        {'date': str(a.date), 'source': a.source, 'distance_m': a.distance_m}
        for a in qs
    ]
    return Response({'results': results})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def attendance_manual(request):
    """Admin o'quvchi uchun qo'lda davomat belgilash."""
    user = request.user
    if user.role != User.ROLE_TEACHER:
        return Response(
            {'detail': "Faqat o'qituvchi uchun."},
            status=status.HTTP_403_FORBIDDEN,
        )

    student_id = request.data.get('student')
    date_str = request.data.get('date')

    try:
        student = User.objects.get(pk=student_id, role=User.ROLE_STUDENT)
    except (User.DoesNotExist, TypeError, ValueError):
        return Response(
            {'detail': "O'quvchi topilmadi."},
            status=status.HTTP_404_NOT_FOUND,
        )

    try:
        from datetime import datetime as _dt
        manual_date = _dt.strptime(date_str, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return Response(
            {'detail': 'Sana formati notogri (YYYY-MM-DD).'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not student.group:
        return Response(
            {'detail': "O'quvchi guruhga biriktirilmagan."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    attendance, _ = Attendance.objects.get_or_create(
        student=student,
        date=manual_date,
        defaults={
            'group': student.group,
            'source': Attendance.SOURCE_MANUAL,
            'marked_by': user,
        },
    )

    return Response({'ok': True, 'date': str(attendance.date)})
