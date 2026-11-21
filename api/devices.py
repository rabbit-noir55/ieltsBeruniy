"""Bir qurilma — bir hisob servisi.

Klient `X-Device-Id` (UUID), `X-Device-Fingerprint` (hash) va
`X-Device-Platform` headerlarini yuboradi. Har bir token berish yoki hisob
yaratishdan oldin qurilma tekshiriladi; boshqa hisob bog'langan bo'lsa 409.
«Chiqish» qurilmani bo'shatmaydi — faqat `release` bilan almashtiriladi.
"""

import logging

from django.utils import timezone

from .models import Device

logger = logging.getLogger(__name__)


def _header(request, name):
    headers = getattr(request, 'headers', None)
    if headers is not None:
        value = headers.get(name)
        if value is not None:
            return value
    meta_key = 'HTTP_' + name.upper().replace('-', '_')
    return getattr(request, 'META', {}).get(meta_key, '')


def resolve_device(request):
    """So'rovdagi qurilmani yozadi/yangilaydi. Device-id yo'q bo'lsa None."""
    device_id = str(_header(request, 'X-Device-Id') or '').strip()[:64]
    if not device_id:
        return None
    fingerprint = str(_header(request, 'X-Device-Fingerprint') or '').strip()[:64]
    platform = str(_header(request, 'X-Device-Platform') or 'web').strip()[:20]
    user_agent = str(_header(request, 'User-Agent') or '')[:1000]
    now = timezone.now()

    device, created = Device.objects.get_or_create(
        device_id=device_id,
        defaults={
            'fingerprint': fingerprint,
            'platform': platform,
            'user_agent': user_agent,
            'linked_at': None,
        },
    )

    update_fields = ['last_seen']
    if fingerprint and device.fingerprint != fingerprint:
        device.fingerprint = fingerprint
        update_fields.append('fingerprint')
    if platform and device.platform != platform:
        device.platform = platform
        update_fields.append('platform')
    if user_agent and device.user_agent != user_agent:
        device.user_agent = user_agent
        update_fields.append('user_agent')

    # Turli kontekst (brauzer / Mini App / app) — fingerprint orqali bog'lash.
    if not device.user_id and fingerprint:
        sibling = (
            Device.objects.filter(fingerprint=fingerprint, user__isnull=False)
            .exclude(pk=device.pk)
            .order_by('-last_seen')
            .first()
        )
        if sibling:
            device.user = sibling.user
            device.linked_at = now
            device.released_at = None
            update_fields.extend(['user', 'linked_at', 'released_at'])

    device.last_seen = now
    device.save(update_fields=list(dict.fromkeys(update_fields)))
    return device


def device_conflict(device, user=None):
    """Qurilma boshqa hisobga bog'langan bo'lsa — o'sha hisobni qaytaradi."""
    if not device or not device.user_id:
        return None
    if user is not None and device.user_id == user.id:
        return None
    return device.user


def new_account_conflict(device):
    """Yangi hisob yaratishdan oldin: qurilma umuman bog'langan bo'lsa — blok."""
    if not device or not device.user_id:
        return None
    return device.user


def bind_device(device, user):
    if not device or not user:
        return
    if device.user_id == user.id:
        return
    device.user = user
    device.linked_at = timezone.now()
    device.released_at = None
    device.save(update_fields=['user', 'linked_at', 'released_at'])


def release_device(device):
    if not device or not device.user_id:
        return False
    device.user = None
    device.released_at = timezone.now()
    device.save(update_fields=['user', 'released_at'])
    logger.info('device %s released', device.device_id[:12])
    return True


def masked_email(email):
    value = (email or '').strip()
    if '@' not in value:
        return value
    local, domain = value.split('@', 1)
    visible = local[:2] if len(local) > 2 else local[:1]
    return f'{visible}***@{domain}'


def account_summary(user):
    if not user:
        return None
    return {
        'id': user.id,
        'name': user.full_name or user.username,
        'email_masked': masked_email(user.email),
    }
