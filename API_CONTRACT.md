# API_CONTRACT — frontend ↔ backend

Bu fayl ikkala repoda bir xil. Agent nomlar yoki formatlarni o'zgartirmasin.

Base URL: `VITE_API_URL` (masalan `https://ieltsberuniy.onrender.com/api`)

Auth: `Authorization: Token <key>` (DRF Token).

---

## 1. Auth (mavjud)

| Method | Path | Body | Javob |
|---|---|---|---|
| POST | `/auth/login/` | `{email, password}` | `{token, user}` |
| POST | `/auth/register/` | `{email, password, first_name, last_name}` | `{token, user}` |
| POST | `/auth/google/` | `{credential}` | `{token, user}` |
| GET | `/auth/me/` | — | `user` |

`user`:

```json
{
  "id": 1, "email": "a@b.com", "first_name": "Ali", "last_name": "Valiyev",
  "full_name": "Ali Valiyev", "role": "student", "group": 3,
  "group_detail": {"id": 3, "name": "IELTS-1", "slug": "ielts-1", "group_type": "ielts"},
  "is_blocked": false, "has_pin": false, "is_examiner": false
}
```

---

## 2. Parol va PIN

### `POST /auth/change-password/` — auth talab qilinadi

```json
{ "old_password": "...", "new_password": "...", "credential": "<Google ID token> (ixtiyoriy)" }
```

Paroli yo'q (Telegram/Google) foydalanuvchi `old_password`ni bo'sh qoldiradi.
Joriy parolni bilmaydigan foydalanuvchi `credential` bilan Google hisobini tasdiqlaydi.

| Holat | HTTP | Body |
|---|---|---|
| OK | 200 | `{"detail": "Parol muvaffaqiyatli ozgartirildi."}` |
| Eski parol xato | 400 | `{"detail": "Eski parol notogri."}` |
| Google hisobi mos emas | 403 | `{"detail": "Google hisobi mos kelmadi."}` |
| Yangi parol qisqa | 400 | `{"detail": "Yangi parol kamida 6 belgidan iborat bolishi kerak."}` |

### `POST /auth/set-pin/` — auth talab qilinadi

```json
{ "pin": "1234", "old_pin": "1234" }
```

PIN birinchi marta o'rnatilganda `old_pin` kerak emas; mavjud PINni
almashtirishda **talab qilinadi**. PIN `make_password` bilan hash qilinadi.

| Holat | HTTP | Body |
|---|---|---|
| OK | 200 | `{"ok": true, "has_pin": true}` |
| Format xato | 400 | `{"detail": "PIN 4 xonali son bo'lishi kerak."}` |
| Joriy PIN xato | 403 | `{"detail": "Joriy PIN noto'g'ri."}` |

### Biometrik tasdiqlash (WebAuthn) — auth talab qilinadi

`POST /auth/webauthn/register/options/` → `navigator.credentials.create()` uchun parametrlar.
`POST /auth/webauthn/register/` → `{credential_id, client_data_json, attestation_object, transports}`.
`POST /auth/webauthn/options/` → `navigator.credentials.get()` uchun challenge.
`POST /auth/webauthn/remove/` → `{credential_id}` (bo'sh bo'lsa hammasi).

`user` obyektida `has_biometric` maydoni bor. Baho qo'yishda:

```json
{
  "student": 12, "skill": "writing", "auth_method": "biometric",
  "webauthn": {"credential_id": "...", "client_data_json": "...", "authenticator_data": "...", "signature": "..."}
}
```

Biometrik mavjud bo'lmasa `auth_method: "pin"` va `pin` ishlatiladi.


---

## 3. Telegram (yangi)

`POST /telegram/link-url/` — auth

```json
{ "url": "https://t.me/ielts_beruniy_bot?start=abc123" }
```

`POST /telegram/webhook/<secret>/` — Telegram serveridan, `AllowAny`, CSRF exempt.
Javob har doim `{"ok": true}` (200), secret xato bo'lsa 403.

---

## 4. Davomat (yangi)

### `POST /attendance/scan/` — auth

So'rov:

```json
{ "code": "ENTHUS8X", "latitude": 41.3111, "longitude": 69.2405, "accuracy": 25 }
```

Muvaffaqiyat (200):

```json
{ "ok": true, "date": "2026-11-01", "distance_m": 42, "group": "IELTS-1" }
```

Xato:

```json
{ "error": "Siz markaz hududida emassiz", "code": "too_far", "distance_m": 420 }
```

| code | HTTP | Ma'nosi |
|---|---|---|
| `invalid_code` | 400 | QR kod noto'g'ri |
| `external_user` | 403 | Guruhga biriktirilmagan |
| `blocked` | 403 | Bloklangan |
| `no_location` | 400 | GPS aniqlanmadi |
| `low_accuracy` | 400 | GPS aniqligi past |
| `too_far` | 400 | Markaz hududida emas |
| `no_lesson` | 400 | Bugun bu guruhda dars yo'q |
| `no_schedule` | 400 | Guruh jadvalida vaqt yo'q |
| `out_of_window` | 400 | Dars vaqti oynasidan tashqarida (oyna: `schedule_time` .. +15 daqiqa) |
| `already_marked` | 409 | Bugun allaqachon belgilangan |

### `GET /attendance/my/` — auth

```json
{ "results": [ { "date": "2026-11-01", "source": "qr", "distance_m": 42 } ] }
```

### `GET /attendance/today/?group=<id>` — admin

```json
{
  "group": {"id": 3, "name": "IELTS-1"},
  "is_lesson_day": true,
  "students": [
    {"id": 1, "full_name": "Ali Valiyev", "present": true, "distance_m": 42, "source": "qr"},
    {"id": 2, "full_name": "Zarina Karimova", "present": false}
  ]
}
```

### `POST /attendance/manual/` — admin

```json
{ "student": 2, "date": "2026-11-01" }
```

Javob: `{"ok": true, "date": "2026-11-01"}`

---

## 5. Xato formati

Mavjud auth API: `{"detail": "..."}`
Yangi davomat API: `{"error": "<odam o'qiydigan matn>", "code": "<mashina kodi>"}`

Frontend **`code`** bo'yicha xabar tanlaydi, `error` ni to'g'ridan-to'g'ri ko'rsatmaydi (tarjima uchun).

---

## 6. Onlayn darslar va materiallar

Barcha endpointlar auth talab qiladi (Cambridge ro'yxatidan tashqari). **Onlayn
darslar (pleylistlar) barcha guruhlarga ochiq.** Materiallar guruh turi bo'yicha:
IELTS → `mock`/`link`, Round Up → `pdf`/`link`, guruhsiz → hammasi. Ustoz barchasini
ko'radi.

### O'quvchi

| Endpoint | Method | Javob |
|---|---|---|
| `/lessons/overview/` | GET | `{group, group_type, is_teacher, playlists[], resources[]}` |
| `/lessons/playlists/` | GET | `{playlists[]}` (`?group=` — ustoz uchun) |
| `/lessons/playlists/<id>/` | GET | `{playlist, videos[]}` |
| `/lessons/videos/<id>/` | GET | `{video, playlist, siblings[]}` |
| `/lessons/videos/<id>/like/` | POST | `{liked, likes}` (toggle) |
| `/lessons/videos/<id>/comments/` | GET/POST | `{enabled, count, comments[]}` / `{comment}` |
| `/lessons/comments/<id>/delete/` | POST | `{ok}` (muallif yoki ustoz) |
| `/lessons/comments/<id>/hide/` | POST | `{ok, is_hidden}` (faqat ustoz) |
| `/lessons/resources/` | GET | `{resources[]}` (`?group=&kind=`) |
| `/cambridge-books/` | GET | `{count, items[]}` — `{series, year, title, skills}` (AllowAny) |
| `/cambridge-books/<series>/<skill>/` | GET | kitobning skill payload'i (AllowAny) |
| `/cambridge-mocks/` | GET | `{count, items[]}` — legacy testlar (AllowAny) |
| `/cambridge-mocks/<series>/<skill>/` | GET | payload (AllowAny); `?test=N` — aniq test |

Izohlar `allow_comments=false` bo'lsa POST 403 qaytaradi. Ustoz yashirgan izoh
o'quvchiga ko'rinmaydi.

### Ustoz paneli

`POST /admin/lessons/` — `action`:

- `save` — `{id?, title, description, group, cover_url, order, is_published}`
- `delete`, `publish` — `{id, value?}`
- `save_video` — `{id?, playlist, title, description, video_url, thumbnail_url, duration_seconds, order, is_published, allow_comments}`
- `delete_video`, `video_publish`
- `comment_hide`, `comment_delete` — `{id, value?}`

`GET /admin/lessons/` → `{playlists[], groups[]}`
`GET /admin/lessons/<id>/` → `{playlist, videos[]}`
`GET /admin/lessons/videos/<id>/comments/` → `{video, comments[]}`

`POST /admin/resources/` — `action`: `save` (`{id?, group, kind, title, description, url, order, is_published}`), `delete`, `publish`.
`GET /admin/resources/` → `{resources[], groups[]}`
`POST /admin/resources/upload/` — multipart `{file, kind: pdf|video|image}` → `{url, name, size}`.

### Mock manbasi va qurilma

- `GET/POST /admin/mocks/` — `source: "our" | "cambridge"`. GET javobida
  `series[]` (Our Mock) va `cambridge_series[]` (Cambridge) alohida.
- `GET /admin/mocks/<id>/` — `?source=cambridge`.
- `GET /mocks/<series>/<skill>/` — `?source=cambridge&test=N` (legacy Cambridge payload).
- Cambridge kitoblar: `GET /admin/mocks/book/<series>/`; `POST /admin/mocks/` —
  `action: "save_book" | "delete_book" | "publish_book"`, maydonlar:
  `series, year, title, listening, reading, writing, speaking (JSON), is_published`.
  `GET /admin/mocks/` javobida `cambridge_books[]`.
- **Mocklar Lessons'da ko'rinmaydi** — materiallar faqat `pdf/link/video`
  (`kind: "mock"` admin tomonidan rad etiladi).
- `GET /games/` va `GET /tools/` — `?device=desktop|mobile`; `device_type="both"`
  elementlar ikkalasida ham chiqadi.
- Admin `save` qabul qiladi: `device_type: "both" | "desktop" | "mobile"`.
