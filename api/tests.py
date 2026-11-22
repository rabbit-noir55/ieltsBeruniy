import hashlib
import json
import secrets
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import authenticate
from django.core import signing
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from .telegram import _link_user
from .telegram_auth import login_or_create_user
from . import webauthn
from .attendance import distance_m, is_lesson_day
from .models import (
    AIUsage, Attendance, CambridgeBook, CambridgeMock, DayOff, Device,
    ExaminerLink, Game, GroupResource, LessonPlaylist, LessonVideo, MockTest,
    ScanEvent, TaskCheck, TelegramChat, TelegramChatMember, TestResult, Tool,
    User, UserGroup, VideoComment, VideoLike, WebAuthnCredential, Week,
)


def authed_client(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    return client


def create_test_user(email, password='pass', **extra):
    """create_user()_AbstractUser username talab qiladi, shuning uchun to'g'ridan create ishlatamiz."""
    user = User(username=email.split('@')[0], email=email, **extra)
    user.set_password(password)
    user.save()
    return user


class ResultProtectionTests(APITestCase):
    """O'quvchi natijalarni soxtalashtirish yoki o'chira olmasligi kerak."""

    def setUp(self):
        self.student = create_test_user(
            'student@test.com', role=User.ROLE_STUDENT
        )
        self.student_token = Token.objects.create(user=self.student)
        self.client = authed_client(self.student_token)

        self.teacher = create_test_user(
            'teacher@test.com', role=User.ROLE_TEACHER
        )
        self.teacher_token = Token.objects.create(user=self.teacher)

        self.result = TestResult.objects.create(
            student=self.student,
            skill='listening',
            series_id=18,
            test_num=1,
            raw_score=30,
            total_questions=40,
            band=7.0,
        )

    def _url(self, pk):
        return reverse('result-detail', args=[pk])

    def test_student_cannot_patch_band(self):
        resp = self.client.patch(self._url(self.result.pk), {'band': 9.0})
        self.assertEqual(resp.status_code, 403)

        self.result.refresh_from_db()
        self.assertEqual(self.result.band, 7.0)

    def test_student_cannot_put_band(self):
        resp = self.client.put(self._url(self.result.pk), {
            'skill': 'listening', 'series_id': 18, 'test_num': 1,
            'raw_score': 40, 'total_questions': 40, 'band': 9.0,
        })
        self.assertEqual(resp.status_code, 403)

    def test_student_cannot_delete_result(self):
        resp = self.client.delete(self._url(self.result.pk))
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(TestResult.objects.filter(pk=self.result.pk).exists())

    def test_student_can_create_result(self):
        resp = self.client.post(reverse('result-list'), {
            'skill': 'reading',
            'series_id': 18,
            'test_num': 2,
            'raw_score': 35,
            'total_questions': 40,
            'band': 8.0,
        })
        self.assertEqual(resp.status_code, 201)
        created = TestResult.objects.get(
            student=self.student, skill='reading', series_id=18, test_num=2
        )
        self.assertEqual(created.student, self.student)

    def test_teacher_can_patch_and_delete(self):
        client = authed_client(self.teacher_token)
        resp = client.patch(self._url(self.result.pk), {'band': 6.5})
        self.assertEqual(resp.status_code, 200)
        self.result.refresh_from_db()
        self.assertEqual(self.result.band, 6.5)

        resp = client.delete(self._url(self.result.pk))
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(TestResult.objects.filter(pk=self.result.pk).exists())

    def test_student_cannot_modify_another_student_result(self):
        other = create_test_user('other@test.com', role=User.ROLE_STUDENT)
        other_result = TestResult.objects.create(
            student=other, skill='listening', series_id=17, test_num=1, band=6.0
        )
        resp = self.client.patch(self._url(other_result.pk), {'band': 9.0})
        self.assertEqual(resp.status_code, 403)


class DailyLimitTests(APITestCase):
    """Writing/Speaking uchun kunlik limit DELETE orqali chetlab o'tilmasligi."""

    def setUp(self):
        self.student = create_test_user(
            'dl_student@test.com', role=User.ROLE_STUDENT
        )
        self.token = Token.objects.create(user=self.student)
        self.client.force_authenticate(user=self.student)

    def _submit_writing(self, series_id=1, test_num=1):
        return self.client.post(reverse('result-list'), {
            'skill': 'writing',
            'series_id': series_id,
            'test_num': test_num,
            'task_part': 1,
            'band': 6.0,
        })

    def test_second_different_writing_test_rejected_same_day(self):
        first = self._submit_writing(series_id=1, test_num=1)
        self.assertEqual(first.status_code, 201)

        second = self._submit_writing(series_id=1, test_num=2)
        self.assertEqual(second.status_code, 400)

        second_task = self.client.post(reverse('result-list'), {
            'skill': 'writing',
            'series_id': 1,
            'test_num': 1,
            'task_part': 2,
            'band': 6.5,
        })
        self.assertEqual(second_task.status_code, 201)

    def test_deleted_today_result_cannot_reset_limit(self):
        first = self._submit_writing(series_id=1, test_num=1)
        self.assertEqual(first.status_code, 201)
        obj = TestResult.objects.get(student=self.student, series_id=1, test_num=1)
        self.client.delete(reverse('result-detail', args=[obj.pk]))
        self.assertTrue(TestResult.objects.filter(pk=obj.pk).exists())

        second = self._submit_writing(series_id=1, test_num=2)
        self.assertEqual(second.status_code, 400)


class AuthTests(APITestCase):
    """Register/login/me — oddiy auth oqimi."""

    def setUp(self):
        # Throttle hisoblagichi testlar orasida qolib ketmasin.
        cache.clear()

    def test_register_returns_token_and_creates_student(self):
        resp = self.client.post(reverse('register'), {
            'email': 'newbie@test.com',
            'password': 'secretpass1',
            'first_name': 'Ali',
            'last_name': 'Vali',
        })
        self.assertEqual(resp.status_code, 201)
        self.assertIn('token', resp.data)
        user = User.objects.get(email='newbie@test.com')
        self.assertEqual(user.role, User.ROLE_STUDENT)
        self.assertTrue(user.check_password('secretpass1'))

    def test_register_duplicate_email_rejected(self):
        create_test_user('dup@test.com')
        resp = self.client.post(reverse('register'), {
            'email': 'dup@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 400)

    def test_login_ok_and_bad_password(self):
        create_test_user('loginuser@test.com', password='goodpass1')
        ok = self.client.post(reverse('login'), {
            'email': 'loginuser@test.com',
            'password': 'goodpass1',
        })
        self.assertEqual(ok.status_code, 200)
        self.assertIn('token', ok.data)

        bad = self.client.post(reverse('login'), {
            'email': 'loginuser@test.com',
            'password': 'wrongpass',
        })
        self.assertEqual(bad.status_code, 401)

    def test_me_requires_auth_and_patches_profile(self):
        user = create_test_user('student1@test.com')
        token = Token.objects.create(user=user)
        client = authed_client(token)

        anon = APIClient()
        self.assertEqual(anon.get(reverse('me')).status_code, 401)

        resp = client.patch(reverse('me'), {'first_name': 'Asad'})
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.first_name, 'Asad')

    def test_telegram_link_url_returns_signed_url(self):
        user = create_test_user('tglink@test.com')
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post(reverse('telegram_link_url'))
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn('url', body)
        self.assertIn('start=', body['url'])

    def test_google_login_creates_user_without_password(self):
        """Google user parolsiz yaratiladi va Sozlamalarda parol o'rnata oladi."""
        google_payload = {
            'email': 'google_user@test.com',
            'sub': '123456789',
            'given_name': 'Google',
            'family_name': 'User',
        }
        with patch('api.views.http_requests.get') as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = google_payload

            resp = self.client.post(reverse('google_login'), {'credential': 'fake-token'})
            self.assertEqual(resp.status_code, 201)
            self.assertIn('token', resp.data)

        user = User.objects.get(email='google_user@test.com')
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.password_plain, '')
        self.assertIsNone(authenticate(username='google_user@test.com', password='pass'))

        # Paroli yo'q foydalanuvchi eski parolni kiritmasdan parol o'rnatadi.
        token = Token.objects.get(user=user)
        client = authed_client(token)
        resp = client.post(reverse('change_password'), {'new_password': 'newpass123'})
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password('newpass123'))

    @patch('api.views.http_requests.get')
    def test_change_password_with_google_credential(self, mock_get):
        """Eski Google user joriy parolni bilmasa, Google bilan tasdiqlaydi."""
        user = create_test_user('legacy_google@test.com', password='randompass1')
        user.password_plain = 'randompass1'
        user.save(update_fields=['password_plain'])
        token = Token.objects.create(user=user)
        client = authed_client(token)

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'email': user.email,
            'email_verified': 'true',
        }
        resp = client.post(reverse('change_password'), {
            'new_password': 'brandnew123',
            'credential': 'fake-token',
        })
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_password('brandnew123'))
        self.assertEqual(user.password_plain, '')

    @patch('api.views.http_requests.get')
    def test_change_password_google_email_mismatch_rejected(self, mock_get):
        user = create_test_user('mismatch@test.com', password='oldpass123')
        token = Token.objects.create(user=user)
        client = authed_client(token)

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'email': 'other@gmail.com',
            'email_verified': 'true',
        }
        resp = client.post(reverse('change_password'), {
            'new_password': 'newpass123',
            'credential': 'fake-token',
        })
        self.assertEqual(resp.status_code, 403)
        user.refresh_from_db()
        self.assertTrue(user.check_password('oldpass123'))

    def test_change_password_without_old_rejected(self):
        """Paroli bor foydalanuvchi eski parolsiz o'zgartira olmaydi."""
        user = create_test_user('needs_old@test.com', password='oldpass123')
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post(reverse('change_password'), {'new_password': 'newpass123'})
        self.assertEqual(resp.status_code, 400)
        user.refresh_from_db()
        self.assertTrue(user.check_password('oldpass123'))

    def test_set_pin_and_update_requires_current_pin(self):
        user = create_test_user('pin_user@test.com')
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post(reverse('set_pin'), {'pin': '1234'})
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_pin('1234'))

        # Joriy PINni bilmasdan almashtirib bo'lmaydi.
        resp = client.post(reverse('set_pin'), {'pin': '5678'})
        self.assertEqual(resp.status_code, 403)
        user.refresh_from_db()
        self.assertTrue(user.check_pin('1234'))

        resp = client.post(reverse('set_pin'), {'pin': '5678', 'old_pin': '1234'})
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.check_pin('5678'))

    def test_set_pin_locks_after_ten_wrong_old_pins(self):
        """Joriy PINni ketma-ket xato kiritish bloklanadi (brute-force)."""
        user = create_test_user('pin_lock@test.com')
        user.set_pin('1234')
        user.save(update_fields=['pin_hash'])
        token = Token.objects.create(user=user)
        client = authed_client(token)

        for _ in range(10):
            resp = client.post(reverse('set_pin'), {'pin': '5678', 'old_pin': '0000'})
            self.assertEqual(resp.status_code, 403)

        resp = client.post(reverse('set_pin'), {'pin': '5678', 'old_pin': '1234'})
        self.assertEqual(resp.status_code, 429)

    @patch('api.views.http_requests.get')
    @override_settings(TEACHER_EMAILS=['ustoz@gmail.com'])
    def test_google_login_teacher_email_creates_teacher(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'email': 'ustoz@gmail.com',
            'email_verified': 'true',
            'given_name': 'Ustoz',
            'family_name': 'Test',
        }
        resp = self.client.post(reverse('google_login'), {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data['user']['role'], User.ROLE_TEACHER)
        self.assertEqual(User.objects.get(email='ustoz@gmail.com').role, User.ROLE_TEACHER)

    @patch('api.views.http_requests.get')
    @override_settings(TEACHER_EMAILS=['ustoz@gmail.com'])
    def test_google_login_promotes_existing_student_to_teacher(self, mock_get):
        user = create_test_user('ustoz@gmail.com', role=User.ROLE_STUDENT)
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'email': 'ustoz@gmail.com',
            'email_verified': 'true',
            'given_name': 'Ustoz',
            'family_name': 'Test',
        }
        resp = self.client.post(reverse('google_login'), {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.role, User.ROLE_TEACHER)

    @patch('api.views.http_requests.get')
    @override_settings(TEACHER_EMAILS=['ustoz@gmail.com'])
    def test_google_login_unverified_email_rejected(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'email': 'ustoz@gmail.com',
            'email_verified': 'false',
        }
        resp = self.client.post(reverse('google_login'), {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 401)

    def test_reveal_password_wrong_google_email_returns_404(self):
        """Admin parolni ko'rsatmaydi — endpoint olib tashlangan."""
        user = create_test_user('reveal@test.com', role=User.ROLE_STUDENT)
        user.password_plain = 'plainpass123'
        user.save(update_fields=['password_plain'])
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post('/api/auth/reveal-password/', {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 404)

    def test_reveal_password_empty_password_returns_404(self):
        user = create_test_user('reveal_empty@test.com', role=User.ROLE_STUDENT)
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post('/api/auth/reveal-password/', {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 404)

    def test_reveal_password_ok_returns_404(self):
        user = create_test_user('reveal_ok@test.com', role=User.ROLE_STUDENT)
        user.password_plain = 'studentpass123'
        user.save(update_fields=['password_plain'])
        token = Token.objects.create(user=user)
        client = authed_client(token)

        resp = client.post('/api/auth/reveal-password/', {'credential': 'fake-token'})
        self.assertEqual(resp.status_code, 404)


@override_settings(TELEGRAM_WEBHOOK_SECRET='secret123', TELEGRAM_BOT_USERNAME='testbot')
class TelegramWebhookTests(APITestCase):
    """Telegram webhook endpoint testlari."""

    def _webhook(self, secret, payload):
        return self.client.post(
            reverse('telegram_webhook', args=[secret]),
            payload,
            content_type='application/json',
        )

    @patch('api.telegram.send_message')
    def test_wrong_secret_returns_403(self, _mock_send):
        resp = self._webhook('wrong-secret', {
            'message': {'chat': {'id': 111}, 'text': '/start'},
        })
        self.assertEqual(resp.status_code, 403)

    @patch('api.telegram.send_message')
    def test_valid_payload_links_telegram_id(self, _mock_send):
        user = create_test_user('tg_user@test.com')
        payload = signing.dumps({'uid': user.id}, salt='tg-link')

        resp = self._webhook('secret123', {
            'message': {
                'chat': {'id': 999888777, 'username': 'test_username'},
                'text': f'/start {payload}',
            },
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])

        user.refresh_from_db()
        self.assertEqual(user.telegram_id, 999888777)
        self.assertEqual(user.telegram_username, 'test_username')
        self.assertIsNotNone(user.linked_at)

    @patch('api.telegram.send_message')
    def test_expired_payload_rejected(self, _mock_send):
        # Imzoni yaroqsiz qilish uchun boshqa salt bilan yaratamiz
        payload = signing.dumps({'uid': 1}, salt='wrong-salt')

        resp = self._webhook('secret123', {
            'message': {
                'chat': {'id': 111},
                'text': f'/start {payload}',
            },
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])

    @patch('api.telegram.http_requests.post')
    def test_send_message_uses_web_app_button(self, mock_post):
        """Mini App ochilishi uchun tugma 'web_app' turida bo'lishi shart.

        'url' bo'lsa Telegram oddiy havola ochadi va initData bo'sh qoladi.
        """
        from django.test import override_settings
        from .telegram import send_message

        mock_post.return_value.status_code = 200
        with override_settings(TELEGRAM_BOT_TOKEN='123:test'):
            send_message(555, 'salom', button_url='https://example.com')

        payload = mock_post.call_args.kwargs['json']
        button = payload['reply_markup']['inline_keyboard'][0][0]
        self.assertIn('web_app', button)
        self.assertNotIn('url', button)
        self.assertEqual(button['web_app']['url'], 'https://example.com')


class AttendanceHelperTests(APITestCase):
    """Davomat yordamchi funksiyalari testlari."""

    def test_distance_same_point_is_zero(self):
        self.assertAlmostEqual(distance_m(41.3111, 69.2405, 41.3111, 69.2405), 0, places=1)

    def test_distance_one_degree_latitude(self):
        # 1 gradus kenglik taxminan 111 km
        meters = distance_m(41.0, 69.0, 42.0, 69.0)
        self.assertAlmostEqual(meters, 111_000, delta=2_000)

    def test_is_lesson_day_odd_schedule(self):
        group = UserGroup.objects.create(
            name='IELTS-Odd', slug='ielts-odd', schedule_type='odd'
        )
        # Dushanba (2026-11-02) toq kun
        self.assertTrue(is_lesson_day(group, date(2026, 11, 2)))
        # Seshanba (2026-11-03) juft kun
        self.assertFalse(is_lesson_day(group, date(2026, 11, 3)))

    def test_is_lesson_day_even_schedule(self):
        group = UserGroup.objects.create(
            name='IELTS-Even', slug='ielts-even', schedule_type='even'
        )
        # Seshanba (2026-11-03) juft kun
        self.assertTrue(is_lesson_day(group, date(2026, 11, 3)))
        # Dushanba (2026-11-02) toq kun
        self.assertFalse(is_lesson_day(group, date(2026, 11, 2)))

    def test_is_lesson_day_sunday_is_false(self):
        group = UserGroup.objects.create(
            name='IELTS-Sun', slug='ielts-sun', schedule_type='odd'
        )
        # Yakshanba (2026-11-01)
        self.assertFalse(is_lesson_day(group, date(2026, 11, 1)))

    def test_is_lesson_day_day_off(self):
        group = UserGroup.objects.create(
            name='IELTS-DayOff', slug='ielts-dayoff', schedule_type='odd'
        )
        lesson_date = date(2026, 11, 2)
        self.assertTrue(is_lesson_day(group, lesson_date))
        DayOff.objects.create(date=lesson_date, group=group, reason='Bayram')
        self.assertFalse(is_lesson_day(group, lesson_date))

    def test_is_lesson_day_whole_center_day_off(self):
        group = UserGroup.objects.create(
            name='IELTS-CenterOff', slug='ielts-centeroff', schedule_type='odd'
        )
        lesson_date = date(2026, 11, 2)
        DayOff.objects.create(date=lesson_date, group=None, reason='Markaz yopiq')
        self.assertFalse(is_lesson_day(group, lesson_date))


@override_settings(
    ATTENDANCE_CODE='ENTHUS8X',
    CENTER_LAT=41.3111,
    CENTER_LNG=69.2405,
    CENTER_RADIUS_M=150,
    MAX_GPS_ACCURACY_M=300,
    ATTENDANCE_WINDOW_MIN=15,
)
class AttendanceScanTests(APITestCase):
    """Davomat skan endpoint testlari."""

    def setUp(self):
        self.group = UserGroup.objects.create(
            name='IELTS-Scan',
            slug='ielts-scan',
            schedule_type='odd',
            schedule_time='09:00:00',
        )
        self.student = create_test_user(
            'scan_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.token = Token.objects.create(user=self.student)
        self.client = authed_client(self.token)

        # Dushanba 2026-11-02, soat 09:05 (dars oynasi ichida)
        self.lesson_dt = datetime(2026, 11, 2, 9, 5, tzinfo=ZoneInfo('Asia/Tashkent'))
        self.lesson_date = self.lesson_dt.date()

    def _scan(self, lat=41.3111, lon=69.2405, accuracy=25, code='ENTHUS8X'):
        return self.client.post(reverse('attendance_scan'), {
            'code': code,
            'latitude': lat,
            'longitude': lon,
            'accuracy': accuracy,
        })

    @patch('api.views.now_tashkent')
    def test_scan_success(self, mock_now):
        mock_now.return_value = self.lesson_dt
        resp = self._scan()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['ok'])
        self.assertEqual(resp.data['group'], self.group.name)
        self.assertTrue(Attendance.objects.filter(student=self.student, date=self.lesson_date).exists())

    @patch('api.views.now_tashkent')
    def test_scan_too_far(self, mock_now):
        mock_now.return_value = self.lesson_dt
        resp = self._scan(lat=41.3000, lon=69.2405)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'too_far')

    @patch('api.views.now_tashkent')
    def test_scan_out_of_window(self, mock_now):
        # Soat 10:30 — oyna tashqarida
        mock_now.return_value = self.lesson_dt.replace(hour=10, minute=30)
        resp = self._scan()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'out_of_window')

    @patch('api.views.now_tashkent')
    def test_scan_before_start_rejected(self, mock_now):
        """Dars boshlanishidan OLDIN skanerlash mumkin emas (oyna 0..+15 daqiqa)."""
        mock_now.return_value = self.lesson_dt.replace(hour=8, minute=55)
        resp = self._scan()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'out_of_window')

    @patch('api.views.now_tashkent')
    def test_scan_exactly_at_start(self, mock_now):
        mock_now.return_value = self.lesson_dt.replace(hour=9, minute=0, second=0, microsecond=0)
        resp = self._scan()
        self.assertEqual(resp.status_code, 200)

    @patch('api.views.now_tashkent')
    def test_scan_without_schedule_time(self, mock_now):
        """Jadvalda vaqt bo'lmasa — kun bo'yi belgilashga ruxsat berilmaydi."""
        mock_now.return_value = self.lesson_dt
        self.group.schedule_time = None
        self.group.save(update_fields=['schedule_time'])
        resp = self._scan()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'no_schedule')

    @patch('api.views.now_tashkent')
    def test_scan_no_lesson(self, mock_now):
        # Seshanba 2026-11-03 — juft kun, toq guruhda dars yo'q
        no_lesson_dt = self.lesson_dt.replace(day=3)
        mock_now.return_value = no_lesson_dt
        resp = self._scan()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'no_lesson')

    @patch('api.views.now_tashkent')
    def test_scan_already_marked(self, mock_now):
        mock_now.return_value = self.lesson_dt
        Attendance.objects.create(
            student=self.student, group=self.group, date=self.lesson_date, source=Attendance.SOURCE_QR
        )
        resp = self._scan()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.data['code'], 'already_marked')

    @patch('api.views.now_tashkent')
    def test_scan_external_user(self, mock_now):
        mock_now.return_value = self.lesson_dt
        self.student.group = None
        self.student.save(update_fields=['group'])
        resp = self._scan()
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.data['code'], 'external_user')

    @patch('api.views.now_tashkent')
    def test_scan_low_accuracy(self, mock_now):
        mock_now.return_value = self.lesson_dt
        resp = self._scan(accuracy=500)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data['code'], 'low_accuracy')

    @patch('api.views.now_tashkent')
    def test_scan_creates_scan_event(self, mock_now):
        mock_now.return_value = self.lesson_dt
        self._scan(lat=41.3000, lon=69.2405)  # xato urinish
        self.assertTrue(ScanEvent.objects.filter(student=self.student, error_code='too_far').exists())


class AttendanceMyAndManualTests(APITestCase):
    """Davomat my va manual endpoint testlari."""

    def setUp(self):
        self.group = UserGroup.objects.create(name='IELTS-Manual', slug='ielts-manual')
        self.student = create_test_user(
            'manual_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.student_token = Token.objects.create(user=self.student)
        self.teacher = create_test_user(
            'manual_teacher@test.com', role=User.ROLE_TEACHER
        )
        self.teacher_token = Token.objects.create(user=self.teacher)

    def test_attendance_my_lists_records(self):
        Attendance.objects.create(
            student=self.student, group=self.group, date=date(2026, 11, 1), source=Attendance.SOURCE_QR, distance_m=42
        )
        client = authed_client(self.student_token)
        resp = client.get(reverse('attendance_my'))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data['results']), 1)
        self.assertEqual(resp.data['results'][0]['distance_m'], 42)

    def test_attendance_manual_requires_teacher(self):
        client = authed_client(self.student_token)
        resp = client.post(reverse('attendance_manual'), {
            'student': self.student.id,
            'date': '2026-11-01',
        })
        self.assertEqual(resp.status_code, 403)

    def test_attendance_manual_creates_record(self):
        client = authed_client(self.teacher_token)
        resp = client.post(reverse('attendance_manual'), {
            'student': self.student.id,
            'date': '2026-11-01',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['ok'])
        self.assertTrue(Attendance.objects.filter(
            student=self.student, date=date(2026, 11, 1), source=Attendance.SOURCE_MANUAL
        ).exists())


class CompetitionTests(APITestCase):
    """League: ptichka -> 20 ball, late -> 0 ball."""

    def setUp(self):
        # PIN urinishlari hisoblagichi testlar orasida qolib ketmasin.
        cache.clear()
        self.group = UserGroup.objects.create(name='IELTS-League', slug='ielts-league')
        self.teacher = create_test_user('league_teacher@test.com', role=User.ROLE_TEACHER)
        self.examiner = create_test_user(
            'league_examiner@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.examiner.is_examiner = True
        self.examiner.set_pin('1234')
        self.examiner.save(update_fields=['is_examiner', 'pin_hash'])
        self.student = create_test_user(
            'league_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.other = create_test_user(
            'league_other@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        ExaminerLink.objects.create(examiner=self.examiner, student=self.student)

        today = date.today()
        self.week = Week.objects.create(
            label='Joriy hafta',
            start_date=today - timedelta(days=3),
            end_date=today + timedelta(days=3),
            is_active=True,
        )
        self.old_week = Week.objects.create(
            label="O'tgan hafta",
            start_date=today - timedelta(days=14),
            end_date=today - timedelta(days=7),
            is_active=False,
        )

    def _client(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        return authed_client(token)

    def test_only_one_active_week(self):
        self.old_week.is_active = True
        self.old_week.save()
        self.week.refresh_from_db()
        self.old_week.refresh_from_db()
        self.assertTrue(self.old_week.is_active)
        self.assertFalse(self.week.is_active)

    def test_examiner_can_toggle_linked_student(self):
        client = self._client(self.examiner)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.student.id, 'skill': 'writing', 'pin': '1234',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['checked'])
        self.assertFalse(resp.data['is_late'])

    def test_examiner_without_pin_blocked(self):
        """PIN o'rnatmagan examiner baho qo'ya olmaydi."""
        user = create_test_user(
            'league_nopin@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        user.is_examiner = True
        user.save(update_fields=['is_examiner'])
        ExaminerLink.objects.create(examiner=user, student=self.other)

        client = self._client(user)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.other.id, 'skill': 'writing', 'pin': '1234',
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn('PIN', resp.data['detail'])

    def test_examiner_wrong_pin_blocked(self):
        client = self._client(self.examiner)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.student.id, 'skill': 'writing', 'pin': '9999',
        })
        self.assertEqual(resp.status_code, 403)

    def test_pin_attempts_locked_after_ten_failures(self):
        """10 marta xato PIN → vaqtincha blok."""
        client = self._client(self.examiner)
        url = reverse('competition_toggle')
        body = {'student': self.student.id, 'skill': 'writing', 'pin': '9999'}
        for _ in range(10):
            resp = client.post(url, body)
            self.assertEqual(resp.status_code, 403)

        resp = client.post(url, {**body, 'pin': '1234'})
        self.assertEqual(resp.status_code, 429)

    def test_examiner_cannot_toggle_other_student(self):
        client = self._client(self.examiner)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.other.id, 'skill': 'writing',
        })
        self.assertEqual(resp.status_code, 403)

    def test_teacher_can_toggle_any_student(self):
        client = self._client(self.teacher)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.other.id, 'skill': 'speaking',
        })
        self.assertEqual(resp.status_code, 200)

    def test_toggle_undo(self):
        client = self._client(self.examiner)
        client.post(reverse('competition_toggle'), {
            'student': self.student.id, 'skill': 'reading', 'pin': '1234',
        })
        self.assertTrue(TaskCheck.objects.filter(student=self.student).exists())
        resp = client.post(reverse('competition_toggle'), {
            'student': self.student.id, 'skill': 'reading', 'pin': '1234',
        })
        self.assertFalse(resp.data['checked'])
        self.assertFalse(TaskCheck.objects.filter(student=self.student).exists())

    def test_leaderboard_score_counts_only_on_time(self):
        # 2 ta oddiy + 1 ta late
        TaskCheck.objects.create(
            student=self.student, week=self.week, skill='writing', is_late=False
        )
        TaskCheck.objects.create(
            student=self.student, week=self.week, skill='reading', is_late=False
        )
        TaskCheck.objects.create(
            student=self.student, week=self.week, skill='speaking', is_late=True
        )
        client = self._client(self.student)
        resp = client.get(reverse('competition_leaderboard'))
        self.assertEqual(resp.status_code, 200)
        row = next(r for r in resp.data['rows'] if r['student_id'] == self.student.id)
        self.assertEqual(row['score'], 40)          # 2 × 20
        self.assertEqual(row['late_count'], 1)
        self.assertEqual(row['checks']['speaking'], 'late')
        self.assertEqual(row['checks']['writing'], 'done')
        self.assertIsNone(row['checks']['vocabulary'])

    def test_closed_week_marks_late(self):
        client = self._client(self.examiner)
        resp = client.post(reverse('competition_toggle'), {
            'student': self.student.id, 'skill': 'vocabulary',
            'week': self.old_week.id, 'pin': '1234',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['is_late'])

    def test_my_progress_totals(self):
        TaskCheck.objects.create(
            student=self.student, week=self.week, skill='writing', is_late=False
        )
        TaskCheck.objects.create(
            student=self.student, week=self.old_week, skill='writing', is_late=False
        )
        client = self._client(self.student)
        resp = client.get(reverse('competition_my'))
        self.assertEqual(resp.data['total'], 40)

    def test_leaderboard_requires_auth(self):
        resp = APIClient().get(reverse('competition_leaderboard'))
        self.assertEqual(resp.status_code, 401)

    def test_panel_control_toggles_check(self):
        """Ustoz paneldan ham ptichka qo'ya oladi."""
        self.client.force_login(self.teacher)
        resp = self.client.post(reverse('panel:competition_control'), {
            'student_id': self.student.id,
            'skill': 'writing',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            TaskCheck.objects.filter(
                student=self.student, skill='writing', week=self.week
            ).exists()
        )

        # Ikkinchi bosish — qaytaradi
        self.client.post(reverse('panel:competition_control'), {
            'student_id': self.student.id,
            'skill': 'writing',
        })
        self.assertFalse(
            TaskCheck.objects.filter(student=self.student, skill='writing').exists()
        )

    def test_panel_control_requires_teacher(self):
        self.client.force_login(self.student)
        resp = self.client.post(reverse('panel:competition_control'), {
            'student_id': self.student.id,
            'skill': 'writing',
        })
        # student -> login sahifasiga redirect
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(TaskCheck.objects.filter(student=self.student).exists())

    def test_admin_league_candidates_only_groupmates(self):
        other_group = UserGroup.objects.create(name='Boshqa guruh', slug='boshqa-guruh')
        outsider = create_test_user(
            'outsider@test.com', role=User.ROLE_STUDENT, group=other_group
        )
        client = self._client(self.teacher)
        resp = client.get(reverse('admin_league'))
        self.assertEqual(resp.status_code, 200)
        examiner = next(
            e for e in resp.data['examiners'] if e['id'] == self.examiner.id
        )
        ids = {c['id'] for c in examiner['candidates']}
        self.assertIn(self.other.id, ids)
        self.assertIn(self.student.id, ids)
        self.assertNotIn(outsider.id, ids)
        self.assertNotIn(self.examiner.id, ids)

    def test_admin_league_toggle_link_same_group(self):
        client = self._client(self.teacher)
        url = reverse('admin_league')

        resp = client.post(url, {
            'action': 'link_toggle',
            'examiner': self.examiner.id,
            'student': self.other.id,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['linked'])
        self.assertTrue(ExaminerLink.objects.filter(
            examiner=self.examiner, student=self.other
        ).exists())

        resp = client.post(url, {
            'action': 'link_toggle',
            'examiner': self.examiner.id,
            'student': self.other.id,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.data['linked'])
        self.assertFalse(ExaminerLink.objects.filter(
            examiner=self.examiner, student=self.other
        ).exists())

    def test_admin_league_cannot_link_other_group(self):
        other_group = UserGroup.objects.create(name='Boshqa 2', slug='boshqa-2')
        outsider = create_test_user(
            'outsider2@test.com', role=User.ROLE_STUDENT, group=other_group
        )
        client = self._client(self.teacher)
        resp = client.post(reverse('admin_league'), {
            'action': 'link_toggle',
            'examiner': self.examiner.id,
            'student': outsider.id,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ExaminerLink.objects.filter(
            examiner=self.examiner, student=outsider
        ).exists())

    def test_admin_league_examiner_without_group_cannot_link(self):
        loner = create_test_user('loner@test.com', role=User.ROLE_STUDENT)
        loner.is_examiner = True
        loner.save(update_fields=['is_examiner'])
        client = self._client(self.teacher)
        resp = client.post(reverse('admin_league'), {
            'action': 'link_toggle',
            'examiner': loner.id,
            'student': self.student.id,
        })
        self.assertEqual(resp.status_code, 400)

    def test_examiner_cannot_toggle_linked_student_from_other_group(self):
        other_group = UserGroup.objects.create(name='Boshqa 3', slug='boshqa-3')
        outsider = create_test_user(
            'outsider3@test.com', role=User.ROLE_STUDENT, group=other_group
        )
        ExaminerLink.objects.create(examiner=self.examiner, student=outsider)
        client = self._client(self.examiner)
        resp = client.post(reverse('competition_toggle'), {
            'student': outsider.id, 'skill': 'writing',
        })
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(TaskCheck.objects.filter(
            student=outsider, skill='writing'
        ).exists())

    def test_admin_league_toggle_moves_student_to_new_examiner(self):
        examiner2 = create_test_user(
            'examiner2@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        examiner2.is_examiner = True
        examiner2.save(update_fields=['is_examiner'])
        client = self._client(self.teacher)

        resp = client.post(reverse('admin_league'), {
            'action': 'link_toggle',
            'examiner': examiner2.id,
            'student': self.student.id,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['linked'])
        self.assertTrue(resp.data.get('moved'))
        self.assertEqual(resp.data['moved_from'], self.examiner.full_name)
        self.assertFalse(ExaminerLink.objects.filter(
            examiner=self.examiner, student=self.student
        ).exists())
        self.assertTrue(ExaminerLink.objects.filter(
            examiner=examiner2, student=self.student
        ).exists())
        self.assertEqual(
            ExaminerLink.objects.filter(student=self.student).count(), 1
        )

    def test_admin_league_link_add_rejects_owned_student(self):
        examiner2 = create_test_user(
            'examiner3@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        examiner2.is_examiner = True
        examiner2.save(update_fields=['is_examiner'])
        client = self._client(self.teacher)

        resp = client.post(reverse('admin_league'), {
            'action': 'link_add',
            'examiner': examiner2.id,
            'student': self.student.id,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ExaminerLink.objects.filter(
            examiner=examiner2, student=self.student
        ).exists())
        self.assertEqual(
            ExaminerLink.objects.filter(student=self.student).count(), 1
        )

    def test_one_student_cannot_have_two_examiners(self):
        from django.db import IntegrityError

        examiner2 = create_test_user(
            'examiner4@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        with self.assertRaises(IntegrityError):
            ExaminerLink.objects.create(examiner=examiner2, student=self.student)


class PurgeNonGmailUsersTests(APITestCase):
    """Test foydalanuvchilarni tozalash buyrug'i."""

    def _run(self, *args):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command('purge_non_gmail_users', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_does_not_delete(self):
        user = create_test_user('test@local.test', role=User.ROLE_STUDENT)
        output = self._run()
        self.assertIn('DRY RUN', output)
        self.assertTrue(User.objects.filter(pk=user.pk).exists())

    def test_apply_deletes_only_test_students(self):
        gmail_user = create_test_user('real@gmail.com', role=User.ROLE_STUDENT)
        local_user = create_test_user('test@local.test', role=User.ROLE_STUDENT)
        teacher = create_test_user('teacher@admin.local', role=User.ROLE_TEACHER)
        staff = create_test_user('staff@test.com', role=User.ROLE_STUDENT)
        staff.is_staff = True
        staff.save(update_fields=['is_staff'])

        output = self._run('--apply')
        self.assertIn("O'chirildi", output)
        self.assertFalse(User.objects.filter(pk=local_user.pk).exists())
        self.assertTrue(User.objects.filter(pk=gmail_user.pk).exists())
        self.assertTrue(User.objects.filter(pk=teacher.pk).exists())
        self.assertTrue(User.objects.filter(pk=staff.pk).exists())

    def test_apply_cascades_related_results(self):
        student = create_test_user('cascade@local.test', role=User.ROLE_STUDENT)
        TestResult.objects.create(
            student=student, skill='listening', series_id=1, test_num=1,
            part_num=1, band=6.0,
        )
        self._run('--apply')
        self.assertFalse(User.objects.filter(pk=student.pk).exists())
        self.assertFalse(TestResult.objects.filter(student_id=student.pk).exists())

    def test_all_flag_deletes_teachers_too(self):
        teacher = create_test_user('legacy@admin.local', role=User.ROLE_TEACHER)
        self._run('--apply', '--all')
        self.assertFalse(User.objects.filter(pk=teacher.pk).exists())


class TeacherGmailAccountsTests(APITestCase):
    """0032 migratsiyasi yaratgan admin Gmail hisoblari."""

    def setUp(self):
        cache.clear()

    def test_bootstrap_admin_accounts_can_login(self):
        for email in ('ieltsberuniy@gmail.com', 'rabbit.noir2009@gmail.com'):
            user = User.objects.get(email=email)
            self.assertEqual(user.role, User.ROLE_TEACHER)
            resp = self.client.post(reverse('login'), {
                'email': email,
                'password': 'Beruniy2026!Admin',
            })
            self.assertEqual(resp.status_code, 200, msg=email)
            self.assertEqual(resp.data['user']['role'], User.ROLE_TEACHER)


class AdminTelegramControlTests(APITestCase):
    """Telegram webhook holati va uni qayta o'rnatish."""

    def setUp(self):
        self.teacher = create_test_user('tg_teacher@test.com', role=User.ROLE_TEACHER)
        self.token, _ = Token.objects.get_or_create(user=self.teacher)
        self.client = authed_client(self.token)

    @override_settings(
        TELEGRAM_BOT_TOKEN='123:abc',
        TELEGRAM_WEBHOOK_SECRET='s3cret',
        TELEGRAM_WEBAPP_URL='https://ieltsberuniy.netlify.app',
    )
    @patch('requests.get')
    def test_status_reports_matching_webhook(self, mock_get):
        mock_get.return_value.content = b'{}'
        mock_get.return_value.json.return_value = {
            'ok': True,
            'result': {
                'url': 'https://ieltsberuniy.onrender.com/api/telegram/webhook/s3cret/',
                'pending_update_count': 2,
            },
        }
        resp = self.client.get(reverse('admin_telegram_control'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['webhook_set'])
        self.assertTrue(resp.data['webhook_matches_secret'])
        self.assertEqual(resp.data['pending_update_count'], 2)

    @override_settings(
        TELEGRAM_BOT_TOKEN='123:abc',
        TELEGRAM_WEBHOOK_SECRET='s3cret',
    )
    @patch('requests.post')
    def test_set_webhook_uses_current_host_and_secret(self, mock_post):
        mock_post.return_value.content = b'{}'
        mock_post.return_value.json.return_value = {'ok': True}
        resp = self.client.post(reverse('admin_telegram_control'), {
            'action': 'set_webhook',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['ok'])
        sent = mock_post.call_args.kwargs['json']
        self.assertEqual(
            sent['url'],
            'http://testserver/api/telegram/webhook/s3cret/',
        )
        self.assertEqual(
            sent['allowed_updates'],
            ['message', 'my_chat_member', 'chat_member', 'chat_join_request'],
        )

    @override_settings(TELEGRAM_BOT_TOKEN='', TELEGRAM_WEBHOOK_SECRET='')
    def test_requires_bot_token(self):
        resp = self.client.get(reverse('admin_telegram_control'))
        self.assertEqual(resp.status_code, 400)

    def test_student_cannot_access(self):
        student = create_test_user('tg_student@test.com', role=User.ROLE_STUDENT)
        student_token = Token.objects.create(user=student)
        resp = authed_client(student_token).get(reverse('admin_telegram_control'))
        self.assertEqual(resp.status_code, 403)


@override_settings(TELEGRAM_WEBHOOK_SECRET='secret123', TELEGRAM_BOT_USERNAME='testbot')
class TelegramContactFlowTests(APITestCase):
    """Saytda telefon/username kiritish va bot orqali ulash."""

    def _webhook(self, payload):
        return self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            payload,
            content_type='application/json',
        )

    def _client_for(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        return authed_client(token)

    def test_site_saves_normalized_phone(self):
        user = create_test_user('tg_phone@test.com')
        client = self._client_for(user)
        resp = client.post(reverse('telegram_contact'), {
            'phone': '+998 90 123-45-67',
        })
        self.assertEqual(resp.status_code, 200)
        user.refresh_from_db()
        self.assertEqual(user.telegram_phone, '998901234567')
        self.assertFalse(resp.data['linked'])

    def test_site_rejects_duplicate_phone(self):
        first = create_test_user('tg_first@test.com')
        second = create_test_user('tg_second@test.com')
        first.telegram_phone = '998901112233'
        first.save(update_fields=['telegram_phone'])
        resp = self._client_for(second).post(reverse('telegram_contact'), {
            'phone': '901112233',
        })
        self.assertEqual(resp.status_code, 400)

    @patch('api.telegram.send_message')
    def test_start_without_username_asks_contact(self, mock_send):
        self._webhook({
            'message': {
                'chat': {'id': 555},
                'from': {'id': 555, 'username': 'unknown_user'},
                'text': '/start',
            },
        })
        args, kwargs = mock_send.call_args
        self.assertIn('request_contact', str(kwargs.get('reply_markup')))

    @patch('api.telegram.send_message')
    def test_start_matches_saved_username(self, mock_send):
        user = create_test_user('tg_named@test.com')
        user.telegram_username = 'my_tg_name'
        user.save(update_fields=['telegram_username'])
        self._webhook({
            'message': {
                'chat': {'id': 777},
                'from': {'id': 777, 'username': 'my_tg_name'},
                'text': '/start',
            },
        })
        user.refresh_from_db()
        self.assertEqual(user.telegram_id, 777)

    @patch('api.telegram.send_message')
    def test_contact_links_user_by_phone(self, mock_send):
        user = create_test_user('tg_contact@test.com')
        user.telegram_phone = '998901234567'
        user.save(update_fields=['telegram_phone'])
        self._webhook({
            'message': {
                'chat': {'id': 888},
                'from': {'id': 888, 'username': 'contact_user'},
                'contact': {
                    'phone_number': '+998901234567',
                    'user_id': 888,
                },
            },
        })
        user.refresh_from_db()
        self.assertEqual(user.telegram_id, 888)
        self.assertEqual(user.telegram_username, 'contact_user')

    @patch('api.telegram.send_message')
    def test_contact_must_belong_to_sender(self, mock_send):
        user = create_test_user('tg_foreign@test.com')
        user.telegram_phone = '998907778899'
        user.save(update_fields=['telegram_phone'])
        self._webhook({
            'message': {
                'chat': {'id': 999},
                'from': {'id': 999, 'username': 'other_user'},
                'contact': {
                    'phone_number': '+998907778899',
                    'user_id': 12345,
                },
            },
        })
        user.refresh_from_db()
        self.assertIsNone(user.telegram_id)


class AIGatewayTests(APITestCase):
    """AI gateway: DB model tanlash, OpenAI-compatible chaqiruv va usage log."""

    def test_openai_compatible_call_logs_usage(self):
        from unittest.mock import patch

        from .ai_gateway import call_ai
        from .models import AIModel, AIProvider, AIUsage

        provider = AIProvider.objects.create(
            name='Groq test', slug='groq-test', kind=AIProvider.KIND_OPENAI,
            base_url='https://api.groq.com/openai/v1',
            api_key_env='GROQ_KEY_1',
        )
        AIModel.objects.create(
            provider=provider, name='Llama', model_id='llama-test',
            features=['tools'], priority=1,
        )
        user = create_test_user('ai_user@test.com')

        with patch.dict('os.environ', {'GROQ_KEY_1': 'test-key'}), \
                patch('api.ai_gateway.requests.post') as mock_post:
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {
                'model': 'llama-test',
                'choices': [{'message': {'content': 'salom'}}],
                'usage': {'prompt_tokens': 12, 'completion_tokens': 8},
            }
            result = call_ai('hi', 'tools', user=user)

        self.assertTrue(result['success'])
        self.assertEqual(result['text'], 'salom')
        self.assertEqual(result['provider'], 'Groq test')
        usage = AIUsage.objects.get()
        self.assertTrue(usage.success)
        self.assertEqual(usage.tokens_in, 12)
        self.assertEqual(usage.tokens_out, 8)
        self.assertEqual(usage.feature, 'tools')

    def test_falls_back_to_env_gemini(self):
        from unittest.mock import patch

        from .ai_gateway import call_ai
        from .models import AIUsage

        with patch('api.ai_gateway.call_gemini') as mock_gemini:
            mock_gemini.return_value = {
                'success': True, 'text': 'zaxira', 'model': 'gemini-test',
            }
            result = call_ai('hi', 'writing')

        self.assertTrue(result['success'])
        self.assertEqual(result['provider'], 'Gemini (env)')
        usage = AIUsage.objects.get()
        self.assertEqual(usage.provider, 'Gemini (env)')
        self.assertEqual(usage.model, 'gemini-test')


class AdminAITests(APITestCase):
    """AI admin API: provayder/model CRUD va sarf statistikasi."""

    def setUp(self):
        self.teacher = create_test_user('ai_teacher@test.com', role=User.ROLE_TEACHER)
        token, _ = Token.objects.get_or_create(user=self.teacher)
        self.client = authed_client(token)

    def test_seed_and_create_model(self):
        from .models import AIModel, AIProvider

        resp = self.client.post(reverse('admin_ai_providers'), {'action': 'seed'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(AIProvider.objects.count(), 5)

        groq = AIProvider.objects.get(slug='groq')
        resp = self.client.post(reverse('admin_ai_models'), {
            'provider': groq.id,
            'name': 'Llama',
            'model_id': 'llama-test',
            'features': ['tools'],
            'priority': 5,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(AIModel.objects.filter(model_id='llama-test').exists())

    def test_usage_endpoint_aggregates(self):
        from .models import AIUsage

        AIUsage.objects.create(feature='tools', provider='Groq', model='x',
                               success=True, tokens_in=10, tokens_out=5)
        AIUsage.objects.create(feature='writing', provider='Groq', model='x',
                               success=False, tokens_in=1, tokens_out=0)
        resp = self.client.get(reverse('admin_ai_usage'), {'days': 7})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['totals']['calls'], 2)
        self.assertEqual(resp.data['totals']['success'], 1)
        self.assertEqual(resp.data['totals']['tokens_in'], 11)

    def test_student_cannot_manage_ai(self):
        student = create_test_user('ai_student@test.com', role=User.ROLE_STUDENT)
        token, _ = Token.objects.get_or_create(user=student)
        resp = authed_client(token).get(reverse('admin_ai_providers'))
        self.assertEqual(resp.status_code, 403)


class TelegramLoginTests(APITestCase):
    """Telegram initData va device-code login xavfsizligi."""

    def setUp(self):
        cache.clear()

    def _init_data(self, tg_user, auth_date=None, bot_token='123:abc'):
        import hashlib
        import hmac
        import json as _json
        import time as _time
        from urllib.parse import urlencode

        pairs = {
            'auth_date': str(auth_date or int(_time.time())),
            'query_id': 'AAHdF6IQAAAAAN0Xoha',
            'user': _json.dumps(tg_user),
        }
        check = "\n".join(f'{k}={v}' for k, v in sorted(pairs.items()))
        secret = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
        digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return urlencode({**pairs, 'hash': digest})

    @override_settings(TELEGRAM_BOT_TOKEN='123:abc')
    def test_init_data_creates_user_and_logs_in(self):
        init_data = self._init_data({
            'id': 424242,
            'first_name': 'Telegram',
            'last_name': 'User',
            'username': 'tg_user',
        })
        resp = self.client.post(reverse('telegram_webapp_login'), {
            'init_data': init_data,
        })
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertIn('token', resp.data)
        user = User.objects.get(telegram_id=424242)
        self.assertEqual(user.role, User.ROLE_STUDENT)

    @override_settings(TELEGRAM_BOT_TOKEN='123:abc')
    def test_replay_and_bad_hash_rejected(self):
        init_data = self._init_data({'id': 555, 'first_name': 'A'})
        first = self.client.post(reverse('telegram_webapp_login'), {'init_data': init_data})
        self.assertEqual(first.status_code, 200)
        replay = self.client.post(reverse('telegram_webapp_login'), {'init_data': init_data})
        self.assertEqual(replay.status_code, 401)

        bad = init_data.replace('hash=', 'hash=0')
        resp = self.client.post(reverse('telegram_webapp_login'), {'init_data': bad})
        self.assertEqual(resp.status_code, 401)

    @override_settings(TELEGRAM_BOT_TOKEN='123:abc')
    def test_init_data_links_existing_username(self):
        existing = create_test_user('tg_username_link@test.com')
        existing.telegram_username = 'tg_link_me'
        existing.save(update_fields=['telegram_username'])

        init_data = self._init_data({
            'id': 909090,
            'first_name': 'Linked',
            'username': 'tg_link_me',
        })
        resp = self.client.post(reverse('telegram_webapp_login'), {'init_data': init_data})
        self.assertEqual(resp.status_code, 200, resp.data)
        existing.refresh_from_db()
        self.assertEqual(existing.telegram_id, 909090)
        self.assertEqual(User.objects.filter(telegram_id=909090).count(), 1)

    @override_settings(TELEGRAM_BOT_TOKEN='123:abc')
    def test_expired_init_data_rejected(self):
        import time as _time

        init_data = self._init_data(
            {'id': 556, 'first_name': 'A'},
            auth_date=int(_time.time()) - 7200,
        )
        resp = self.client.post(reverse('telegram_webapp_login'), {'init_data': init_data})
        self.assertEqual(resp.status_code, 401)

    @override_settings(
        TELEGRAM_WEBHOOK_SECRET='secret123',
        TELEGRAM_BOT_TOKEN='123:abc',
    )
    @patch('api.telegram.send_message')
    def test_device_flow_approved_by_linked_chat(self, _mock_send):
        user = create_test_user('device@test.com')
        user.telegram_id = 777001
        user.save(update_fields=['telegram_id'])

        started = self.client.post(reverse('telegram_device_start'))
        self.assertEqual(started.status_code, 200)
        code = started.data['code']
        self.assertIn('start=login_', started.data['bot_url'])

        self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            {'message': {
                'chat': {'id': 777001},
                'from': {'id': 777001, 'username': 'linked'},
                'text': f'/start login_{code}',
            }},
            content_type='application/json',
        )

        polled = self.client.get(reverse('telegram_device_poll', args=[code]))
        self.assertEqual(polled.status_code, 200, polled.data)
        self.assertIn('token', polled.data)

        again = self.client.get(reverse('telegram_device_poll', args=[code]))
        self.assertEqual(again.status_code, 410)

    @override_settings(
        TELEGRAM_WEBHOOK_SECRET='secret123',
        TELEGRAM_BOT_TOKEN='123:abc',
    )
    @patch('api.telegram.send_message')
    def test_device_flow_creates_new_user_from_contact(self, _mock_send):
        code = self.client.post(reverse('telegram_device_start')).data['code']
        chat_id = 777003
        tg_from = {'id': chat_id, 'username': 'new_app_user', 'first_name': 'New'}

        self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            {'message': {
                'chat': {'id': chat_id},
                'from': tg_from,
                'text': f'/start login_{code}',
            }},
            content_type='application/json',
        )
        self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            {'message': {
                'chat': {'id': chat_id},
                'from': tg_from,
                'contact': {'phone_number': '+998909998877', 'user_id': chat_id},
            }},
            content_type='application/json',
        )

        polled = self.client.get(reverse('telegram_device_poll', args=[code]))
        self.assertEqual(polled.status_code, 200, polled.data)
        user = User.objects.get(telegram_id=chat_id)
        self.assertEqual(user.telegram_phone, '998909998877')
        self.assertEqual(user.role, User.ROLE_STUDENT)

    @override_settings(
        TELEGRAM_WEBHOOK_SECRET='secret123',
        TELEGRAM_BOT_TOKEN='123:abc',
    )
    @patch('api.telegram.send_message')
    def test_device_flow_links_by_contact_then_approves(self, _mock_send):
        user = create_test_user('device_phone@test.com')
        user.telegram_phone = '998901112233'
        user.save(update_fields=['telegram_phone'])

        code = self.client.post(reverse('telegram_device_start')).data['code']

        # 1) /start login_CODE — chat hali bog'lanmagan, contact so'raladi
        self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            {'message': {
                'chat': {'id': 777002},
                'from': {'id': 777002, 'username': 'newchat'},
                'text': f'/start login_{code}',
            }},
            content_type='application/json',
        )

        # 2) contact keladi — telefon orqali bog'lanadi va login tasdiqlanadi
        self.client.post(
            reverse('telegram_webhook', args=['secret123']),
            {'message': {
                'chat': {'id': 777002},
                'from': {'id': 777002, 'username': 'newchat'},
                'contact': {'phone_number': '+998901112233', 'user_id': 777002},
            }},
            content_type='application/json',
        )

        polled = self.client.get(reverse('telegram_device_poll', args=[code]))
        self.assertEqual(polled.status_code, 200, polled.data)
        user.refresh_from_db()
        self.assertEqual(user.telegram_id, 777002)


# ── WebAuthn test yordamchilari ──────────────────────────────────────────────


def _cbor_head(major, length):
    if length < 24:
        return bytes([(major << 5) | length])
    if length < 256:
        return bytes([(major << 5) | 24, length])
    if length < 65536:
        return bytes([(major << 5) | 25]) + length.to_bytes(2, 'big')
    return bytes([(major << 5) | 26]) + length.to_bytes(4, 'big')


def cbor_encode(value):
    if isinstance(value, bool):
        return bytes([0xF5 if value else 0xF4])
    if value is None:
        return b'\xf6'
    if isinstance(value, int):
        if value >= 0:
            return _cbor_head(0, value)
        return _cbor_head(1, -1 - value)
    if isinstance(value, bytes):
        return _cbor_head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode('utf-8')
        return _cbor_head(3, len(raw)) + raw
    if isinstance(value, list):
        return _cbor_head(4, len(value)) + b''.join(cbor_encode(v) for v in value)
    if isinstance(value, dict):
        return _cbor_head(5, len(value)) + b''.join(
            cbor_encode(key) + cbor_encode(item) for key, item in value.items()
        )
    raise TypeError(f'CBOR: {type(value)}')


def _der_integer(value):
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big')
    if raw[0] & 0x80:
        raw = b'\x00' + raw
    return b'\x02' + bytes([len(raw)]) + raw


def ecdsa_sign(private_key, message):
    digest = int.from_bytes(hashlib.sha256(message).digest(), 'big')
    order = webauthn.P256_N
    while True:
        nonce = secrets.randbelow(order - 1) + 1
        point = webauthn.point_mul(nonce, webauthn.P256_G)
        r = point[0] % order
        if not r:
            continue
        s = (pow(nonce, -1, order) * (digest + r * private_key)) % order
        if s:
            body = _der_integer(r) + _der_integer(s)
            return b'\x30' + bytes([len(body)]) + body


class WebAuthnTests(APITestCase):
    """Examiner biometrik tasdiqlash (WebAuthn) oqimi."""

    def setUp(self):
        cache.clear()
        self.group = UserGroup.objects.create(name='WA-League', slug='wa-league')
        self.examiner = create_test_user(
            'wa_examiner@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.examiner.is_examiner = True
        self.examiner.save(update_fields=['is_examiner'])
        self.student = create_test_user(
            'wa_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        ExaminerLink.objects.create(examiner=self.examiner, student=self.student)

        today = date.today()
        Week.objects.create(
            label='WA hafta',
            start_date=today - timedelta(days=3),
            end_date=today + timedelta(days=3),
            is_active=True,
        )

        token = Token.objects.create(user=self.examiner)
        self.client = authed_client(token)

        self.origin = settings.WEBAUTHN_ORIGINS[0]
        self.rp_id = settings.WEBAUTHN_RP_ID
        self.credential_id = secrets.token_bytes(16)
        self.private_key = secrets.randbelow(webauthn.P256_N - 1) + 1
        self.public_point = webauthn.point_mul(
            self.private_key, webauthn.P256_G
        )

    # ── Yordamchilar ─────────────────────────────────────────────────────────

    def _cose_key(self):
        return {
            1: 2,
            3: -7,
            -1: 1,
            -2: self.public_point[0].to_bytes(32, 'big'),
            -3: self.public_point[1].to_bytes(32, 'big'),
        }

    def _register(self, origin=None, client_type='webauthn.create'):
        options = self.client.post(reverse('webauthn_register_options'))
        self.assertEqual(options.status_code, 200, options.data)
        client_data = json.dumps({
            'type': client_type,
            'challenge': options.data['challenge'],
            'origin': origin or self.origin,
            'crossOrigin': False,
        }).encode('utf-8')
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + bytes([0x45])  # UP + UV + AT
            + (0).to_bytes(4, 'big')
            + b'\x00' * 16
            + len(self.credential_id).to_bytes(2, 'big')
            + self.credential_id
            + cbor_encode(self._cose_key())
        )
        attestation = cbor_encode({
            'fmt': 'none',
            'attStmt': {},
            'authData': auth_data,
        })
        return self.client.post(reverse('webauthn_register'), {
            'credential_id': webauthn.b64url_encode(self.credential_id),
            'client_data_json': webauthn.b64url_encode(client_data),
            'attestation_object': webauthn.b64url_encode(attestation),
            'transports': ['internal'],
        }, format='json')

    def _assertion(self, private_key=None, origin=None, flags=0x05):
        options = self.client.post(reverse('webauthn_auth_options'))
        self.assertEqual(options.status_code, 200, options.data)
        client_data = json.dumps({
            'type': 'webauthn.get',
            'challenge': options.data['challenge'],
            'origin': origin or self.origin,
            'crossOrigin': False,
        }).encode('utf-8')
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + bytes([flags])
            + (1).to_bytes(4, 'big')
        )
        signature = ecdsa_sign(
            private_key or self.private_key,
            auth_data + hashlib.sha256(client_data).digest(),
        )
        return {
            'credential_id': webauthn.b64url_encode(self.credential_id),
            'client_data_json': webauthn.b64url_encode(client_data),
            'authenticator_data': webauthn.b64url_encode(auth_data),
            'signature': webauthn.b64url_encode(signature),
        }

    def _toggle(self, payload, method='biometric'):
        return self.client.post(reverse('competition_toggle'), {
            'student': self.student.id,
            'skill': 'writing',
            'auth_method': method,
            'webauthn': payload,
        }, format='json')

    # ── Testlar ──────────────────────────────────────────────────────────────

    def test_register_and_biometric_toggle(self):
        registered = self._register()
        self.assertEqual(registered.status_code, 200, registered.data)
        self.assertTrue(WebAuthnCredential.objects.filter(user=self.examiner).exists())

        response = self._toggle(self._assertion())
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['checked'])
        self.assertTrue(TaskCheck.objects.filter(student=self.student).exists())

    def test_same_assertion_can_be_reused(self):
        """Bitta biometrik tasdiqlash bilan bir nechta ptichka qo'yiladi."""
        self.assertEqual(self._register().status_code, 200)
        payload = self._assertion()
        self.assertEqual(self._toggle(payload).status_code, 200)
        second = self._toggle(payload)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertFalse(second.data['checked'])

    def test_bad_signature_rejected(self):
        self.assertEqual(self._register().status_code, 200)
        other_key = secrets.randbelow(webauthn.P256_N - 1) + 1
        response = self._toggle(self._assertion(private_key=other_key))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TaskCheck.objects.filter(student=self.student).exists())

    def test_wrong_origin_rejected(self):
        self.assertEqual(self._register().status_code, 200)
        response = self._toggle(self._assertion(origin='https://evil.example'))
        self.assertEqual(response.status_code, 403)

    def test_user_verification_required(self):
        self.assertEqual(self._register().status_code, 200)
        response = self._toggle(self._assertion(flags=0x01))  # faqat UP
        self.assertEqual(response.status_code, 403)

    def test_registration_rejects_wrong_client_type(self):
        response = self._register(client_type='webauthn.get')
        self.assertEqual(response.status_code, 400)

    def test_remove_credential(self):
        self.assertEqual(self._register().status_code, 200)
        payload = self._assertion()

        removed = self.client.post(reverse('webauthn_remove'), {}, format='json')
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(removed.data['has_biometric'])

        options = self.client.post(reverse('webauthn_auth_options'))
        self.assertEqual(options.status_code, 400)
        self.assertEqual(self._toggle(payload).status_code, 403)

    def test_options_require_auth(self):
        anonymous = APIClient()
        self.assertEqual(
            anonymous.post(reverse('webauthn_register_options')).status_code, 401
        )
        self.assertEqual(
            anonymous.post(reverse('webauthn_auth_options')).status_code, 401
        )

    def test_me_reports_has_biometric(self):
        before = self.client.get(reverse('me'))
        self.assertFalse(before.data['has_biometric'])
        self.assertEqual(self._register().status_code, 200)
        after = self.client.get(reverse('me'))
        self.assertTrue(after.data['has_biometric'])


class LessonsApiTests(APITestCase):
    """Onlayn darslar: guruh scoping, layk, izoh va materiallar."""

    def setUp(self):
        cache.clear()
        self.group = UserGroup.objects.create(
            name='Lessons IELTS', slug='lessons-ielts', group_type='ielts'
        )
        self.other_group = UserGroup.objects.create(
            name='Lessons Round', slug='lessons-round', group_type='roundup'
        )
        self.teacher = create_test_user(
            'lessons_teacher@test.com', role=User.ROLE_TEACHER
        )
        self.student = create_test_user(
            'lessons_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.outsider = create_test_user(
            'lessons_outsider@test.com', role=User.ROLE_STUDENT, group=self.other_group
        )
        self.teacher_client = authed_client(Token.objects.create(user=self.teacher))
        self.student_client = authed_client(Token.objects.create(user=self.student))
        self.outsider_client = authed_client(Token.objects.create(user=self.outsider))

        playlist = self.teacher_client.post(reverse('admin_lessons'), {
            'action': 'save',
            'title': 'Dars 1',
            'description': 'Kirish',
            'group': self.group.id,
        }, format='json')
        self.assertEqual(playlist.status_code, 200, playlist.data)
        self.playlist_id = playlist.data['id']

        video = self.teacher_client.post(reverse('admin_lessons'), {
            'action': 'save_video',
            'playlist': self.playlist_id,
            'title': 'Video 1',
            'video_url': 'https://example.com/v.mp4',
            'allow_comments': True,
        }, format='json')
        self.assertEqual(video.status_code, 200, video.data)
        self.video_id = video.data['id']

    def test_playlists_are_open_to_all_groups(self):
        mine = self.student_client.get(reverse('lessons_overview'))
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(len(mine.data['playlists']), 1)

        other = self.outsider_client.get(reverse('lessons_overview'))
        self.assertEqual(len(other.data['playlists']), 1)

        teacher = self.teacher_client.get(reverse('lessons_overview'))
        self.assertEqual(len(teacher.data['playlists']), 1)

    def test_playlist_detail_is_open_to_all_groups(self):
        url = reverse('lesson_playlist_detail', args=[self.playlist_id])
        self.assertEqual(self.student_client.get(url).status_code, 200)
        self.assertEqual(self.outsider_client.get(url).status_code, 200)

    def test_like_toggle(self):
        url = reverse('lesson_video_like', args=[self.video_id])
        first = self.student_client.post(url)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.data['liked'])
        self.assertEqual(first.data['likes'], 1)

        second = self.student_client.post(url)
        self.assertFalse(second.data['liked'])
        self.assertEqual(second.data['likes'], 0)

    def test_comments_flow_and_teacher_hide(self):
        url = reverse('lesson_video_comments', args=[self.video_id])
        created = self.student_client.post(
            url, {'text': "Zo'r dars!"}, format='json'
        )
        self.assertEqual(created.status_code, 201, created.data)
        comment_id = created.data['comment']['id']

        listed = self.student_client.get(url)
        self.assertEqual(listed.data['count'], 1)
        self.assertEqual(listed.data['comments'][0]['text'], "Zo'r dars!")
        # Darslar barcha guruhlarga ochiq
        self.assertEqual(self.outsider_client.get(url).status_code, 200)

        hide = self.teacher_client.post(
            reverse('lesson_comment_hide', args=[comment_id]), {}, format='json'
        )
        self.assertEqual(hide.status_code, 200)
        self.assertEqual(self.student_client.get(url).data['count'], 0)
        self.assertEqual(self.teacher_client.get(url).data['count'], 1)

        delete = self.teacher_client.post(
            reverse('lesson_comment_delete', args=[comment_id])
        )
        self.assertEqual(delete.status_code, 200)
        self.assertFalse(VideoComment.objects.filter(pk=comment_id).exists())

    def test_comments_disabled(self):
        updated = self.teacher_client.post(reverse('admin_lessons'), {
            'action': 'save_video',
            'id': self.video_id,
            'playlist': self.playlist_id,
            'title': 'Video 1',
            'video_url': 'https://example.com/v.mp4',
            'allow_comments': False,
        }, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)

        response = self.student_client.post(
            reverse('lesson_video_comments', args=[self.video_id]),
            {'text': 'Salom'},
            format='json',
        )
        self.assertEqual(response.status_code, 403)

    def test_student_cannot_use_admin_content(self):
        self.assertEqual(
            self.student_client.get(reverse('admin_lessons')).status_code, 403
        )
        self.assertEqual(
            self.student_client.get(reverse('admin_resources')).status_code, 403
        )

    def test_resources_are_group_scoped(self):
        created = self.teacher_client.post(reverse('admin_resources'), {
            'action': 'save',
            'group': self.group.id,
            'kind': 'pdf',
            'title': 'Round Up 1',
            'url': 'https://example.com/book.pdf',
        }, format='json')
        self.assertEqual(created.status_code, 200, created.data)

        mine = self.student_client.get(reverse('lesson_resources'))
        self.assertEqual(len(mine.data['resources']), 1)
        self.assertEqual(mine.data['resources'][0]['kind'], 'pdf')

        other = self.outsider_client.get(reverse('lesson_resources'))
        self.assertEqual(other.data['resources'], [])

    def test_resources_follow_group_type(self):
        """IELTS -> mock, Round Up -> PDF, guruhsiz -> ikkisi ham."""
        self.teacher_client.post(reverse('admin_resources'), {
            'action': 'save',
            'group': self.group.id,
            'kind': 'link',
            'title': 'IELTS material',
            'url': 'https://example.com/m',
        }, format='json')
        self.teacher_client.post(reverse('admin_resources'), {
            'action': 'save',
            'group': self.other_group.id,
            'kind': 'pdf',
            'title': 'Round Up PDF',
            'url': 'https://example.com/p.pdf',
        }, format='json')

        ielts = self.student_client.get(reverse('lesson_resources'))
        titles = {item['title'] for item in ielts.data['resources']}
        self.assertIn('IELTS material', titles)
        self.assertNotIn('Round Up PDF', titles)

        roundup = self.outsider_client.get(reverse('lesson_resources'))
        titles = {item['title'] for item in roundup.data['resources']}
        self.assertIn('Round Up PDF', titles)
        self.assertNotIn('IELTS material', titles)

        groupless = create_test_user(
            'lessons_groupless@test.com', role=User.ROLE_STUDENT
        )
        client = authed_client(Token.objects.create(user=groupless))
        both = client.get(reverse('lesson_resources'))
        titles = {item['title'] for item in both.data['resources']}
        self.assertEqual(titles, {'IELTS material', 'Round Up PDF'})

    def test_mock_resources_never_appear_in_lessons(self):
        """Mocklar Lessons'da ko'rinmaydi — faqat Mock testlar bo'limida."""
        GroupResource.objects.create(
            group=self.group,
            kind='mock',
            title='Legacy mock',
            url='https://example.com/legacy',
            is_published=True,
        )
        response = self.student_client.get(reverse('lesson_resources'))
        titles = {item['title'] for item in response.data['resources']}
        self.assertNotIn('Legacy mock', titles)

        rejected = self.teacher_client.post(reverse('admin_resources'), {
            'action': 'save',
            'group': self.group.id,
            'kind': 'mock',
            'title': 'Yangi mock',
            'url': 'https://example.com/new',
        }, format='json')
        self.assertEqual(rejected.status_code, 400)

    def test_cambridge_book_public_endpoints(self):
        reading_payload = {
            'book': 'IELTS 20',
            'type': 'reading',
            'series_id': 20,
            'tests': {'1': {'parts': {}}},
        }
        CambridgeBook.objects.create(
            series_id=20,
            year=2025,
            title='IELTS 20',
            reading_payload=reading_payload,
            listening_payload={'book': 'IELTS 20', 'type': 'listening'},
        )
        anonymous = APIClient()
        listed = anonymous.get(reverse('cambridge_books'))
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data['count'], 1)
        self.assertEqual(set(listed.data['items'][0]['skills']), {'listening', 'reading'})

        detail = anonymous.get(
            reverse('cambridge_book_detail', args=[20, 'reading'])
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['book'], 'IELTS 20')

    def test_admin_cambridge_book_crud(self):
        response = self.teacher_client.post(reverse('admin_mocks'), {
            'action': 'save_book',
            'series': 21,
            'year': 2026,
            'title': 'IELTS 21',
            'reading': json.dumps({
                'book': 'IELTS 21',
                'type': 'reading',
                'series_id': 21,
                'tests': {'1': {'parts': {}}},
            }),
            'listening': json.dumps({
                'book': 'IELTS 21',
                'type': 'listening',
                'series_id': 21,
                'tests': {'1': {}},
            }),
            'is_published': True,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        book = CambridgeBook.objects.get(series_id=21)
        self.assertTrue(book.reading_payload)
        self.assertTrue(book.listening_payload)

        detail = self.teacher_client.get(
            reverse('admin_cambridge_book_detail', args=[21])
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['year'], 2026)

        listing = self.teacher_client.get(reverse('admin_mocks'))
        series_list = [item['series'] for item in listing.data['cambridge_books']]
        self.assertIn(21, series_list)

        removed = self.teacher_client.post(reverse('admin_mocks'), {
            'action': 'delete_book',
            'series': 21,
        }, format='json')
        self.assertEqual(removed.status_code, 200)
        self.assertFalse(CambridgeBook.objects.filter(series_id=21).exists())

    def test_cambridge_mock_public_endpoints(self):
        mock = CambridgeMock.objects.create(
            skill='reading',
            series_id=18,
            test_num=2,
            title='Cambridge 18',
            payload={'meta': {'title': 'C'}, 'answer_key': {'1': ['a']}},
        )
        anonymous = APIClient()
        listed = anonymous.get(reverse('cambridge_mocks'))
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data['count'], 1)

        detail = anonymous.get(
            reverse('cambridge_mock_detail', args=[18, 'reading'])
        )
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['id'], mock.id)

    def test_roundup_student_cannot_access_mocks(self):
        for name in ('our_mocks_list', 'cambridge_books', 'cambridge_mocks'):
            response = self.outsider_client.get(reverse(name))
            self.assertEqual(response.status_code, 403, name)
        response = self.student_client.get(reverse('our_mocks_list'))
        self.assertEqual(response.status_code, 200)

    def test_admin_mock_list_includes_cambridge(self):
        CambridgeMock.objects.create(
            skill='listening', series_id=17, test_num=1, title='C17', payload={},
        )
        response = self.teacher_client.get(reverse('admin_mocks'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['cambridge_series']), 1)


class DeviceTargetingTests(APITestCase):
    """O'yin/tool qurilma bo'yicha filtrlanishi."""

    def setUp(self):
        Game.objects.create(title='Desktop game', html_code='<html></html>', device_type='desktop')
        Game.objects.create(title='Mobile game', html_code='<html></html>', device_type='mobile')
        Game.objects.create(title='Both game', html_code='<html></html>', device_type='both')
        Tool.objects.create(title='Desktop tool', html_code='<html></html>', device_type='desktop')
        Tool.objects.create(title='Mobile tool', html_code='<html></html>', device_type='mobile')

    def test_games_filter_by_device(self):
        client = APIClient()
        mobile = client.get(reverse('games_list') + '?device=mobile')
        titles = {item['title'] for item in mobile.data['items']}
        self.assertEqual(titles, {'Mobile game', 'Both game'})

        desktop = client.get(reverse('games_list') + '?device=desktop')
        titles = {item['title'] for item in desktop.data['items']}
        self.assertEqual(titles, {'Desktop game', 'Both game'})

        self.assertEqual(client.get(reverse('games_list')).data['count'], 3)

    def test_tools_filter_by_device(self):
        client = APIClient()
        mobile = client.get(reverse('tools_list') + '?device=mobile')
        titles = {item['title'] for item in mobile.data['items']}
        self.assertEqual(titles, {'Mobile tool'})

        desktop = client.get(reverse('tools_list') + '?device=desktop')
        titles = {item['title'] for item in desktop.data['items']}
        self.assertEqual(titles, {'Desktop tool'})

    def test_admin_payload_has_device_type(self):
        teacher = create_test_user('device_teacher@test.com', role=User.ROLE_TEACHER)
        client = authed_client(Token.objects.create(user=teacher))
        response = client.get(reverse('admin_games'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('device_type', response.data['games'][0])


# ── Telegram guruh sinxronizatsiyasi ────────────────────────────────────────

TG_GROUP_SETTINGS = dict(
    TELEGRAM_WEBHOOK_SECRET='secret123',
    TELEGRAM_BOT_TOKEN='123:abc',
    TELEGRAM_BOT_USERNAME='testbot',
    SITE_URL='https://site.test',
)


@override_settings(**TG_GROUP_SETTINGS)
class TelegramGroupWebhookTests(APITestCase):
    """my_chat_member / chat_member / guruh xabarlari va /register."""

    def setUp(self):
        cache.clear()
        self.group = UserGroup.objects.create(name='TG-G13', slug='tg-g13')
        self.user = create_test_user(
            'tg_group_user@test.com', role=User.ROLE_STUDENT, telegram_id=501
        )

    def _post(self, payload, secret='secret123'):
        return self.client.post(
            reverse('telegram_webhook', args=[secret]),
            payload,
            content_type='application/json',
        )

    def _linked_chat(self, chat_id=-1001234567890, title='G13', group=None):
        return TelegramChat.objects.create(
            chat_id=chat_id,
            title=title,
            chat_type='supergroup',
            group=group or self.group,
            auto_sync=True,
            is_active=True,
        )

    def _member_update(self, status='member', user_id=501, chat_id=-1001234567890):
        return {'chat_member': {
            'chat': {'id': chat_id, 'title': 'G13', 'type': 'supergroup'},
            'new_chat_member': {
                'status': status,
                'user': {
                    'id': user_id, 'first_name': 'Ali',
                    'username': 'ali', 'is_bot': False,
                },
            },
        }}

    def _message(self, text='', user_id=501, chat_id=-1001234567890, **extra):
        payload = {'message': {
            'chat': {'id': chat_id, 'title': 'G13', 'type': 'supergroup'},
            'from': {
                'id': user_id, 'first_name': 'Ali',
                'username': 'ali', 'is_bot': False,
            },
            'text': text,
        }}
        payload['message'].update(extra)
        return payload

    def test_my_chat_member_creates_chat(self):
        response = self._post({'my_chat_member': {
            'chat': {'id': -100555, 'title': 'G13', 'type': 'supergroup'},
            'new_chat_member': {'status': 'administrator'},
        }})
        self.assertEqual(response.status_code, 200)
        chat = TelegramChat.objects.get(chat_id=-100555)
        self.assertTrue(chat.is_active)
        self.assertEqual(chat.bot_status, 'administrator')

    def test_my_chat_member_kicked_deactivates(self):
        TelegramChat.objects.create(
            chat_id=-100556, title='Old', chat_type='supergroup'
        )
        self._post({'my_chat_member': {
            'chat': {'id': -100556, 'title': 'Old', 'type': 'supergroup'},
            'new_chat_member': {'status': 'kicked'},
        }})
        chat = TelegramChat.objects.get(chat_id=-100556)
        self.assertFalse(chat.is_active)
        self.assertEqual(chat.bot_status, 'kicked')

    def test_group_message_records_and_links_member(self):
        self._post(self._message('salom'))
        chat = TelegramChat.objects.get(chat_id=-1001234567890)
        member = chat.members.get(telegram_id=501)
        self.assertEqual(member.status, 'member')
        self.assertEqual(member.site_user_id, self.user.id)

    def test_group_start_does_not_link_group_chat_id(self):
        self._post(self._message('/start'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.telegram_id, 501)
        self.assertTrue(
            TelegramChatMember.objects.filter(telegram_id=501).exists()
        )

    @patch('api.telegram.send_message')
    def test_register_assigns_registered_member(self, mock_send):
        self._linked_chat()
        self._post(self._message('/register'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.group_id, self.group.id)
        self.assertTrue(mock_send.called)

    @patch('api.telegram.send_message')
    def test_register_creates_missing_site_user(self, mock_send):
        self._linked_chat()
        self._post(self._message('/register', user_id=777))
        user = User.objects.get(telegram_id=777)
        self.assertEqual(user.email, 'tg777@telegram.local')
        self.assertTrue(user.needs_name)
        self.assertEqual(user.group_id, self.group.id)
        member = TelegramChatMember.objects.get(telegram_id=777)
        self.assertEqual(member.site_user_id, user.id)
        self.assertTrue(mock_send.called)
        self.assertIn('site.test', str(mock_send.call_args.kwargs.get('reply_markup')))

    def test_group_message_creates_user_only_for_linked_chat(self):
        self._post(self._message('salom', user_id=778))
        self.assertFalse(User.objects.filter(telegram_id=778).exists())

    def test_chat_member_join_assigns_user(self):
        self._linked_chat()
        self._post(self._member_update('member'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.group_id, self.group.id)

    def test_chat_member_leave_unassigns_user(self):
        self._linked_chat()
        self.user.group = self.group
        self.user.save(update_fields=['group'])
        TelegramChatMember.objects.create(
            chat=TelegramChat.objects.get(chat_id=-1001234567890),
            telegram_id=501, status='member', is_member=True,
            site_user=self.user,
        )
        self._post(self._member_update('left'))
        self.user.refresh_from_db()
        self.assertIsNone(self.user.group_id)

    def test_leave_moves_to_latest_other_linked_chat(self):
        other_group = UserGroup.objects.create(name='TG-G14', slug='tg-g14')
        first = self._linked_chat()
        second = self._linked_chat(chat_id=-100999, title='G14', group=other_group)
        self.user.group = self.group
        self.user.save(update_fields=['group'])
        TelegramChatMember.objects.create(
            chat=first, telegram_id=501, status='member',
            is_member=True, site_user=self.user,
        )
        TelegramChatMember.objects.create(
            chat=second, telegram_id=501, status='member',
            is_member=True, site_user=self.user,
        )
        self._post(self._member_update('left'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.group_id, other_group.id)

    def test_join_request_is_pending(self):
        self._post({'chat_join_request': {
            'chat': {'id': -100777, 'title': 'G13', 'type': 'supergroup'},
            'from': {'id': 888, 'first_name': 'New', 'username': 'new'},
        }})
        member = TelegramChatMember.objects.get(telegram_id=888)
        self.assertEqual(member.status, 'pending')

    def test_link_user_rejects_group_chat_id(self):
        ok, message = _link_user(self.user, -100123, 'group')
        self.assertFalse(ok)
        self.user.refresh_from_db()
        self.assertEqual(self.user.telegram_id, 501)


@override_settings(**TG_GROUP_SETTINGS)
class TelegramGroupSyncTests(APITestCase):
    """Login/registratsiya paytida guruh biriktirish."""

    def setUp(self):
        cache.clear()
        self.group = UserGroup.objects.create(name='TG Sync', slug='tg-sync')
        self.chat = TelegramChat.objects.create(
            chat_id=-1004242, title='Sync', chat_type='supergroup',
            group=self.group, auto_sync=True, is_active=True,
        )

    def _member(self, telegram_id, site_user=None):
        return TelegramChatMember.objects.create(
            chat=self.chat, telegram_id=telegram_id, status='member',
            is_member=True, site_user=site_user,
        )

    def test_login_assigns_linked_group(self):
        user = create_test_user(
            'tg_sync_user@test.com', role=User.ROLE_STUDENT, telegram_id=601
        )
        self._member(601, site_user=user)
        login_or_create_user({'id': 601, 'first_name': 'Ali'})
        user.refresh_from_db()
        self.assertEqual(user.group_id, self.group.id)

    def test_login_moves_from_other_group(self):
        other = UserGroup.objects.create(name='TG Other', slug='tg-other')
        user = create_test_user(
            'tg_sync_move@test.com', role=User.ROLE_STUDENT, telegram_id=602
        )
        user.group = other
        user.save(update_fields=['group'])
        self._member(602, site_user=user)
        login_or_create_user({'id': 602, 'first_name': 'Ali'})
        user.refresh_from_db()
        self.assertEqual(user.group_id, self.group.id)

    def test_teacher_is_not_moved(self):
        teacher = create_test_user(
            'tg_sync_teacher@test.com', role=User.ROLE_TEACHER, telegram_id=603
        )
        self._member(603, site_user=teacher)
        login_or_create_user({'id': 603, 'first_name': 'Ustoz'})
        teacher.refresh_from_db()
        self.assertIsNone(teacher.group_id)

    def test_auto_sync_off_skips_assignment(self):
        self.chat.auto_sync = False
        self.chat.save(update_fields=['auto_sync'])
        user = create_test_user(
            'tg_sync_off@test.com', role=User.ROLE_STUDENT, telegram_id=604
        )
        self._member(604, site_user=user)
        login_or_create_user({'id': 604, 'first_name': 'Ali'})
        user.refresh_from_db()
        self.assertIsNone(user.group_id)

    def test_sync_creates_and_assigns_missing_member(self):
        from .telegram_groups import sync_chat

        self._member(605)
        stats = sync_chat(self.chat)
        user = User.objects.get(telegram_id=605)
        self.assertEqual(stats['created'], 1)
        self.assertEqual(user.group_id, self.group.id)
        self.assertTrue(user.needs_name)
        self.assertEqual(user.role, User.ROLE_STUDENT)

    def test_sync_links_existing_username_without_duplicate(self):
        from .telegram_groups import sync_chat

        existing = create_test_user(
            'tg_existing@test.com', role=User.ROLE_STUDENT,
            telegram_username='mirzo',
        )
        TelegramChatMember.objects.create(
            chat=self.chat, telegram_id=606, username='mirzo',
            status='member', is_member=True,
        )
        stats = sync_chat(self.chat)
        existing.refresh_from_db()
        self.assertEqual(stats['created'], 0)
        self.assertEqual(existing.telegram_id, 606)
        self.assertEqual(existing.group_id, self.group.id)
        self.assertEqual(
            User.objects.filter(telegram_id=606).count(), 1
        )

    def test_sync_skips_group_administrators(self):
        from .telegram_groups import sync_chat

        TelegramChatMember.objects.create(
            chat=self.chat, telegram_id=607, username='admin',
            status='administrator', is_member=True,
        )
        stats = sync_chat(self.chat)
        self.assertEqual(stats['created'], 0)
        self.assertFalse(User.objects.filter(telegram_id=607).exists())

    def test_auto_sync_off_creates_no_user(self):
        from .telegram_groups import sync_chat

        self.chat.auto_sync = False
        self.chat.save(update_fields=['auto_sync'])
        self._member(608)
        stats = sync_chat(self.chat)
        self.assertEqual(stats['created'], 0)
        self.assertFalse(User.objects.filter(telegram_id=608).exists())


@override_settings(**TG_GROUP_SETTINGS)
class AdminTelegramChatTests(APITestCase):
    """Admin: chat qo'shish/bog'lash/sinxronlash va a'zolar."""

    def setUp(self):
        self.group = UserGroup.objects.create(name='TG Admin', slug='tg-admin')
        self.teacher = create_test_user(
            'tg_admin_teacher@test.com', role=User.ROLE_TEACHER
        )
        self.student = create_test_user(
            'tg_admin_student@test.com', role=User.ROLE_STUDENT
        )
        self.teacher_client = authed_client(
            Token.objects.create(user=self.teacher)
        )
        self.student_client = authed_client(
            Token.objects.create(user=self.student)
        )

    @patch('api.admin_api.tg_api')
    def test_add_chat(self, mock_api):
        mock_api.return_value = {
            'id': -100888, 'title': 'G13 admin',
            'type': 'supergroup', 'username': 'g13admin',
        }
        response = self.teacher_client.post(
            reverse('admin_telegram_chats'),
            {'action': 'add', 'chat': '@g13admin'},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        chat = TelegramChat.objects.get(chat_id=-100888)
        self.assertEqual(chat.title, 'G13 admin')

    @patch('api.admin_api.tg_api')
    def test_add_private_chat_rejected(self, mock_api):
        mock_api.return_value = {'id': 999, 'type': 'private'}
        response = self.teacher_client.post(
            reverse('admin_telegram_chats'),
            {'action': 'add', 'chat': '999'},
            format='json',
        )
        self.assertEqual(response.status_code, 400)

    def test_link_and_sync_moves_user(self):
        chat = TelegramChat.objects.create(
            chat_id=-100889, title='G13', chat_type='supergroup'
        )
        TelegramChatMember.objects.create(
            chat=chat, telegram_id=701, status='member',
            is_member=True, site_user=self.student,
        )
        link = self.teacher_client.post(
            reverse('admin_telegram_chat_detail', args=[chat.pk]),
            {'action': 'link', 'group_id': self.group.id},
            format='json',
        )
        self.assertEqual(link.status_code, 200, link.data)
        sync = self.teacher_client.post(
            reverse('admin_telegram_chat_detail', args=[chat.pk]),
            {'action': 'sync'},
            format='json',
        )
        self.assertEqual(sync.status_code, 200, sync.data)
        self.student.refresh_from_db()
        self.assertEqual(self.student.group_id, self.group.id)

    def test_member_list_reports_missing(self):
        chat = TelegramChat.objects.create(
            chat_id=-100890, title='G13', chat_type='supergroup'
        )
        TelegramChatMember.objects.create(
            chat=chat, telegram_id=702, status='member', is_member=True
        )
        response = self.teacher_client.get(
            reverse('admin_telegram_chat_detail', args=[chat.pk])
            + '?status=active&site=missing'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['members']), 1)
        self.assertEqual(response.data['members'][0]['site_status'], 'missing')

    def test_student_forbidden(self):
        self.assertEqual(
            self.student_client.get(reverse('admin_telegram_chats')).status_code,
            403,
        )

    def test_groups_payload_includes_telegram_chats(self):
        TelegramChat.objects.create(
            chat_id=-100891, title='G13 badge', chat_type='supergroup',
            group=self.group,
        )
        response = self.teacher_client.get(reverse('admin_groups'))
        self.assertEqual(response.status_code, 200)
        target = next(
            item for item in response.data['groups'] if item['id'] == self.group.id
        )
        self.assertEqual(len(target['telegram_chats']), 1)
        self.assertEqual(target['telegram_chats'][0]['title'], 'G13 badge')


class DeviceAccountTests(APITestCase):
    """Bir qurilma — bir hisob; almashtirish va fingerprint."""

    def setUp(self):
        cache.clear()
        self.user_a = create_test_user('device_a@test.com', password='passA123')
        self.user_b = create_test_user('device_b@test.com', password='passB123')
        self.headers = {
            'HTTP_X_DEVICE_ID': 'device-test-1',
            'HTTP_X_DEVICE_FINGERPRINT': 'fp-test-1',
            'HTTP_X_DEVICE_PLATFORM': 'web',
        }

    def _login(self, email, password, headers=None):
        return self.client.post(
            reverse('login'),
            {'email': email, 'password': password},
            format='json',
            **(headers or self.headers),
        )

    def test_login_binds_device(self):
        response = self._login('device_a@test.com', 'passA123')
        self.assertEqual(response.status_code, 200)
        device = Device.objects.get(device_id='device-test-1')
        self.assertEqual(device.user_id, self.user_a.id)

    def test_second_account_blocked(self):
        self._login('device_a@test.com', 'passA123')
        response = self._login('device_b@test.com', 'passB123')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'device_linked')
        self.assertNotIn('token', response.data)
        device = Device.objects.get(device_id='device-test-1')
        self.assertEqual(device.user_id, self.user_a.id)

    def test_release_allows_switch(self):
        self._login('device_a@test.com', 'passA123')
        release = self.client.post(
            reverse('device_release'), {}, format='json', **self.headers
        )
        self.assertEqual(release.status_code, 200)
        response = self._login('device_b@test.com', 'passB123')
        self.assertEqual(response.status_code, 200)
        device = Device.objects.get(device_id='device-test-1')
        self.assertEqual(device.user_id, self.user_b.id)

    def test_register_on_linked_device_blocked(self):
        self._login('device_a@test.com', 'passA123')
        response = self.client.post(
            reverse('register'),
            {
                'email': 'device_new@test.com',
                'password': 'newpass123',
                'first_name': 'New',
            },
            format='json',
            **self.headers,
        )
        self.assertEqual(response.status_code, 409)
        self.assertFalse(User.objects.filter(email='device_new@test.com').exists())

    def test_register_on_new_device_binds(self):
        response = self.client.post(
            reverse('register'),
            {
                'email': 'device_new@test.com',
                'password': 'newpass123',
                'first_name': 'New',
            },
            format='json',
            **self.headers,
        )
        self.assertEqual(response.status_code, 201)
        user = User.objects.get(email='device_new@test.com')
        device = Device.objects.get(device_id='device-test-1')
        self.assertEqual(device.user_id, user.id)

    def test_fingerprint_links_same_account_in_new_context(self):
        self._login('device_a@test.com', 'passA123')
        new_context = {
            'HTTP_X_DEVICE_ID': 'device-test-2',
            'HTTP_X_DEVICE_FINGERPRINT': 'fp-test-1',
            'HTTP_X_DEVICE_PLATFORM': 'telegram',
        }
        response = self._login(
            'device_a@test.com', 'passA123', headers=new_context
        )
        self.assertEqual(response.status_code, 200)
        device = Device.objects.get(device_id='device-test-2')
        self.assertEqual(device.user_id, self.user_a.id)

        other_context = {
            'HTTP_X_DEVICE_ID': 'device-test-3',
            'HTTP_X_DEVICE_FINGERPRINT': 'fp-test-1',
            'HTTP_X_DEVICE_PLATFORM': 'web',
        }
        blocked = self._login(
            'device_b@test.com', 'passB123', headers=other_context
        )
        self.assertEqual(blocked.status_code, 409)

    def test_status_endpoint(self):
        self._login('device_a@test.com', 'passA123')
        response = self.client.get(reverse('device_status'), **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['linked'])
        self.assertIn('***@', response.data['account']['email_masked'])

    @patch('api.telegram.verify_init_data')
    def test_webapp_login_blocked_on_linked_device(self, mock_verify):
        create_test_user(
            'tg_device_user@test.com',
            role=User.ROLE_STUDENT,
            telegram_id=900,
        )
        self._login('device_a@test.com', 'passA123')
        mock_verify.return_value = {'id': 900, 'first_name': 'TG'}
        response = self.client.post(
            reverse('telegram_webapp_login'),
            {'init_data': 'fake'},
            format='json',
            **self.headers,
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'device_linked')


class NameCompletionTests(APITestCase):
    """Telegram hisoblarida ism-familiyani majburiy tasdiqlash."""

    def setUp(self):
        cache.clear()
        self.user = create_test_user(
            'tg_name@test.com', role=User.ROLE_STUDENT, telegram_id=910,
            name_confirmed=False,
        )
        self.client = authed_client(Token.objects.create(user=self.user))

    def test_serializer_reports_needs_name(self):
        response = self.client.get(reverse('me'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['needs_name'])

    def test_complete_name_sets_flag(self):
        response = self.client.post(
            reverse('complete_name'),
            {'first_name': 'Aziz', 'last_name': 'Karimov'},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['needs_name'])
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Aziz')
        self.assertTrue(self.user.name_confirmed)

    def test_complete_name_requires_both_names(self):
        response = self.client.post(
            reverse('complete_name'),
            {'first_name': 'A', 'last_name': ''},
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('first_name', response.data)
        self.assertIn('last_name', response.data)
        self.user.refresh_from_db()
        self.assertFalse(self.user.name_confirmed)

    def test_complete_name_rejects_digits(self):
        response = self.client.post(
            reverse('complete_name'),
            {'first_name': 'Aziz2', 'last_name': 'Karimov'},
            format='json',
        )
        self.assertEqual(response.status_code, 400)

    def test_new_telegram_login_needs_name(self):
        user, _token = login_or_create_user({'id': 911, 'first_name': 'TG'})
        self.assertTrue(user.needs_name)
        self.assertFalse(user.name_confirmed)


class BoostToolTests(APITestCase):
    """Band Booster: tahlil, profil, diagnostika, reja va kontekst."""

    def setUp(self):
        cache.clear()
        self.ielts = UserGroup.objects.create(
            name='Boost IELTS', slug='boost-ielts', group_type='ielts'
        )
        self.roundup = UserGroup.objects.create(
            name='Boost Round', slug='boost-round', group_type='roundup'
        )
        self.student = create_test_user(
            'boost_student@test.com', role=User.ROLE_STUDENT, group=self.ielts
        )
        self.outsider = create_test_user(
            'boost_outsider@test.com', role=User.ROLE_STUDENT
        )
        self.round_student = create_test_user(
            'boost_round@test.com', role=User.ROLE_STUDENT, group=self.roundup
        )
        self.client = authed_client(Token.objects.create(user=self.student))
        self.outsider_client = authed_client(
            Token.objects.create(user=self.outsider)
        )
        self.round_client = authed_client(
            Token.objects.create(user=self.round_student)
        )

    def _reading_result(self, part, band, student=None, test=1):
        return TestResult.objects.create(
            student=student or self.student, skill='reading',
            series_id=20, test_num=test, part_num=part,
            raw_score=part * 8, total_questions=40, band=band,
        )

    def test_snapshot_aggregates_own_results(self):
        self._reading_result(1, 6.0)
        self._reading_result(2, 6.5)
        TestResult.objects.create(
            student=self.student, skill='writing', series_id=20,
            test_num=2, task_part=1, band=6.0,
        )
        TestResult.objects.create(
            student=self.student, skill='writing', series_id=20,
            test_num=2, task_part=2, band=7.0,
        )
        response = self.client.get(reverse('boost_snapshot'))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['skills']['reading']['attempts'], 1)
        self.assertEqual(response.data['skills']['reading']['best_band'], 6.5)
        self.assertEqual(response.data['skills']['writing']['best_band'], 6.5)
        self.assertTrue(response.data['weak'])

    def test_roundup_and_teacher_are_blocked(self):
        self.assertEqual(
            self.round_client.get(reverse('boost_snapshot')).status_code, 403
        )
        self.assertEqual(
            self.round_client.post(
                reverse('boost_plan'), {}, format='json'
            ).status_code, 403
        )

    def test_group_less_student_is_allowed(self):
        response = self.outsider_client.get(reverse('boost_snapshot'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['needs_diagnostic'] is None)

    def test_profile_saves_and_validates(self):
        response = self.client.post(
            reverse('boost_profile'),
            {
                'target_band': 7.5,
                'weekly_hours': 10,
                'focus_skills': ['reading', 'listening'],
                'exam_date': (date.today() + timedelta(days=30)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['profile']['target_band'], 7.5)
        bad = self.client.post(
            reverse('boost_profile'), {'target_band': 9.5}, format='json'
        )
        self.assertEqual(bad.status_code, 400)

    def test_context_has_no_private_fields(self):
        response = self.client.get(reverse('tools_context'))
        self.assertEqual(response.status_code, 200)
        body = json.dumps(response.data)
        self.assertNotIn('email', body)
        self.assertNotIn('answers', body)
        self.assertNotIn('telegram', body)

    def test_diagnostic_start_and_submit(self):
        MockTest.objects.create(
            skill='reading', series_id=30, test_num=1, is_published=True,
            payload={
                'parts': [{
                    'part': 1, 'title': 'Part 1',
                    'passages': ['Short passage'],
                    'questions': [
                        {'number': 1, 'type': 'input', 'prompt': 'Name?'},
                        {'number': 2, 'type': 'single_choice',
                         'prompt': 'Pick A', 'options': ['A', 'B']},
                    ],
                }],
                'answer_key': {'1': ['Aziz'], '2': ['A']},
            },
        )
        start = self.client.get(reverse('boost_diagnostic') + '?skill=reading')
        self.assertEqual(start.status_code, 200, start.data)
        self.assertNotIn('answer_key', json.dumps(start.data))
        self.assertEqual(start.data['total'], 2)
        session = start.data['session']
        submit = self.client.post(
            reverse('boost_diagnostic'),
            {
                **session,
                'answers': {'1': 'Aziz', '2': 'B'},
            },
            format='json',
        )
        self.assertEqual(submit.status_code, 200, submit.data)
        self.assertEqual(submit.data['score'], 1)
        self.assertEqual(submit.data['total'], 2)
        self.assertIn('input', submit.data['by_type'])

    @patch('api.study_analyzer.call_ai')
    def test_plan_generation_and_task_toggle(self, mock_ai):
        self._reading_result(1, 6.0)
        mock_ai.return_value = {
            'success': True,
            'text': json.dumps({
                'summary': 'Reja',
                'weeks': [{
                    'week': 1, 'goal': 'Reading',
                    'tasks': [{
                        'day': 'Dushanba', 'title': 'Reading Part 3',
                        'minutes': 30, 'type': 'practice',
                    }],
                }],
            }),
        }
        response = self.client.post(reverse('boost_plan'), {}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        plan = response.data['plan']
        self.assertEqual(plan['weeks'][0]['tasks'][0]['id'], 'w1-t1')
        task_id = plan['weeks'][0]['tasks'][0]['id']
        toggled = self.client.post(
            reverse('boost_tasks'),
            {'task_id': task_id, 'done': True},
            format='json',
        )
        self.assertEqual(toggled.status_code, 200, toggled.data)
        self.assertEqual(toggled.data['progress'], 100)


class CoachAndToolAITests(APITestCase):
    """Savol tahlili, coach cache va tool AI tier/limitlari."""

    def setUp(self):
        cache.clear()
        self.group = UserGroup.objects.create(
            name='Coach IELTS', slug='coach-ielts', group_type='ielts'
        )
        self.student = create_test_user(
            'coach_student@test.com', role=User.ROLE_STUDENT, group=self.group
        )
        self.client = authed_client(Token.objects.create(user=self.student))

    def _answer_payload(self):
        return {
            'v': 1,
            'source': 'our',
            'duration_seconds': 900,
            'part': 1,
            'questions': [
                {
                    'qid': '1', 'number': 1, 'type': 'single_choice',
                    'prompt': 'Choose A', 'userAns': 'A',
                    'correctAns': 'B', 'isCorrect': False,
                },
                {
                    'qid': '2', 'number': 2, 'type': 'input',
                    'prompt': 'Write a word', 'userAns': 'cat',
                    'correctAns': 'cat', 'isCorrect': True,
                },
                {
                    'qid': '3', 'number': 3, 'type': 'input',
                    'prompt': 'Write another', 'userAns': 'dog',
                    'correctAns': 'bird', 'isCorrect': False,
                },
                {
                    'qid': '4', 'number': 4, 'type': 'input',
                    'prompt': 'One more', 'userAns': 'x',
                    'correctAns': 'y', 'isCorrect': False,
                },
            ],
        }

    def test_answers_saved_and_attempt_review(self):
        response = self.client.post(
            reverse('result-list'),
            {
                'skill': 'reading', 'series_id': 20, 'test_num': 1,
                'part_num': 1, 'raw_score': 1, 'total_questions': 40,
                'band': 3.0, 'answers': self._answer_payload(),
            },
            format='json',
        )
        self.assertEqual(response.status_code, 201, response.data)
        attempt = self.client.get(
            reverse('boost_attempt')
            + '?skill=reading&series=20&test=1'
        )
        self.assertEqual(attempt.status_code, 200, attempt.data)
        self.assertTrue(attempt.data['has_details'])
        self.assertEqual(attempt.data['summary']['wrong'], 3)
        self.assertEqual(attempt.data['wrong'][0]['correctAns'], 'B')

    @patch('api.study_coach.call_ai')
    def test_coach_report_cached(self, mock_ai):
        TestResult.objects.create(
            student=self.student, skill='reading', series_id=20,
            test_num=2, part_num=1, raw_score=1, total_questions=40,
            band=3.0, answers=self._answer_payload(),
        )
        mock_ai.return_value = {
            'success': True,
            'text': json.dumps({
                'headline': 'Tahlil',
                'verdict': 'Part 1 ga e’tibor bering.',
                'mistakes': [],
                'patterns': [],
                'next_actions': [],
            }),
        }
        first = self.client.post(
            reverse('boost_attempt_coach'),
            {'skill': 'reading', 'series': 20, 'test': 2},
            format='json',
        )
        self.assertEqual(first.status_code, 200, first.data)
        self.assertFalse(first.data['cached'])
        second = self.client.post(
            reverse('boost_attempt_coach'),
            {'skill': 'reading', 'series': 20, 'test': 2},
            format='json',
        )
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue(second.data['cached'])

    def test_tool_ai_quota_and_tier(self):
        tool = Tool.objects.create(
            title='AI Tool', html_code='<html>tool</html>',
            config={'ai_tier': 'smart'}, is_active=True,
        )
        for _ in range(3):
            AIUsage.objects.create(
                user=self.student, feature='tools', tier='smart',
                tool=f'tool:{tool.id}', success=True,
            )
        response = self.client.post(
            reverse('tools_ai'),
            {'tool_id': tool.id, 'tier': 'smart', 'prompt': 'Salom'},
            format='json',
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data['code'], 'quota_exceeded')

    def test_tool_ai_rejects_unknown_tool(self):
        response = self.client.post(
            reverse('tools_ai'),
            {'tool_key': 'nope', 'prompt': 'Salom'},
            format='json',
        )
        self.assertEqual(response.status_code, 404)

    def test_ai_tier_candidates(self):
        from api.ai_gateway import candidates_for
        from api.models import AIModel, AIProvider

        provider = AIProvider.objects.create(
            name='P', slug='p-tier', kind=AIProvider.KIND_OPENAI,
            base_url='https://example.com', enabled=True,
        )
        AIModel.objects.create(
            provider=provider, name='fast', model_id='f', features=['tools'],
            tier='fast', priority=1,
        )
        AIModel.objects.create(
            provider=provider, name='smart', model_id='s', features=['tools'],
            tier='smart', priority=2,
        )
        ordered = candidates_for('tools', tier='fast')
        self.assertEqual(ordered[0].tier, 'fast')
