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

---

## Telegram guruh → sayt guruhi

Bot Telegram guruhga qo'shiladi; ustoz uni sayt guruhiga bog'laydi. A'zo saytda
Telegram orqali **kirgach** (yoki `/register` bosgach) sayt guruhi avtomatik
biriktiriladi. Hisob avtomatik yaratilmaydi — foydalanuvchi saytda ro'yxatdan
o'tadi. Guruh `chat_id` (manfiy) hech qachon `User.telegram_id` ga yozilmaydi.

| Endpoint | Method | Izoh |
|---|---|---|
| `/admin/telegram/` | GET | Webhook holati: `token_configured`, `secret_configured`, `webapp_url_configured`, `webhook_set`, `chats_count`, `allowed_updates_required/actual/ok`, `needs_webhook_reapply`, `pending_update_count` |
| `/admin/telegram/` | POST | `action`: `set_webhook` \| `delete_webhook` \| `set_commands` |
| `/admin/telegram/chats/` | GET | `{chats[], groups[]}` — chatda `group_id`, `auto_sync`, `is_active`, `bot_status`, `active_member_count`, `linked_member_count` |
| `/admin/telegram/chats/` | POST | `{action: "add", chat: "@username" yoki "-100…"}` |
| `/admin/telegram/chats/<id>/` | GET | `?status=active\|left\|all&site=linked\|missing&q=&limit=&offset=` → `{chat, members[], counts}` |
| `/admin/telegram/chats/<id>/` | POST | `action`: `link` (`group_id`), `unlink`, `auto_sync` (`value`), `sync`, `refresh`, `delete`, `assign`/`unassign` (`member`) |

`POST /admin/groups/` `save` qabul qiladi: `telegram_chat` (chat id yoki `null`),
`telegram_auto_sync`. `GET /admin/groups/` har bir guruhda `telegram_chats[]`.

Webhook `allowed_updates = message, my_chat_member, chat_member, chat_join_request`.
Guruhda `/register` a'zolikni yozadi va sayt havolasini qaytaradi. Qo'shilish →
biriktirish; chiqish → guruh mos bo'lsa `group=null` (boshqa linked chat bo'lsa
o'shanga ko'chirish). `sync` faqat DB'dan ishlaydi; `refresh` — Bot API'dan.

**Avtomatik hisob:** bog'langan (`group` bor) va `auto_sync` yoqilgan guruhda
faol a'zo uchun sayt hisobi topiladi: avval `telegram_id`, keyin
`telegram_username` bo'yicha. Topilmasa — `tg<id>@telegram.local` email bilan
`student` hisobi yaratiladi (`name_confirmed=False`, parol o'rnatilmaydi).
Guruh adminlari (`creator`/`administrator`) uchun hisob yaratilmaydi. `sync`
javobida `stats.created` — yangi hisoblar soni; guruhni bog'lash (`link` va
`/admin/groups/` `save`) darhol `sync` qiladi. Bir qurilma qoidasi buzilmaydi:
yaratish qurilmaga bog'lanmaydi, keyingi kirishda 409 tekshiruvi ishlaydi.

## Ism-familiyani majburiy tasdiqlash

Telegram hisoblarida `User.name_confirmed=False` (migratsiya `0042` barcha
mavjud `telegram_id`li hisoblarni ham belgilaydi). `UserSerializer`da
`needs_name` maydoni bor; `true` bo'lsa frontend `/complete-profile`ga
yo'naltiradi va boshqa sahifalarga kiritmaydi.

| Endpoint | Method | Javob |
|---|---|---|
| `/auth/complete-name/` | POST | `{first_name, last_name}` → yangilangan `user` (`needs_name: false`) |

Ism va familiya kamida 2 harf, raqamsiz; ikkalasi ham majburiy. `needs_name`
bo'lgan a'zoga guruhda `/register` bosilganda bot sayt havolasini qayta yuboradi.

CORS headerlari: `X-Device-Id`, `X-Device-Fingerprint`, `X-Device-Platform`
ruxsat etilgan (`CORS_ALLOW_HEADERS`).

## Bir qurilma — bir hisob

Auth so'rovlariga ixtiyoriy headerlar: `X-Device-Id`, `X-Device-Fingerprint`,
`X-Device-Platform` (`web|telegram|android`). Bir xil fingerprint yangi
`device_id` bilan kelsa, mavjud bog'langan hisobga ulanadi.

| Endpoint | Method | Javob |
|---|---|---|
| `/auth/device/status/` | GET | `{linked, platform, can_switch, account}` (AllowAny) |
| `/auth/device/release/` | POST | `{ok: true}` — bog'lanishni uzadi (AllowAny) |

`register`, `login`, `google`, `telegram/webapp-login`, `telegram/device/poll`
boshqa hisobga bog'langan qurilmada **409**:
`{detail, code: "device_linked", account: {name, email_masked}}` — token
berilmaydi, yangi hisob yaratilmaydi. Chiqish (logout) qurilma bog'lanishini
saqlaydi. Ustozlar uchun ham bir xil qoida. Migratsiyalar: `0040`, `0041`, `0042`.

---

## Band Booster (IELTS tahlil va reja tool)

`/tools/boost/*` — o'quvchining o'z `TestResult` natijalari asosida zaif
skill/part/savol turlarini topadi, diagnostika o'tkazadi va AI haftalik reja
yaratadi. Faqat `student` va Round Up bo'lmagan guruh (guruhsiz ham) uchun;
aks holda `403 {"detail": ...}`.

| Endpoint | Method | Javob |
|---|---|---|
| `/tools/boost/` | GET | `{profile, skills, weak, recent, diagnostic, plan, task_state, progress, needs_diagnostic}` |
| `/tools/boost/profile/` | POST | `{target_band?, exam_date?, weekly_hours?, focus_skills?}` → `{ok, profile}` |
| `/tools/boost/tasks/` | POST | `{task_id, done}` → `{ok, task_state, progress}` |
| `/tools/boost/diagnostic/?skill=reading\|listening` | GET | `{session, part, total}` (javob kaliti yo'q) |
| `/tools/boost/diagnostic/` | POST | `{skill, source, series_id, test_num, part_index, answers}` → `{score,total,percent,by_type,wrong}` |
| `/tools/boost/plan/` | POST | `{plan, cached, generated_at}` — AI feature `study_plan` |
| `/tools/context/` | GET | HTML tool'lar uchun sanitized kontekst; student + Round Up emas |

- `StudyProfile` modeli (`0043`): target band, exam date, weekly hours, focus,
  plan, diagnostic, task state.
- Tahlil: L/R testlari cumulative — test bandi eng katta qator; Writing
  `task1/3 + task2*2/3`; Speaking o'rtacha. Eski natijalarda savol javoblari
  yo'q, shuning uchun savol turi tahlili diagnostikadan olinadi.
- AI reja kuniga 1 marta (Tashkent kuni); mavjud reja `cached: true` bilan
  qaytariladi. AI xatosi `502`, reja saqlanmaydi va kvota yonmaydi.
- HTML tool bridge: `og:init.capabilities` ichida `context`; tool
  `{type:"og:context:get"}` yuboradi, javob `{type:"og:context", context}`.
  Xato: `og:context:error` (`not_allowed`).

---

## Band Booster 2.0 — savol darajasidagi coach

Reading/Listening natijalari endi `TestResult.answers` ichida savol tafsilotlarini
saqlaydi: `{v, source, duration_seconds, part, questions:[{qid,number,type,
prompt,context,options,userAns,correctAns,isCorrect}]}` (≤30 KB).

| Endpoint | Method | Javob |
|---|---|---|
| `/tools/boost/attempts/` | GET | oxirgi testlar: `{key,skill,band,total,wrong_count,has_details,date}` |
| `/tools/boost/attempt/?skill=&series=&test=` | GET | `{summary,wrong[],questions[],report,can_generate}` |
| `/tools/boost/attempt/coach/` | POST | `{skill,series,test,force?}` → AI coach report (smart, 3/kun, cache) |
| `/tools/boost/sync-local/` | POST | `{items:[{skill,series_id,test_num,part_num,answers}]}` → `{updated,skipped}` |
| `/tools/boost/diagnostic/` | GET/POST | part olish / javoblar; POST `wrong[]`da `correct`, `correct_answers` (faqat submitdan keyin, 5 start/kun) |

Coach report sxemasi: `headline, verdict, strengths, mistakes[{qid,category,why,fix}],
patterns[], lost_control[], next_actions[], note`. `CoachReport` modeli keshlaydi
(`source_hash` o'zgarsa yangilanadi). AI feature: `study_coach`.

## Tool AI tierlari

- `AIModel.tier`: `fast | balanced | smart` (default balanced).
- `AIUsage.tier/tool` — limit va statistikalar uchun.
- `call_ai(..., tier=, tool=)`; `candidates_for(feature, tier)` exact tier, keyin
  `balanced → fast → smart` fallback.
- `POST /tools/ai/` — `{tool_id|tool_key, tier, prompt, schema?, max_tokens?}`.
  Custom tool ruxsati `Tool.config.ai_tier`; built-in `boost` smart. Limitlar:
  prompt ≤12 000, schema ≤12 KB, max_tokens ≤2048; kunlik fast 20 / balanced 10 /
  smart 3 (successful calls). Javob `{ok,data,text,tier,model,provider}`;
  xato `{detail, code}`.
- Bridge: `og:init.capabilities=["state","context","ai"]`, `og:ai:request` →
  `og:ai:result` / `og:ai:error`. Sandbox tashqi AI'ga chiqmaydi.
- Admin: `AIModel.tier` formasi, tool `ai_tier` (metadata config + AdminTools),
  usage `by_tier`/`by_tool`.
