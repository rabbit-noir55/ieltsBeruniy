"""Telegram orqali kirish: initData tekshiruvi va bir martalik kod oqimi."""

import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qsl

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.authtoken.models import Token

from .models import TelegramLoginRequest, User

logger = logging.getLogger(__name__)

DEVICE_CODE_TTL = 300  # 5 daqiqa
INIT_DATA_MAX_AGE = 3600  # 1 soat


class TelegramAuthError(Exception):
    pass


def verify_init_data(init_data):
    """Telegram WebApp initData'ni bot tokeni bilan HMAC orqali tekshiradi."""
    bot_token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
    if not bot_token:
        raise TelegramAuthError('Bot token sozlanmagan.')
    if not init_data:
        raise TelegramAuthError('initData yo\'q.')

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop('hash', '')
    if not received_hash:
        raise TelegramAuthError('hash yo\'q.')

    data_check_string = "\n".join(
        f'{key}={value}' for key, value in sorted(pairs.items())
    )
    secret_key = hmac.new(
        b'WebAppData', bot_token.encode('utf-8'), hashlib.sha256
    ).digest()
    calculated = hmac.new(
        secret_key, data_check_string.encode('utf-8'), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise TelegramAuthError('Imzo noto\'g\'ri.')

    try:
        auth_date = int(pairs.get('auth_date') or 0)
    except (TypeError, ValueError):
        auth_date = 0
    if not auth_date or time.time() - auth_date > INIT_DATA_MAX_AGE:
        raise TelegramAuthError('initData eskirgan.')

    # Replay himoyasi: bir xil imzoni qayta ishlatib bo'lmaydi.
    replay_key = f'tg-init:{received_hash}'
    if cache.get(replay_key):
        raise TelegramAuthError('initData allaqachon ishlatilgan.')
    cache.set(replay_key, '1', INIT_DATA_MAX_AGE)

    try:
        tg_user = json.loads(pairs.get('user') or '{}')
    except (TypeError, ValueError):
        raise TelegramAuthError('user ma\'lumoti noto\'g\'ri.')
    if not tg_user.get('id'):
        raise TelegramAuthError('Telegram user id yo\'q.')

    return tg_user


def create_user_from_telegram(tg_user, phone=''):
    """Telegram tasdiqlagan foydalanuvchi uchun yangi sayt hisobi."""
    tg_id = int(tg_user['id'])
    existing = User.objects.filter(telegram_id=tg_id).first()
    if existing:
        return existing

    base_username = str(tg_user.get('username') or f'tg{tg_id}')[:140]
    username = base_username
    counter = 1
    while User.objects.filter(username=username).exists():
        username = f'{base_username}{counter}'
        counter += 1

    email = f'tg{tg_id}@telegram.local'
    user = User(
        username=username,
        email=email,
        first_name=(tg_user.get('first_name') or '')[:150],
        last_name=(tg_user.get('last_name') or '')[:150],
        role=User.ROLE_STUDENT,
        telegram_id=tg_id,
        telegram_username=(tg_user.get('username') or '')[:64],
        telegram_phone=phone or '',
        linked_at=timezone.now(),
        name_confirmed=False,
    )
    user.set_unusable_password()
    user.save()
    return user


def login_or_create_user(tg_user):
    """Telegram user uchun sayt hisobini topadi yoki yaratadi."""
    tg_id = int(tg_user['id'])
    user = User.objects.filter(telegram_id=tg_id).first()

    # Saytda username kiritilgan bo'lsa — o'sha hisobga bog'laymiz.
    if user is None and tg_user.get('username'):
        candidate = User.objects.filter(
            telegram_username__iexact=str(tg_user['username'])[:64],
            telegram_id__isnull=True,
        ).first()
        if candidate:
            candidate.telegram_id = tg_id
            candidate.linked_at = timezone.now()
            candidate.save(update_fields=['telegram_id', 'linked_at'])
            user = candidate

    if user is None:
        email = f'tg{tg_id}@telegram.local'
        base_username = f'tg{tg_id}'
        username = base_username
        counter = 1
        while User.objects.filter(username=username).exists():
            username = f'{base_username}{counter}'
            counter += 1
        user = User(
            username=username,
            email=email,
            first_name=(tg_user.get('first_name') or '')[:150],
            last_name=(tg_user.get('last_name') or '')[:150],
            role=User.ROLE_STUDENT,
            telegram_id=tg_id,
            telegram_username=(tg_user.get('username') or '')[:64],
            linked_at=timezone.now(),
            name_confirmed=False,
        )
        user.set_unusable_password()
        user.save()

    if user.is_blocked:
        raise TelegramAuthError('Hisobingiz bloklangan.')

    # TG guruh a'zoligi bo'yicha sayt guruhiga biriktirish (xato loginni buzmaydi)
    try:
        from .telegram_groups import sync_user_groups
        sync_user_groups(user, tg_id=tg_id, reason='webapp_login')
    except Exception:
        logger.exception('Telegram guruh sinxronizatsiyasi xatosi')

    token, _ = Token.objects.get_or_create(user=user)
    return user, token


def _hash_code(raw_code):
    return hashlib.sha256(raw_code.encode('utf-8')).hexdigest()


def create_device_request():
    """Yangi bir martalik kod yaratadi. Qaytaradi: (raw_code, request)."""
    raw_code = secrets.token_urlsafe(24)
    request = TelegramLoginRequest.objects.create(
        code_hash=_hash_code(raw_code),
        expires_at=timezone.now() + timedelta(seconds=DEVICE_CODE_TTL),
    )
    return raw_code, request


def find_device_request(raw_code):
    if not raw_code:
        return None
    return TelegramLoginRequest.objects.filter(
        code_hash=_hash_code(raw_code)
    ).first()


def approve_device_request(request, user, chat_id=None):
    if request is None or user is None:
        return False
    if request.approved_at or request.consumed_at:
        return False
    if request.expires_at <= timezone.now():
        return False
    request.user = user
    request.chat_id = chat_id
    request.approved_at = timezone.now()
    request.save(update_fields=['user', 'chat_id', 'approved_at'])
    return True


def approve_pending_for_chat(chat_id, user):
    """Shu chat uchun kutayotgan barcha login so'rovlarini tasdiqlaydi."""
    if not chat_id or not user:
        return 0
    now = timezone.now()
    return TelegramLoginRequest.objects.filter(
        chat_id=chat_id,
        approved_at__isnull=True,
        consumed_at__isnull=True,
        expires_at__gt=now,
    ).update(user=user, approved_at=now)
