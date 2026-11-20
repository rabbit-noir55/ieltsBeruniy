"""WebAuthn (biometrik) tasdiqlash yordamchilari.

Tashqi paketlarsiz ishlaydi: WebAuthn javoblarini tekshirish uchun kerakli
minimal CBOR dekoder, stateless challenge va ES256/RS256 imzo tekshiruvi.

Qo'llanadi:
- Examiner platforma autentifikatori (Windows Hello, Touch ID, Android
  barmoq izi) bilan ro'yxatdan o'tsa, `verify_registration` chaqiriladi.
- Har bir baho qo'yishda `verify_assertion` imzoni serverda tekshiradi.
"""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import urlparse

from django.conf import settings


class WebAuthnError(Exception):
    """WebAuthn javobi yaroqsiz."""


# ── base64url ────────────────────────────────────────────────────────────────


def b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def b64url_decode(value):
    if isinstance(value, bytes):
        value = value.decode('ascii')
    value = (value or '').strip()
    if not value:
        raise WebAuthnError("Bo'sh qiymat.")
    padding = '=' * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except Exception as exc:
        raise WebAuthnError('base64 xato.') from exc


# ── Sozlamalar ───────────────────────────────────────────────────────────────


def rp_id():
    return getattr(settings, 'WEBAUTHN_RP_ID', 'localhost')


def rp_name():
    return getattr(settings, 'WEBAUTHN_RP_NAME', 'IELTS Beruniy')


def rp_id_for_origin(origin):
    """Origin uchun mos RP ID. Lokal ishlab chiqishda host'ning o'zi."""
    host = (urlparse(origin or '').hostname or '').lower()
    if host in ('localhost', '127.0.0.1'):
        return host
    return rp_id()


def _norm_origin(value):
    return (value or '').strip().lower().rstrip('/')


def allowed_origins():
    raw = getattr(settings, 'WEBAUTHN_ORIGINS', [])
    if isinstance(raw, str):
        raw = raw.split(',')
    return {_norm_origin(o) for o in raw if o}


# ── Stateless challenge ──────────────────────────────────────────────────────
# Har bir worker bir xil SECRET_KEY bilan imzoni tekshira oladi — cache yoki
# DB holatiga bog'liq emas.

CHALLENGE_TTL = 180


def make_challenge(user, purpose):
    payload = json.dumps(
        {'uid': user.pk, 'purpose': purpose, 'exp': int(time.time()) + CHALLENGE_TTL},
        separators=(',', ':'),
    ).encode('utf-8')
    signature = hmac.new(
        settings.SECRET_KEY.encode('utf-8'), payload, hashlib.sha256
    ).digest()
    return b64url_encode(payload + signature)


def verify_challenge(token, user, purpose):
    raw = b64url_decode(token)
    if len(raw) <= 32:
        raise WebAuthnError('Challenge xato.')
    payload, signature = raw[:-32], raw[-32:]
    expected = hmac.new(
        settings.SECRET_KEY.encode('utf-8'), payload, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(signature, expected):
        raise WebAuthnError('Challenge imzosi xato.')
    try:
        data = json.loads(payload.decode('utf-8'))
    except Exception as exc:
        raise WebAuthnError('Challenge xato.') from exc
    if data.get('uid') != user.pk or data.get('purpose') != purpose:
        raise WebAuthnError('Challenge mos emas.')
    if int(data.get('exp') or 0) < time.time():
        raise WebAuthnError('Challenge muddati tugagan.')


# ── CBOR (kerakli qism) ──────────────────────────────────────────────────────


def cbor_decode(data, offset=0):
    """CBOR qiymatini o'qiydi: (value, yangi_offset)."""
    if offset < 0 or offset >= len(data):
        raise WebAuthnError('CBOR tugadi.')
    initial = data[offset]
    offset += 1
    major = initial >> 5
    info = initial & 0x1F

    if info < 24:
        length = info
    elif info == 24:
        length = data[offset]
        offset += 1
    elif info == 25:
        length = int.from_bytes(data[offset:offset + 2], 'big')
        offset += 2
    elif info == 26:
        length = int.from_bytes(data[offset:offset + 4], 'big')
        offset += 4
    elif info == 27:
        length = int.from_bytes(data[offset:offset + 8], 'big')
        offset += 8
    else:
        raise WebAuthnError("CBOR: noto'g'ri uzunlik.")

    if major == 0:
        return length, offset
    if major == 1:
        return -1 - length, offset
    if major in (2, 3):
        end = offset + length
        if end > len(data):
            raise WebAuthnError('CBOR: ma\'lumot tugadi.')
        chunk = data[offset:end]
        if major == 3:
            try:
                return chunk.decode('utf-8'), end
            except UnicodeDecodeError as exc:
                raise WebAuthnError('CBOR matn xato.') from exc
        return chunk, end
    if major == 4:
        items = []
        for _ in range(length):
            item, offset = cbor_decode(data, offset)
            items.append(item)
        return items, offset
    if major == 5:
        result = {}
        for _ in range(length):
            key, offset = cbor_decode(data, offset)
            value, offset = cbor_decode(data, offset)
            result[key] = value
        return result, offset
    if major == 7:
        if info == 20:
            return False, offset
        if info == 21:
            return True, offset
        if info == 22:
            return None, offset
    raise WebAuthnError("CBOR: qo'llab-quvvatlanmaydigan tur.")


# ── P-256 / ECDSA (ES256) ────────────────────────────────────────────────────


P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_A = (-3) % P256_P
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)

FLAG_UP = 0x01
FLAG_UV = 0x04
FLAG_AT = 0x40


def point_add(first, second):
    if first is None:
        return second
    if second is None:
        return first
    x1, y1 = first
    x2, y2 = second
    if x1 == x2:
        if (y1 + y2) % P256_P == 0:
            return None
        slope = (3 * x1 * x1 + P256_A) * pow(2 * y1, -1, P256_P) % P256_P
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, P256_P) % P256_P
    x3 = (slope * slope - x1 - x2) % P256_P
    y3 = (slope * (x1 - x3) - y1) % P256_P
    return (x3, y3)


def point_mul(scalar, point):
    result = None
    addend = point
    while scalar:
        if scalar & 1:
            result = point_add(result, addend)
        addend = point_add(addend, addend)
        scalar >>= 1
    return result


def _der_to_rs(signature):
    if len(signature) == 64:
        return (
            int.from_bytes(signature[:32], 'big'),
            int.from_bytes(signature[32:], 'big'),
        )
    if len(signature) < 8 or signature[0] != 0x30:
        raise WebAuthnError('Imzo formati xato.')
    index = 1
    if signature[index] & 0x80:
        count = signature[index] & 0x7F
        index += 1 + count
    else:
        index += 1
    if index + 1 >= len(signature) or signature[index] != 0x02:
        raise WebAuthnError('Imzo formati xato.')
    r_len = signature[index + 1]
    r = int.from_bytes(signature[index + 2:index + 2 + r_len], 'big')
    index += 2 + r_len
    if index + 1 >= len(signature) or signature[index] != 0x02:
        raise WebAuthnError('Imzo formati xato.')
    s_len = signature[index + 1]
    s = int.from_bytes(signature[index + 2:index + 2 + s_len], 'big')
    return r, s


def _verify_es256(public_key, signature, signed_data):
    try:
        x = int.from_bytes(b64url_decode(public_key.get('x')), 'big')
        y = int.from_bytes(b64url_decode(public_key.get('y')), 'big')
        r, s = _der_to_rs(signature)
    except Exception:
        return False
    if not (1 <= r < P256_N and 1 <= s < P256_N):
        return False
    digest = int.from_bytes(hashlib.sha256(signed_data).digest(), 'big')
    weight = pow(s, -1, P256_N)
    u1 = (digest * weight) % P256_N
    u2 = (r * weight) % P256_N
    point = point_add(point_mul(u1, P256_G), point_mul(u2, (x, y)))
    return point is not None and point[0] % P256_N == r


# ── RSA (RS256) ──────────────────────────────────────────────────────────────

_SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')


def _verify_rs256(public_key, signature, signed_data):
    try:
        modulus = int.from_bytes(b64url_decode(public_key.get('n')), 'big')
        exponent = int.from_bytes(b64url_decode(public_key.get('e')), 'big')
    except Exception:
        return False
    if modulus <= 0 or exponent <= 0:
        return False
    size = (modulus.bit_length() + 7) // 8
    if len(signature) != size:
        return False
    message = pow(int.from_bytes(signature, 'big'), exponent, modulus)
    encoded = message.to_bytes(size, 'big')
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(signed_data).digest()
    padding = size - 3 - len(digest_info)
    if padding < 8:
        return False
    expected = b'\x00\x01' + b'\xff' * padding + b'\x00' + digest_info
    return hmac.compare_digest(encoded, expected)


def verify_signature(public_key, signature, signed_data):
    kind = (public_key or {}).get('kty')
    if kind == 'EC2':
        return _verify_es256(public_key, signature, signed_data)
    if kind == 'RSA':
        return _verify_rs256(public_key, signature, signed_data)
    return False


# ── COSE kalit ───────────────────────────────────────────────────────────────


def parse_cose_key(cose):
    if not isinstance(cose, dict):
        raise WebAuthnError('COSE kalit xato.')
    key_type = cose.get(1)
    algorithm = cose.get(3)
    if key_type == 2 and algorithm == -7:
        if cose.get(-1) != 1:
            raise WebAuthnError("Faqat P-256 qo'llab-quvvatlanadi.")
        x = cose.get(-2)
        y = cose.get(-3)
        if not isinstance(x, bytes) or not isinstance(y, bytes):
            raise WebAuthnError('COSE kalit xato.')
        return {'kty': 'EC2', 'alg': -7, 'x': b64url_encode(x), 'y': b64url_encode(y)}
    if key_type == 3 and algorithm == -257:
        n = cose.get(-1)
        e = cose.get(-2)
        if not isinstance(n, bytes) or not isinstance(e, bytes):
            raise WebAuthnError('COSE kalit xato.')
        return {'kty': 'RSA', 'alg': -257, 'n': b64url_encode(n), 'e': b64url_encode(e)}
    raise WebAuthnError("Qo'llab-quvvatlanmaydigan kalit turi.")


# ── Auth data ────────────────────────────────────────────────────────────────


def _parse_auth_data(auth_data):
    if len(auth_data) < 37:
        raise WebAuthnError('authenticatorData xato.')
    return (
        auth_data[:32],
        auth_data[32],
        int.from_bytes(auth_data[33:37], 'big'),
    )


def _rp_hash_ok(rp_hash, origin):
    host = (urlparse(origin).hostname or '').lower()
    candidates = {rp_id(), host}
    if host in ('localhost', '127.0.0.1'):
        candidates.add(host)
    return any(
        rp_hash == hashlib.sha256(candidate.encode('utf-8')).digest()
        for candidate in candidates
        if candidate
    )


def _check_client_data(client_data, expected_type, user, purpose):
    if client_data.get('type') != expected_type:
        raise WebAuthnError('clientData turi xato.')
    if client_data.get('crossOrigin') is True:
        raise WebAuthnError("Cross-origin ruxsat etilmaydi.")
    origin = _norm_origin(client_data.get('origin'))
    if origin not in allowed_origins():
        raise WebAuthnError('Origin mos emas.')
    verify_challenge(client_data.get('challenge'), user, purpose)
    return origin


def _client_data(payload):
    try:
        raw = b64url_decode(payload.get('client_data_json'))
        data = json.loads(raw.decode('utf-8'))
    except Exception as exc:
        raise WebAuthnError('clientData xato.') from exc
    if not isinstance(data, dict):
        raise WebAuthnError('clientData xato.')
    return raw, data


# ── Registration / assertion ─────────────────────────────────────────────────


def verify_registration(payload, user):
    """`navigator.credentials.create()` javobini tekshiradi.

    Qaytaradi: {credential_id, public_key, sign_count}
    """
    _, client_data = _client_data(payload)
    origin = _check_client_data(client_data, 'webauthn.create', user, 'register')

    attestation_raw = b64url_decode(payload.get('attestation_object'))
    attestation, _ = cbor_decode(attestation_raw)
    if not isinstance(attestation, dict) or 'authData' not in attestation:
        raise WebAuthnError('Attestation xato.')
    auth_data = attestation['authData']
    if not isinstance(auth_data, bytes):
        raise WebAuthnError('Attestation xato.')

    rp_hash, flags, sign_count = _parse_auth_data(auth_data)
    if not _rp_hash_ok(rp_hash, origin):
        raise WebAuthnError('RP ID mos emas.')
    if not flags & FLAG_UP:
        raise WebAuthnError("Qurilma tasdiqlashi kerak.")
    if not flags & FLAG_UV:
        raise WebAuthnError('Biometrik tasdiqlash talab qilinadi.')
    if not flags & FLAG_AT:
        raise WebAuthnError('Attestation kaliti yo\'q.')

    offset = 37 + 16
    if len(auth_data) < offset + 2:
        raise WebAuthnError('authenticatorData xato.')
    credential_len = int.from_bytes(auth_data[offset:offset + 2], 'big')
    offset += 2
    credential_id = auth_data[offset:offset + credential_len]
    offset += credential_len
    if not credential_id:
        raise WebAuthnError('Credential ID yo\'q.')
    if b64url_encode(credential_id) != payload.get('credential_id'):
        raise WebAuthnError('Credential ID mos emas.')

    cose, _ = cbor_decode(auth_data, offset)
    public_key = parse_cose_key(cose)
    return {
        'credential_id': b64url_encode(credential_id),
        'public_key': public_key,
        'sign_count': sign_count,
    }


def verify_assertion(payload, user, credential):
    """`navigator.credentials.get()` javobini tekshiradi.

    Muvaffaqiyatli bo'lsa yangi signCount'ni qaytaradi.
    """
    if payload.get('credential_id') != credential.credential_id:
        raise WebAuthnError('Credential mos emas.')

    raw_client, client_data = _client_data(payload)
    origin = _check_client_data(client_data, 'webauthn.get', user, 'auth')

    auth_data = b64url_decode(payload.get('authenticator_data'))
    signature = b64url_decode(payload.get('signature'))

    rp_hash, flags, sign_count = _parse_auth_data(auth_data)
    if not _rp_hash_ok(rp_hash, origin):
        raise WebAuthnError('RP ID mos emas.')
    if not flags & FLAG_UP:
        raise WebAuthnError("Qurilma tasdiqlashi kerak.")
    if not flags & FLAG_UV:
        raise WebAuthnError('Biometrik tasdiqlash talab qilinadi.')

    signed_data = auth_data + hashlib.sha256(raw_client).digest()
    if not verify_signature(credential.public_key, signature, signed_data):
        raise WebAuthnError("Imzo noto'g'ri.")
    # Bir xil assertion 60 soniya ichida qayta ishlatilishi mumkin (frontend
    # bir nechta ptichkani bitta biometrik tasdiqlash bilan qo'yadi), shuning
    # uchun teng qiymat rad etilmaydi — faqat kamayish xato hisoblanadi.
    if credential.sign_count and sign_count and sign_count < credential.sign_count:
        raise WebAuthnError('Hisoblagich xato.')
    return sign_count
