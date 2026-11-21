import json
import logging
import re

import requests as http_requests
from django.conf import settings
from django.core import signing
from django.db import IntegrityError
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.response import Response

from .models import TelegramLoginRequest, User
from .serializers import UserSerializer
from .telegram_auth import (
    DEVICE_CODE_TTL,
    TelegramAuthError,
    approve_device_request,
    approve_pending_for_chat,
    create_device_request,
    create_user_from_telegram,
    find_device_request,
    login_or_create_user,
    verify_init_data,
)
from .devices import (
    account_summary,
    bind_device,
    device_conflict,
    new_account_conflict,
    resolve_device,
)
from .telegram_groups import (
    GROUP_CHAT_TYPES,
    deactivate_chat,
    link_membership,
    mark_member_left,
    recompute_after_leave,
    sync_user_groups,
    upsert_chat,
    upsert_member,
)
from .throttles import AuthThrottle

logger = logging.getLogger(__name__)

USERNAME_RE = re.compile(r'^[a-z0-9_]{4,32}$')


def normalize_phone(raw):
    """Telefonni 998XXXXXXXXX ko'rinishiga keltiradi."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if not digits:
        return ''
    if digits.startswith('00'):
        digits = digits[2:]
    if len(digits) == 9:
        digits = f'998{digits}'
    elif len(digits) == 10 and digits.startswith('0'):
        digits = f'998{digits[1:]}'
    return digits[:15]


def clean_telegram_username(raw):
    value = str(raw or '').strip().lstrip('@').lower()
    return value if USERNAME_RE.match(value) else ''


def bot_url():
    username = getattr(settings, 'TELEGRAM_BOT_USERNAME', '') or 'ielts_beruniy_bot'
    return f'https://t.me/{username}'


def webapp_url():
    return getattr(settings, 'TELEGRAM_WEBAPP_URL', '') or ''


def send_message(chat_id, text, button_url=None, reply_markup=None):
    """Telegram bot orqali xabar yuborish. Xatolik yuz bersa log yozadi."""
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
    if not token:
        logger.warning('TELEGRAM_BOT_TOKEN sozlanmagan, xabar yuborilmadi')
        return

    url = f'https://api.telegram.org/bot{token}/sendMessage'
    payload = {'chat_id': chat_id, 'text': text}

    if reply_markup is not None:
        payload['reply_markup'] = reply_markup
    elif button_url:
        # Mini App sifatida ochilishi uchun 'web_app' bo'lishi shart.
        payload['reply_markup'] = {
            'inline_keyboard': [[
                {'text': 'Saytni ochish', 'web_app': {'url': button_url}}
            ]]
        }

    try:
        resp = http_requests.post(url, json=payload, timeout=10)
        if resp.status_code != 200:
            logger.error(
                'Telegram xabar yuborishda xato: %s %s',
                resp.status_code,
                resp.text,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception('Telegram API ga ulanishda xatolik: %s', exc)


CONTACT_KEYBOARD = {
    'keyboard': [[{
        'text': '📱 Telefon raqamni yuborish',
        'request_contact': True,
    }]],
    'resize_keyboard': True,
    'one_time_keyboard': True,
}
REMOVE_KEYBOARD = {'remove_keyboard': True}


def _link_user(user, chat_id, tg_username):
    """Telegram hisobni sayt useriga bog'laydi."""
    try:
        if int(chat_id) <= 0:
            return False, "❌ Guruh chati sayt hisobiga bog'lanmaydi."
    except (TypeError, ValueError):
        return False, "❌ Telegram chat id xato."
    if user.telegram_id and user.telegram_id != chat_id:
        return False, "❌ Bu sayt hisobi boshqa Telegram akkauntga bog'langan."
    try:
        user.telegram_id = chat_id
        user.telegram_username = (tg_username or '')[:64]
        user.linked_at = timezone.now()
        user.save(update_fields=['telegram_id', 'telegram_username', 'linked_at'])
    except IntegrityError:
        return False, "❌ Bu Telegram akkaunt boshqa hisobga bog'langan."
    return True, '✅ Telegram hisobingiz ulandi!'


def _sync_user_groups_safe(user, reason=''):
    """Guruh sinxronizatsiyasi login/javobni buzmasligi kerak."""
    try:
        sync_user_groups(user, reason=reason)
    except Exception:
        logger.exception('Telegram guruh sinxronizatsiyasi xatosi')


def webhook(request, secret):
    """Telegram bot webhook handler."""
    expected = getattr(settings, 'TELEGRAM_WEBHOOK_SECRET', '')
    if secret != expected:
        return JsonResponse({'detail': 'Ruxsat yo\'q.'}, status=status.HTTP_403_FORBIDDEN)

    if hasattr(request, 'data') and isinstance(request.data, dict):
        data = request.data
    else:
        try:
            data = json.loads(request.body or '{}')
        except (json.JSONDecodeError, TypeError):
            data = {}

    message = data.get('message') or {}

    # ── Guruh a'zoligi / bot holati yangilanishlari ─────────────────────────
    if data.get('my_chat_member'):
        return _handle_my_chat_member(data)
    if data.get('chat_member'):
        return _handle_chat_member(data)
    if data.get('chat_join_request'):
        return _handle_chat_join_request(data)

    chat = message.get('chat') or {}
    chat_id = chat.get('id')
    text = (message.get('text') or '').strip()
    from_user = message.get('from') or {}
    tg_username = (
        from_user.get('username') or chat.get('username') or ''
    ).lower()

    if not chat_id:
        return JsonResponse({'ok': True})

    # Guruh (manfiy chat_id) — alohida ishlanadi; private oqim o'zgarmaydi.
    if chat.get('type') in GROUP_CHAT_TYPES or (chat_id or 0) < 0:
        try:
            return _handle_group_message(message, chat, chat_id)
        except Exception:
            logger.exception('Telegram guruh yangilanishini qayta ishlashda xato')
            return JsonResponse({'ok': True})

    # ── Telefon raqam (contact) keldi ──────────────────────────────────────
    contact = message.get('contact') or {}
    if contact:
        if contact.get('user_id') != from_user.get('id'):
            send_message(chat_id, "❌ Faqat o'zingizning raqamingizni yuboring.")
            return JsonResponse({'ok': True})

        phone = normalize_phone(contact.get('phone_number'))
        user = User.objects.filter(telegram_phone=phone).first() if phone else None

        # Yangi foydalanuvchi ilova orqali kirayotgan bo'lsa va saytda hisobi
        # bo'lmasa — Telegram tasdiqlagan raqam asosida hisob yaratamiz.
        if user is None:
            has_pending_login = TelegramLoginRequest.objects.filter(
                chat_id=chat_id,
                approved_at__isnull=True,
                consumed_at__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
            if has_pending_login and from_user.get('id'):
                user = create_user_from_telegram(from_user, phone=phone)

        if user:
            ok, reply = _link_user(user, chat_id, tg_username)
            if ok:
                approve_pending_for_chat(chat_id, user)
                _sync_user_groups_safe(user, 'contact')
            send_message(
                chat_id,
                reply if not ok else f"{reply}\n\nEndi saytga Telegram orqali kirishingiz mumkin.",
                button_url=webapp_url() or None,
                reply_markup=None if ok else REMOVE_KEYBOARD,
            )
        else:
            send_message(
                chat_id,
                "❌ Bu raqam saytda topilmadi.\n\n"
                "Avval saytda Sozlamalar → Telegram bo'limida telefon raqamingizni kiriting, "
                "keyin qayta /start bosing.",
                reply_markup=REMOVE_KEYBOARD,
            )
        return JsonResponse({'ok': True})

    if text == '/start':
        # 1) Saytda username kiritilgan bo'lsa — darhol topamiz.
        user = None
        if tg_username:
            user = User.objects.filter(telegram_username=tg_username).first()
            if user and (user.telegram_id and user.telegram_id != chat_id):
                user = None
        if user:
            ok, reply = _link_user(user, chat_id, tg_username)
            if ok:
                approve_pending_for_chat(chat_id, user)
                _sync_user_groups_safe(user, 'start')
            send_message(chat_id, reply, button_url=webapp_url() or None)
            return JsonResponse({'ok': True})

        # 2) Aks holda telefon raqam so'raymiz.
        send_message(
            chat_id,
            'Assalomu alaykum! IELTS Beruniy botiga xush kelibsiz.\n\n'
            'Saytdagi hisobingizga ulash uchun telefon raqamingizni yuboring.',
            reply_markup=CONTACT_KEYBOARD,
        )
        return JsonResponse({'ok': True})

    if text.startswith('/start '):
        payload = text[len('/start '):].strip()

        # Ilova/brauzer uchun bir martalik login kodi
        if payload.startswith('login_'):
            raw_code = payload[len('login_'):].strip()
            login_request = find_device_request(raw_code)
            if login_request is None:
                send_message(chat_id, "❌ Kirish kodi topilmadi.")
            elif login_request.expires_at <= timezone.now():
                send_message(chat_id, "❌ Kirish kodining muddati tugagan. Ilovada qayta urinib ko'ring.")
            else:
                linked_user = User.objects.filter(telegram_id=chat_id).first()
                if linked_user is None and tg_username:
                    linked_user = User.objects.filter(
                        telegram_username=tg_username
                    ).first()
                    if linked_user and linked_user.telegram_id not in (None, chat_id):
                        linked_user = None
                if linked_user:
                    ok, _reply = _link_user(linked_user, chat_id, tg_username)
                    if ok:
                        approve_device_request(login_request, linked_user, chat_id)
                        _sync_user_groups_safe(linked_user, 'device_link')
                        send_message(
                            chat_id,
                            '✅ Kirish tasdiqlandi. Ilovaga qaytib davom eting.',
                        )
                    else:
                        send_message(chat_id, _reply)
                else:
                    login_request.chat_id = chat_id
                    login_request.save(update_fields=['chat_id'])
                    send_message(
                        chat_id,
                        'Sayt hisobingizga ulanish uchun telefon raqamingizni yuboring.',
                        reply_markup=CONTACT_KEYBOARD,
                    )
            return JsonResponse({'ok': True})

        try:
            decoded = signing.loads(payload, salt='tg-link', max_age=900)
            user_id = decoded.get('uid')
            user = User.objects.filter(pk=user_id).first()
            if user:
                ok, reply = _link_user(user, chat_id, tg_username)
                if ok:
                    _sync_user_groups_safe(user, 'signed_link')
                send_message(chat_id, reply, button_url=webapp_url() or None)
            else:
                send_message(chat_id, '❌ Foydalanuvchi topilmadi')
        except signing.SignatureExpired:
            send_message(chat_id, '❌ Havola eskirgan')
        except signing.BadSignature:
            send_message(chat_id, '❌ Havola eskirgan')
        return JsonResponse({'ok': True})

    return JsonResponse({'ok': True})


# ── Guruh yangilanishlari ───────────────────────────────────────────────────


def _site_login_url():
    return (
        getattr(settings, 'SITE_URL', '')
        or getattr(settings, 'TELEGRAM_WEBAPP_URL', '')
        or bot_url()
    ).rstrip('/')


def _handle_my_chat_member(data):
    update = data.get('my_chat_member') or {}
    chat = update.get('chat') or {}
    new_member = update.get('new_chat_member') or {}
    status_value = (new_member.get('status') or '').strip()
    if not chat.get('id') or chat.get('type') not in GROUP_CHAT_TYPES:
        return JsonResponse({'ok': True})
    if status_value in ('left', 'kicked'):
        deactivate_chat(chat.get('id'), status=status_value)
    else:
        upsert_chat(chat, bot_status=status_value, is_active=True)
    return JsonResponse({'ok': True})


def _handle_chat_member(data):
    update = data.get('chat_member') or {}
    chat_data = update.get('chat') or {}
    new_member = update.get('new_chat_member') or {}
    user_data = new_member.get('user') or {}
    status_value = (new_member.get('status') or 'member').strip()

    chat = upsert_chat(chat_data)
    if not chat:
        return JsonResponse({'ok': True})

    if status_value in ('left', 'kicked'):
        member = mark_member_left(chat, user_data.get('id'), source='chat_member')
        if member:
            recompute_after_leave(member)
    else:
        member = upsert_member(
            chat, user_data, status=status_value, source='chat_member'
        )
        if member and member.is_active_member and chat.auto_sync and chat.group_id:
            user = member.site_user or link_membership(member)
            if user:
                _sync_user_groups_safe(user, 'chat_member')
    return JsonResponse({'ok': True})


def _handle_chat_join_request(data):
    update = data.get('chat_join_request') or {}
    chat = upsert_chat(update.get('chat') or {})
    user_data = update.get('from') or {}
    if chat:
        upsert_member(chat, user_data, status='pending', source='join_request')
    return JsonResponse({'ok': True})


def _handle_group_message(message, chat, chat_id):
    tg_chat = upsert_chat(chat)
    if not tg_chat:
        return JsonResponse({'ok': True})

    for user_data in message.get('new_chat_members') or []:
        member = upsert_member(tg_chat, user_data, status='member', source='join')
        if member and tg_chat.auto_sync and tg_chat.group_id:
            user = member.site_user or link_membership(member)
            if user:
                _sync_user_groups_safe(user, 'join')

    left_member = message.get('left_chat_member')
    if left_member:
        member = mark_member_left(tg_chat, left_member.get('id'), source='leave')
        if member:
            recompute_after_leave(member)

    from_user = message.get('from') or {}
    if not from_user or from_user.get('is_bot'):
        return JsonResponse({'ok': True})

    member = upsert_member(
        tg_chat, from_user, status='member', source='message'
    )
    text = (message.get('text') or '').strip()
    if text:
        command = text.split()[0].split('@')[0].lower()
        if command == '/register' and member:
            _handle_register_command(tg_chat, member, from_user)
    return JsonResponse({'ok': True})


def _handle_register_command(chat, member, from_user):
    """Guruhda /register: a'zoni yozadi va saytga yo'naltiradi."""
    user = member.site_user or link_membership(member)
    site_url = _site_login_url()
    button = (
        {'inline_keyboard': [[{'text': 'Saytni ochish', 'url': site_url}]]}
        if site_url else None
    )

    if not user:
        send_message(
            chat.chat_id,
            "Sayt hisobi topilmadi.\n\nSaytga Telegram orqali kiring, "
            "keyin guruhda /register ni qayta yuboring.",
            reply_markup=button,
        )
        return

    if chat.group_id and chat.auto_sync:
        _sync_user_groups_safe(user, 'register')

    if user.needs_name:
        send_message(
            chat.chat_id,
            f"✅ {member.display_name}, ro'yxatga olindingiz.\n\n"
            "Saytga kirib ism va familiyangizni to'liq yozing — bu majburiy.",
            reply_markup=button,
        )
        return

    if chat.group_id and chat.auto_sync:
        group_name = chat.group.name if chat.group_id else ''
        send_message(
            chat.chat_id,
            f"✅ {member.display_name}, sayt hisobingiz «{group_name}» "
            "guruhiga biriktirildi.",
        )
    else:
        send_message(
            chat.chat_id,
            f"✅ {member.display_name}, ro'yxatga olindingiz. "
            "Ustoz guruhni bog'lagach, avtomatik biriktirilasiz.",
        )


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def set_contact(request):
    """Saytda telefon/username kiritish — bot shu ma'lumot orqali topadi."""
    phone = normalize_phone(request.data.get('phone'))
    username = clean_telegram_username(request.data.get('username'))

    if not phone and not username:
        return Response(
            {'detail': "Telefon raqam yoki Telegram username kiriting."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = request.user
    if phone and User.objects.filter(telegram_phone=phone).exclude(pk=user.pk).exists():
        return Response(
            {'detail': "Bu telefon raqam boshqa hisobga bog'langan."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if username and User.objects.filter(
        telegram_username=username
    ).exclude(pk=user.pk).exists():
        return Response(
            {'detail': "Bu username boshqa hisobga bog'langan."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if phone:
        user.telegram_phone = phone
    if username:
        user.telegram_username = username
    user.save(update_fields=['telegram_phone', 'telegram_username'])

    return Response({
        'ok': True,
        'linked': bool(user.telegram_id),
        'phone': user.telegram_phone,
        'telegram_username': user.telegram_username,
        'bot_url': bot_url(),
        'instructions': (
            "Endi botni ochib /start bosing. Bot telefon raqamingizni so'raydi — "
            "yuborsangiz hisobingiz avtomatik ulanadi."
        ),
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def status_view(request):
    user = request.user
    return Response({
        'linked': bool(user.telegram_id),
        'telegram_username': user.telegram_username,
        'telegram_phone': user.telegram_phone,
        'linked_at': user.linked_at,
        'bot_url': bot_url(),
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def link_url(request):
    """Auth user uchun Telegram bog'lash havolasini qaytaradi."""
    payload = signing.dumps({'uid': request.user.id}, salt='tg-link')
    return JsonResponse({'url': f'{bot_url()}?start={payload}'})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def webapp_login(request):
    """Telegram Mini App initData orqali bir bosishda kirish."""
    try:
        tg_user = verify_init_data(request.data.get('init_data') or '')
        device = resolve_device(request)
        tg_id = int(tg_user['id'])
        existing = User.objects.filter(telegram_id=tg_id).first()
        if existing is None and tg_user.get('username'):
            existing = User.objects.filter(
                telegram_username__iexact=str(tg_user['username'])[:64],
                telegram_id__isnull=True,
            ).first()
        linked = (
            device_conflict(device, existing)
            if existing is not None
            else new_account_conflict(device)
        )
        if linked:
            return Response(
                {
                    'detail': "Bu qurilma boshqa hisobga bog'langan.",
                    'code': 'device_linked',
                    'account': account_summary(linked),
                },
                status=status.HTTP_409_CONFLICT,
            )
        user, token = login_or_create_user(tg_user)
        bind_device(device, user)
    except TelegramAuthError as exc:
        return Response(
            {'detail': str(exc)},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return Response({'token': token.key, 'user': UserSerializer(user).data})


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
@throttle_classes([AuthThrottle])
def device_start(request):
    """Ilova/brauzer uchun Telegram tasdiqlash kodini boshlaydi."""
    raw_code, _login_request = create_device_request()
    return Response({
        'code': raw_code,
        'bot_url': f'{bot_url()}?start=login_{raw_code}',
        'expires_in': DEVICE_CODE_TTL,
    })


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def device_poll(request, code):
    """Kod tasdiqlangan bo'lsa — token qaytaradi (bir marta)."""
    login_request = find_device_request(code)
    if login_request is None:
        return Response(
            {'detail': 'Kod topilmadi.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if login_request.consumed_at:
        return Response(
            {'detail': 'Kod allaqachon ishlatilgan.'},
            status=status.HTTP_410_GONE,
        )
    if login_request.expires_at <= timezone.now():
        return Response(
            {'detail': 'Kod muddati tugagan.'},
            status=status.HTTP_410_GONE,
        )
    if not login_request.approved_at or not login_request.user_id:
        return Response({'status': 'pending'}, status=status.HTTP_202_ACCEPTED)

    user = login_request.user
    if user.is_blocked:
        return Response(
            {'detail': 'Hisobingiz bloklangan.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    device = resolve_device(request)
    linked = device_conflict(device, user)
    if linked:
        return Response(
            {
                'detail': "Bu qurilma boshqa hisobga bog'langan.",
                'code': 'device_linked',
                'account': account_summary(linked),
            },
            status=status.HTTP_409_CONFLICT,
        )

    # Atomik "bir marta" himoyasi
    updated = TelegramLoginRequest.objects.filter(
        pk=login_request.pk,
        consumed_at__isnull=True,
        approved_at__isnull=False,
    ).update(consumed_at=timezone.now())
    if not updated:
        return Response(
            {'detail': 'Kod allaqachon ishlatilgan.'},
            status=status.HTTP_410_GONE,
        )

    bind_device(device, user)
    _sync_user_groups_safe(user, 'device_poll')
    from rest_framework.authtoken.models import Token

    token, _ = Token.objects.get_or_create(user=user)
    return Response({'token': token.key, 'user': UserSerializer(user).data})
