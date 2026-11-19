"""Examiner PIN urinishlarini cheklash (brute-force himoyasi).

Hisoblagich cache'da saqlanadi va `toggle_check` hamda `set_pin`
endpoint'lari uchun **umumiy** — bir endpoint orqali blokni chetlab
o'tib bo'lmaydi.
"""

from django.core.cache import cache

PIN_FAIL_LIMIT = 10
PIN_FAIL_WINDOW = 600  # sekund

LOCKED_MESSAGE = "PIN vaqtincha bloklangan. 10 daqiqadan keyin urinib ko'ring."


def _key(user):
    return f'pin-fail:{user.pk}'


def is_locked(user):
    return cache.get(_key(user), 0) >= PIN_FAIL_LIMIT


def record_failure(user):
    key = _key(user)
    cache.set(key, cache.get(key, 0) + 1, PIN_FAIL_WINDOW)


def reset(user):
    cache.delete(_key(user))
