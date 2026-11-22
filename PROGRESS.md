# PROGRESS

> Agent har ish birligidan keyin shu faylni yangilaydi.
> Qo'lda ham tahrirlash mumkin — keyingi run shu yerdan davom etadi.

## Hozirgi holat

- Bosqich: auth/PIN tuzatishlari (2026-11-19)
- Oxirgi commit: `52fcdb2` — Telegram initData login; ustiga commit qilinmagan tuzatishlar bor
- Oxirgi run: qo'lda tuzatishlar (Claude Code, 2026-11-19)

## Bajarilgan

### 2026-11-21 — Telegram guruh sinxronizatsiyasi va qurilma nazorati

- [x] Modellar: `TelegramChat`, `TelegramChatMember`, `Device`; migratsiyalar `0040`, `0041`
- [x] `api/telegram_groups.py`: Bot API (429 retry), chat/a'zo upsert, link/unlink,
      `sync_user_groups`, `recompute_after_leave`, `sync_chat`, `refresh_chat`
- [x] Webhook: `my_chat_member`, `chat_member`, `chat_join_request`, guruh xabarlari,
      `new_chat_members`/`left_chat_member`, `/register` — **hisob avtomatik yaratilmaydi**
- [x] Login hooklari: webapp-login, device poll, contact — keyin `sync_user_groups`
- [x] Admin API: `/admin/telegram/chats/` (list/add/detail/actions), `allowed_updates`,
      guruhlarda `telegram_chat` + `telegram_auto_sync`
- [x] `api/devices.py`: `device_id` + fingerprint, cross-context linking, 409
      `device_linked`, release; register/login/google/webapp/device-poll integratsiyasi
- [x] Testlar: 153 OK (21 Telegram guruh + 8 qurilma testi qo'shildi)
- [x] `0040`/`0041` Neon bazasiga qo'llandi (2026-11-21, ruxsat bilan); backend
      yangi kod bilan qayta ishga tushirildi
- Playwright (backend mock): AdminTelegram desktop + mobil, a'zolar modali,
  AdminGroups TG select/badge — overflow yo'q

### 2026-11-21 — TG a'zolarini avtomatik hisobga olish + ism majburiyligi

- [x] `ensure_site_user`: linked + auto_sync guruhda faol a'zo uchun hisob
      (`telegram_id` → `telegram_username` → yangi `tg<id>@telegram.local`),
      dublikat yaratmaydi; guruh adminlari (creator/administrator) chiqarib tashlanadi
- [x] `sync_chat` `stats.created`; chat `link` va `/admin/groups/` `save` darhol sync qiladi
- [x] `User.name_confirmed` + `needs_name`; `0042` data migration barcha TG hisoblarni belgilaydi
- [x] `POST /auth/complete-name/` (kamida 2 harf, raqamsiz) va serializer maydoni
- [x] `/register` endi yaratilgan hisobga ham sayt havolasini qaytaradi
- [x] CORS: `x-device-id`, `x-device-fingerprint`, `x-device-platform` ruxsat etildi
- [x] Testlar: 163 OK (yangi: avtomatik yaratish/link qilish/skip + `NameCompletionTests`)
- [x] `0042` Neon bazasiga qo'llandi, backend qayta ishga tushirildi; CORS preflight tekshirildi

### 2026-11-20 — onlayn darslar va guruh kontenti

- [x] Modellar: LessonPlaylist, LessonVideo, VideoLike, VideoComment, GroupResource, CambridgeMock
- [x] Migratsiya `0038_game_device_type_tool_device_type_groupresource_and_more.py`
- [x] O'quvchi API: overview, pleylist, video, layk, izohlar (yashirish/o'chirish), materiallar
- [x] Ustoz API: `/admin/lessons/`, `/admin/resources/`, fayl yuklash (PDF/video/rasm)
- [x] Cambridge mocklar: alohida model, admin `source`, public ro'yxat va `?source=cambridge` orqali payload
- [x] Game/Tool `device_type` + `?device=` filtri
- [x] Testlar: LessonsApiTests, DeviceTargetingTests (12 ta) — barchasi yashil
- [x] Qoidalar: onlayn darslar barcha guruhlarga ochiq; materiallar guruh turi bo'yicha —
      IELTS → mock, Round Up → PDF, guruhsiz → ikkisi ham
- [x] Cambridge mocklar saytning Cambridge bo'limida: Home ro'yxati + Reading/Listening
      avval yuklanganini (`?source=cambridge&test=N`) oladi, 404 bo'lsa statik faylga tushadi
- [x] Cambridge **kitob** modeli: ustoz bitta JSON (skill bo'yicha) yuklaydi; Home'da
      "IELTS 21 2026" kartasi (Test 1–4, 4 skill) paydo bo'ladi; `0039` migratsiya
- [x] Mocklar Lessons'dan butunlay chiqarildi (`kind=mock` rad etiladi); Lessons faqat video + PDF

### 2026-11-20 — examiner biometrik tasdiqlash (WebAuthn)

- [x] `WebAuthnCredential` modeli + `0037` migratsiya
- [x] `api/webauthn.py`: CBOR, stateless challenge (HMAC), ES256 (P-256) va RS256 tekshiruvi — tashqi paketsiz
- [x] Endpointlar: `register/options`, `register`, `options`, `remove`; `UserSerializer.has_biometric`
- [x] `toggle_check`: `auth_method: "biometric"` — imzo serverda tekshiriladi; PIN fallback saqlanadi
- [x] 9 ta test (haqiqiy ECDSA imzo bilan): ro'yxatdan o'tish, toggle, qayta ishlatish, xato imzo/origin/UV, o'chirish
- [x] Diqqat: lokal `.env` Neon'ga ulanadi — `0037` va `0038` migratsiyalar shu bazaga qo'llandi (2026-11-20)

### 2026-11-19 — auth va PIN tuzatishlari

- [x] `google_login`: yangi user `set_unusable_password()` bilan yaratiladi; `password_plain`ga random parol yozilmaydi
- [x] `change_password`: paroli yo'q user eski parolsiz o'rnatadi; eski Google user `credential` bilan tasdiqlab o'rnatadi; `password_plain` tozalanadi
- [x] `set_pin`: PIN mavjud bo'lsa `old_pin` talab qilinadi (403)
- [x] `toggle_check`: 10 marta xato PIN → 10 daqiqa blok (429)
- [x] `admin_api.mocks`: `jsonb_object_keys` faqat obyekt uchun ishlaydi — noto'g'ri turda 500 o'rniga 0
- [x] Testlar: google parol oqimi, Google credential bilan parol, `set_pin`, PIN blok — `AuthTests` + `CompetitionTests` 38/38 yashil
- [x] `api/pin_guard.py`: PIN urinishlari hisoblagichi ikkala endpoint (`toggle_check`, `set_pin`) uchun umumiy
- [x] `admin_api`: ustoz uchun `reset_pin` amali (PIN esdan chiqsa qayta o'rnatish)
- [x] Testlar SQLite'da: `DATABASE_URL="sqlite:///dev-test.sqlite3" python manage.py test api --noinput`.
  Diqqat: lokal `.env` Neon'ga ulanadi va test DB `test_neondb` bo'ladi — sekin va production klasterini band qiladi.

### Oldingi run

- [x] SQLite testlarini bloklagan migration tuzatildi (`api/migrations/0015_remove_news.py`: `DROP TABLE ... CASCADE` olib tashlandi)
- [x] `python manage.py check` va `python manage.py test api --noinput` yashil
- [x] **0. Google parol bug**: `google_login` endi `set_password(random_password)` ishlatadi, data migration qo'shildi, test yozildi
- [x] **1. Telegram**: `User` telegram maydonlari, `api/telegram.py`, webhook va link-url endpointlari, testlar, `reveal_password` view
- [x] **2. Davomat modellar/yordamchilar**: `Attendance`, `DayOff`, `ScanEvent`, sozlamalar, `api/attendance.py`, testlar
- [x] **3. Davomat API**: `POST /attendance/scan/`, `GET /attendance/my/`, `POST /attendance/manual/` + testlar
- [x] **4. Davomat admin paneli**: bugungi davomat, istisno kunlar, oylik jurnal, CSV eksport, QR chop etish, skan jurnali, jadval ogohlantirishi
- [x] **5. Yakuniy tekshiruv**: 38 ta test yashil, barcha migratsiyalar SQLite'da muvaffaqiyatli o'tdi

## Keyingi qadam

Qo'lda tuzatilganlar (2026-11-02):
- [x] Vaqt oynasi: endi faqat `schedule_time` .. +15 daqiqa (avval `abs()` bilan ±15 edi)
- [x] `schedule_time` bo'sh bo'lsa `no_schedule` (avval tekshiruv o'tkazib yuborilardi)
- [x] Telegram tugmasi `web_app` turida (avval `url` — Mini App ochilmasdi)
- [x] `telegram_id` bog'lashda `IntegrityError` ushlanadi
- [x] Parallel skanda `IntegrityError` → 409 `already_marked`
- [x] `reveal_password` email solishtiruvi case-insensitive
- [x] 42 test (4 yangi: oynadan oldin, aynan boshlanishda, jadval yo'q, web_app tugmasi)

## Ma'lum muammolar

- SQLite'da `DROP TABLE ... CASCADE` qo'llab-quvvatlanmaydi; tuzatildi.
- Barcha yangi funksiyalar test bilan qoplangan.

## Xulosa

Barcha TASKS.md dagi vazifalar bajarildi. Kod `python manage.py check` va `python manage.py test api --noinput` orqali tekshirildi (38/38 test yashil). Har bir kichik bo'lak alohida commit va push qilindi.

### 2026-11-22 — Band Booster tool

- [x] `StudyProfile` modeli + `0043` additive migratsiya
- [x] `api/study_analyzer.py`: skill/part tahlili, zaif nuqtalar, diagnostika, AI reja, kvota
- [x] `/tools/boost/*` endpointlari va `StudyProfileSerializer` validatsiyasi
- [x] `study_plan` AI feature (gateway + model choices)
- [x] `/tools/context/` va HTML tool bridge `og:context:get` (read-only)
- [x] `BoostToolTests` (7 ta) — tahlil, 403, diagnostika, plan, kontekst
- [ ] Neon'ga `0043` migratsiyasi hali qo'llanmagan (ruxsat bilan)

### 2026-11-22 — Band Booster 2.0 va tool AI tierlari

- [x] Savol tafsilotlari `TestResult.answers`ga (source/duration/type/prompt/options)
- [x] `study_coach.py`: attempt summary, xato klasterlari, pacing, AI coach report,
      `CoachReport` kesh, 3 smart report/kun
- [x] `/tools/boost/attempts/`, `/attempt/`, `/attempt/coach/`, `/sync-local/`
- [x] Diagnostika review: to'g'ri javoblar, 5 start/kun limit
- [x] `AIModel.tier` + `AIUsage.tier/tool`; gateway tier fallback
- [x] `/tools/ai/` endpoint, tool config `ai_tier`, `og:ai` bridge, limitlar 20/10/3
- [x] Admin AI model tier + tool AI tier formasi
- [x] `CoachAndToolAITests` (5) — 176 test OK
- [ ] Neon migratsiyasi `0044` qo'llandi; deploy hali qilinmagan
