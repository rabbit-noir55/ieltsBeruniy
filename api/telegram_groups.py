"""Telegram guruh a'zolarini sayt guruhlariga bog'lash servisi.

Bot guruh a'zolarini kuzatadi (join / xabar / /register). A'zo saytda Telegram
orqali ro'yxatdan o'tgach, `sync_user_groups` uni bog'langan sayt guruhiga
biriktiradi (boshqa guruhda bo'lsa ko'chiradi). Guruhdan chiqsa — chiqaradi.
"""

import logging
import time

import requests as http_requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from .models import TelegramChat, TelegramChatMember, User

logger = logging.getLogger(__name__)

ALLOWED_UPDATES = ['message', 'my_chat_member', 'chat_member', 'chat_join_request']
GROUP_CHAT_TYPES = {'group', 'supergroup'}
ACTIVE_STATUSES = TelegramChatMember.ACTIVE_STATUSES


class TelegramApiError(Exception):
    """Telegram Bot API xatosi."""


def tg_api(method, payload=None, timeout=10, _retry=True):
    """Bot API metodini chaqiradi va `result`ni qaytaradi."""
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
    if not token:
        raise TelegramApiError('TELEGRAM_BOT_TOKEN sozlanmagan.')
    url = f'https://api.telegram.org/bot{token}/{method}'
    try:
        response = http_requests.post(url, json=payload or {}, timeout=timeout)
    except Exception as exc:  # tarmoq xatosi
        raise TelegramApiError('Telegram bilan ulanishda xatolik.') from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise TelegramApiError('Telegram javobi xato.') from exc

    if not data.get('ok'):
        retry_after = (data.get('parameters') or {}).get('retry_after')
        if data.get('error_code') == 429 and retry_after and _retry:
            time.sleep(min(5, int(retry_after)))
            return tg_api(method, payload, timeout=timeout, _retry=False)
        raise TelegramApiError(data.get('description') or 'Telegram xatosi.')
    return data.get('result')


def _positive_id(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


# ── Chat va a'zo yozuvlari ───────────────────────────────────────────────────


def upsert_chat(chat_data, bot_status=None, is_active=None, added_by=None):
    """Guruh chatini yangilaydi/yaratadi. Guruh bo'lmasa — None."""
    if not isinstance(chat_data, dict):
        return None
    chat_id = chat_data.get('id')
    if chat_id is None:
        return None
    chat_type = (chat_data.get('type') or '').strip()
    if chat_type and chat_type not in GROUP_CHAT_TYPES:
        return None

    defaults = {
        'title': (chat_data.get('title') or '')[:255],
        'username': (chat_data.get('username') or '')[:64],
        'chat_type': chat_type,
        'last_update_at': timezone.now(),
    }
    if bot_status:
        defaults['bot_status'] = bot_status
    if is_active is not None:
        defaults['is_active'] = is_active
    if added_by is not None:
        defaults['linked_by'] = added_by

    chat, _created = TelegramChat.objects.update_or_create(
        chat_id=chat_id, defaults=defaults
    )
    return chat


def deactivate_chat(chat_id, status='left'):
    TelegramChat.objects.filter(chat_id=chat_id).update(
        is_active=False,
        bot_status=status,
        last_update_at=timezone.now(),
    )


def upsert_member(chat, tg_user, status='member', source='', event_at=None,
                  registered=False):
    """A'zoni yozadi/yangilaydi. Botlar va manfiy id e'tiborsiz."""
    if not chat or not isinstance(tg_user, dict) or tg_user.get('is_bot'):
        return None
    telegram_id = _positive_id(tg_user.get('id'))
    if not telegram_id:
        return None

    now = event_at or timezone.now()
    member, _created = TelegramChatMember.objects.get_or_create(
        chat=chat, telegram_id=telegram_id
    )
    member.username = (tg_user.get('username') or '')[:64]
    member.first_name = (tg_user.get('first_name') or '')[:150]
    member.last_name = (tg_user.get('last_name') or '')[:150]
    member.status = status or member.status or 'member'
    member.is_member = member.status in ACTIVE_STATUSES
    member.source = (source or member.source or '')[:20]
    member.last_seen_at = now
    if member.status in ACTIVE_STATUSES:
        if not member.joined_at:
            member.joined_at = now
        member.left_at = None
    elif member.status in ('left', 'kicked'):
        member.left_at = now
    if registered:
        member.registered_at = now
    member.save()
    link_membership(member)
    try:
        user, created = ensure_site_user(member, chat)
        if created and user:
            # Yangi hisob darhol (agar linked guruh bo'lsa) biriktiriladi.
            sync_user_groups(user, reason='tg_member_created')
    except Exception:
        logger.exception('tg-sync: a\'zo hisobini yaratishda xato')
    return member


def mark_member_left(chat, telegram_id, source='leave', event_at=None):
    telegram_id = _positive_id(telegram_id)
    member = TelegramChatMember.objects.filter(
        chat=chat, telegram_id=telegram_id
    ).first()
    if not member:
        return None
    member.status = 'left'
    member.is_member = False
    member.source = (source or member.source or '')[:20]
    member.left_at = event_at or timezone.now()
    member.save()
    return member


def link_membership(member):
    """A'zoni `telegram_id` bo'yicha mavjud sayt hisobiga bog'laydi."""
    if member.site_user_id or not member.telegram_id:
        return member.site_user
    user = User.objects.filter(telegram_id=member.telegram_id).first()
    if user:
        member.site_user = user
        member.save(update_fields=['site_user'])
    return user


def link_memberships(user):
    """Foydalanuvchi telegram_id'siga mos bo'sh a'zoliklarni bog'laydi."""
    if not user or not user.telegram_id:
        return 0
    return TelegramChatMember.objects.filter(
        telegram_id=user.telegram_id, site_user__isnull=True
    ).update(site_user=user)


def find_site_user(telegram_id):
    if not telegram_id:
        return None
    return User.objects.filter(telegram_id=telegram_id).first()


PLACEHOLDER_EMAIL_DOMAIN = 'telegram.local'


def placeholder_email(telegram_id):
    return f'tg{int(telegram_id)}@{PLACEHOLDER_EMAIL_DOMAIN}'


def is_placeholder_email(email):
    return (email or '').lower().endswith(f'@{PLACEHOLDER_EMAIL_DOMAIN}')


def ensure_site_user(member, chat=None):
    """A'zo uchun sayt hisobini topadi yoki yaratadi.

    Qaytaradi: `(user, created)`. Hisob faqat faol a'zo, bog'langan va
    auto_sync yoqilgan guruh uchun yaratiladi. Guruh adminlari
    (`creator`/`administrator`) uchun yaratilmaydi — ular odatda ustozlar
    va saytga o'zi kiradi.
    """
    chat = chat or (member.chat if member else None)
    if not member:
        return None, False
    if member.site_user_id:
        return member.site_user, False
    if not member.is_active_member or member.telegram_id <= 0:
        return None, False
    if member.status in ('creator', 'administrator'):
        return None, False
    if not chat or not chat.is_active or not chat.auto_sync or not chat.group_id:
        return None, False

    user = User.objects.filter(telegram_id=member.telegram_id).first()
    if user is None and member.username:
        # Saytda username kiritilgan (lekin Telegram hali bog'lanmagan) hisob.
        user = User.objects.filter(
            telegram_username__iexact=member.username,
            telegram_id__isnull=True,
        ).first()
        if user:
            user.telegram_id = member.telegram_id
            user.telegram_username = member.username[:64]
            user.linked_at = timezone.now()
            user.save(update_fields=[
                'telegram_id', 'telegram_username', 'linked_at',
            ])

    created = False
    if user is None:
        user = User(
            email=placeholder_email(member.telegram_id),
            first_name=(member.first_name or '')[:150],
            last_name=(member.last_name or '')[:150],
            role=User.ROLE_STUDENT,
            telegram_id=member.telegram_id,
            telegram_username=(member.username or '')[:64],
            linked_at=timezone.now(),
            name_confirmed=False,
        )
        user.set_unusable_password()
        try:
            with transaction.atomic():
                user.save()
            created = True
        except IntegrityError:
            # Parallel webhook ikkita hisob yaratmasin — mavjudini olamiz.
            user = User.objects.filter(telegram_id=member.telegram_id).first()
            if user is None:
                raise

    if user:
        member.site_user = user
        member.save(update_fields=['site_user'])
    return user, created


# ── Guruh biriktirish ───────────────────────────────────────────────────────


def _best_membership(telegram_id, exclude_chat_pk=None):
    queryset = (
        TelegramChatMember.objects.filter(
            telegram_id=telegram_id,
            status__in=ACTIVE_STATUSES,
            chat__is_active=True,
            chat__auto_sync=True,
            chat__group__isnull=False,
        )
        .select_related('chat__group')
        .order_by('-last_seen_at', '-id')
    )
    if exclude_chat_pk:
        queryset = queryset.exclude(chat_id=exclude_chat_pk)
    return queryset.first()


def sync_user_groups(user, tg_id=None, reason=''):
    """Sayt hisobini TG a'zoligi bo'yicha guruhga biriktiradi/ko'chiradi."""
    if not user or user.role != User.ROLE_STUDENT or user.is_blocked:
        return None
    telegram_id = tg_id or user.telegram_id
    if not telegram_id:
        return None

    link_memberships(user)
    best = _best_membership(telegram_id)
    if not best:
        return None

    if user.group_id != best.chat.group_id:
        user.group = best.chat.group
        user.save(update_fields=['group'])
        logger.info(
            'tg-sync: user %s -> group %s (%s)',
            user.pk, best.chat.group_id, reason,
        )
    return best


def recompute_after_leave(member, reason='leave'):
    """A'zo chiqqach: boshqa linked guruhga ko'chirish yoki guruhni bo'shatish."""
    user = member.site_user or find_site_user(member.telegram_id)
    if not user or user.role != User.ROLE_STUDENT:
        return None
    if not member.chat.auto_sync or not member.chat.group_id:
        return None

    best = _best_membership(
        member.telegram_id, exclude_chat_pk=member.chat_id
    )
    if best:
        if user.group_id != best.chat.group_id:
            user.group = best.chat.group
            user.save(update_fields=['group'])
            logger.info(
                'tg-sync: user %s moved to %s (%s)',
                user.pk, best.chat.group_id, reason,
            )
        return best

    # Faqat shu chatning guruhiga tegishli bo'lsa bo'shatamiz — qo'lda
    # berilgan boshqa guruhga tegmaymiz.
    if user.group_id == member.chat.group_id:
        user.group = None
        user.save(update_fields=['group'])
        logger.info('tg-sync: user %s group cleared (%s)', user.pk, reason)
    return None


def sync_chat(chat):
    """DB'dagi ma'lum a'zolarni qayta hisoblaydi (Telegram'ga so'rov yubormaydi)."""
    stats = {
        'assigned': 0, 'moved': 0, 'unassigned': 0, 'created': 0,
        'skipped': 0, 'total': 0,
    }
    if not chat or not chat.group_id:
        return stats

    members = list(chat.members.select_related('site_user', 'chat__group'))
    stats['total'] = len(members)
    for member in members:
        if member.is_active_member and not member.site_user_id:
            try:
                _user, created = ensure_site_user(member, chat)
                if created:
                    stats['created'] += 1
            except Exception:
                logger.exception('tg-sync: a\'zo hisobini yaratishda xato')
        user = member.site_user or link_membership(member)
        if not user or user.role != User.ROLE_STUDENT or user.is_blocked:
            stats['skipped'] += 1
            continue

        if member.is_active_member:
            if not chat.auto_sync:
                stats['skipped'] += 1
                continue
            if user.group_id != chat.group_id:
                had_group = user.group_id is not None
                user.group = chat.group
                user.save(update_fields=['group'])
                stats['moved' if had_group else 'assigned'] += 1
        else:
            if user.group_id == chat.group_id:
                before = user.group_id
                recompute_after_leave(member, reason='sync')
                if before is not None and user.group_id is None:
                    stats['unassigned'] += 1
            else:
                stats['skipped'] += 1

    chat.last_synced_at = timezone.now()
    chat.save(update_fields=['last_synced_at'])
    return stats


def refresh_chat(chat, include_admins=True):
    """Telegram'dan chat sarlavhasi, a'zolar soni va adminlarni yangilaydi."""
    if not chat:
        return {'updated': False}
    info = tg_api('getChat', {'chat_id': chat.chat_id}) or {}
    if info:
        chat.title = (info.get('title') or chat.title)[:255]
        chat.username = (info.get('username') or chat.username)[:64]
        chat.chat_type = info.get('type') or chat.chat_type
    count = tg_api('getChatMemberCount', {'chat_id': chat.chat_id})
    try:
        chat.member_count = max(0, int(count or chat.member_count))
    except (TypeError, ValueError):
        pass
    chat.bot_status = 'administrator' if chat.bot_status == 'administrator' else chat.bot_status
    chat.last_update_at = timezone.now()
    chat.save()

    found_admins = 0
    if include_admins:
        admins = tg_api('getChatAdministrators', {'chat_id': chat.chat_id}) or []
        for item in admins:
            user_data = item.get('user') or {}
            if upsert_member(
                chat,
                user_data,
                status=item.get('status') or 'administrator',
                source='admin',
            ):
                found_admins += 1
    return {
        'updated': True,
        'member_count': chat.member_count,
        'admins': found_admins,
    }


def chat_counts(chat):
    members = chat.members.all()
    total = members.count()
    active = members.filter(status__in=ACTIVE_STATUSES).count()
    linked = members.filter(site_user__isnull=False).count()
    active_linked = members.filter(
        status__in=ACTIVE_STATUSES, site_user__isnull=False
    ).count()
    left = members.filter(status__in=['left', 'kicked']).count()
    return {
        'total': total,
        'active': active,
        'linked': linked,
        'missing': max(0, active - active_linked),
        'left': left,
    }


def chat_summary(chat):
    counts = chat_counts(chat)
    return {
        'id': chat.id,
        'chat_id': chat.chat_id,
        'title': chat.title,
        'username': chat.username,
        'chat_type': chat.chat_type,
        'is_active': chat.is_active,
        'bot_status': chat.bot_status,
        'auto_sync': chat.auto_sync,
        'member_count': chat.member_count,
        'group': (
            {'id': chat.group.id, 'name': chat.group.name}
            if chat.group_id else None
        ),
        'group_id': chat.group_id,
        'members': counts['active'],
        'active_member_count': counts['active'],
        'linked_member_count': counts['linked'],
        'total_member_count': counts['total'],
        'missing_count': counts['missing'],
        'left_count': counts['left'],
        'last_update_at': (
            timezone.localtime(chat.last_update_at).isoformat()
            if chat.last_update_at else None
        ),
        'last_synced_at': (
            timezone.localtime(chat.last_synced_at).isoformat()
            if chat.last_synced_at else None
        ),
        'linked_at': (
            timezone.localtime(chat.linked_at).isoformat()
            if chat.linked_at else None
        ),
    }
