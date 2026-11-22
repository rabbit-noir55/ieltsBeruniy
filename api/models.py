from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Value
from django.db.models.functions import Coalesce


class UserGroup(models.Model):
    GROUP_TYPE_IELTS = 'ielts'
    GROUP_TYPE_ROUNDUP = 'roundup'
    GROUP_TYPE_CHOICES = [
        (GROUP_TYPE_IELTS, 'IELTS'),
        (GROUP_TYPE_ROUNDUP, 'Round Up'),
    ]

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True)
    group_type = models.CharField(max_length=10, choices=GROUP_TYPE_CHOICES, default=GROUP_TYPE_IELTS)
    logo = models.ImageField(upload_to='group_logos/', blank=True, null=True)
    parameters = models.JSONField(default=dict, blank=True, help_text=(
        'JSON parameters for this group, e.g. '
        '{"ai_limit": 4, "mock_access": true, "show_logo": true}'
    ))
    ielts_date = models.DateTimeField(null=True, blank=True, help_text='IELTS test sanasi (countdown uchun)')
    schedule_type = models.CharField(max_length=10, blank=True, default='', choices=[('', 'Belgilanmagan'), ('odd', 'Toq kunlar'), ('even', 'Juft kunlar')])
    schedule_time = models.TimeField(null=True, blank=True, help_text='Dars vaqti')
    description = models.TextField(blank=True, default='', help_text='Guruh haqida qisqacha ma\'lumot')
    competition_url = models.URLField(max_length=500, blank=True, default='', help_text='Competition Google Sheet base URL (gid sizsiz)')
    # Logotip bazada (data URL) saqlanadi — doimiy disk/tashqi storage talab qilmaydi.
    logo_data = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def logo_url(self):
        """Panel va API uchun yagona logo manbasi."""
        if self.logo_data:
            return self.logo_data
        if self.logo:
            try:
                return self.logo.url
            except ValueError:
                return ''
        return ''

    @property
    def logo_initial(self):
        return (self.name or '?').strip()[:1].upper()


class User(AbstractUser):
    ROLE_STUDENT = 'student'
    ROLE_TEACHER = 'teacher'
    ROLE_CHOICES = [
        (ROLE_STUDENT, 'Student'),
        (ROLE_TEACHER, 'Teacher'),
    ]

    username = models.CharField(max_length=150, unique=True, blank=True, default='')
    email = models.EmailField(unique=True, blank=False, default='')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=ROLE_STUDENT)
    group = models.ForeignKey(
        UserGroup, on_delete=models.SET_NULL, null=True, blank=True, related_name='users'
    )
    is_blocked = models.BooleanField(default=False)
    # Competition: ustoz ruxsat bergan o'quvchi boshqa 5 o'quvchiga ptichka qo'yadi.
    is_examiner = models.BooleanField(default=False)
    password_plain = models.CharField(max_length=255, blank=True, default='')
    # Examiner himoyasi: 4 xonali PIN (hash ko'rinishida saqlanadi).
    pin_hash = models.CharField(max_length=128, blank=True, default='')
    telegram_id = models.BigIntegerField(null=True, blank=True, unique=True, db_index=True)
    telegram_username = models.CharField(max_length=64, blank=True, default='')
    # Telegram'dan kelgan hisoblarda ism-familiya Telegram profilidan olinadi,
    # lekin u ishonchli emas — foydalanuvchi saytda bir marta tasdiqlashi shart.
    name_confirmed = models.BooleanField(default=True)
    # Saytda kiritilgan telefon — bot /start bosganda shu raqam orqali topiladi.
    telegram_phone = models.CharField(
        max_length=20, blank=True, default='', db_index=True
    )
    linked_at = models.DateTimeField(null=True, blank=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    class Meta:
        ordering = ['email']

    def __str__(self):
        return self.email

    def clean(self):
        super().clean()
        if not self.username and self.email:
            base = self.email.split('@')[0].lower().replace('.', '').replace('-', '').replace('_', '')
            username = base
            counter = 1
            while User.objects.filter(username=username).exclude(pk=self.pk).exists():
                username = f'{base}{counter}'
                counter += 1
            self.username = username

    def save(self, *args, **kwargs):
        if not self.username and self.email:
            self.clean()
        super().save(*args, **kwargs)

    @property
    def full_name(self):
        name = f'{self.first_name} {self.last_name}'.strip()
        return name or self.username

    @property
    def needs_name(self):
        """Telegram hisobi uchun to'liq ism-familiya hali tasdiqlanmagan."""
        return not self.name_confirmed

    def set_pin(self, raw_pin):
        from django.contrib.auth.hashers import make_password
        self.pin_hash = make_password(str(raw_pin))

    def check_pin(self, raw_pin):
        from django.contrib.auth.hashers import check_password
        return bool(self.pin_hash) and check_password(str(raw_pin), self.pin_hash)

    @property
    def has_pin(self):
        return bool(self.pin_hash)


class TestResult(models.Model):
    SKILL_CHOICES = [
        ('listening', 'Listening'),
        ('reading', 'Reading'),
        ('writing', 'Writing'),
        ('speaking', 'Speaking'),
    ]

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='results')
    skill = models.CharField(max_length=20, choices=SKILL_CHOICES)
    series_id = models.PositiveIntegerField()
    test_num = models.PositiveIntegerField()
    part_num = models.PositiveIntegerField(null=True, blank=True)
    task_part = models.PositiveIntegerField(null=True, blank=True)
    raw_score = models.PositiveIntegerField(null=True, blank=True)
    total_questions = models.PositiveIntegerField(null=True, blank=True)
    band = models.FloatField(null=True, blank=True)
    answers = models.JSONField(null=True, blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-series_id', 'test_num', 'skill']
        # MUHIM: oddiy `unique_together` bu yerda ISHLAMAYDI, chunki
        # `part_num` va `task_part` NULL bo'lishi mumkin, SQL'da esa
        # NULL != NULL — ya'ni writing/speaking natijalari uchun (part_num
        # yo'q) cheklov hech qachon kuchga kirmasdi va bir vaqtda kelgan
        # ikki so'rov dublikat yaratardi. Coalesce bilan NULL'ni -1 ga
        # aylantirib, cheklovni haqiqiy ishlaydigan qilamiz.
        constraints = [
            models.UniqueConstraint(
                'student',
                'skill',
                'series_id',
                'test_num',
                Coalesce('part_num', Value(-1)),
                Coalesce('task_part', Value(-1)),
                name='uniq_result_per_student_test_part',
            ),
        ]

    def __str__(self):
        return f'{self.student} - {self.skill} s{self.series_id} t{self.test_num} p{self.part_num}'


class TypingResult(models.Model):
    MODE_CHOICES = [
        ('general', 'General words'),
        ('ielts', 'IELTS vocabulary'),
        ('phrasal', 'Phrasal verbs & collocations'),
        ('sentences', 'IELTS sentences'),
        ('mixed', 'Mixed'),
    ]

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='typing_results')
    mode = models.CharField(max_length=20, choices=MODE_CHOICES)
    duration_seconds = models.PositiveIntegerField()
    wpm = models.FloatField()
    accuracy = models.FloatField()  # 0-100
    characters = models.PositiveIntegerField()
    errors = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.student} - {self.mode} {self.wpm} wpm'


class MockTest(models.Model):
    """Our Mock testi — ustoz admin paneldan qo'shadi.

    `payload` — `ourmock/v2` standartidagi to'liq JSON (api/mock_schema.py).
    """

    SKILL_LISTENING = 'listening'
    SKILL_READING = 'reading'
    SKILL_CHOICES = [
        (SKILL_LISTENING, 'Listening'),
        (SKILL_READING, 'Reading'),
    ]

    skill = models.CharField(max_length=20, choices=SKILL_CHOICES)
    series_id = models.PositiveIntegerField(help_text='Mock raqami')
    test_num = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=200, blank=True, default='')
    payload = models.JSONField()
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_mocks',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['series_id', 'skill']
        constraints = [
            models.UniqueConstraint(
                fields=['skill', 'series_id', 'test_num'],
                name='unique_mock_skill_series_test',
            ),
        ]

    def __str__(self):
        return f'Mock {self.series_id} — {self.skill} (t{self.test_num})'

    @property
    def question_count(self):
        try:
            return len(self.payload.get('answer_key') or {})
        except AttributeError:
            return 0


class MockPreview(models.Model):
    """Saqlashdan oldin "Mockni ko'rish" uchun vaqtinchalik nusxa.

    Frontend boshqa domenda va cookie yubormaydi (CORS_ALLOW_CREDENTIALS=False),
    shuning uchun token orqali ochiladi. 1 kundan keyin o'chiriladi.
    """

    token = models.CharField(max_length=64, unique=True, db_index=True)
    skill = models.CharField(max_length=20)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Preview {self.token[:8]} ({self.skill})'


class Game(models.Model):
    """Ustoz qo'shgan o'yin.

    `html_code` — sandbox iframe ichida ishlaydigan bitta faylli HTML o'yin.
    `config` — vaqt, ball chegaralari va h.k. (o'yinning o'zi ham oladi).
    """

    title = models.CharField(max_length=150)
    description = models.CharField(max_length=300, blank=True, default='')
    html_code = models.TextField()
    config = models.JSONField(default=dict, blank=True)
    # Kartochka uchun: emoji ikonka va o'yinda ishlatilgan ranglar
    # Emoji yoki inline SVG (matn sifatida)
    icon = models.TextField(blank=True, default='')
    colors = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)
    device_type = models.CharField(
        max_length=10, default='both',
        choices=[
            ('both', 'Barcha qurilmalar'),
            ('desktop', 'Kompyuter'),
            ('mobile', 'Mobil'),
        ],
        help_text="O'yin qaysi qurilmalarda ko'rinadi",
    )
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_games',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.title


class GameResult(models.Model):
    """O'yin yuborgan ma'lumot — server faqat saqlaydi, tahlil qilmaydi."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='results')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='game_results')
    data = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.game.title} — {self.user_id}'


class Tool(models.Model):
    """Ustoz qo'shgan tool (vosita). O'yin kabi sandbox iframe'da ishlaydi,
    farqi — leaderboard yo'q, lekin bazada o'z xotirasi bor."""

    title = models.CharField(max_length=150)
    description = models.CharField(max_length=300, blank=True, default='')
    html_code = models.TextField()
    config = models.JSONField(default=dict, blank=True)
    icon = models.TextField(blank=True, default='')
    colors = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)
    device_type = models.CharField(
        max_length=10, default='both',
        choices=[
            ('both', 'Barcha qurilmalar'),
            ('desktop', 'Kompyuter'),
            ('mobile', 'Mobil'),
        ],
        help_text="Tool qaysi qurilmalarda ko'rinadi",
    )
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_tools',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.title


class ToolState(models.Model):
    """Tool uchun foydalanuvchi xotirasi (bazada saqlanadi)."""

    tool = models.ForeignKey(Tool, on_delete=models.CASCADE, related_name='states')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tool_states')
    key = models.CharField(max_length=120)
    value = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        constraints = [
            models.UniqueConstraint(fields=['tool', 'user', 'key'], name='unique_tool_user_key'),
        ]

    def __str__(self):
        return f'{self.tool_id}:{self.user_id}:{self.key}'


class StudyProfile(models.Model):
    """Band Booster: o'quv maqsadi, AI reja va diagnostika holati.

    Built-in tool bo'lgani uchun `ToolState` (Tool FK talab qiladi) ishlatilmaydi.
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name='study_profile'
    )
    target_band = models.FloatField(null=True, blank=True)
    exam_date = models.DateField(null=True, blank=True)
    weekly_hours = models.PositiveSmallIntegerField(default=5)
    focus_skills = models.JSONField(default=list, blank=True)
    plan = models.JSONField(default=dict, blank=True)
    plan_generated_at = models.DateTimeField(null=True, blank=True)
    diagnostic = models.JSONField(default=dict, blank=True)
    diagnostic_at = models.DateTimeField(null=True, blank=True)
    task_state = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'StudyProfile: {self.user_id}'


class CoachReport(models.Model):
    """Bitta mock urinishi uchun AI coach tahlili (kesh)."""

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='coach_reports'
    )
    skill = models.CharField(max_length=20)
    series_id = models.PositiveIntegerField()
    test_num = models.PositiveIntegerField()
    report = models.JSONField(default=dict, blank=True)
    source_hash = models.CharField(max_length=64, blank=True, default='')
    model = models.CharField(max_length=160, blank=True, default='')
    tier = models.CharField(max_length=10, blank=True, default='smart')
    generated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'skill', 'series_id', 'test_num'],
                name='unique_coach_report_per_test',
            ),
        ]

    def __str__(self):
        return f'{self.user_id}:{self.skill}:{self.series_id}:{self.test_num}'


class GameRating(models.Model):
    """O'yin uchun yulduzcha (1-5). Bir o'quvchi — bitta baho."""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name='ratings')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='game_ratings')
    rating = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        constraints = [
            models.UniqueConstraint(fields=['game', 'user'], name='unique_game_user_rating'),
        ]

    def __str__(self):
        return f'{self.game_id} — {self.user_id}: {self.rating}'


class Attendance(models.Model):
    """O'quvchining davomati."""

    SOURCE_QR = 'qr'
    SOURCE_MANUAL = 'manual'
    SOURCE_CHOICES = [
        (SOURCE_QR, 'QR'),
        (SOURCE_MANUAL, 'Qo\'lda'),
    ]

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='attendances')
    group = models.ForeignKey(UserGroup, on_delete=models.CASCADE, related_name='attendances')
    date = models.DateField()
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_QR)
    distance_m = models.PositiveIntegerField(null=True, blank=True)
    marked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='manual_attendances',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-created_at']
        constraints = [
            models.UniqueConstraint(fields=['student', 'date'], name='unique_attendance_per_day'),
        ]

    def __str__(self):
        return f'{self.student} — {self.date}'


class DayOff(models.Model):
    """Dars bo'lmagan istisno kunlar."""

    date = models.DateField()
    group = models.ForeignKey(
        UserGroup, on_delete=models.CASCADE, null=True, blank=True,
        related_name='days_off',
    )
    reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-date']
        verbose_name_plural = 'Days off'
        constraints = [
            models.UniqueConstraint(
                fields=['date', 'group'],
                name='unique_day_off_per_group',
            ),
        ]

    def __str__(self):
        if self.group:
            return f'{self.date} — {self.group}'
        return f'{self.date} — butun markaz'


class ScanEvent(models.Model):
    """QR skan urinishlari jurnali."""

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name='scan_events')
    group = models.ForeignKey(
        UserGroup, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='scan_events',
    )
    date = models.DateField()
    code = models.CharField(max_length=50)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    accuracy = models.FloatField(null=True, blank=True)
    distance_m = models.FloatField(null=True, blank=True)
    error_code = models.CharField(max_length=50, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.student} — {self.date} — {self.code}'


# ── Competition (English Learning League) ────────────────────────────────────


class Week(models.Model):
    """League haftasi. Bir vaqtda faqat bittasi faol bo'ladi."""

    label = models.CharField(max_length=100)
    start_date = models.DateField(unique=True)
    end_date = models.DateField()
    is_active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date']

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_active:
            Week.objects.exclude(pk=self.pk).filter(is_active=True).update(is_active=False)


class ExaminerLink(models.Model):
    """Ustoz belgilaydigan bog'lanish: examiner -> o'quvchi."""

    examiner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='assigned_students'
    )
    student = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='examiner_links'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Bir o'quvchi faqat bitta examinerga biriktiriladi.
        constraints = [
            models.UniqueConstraint(
                fields=['student'], name='unique_examiner_per_student'
            ),
        ]
        ordering = ['examiner_id', 'student__first_name']

    def __str__(self):
        return f'{self.examiner} → {self.student}'


class TaskCheck(models.Model):
    """Haftalik task ptichkasi. Ptichka bor = task bajarilgan (20 ball)."""

    SKILL_WRITING = 'writing'
    SKILL_VOCABULARY = 'vocabulary'
    SKILL_READING = 'reading'
    SKILL_SPEAKING = 'speaking'
    SKILL_RANDOM = 'random'
    SKILL_CHOICES = [
        (SKILL_WRITING, 'Writing'),
        (SKILL_VOCABULARY, 'Vocabulary'),
        (SKILL_READING, 'Reading'),
        (SKILL_SPEAKING, 'Speaking'),
        (SKILL_RANDOM, 'Random speaking'),
    ]
    POINTS = 20

    student = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='task_checks'
    )
    week = models.ForeignKey(Week, on_delete=models.CASCADE, related_name='checks')
    skill = models.CharField(max_length=20, choices=SKILL_CHOICES)
    checked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='given_checks',
    )
    checked_at = models.DateTimeField(auto_now_add=True)
    # Kech qo'yilgani uchun ball hisoblanmaydi, lekin tarixda ko'rinadi.
    is_late = models.BooleanField(default=False)

    class Meta:
        unique_together = [('student', 'week', 'skill')]
        ordering = ['student_id', 'week_id', 'skill']

    def __str__(self):
        return f'{self.student} — {self.week} — {self.skill}'


class AIProvider(models.Model):
    """AI provayder (Gemini, Groq, OpenRouter, ...). Kalitlar env'da saqlanadi."""

    KIND_GEMINI = 'gemini'
    KIND_OPENAI = 'openai'
    KIND_CHOICES = [
        (KIND_GEMINI, 'Google Gemini'),
        (KIND_OPENAI, 'OpenAI-compatible'),
    ]

    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80, unique=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=KIND_OPENAI)
    base_url = models.CharField(max_length=300, blank=True, default='')
    # Masalan: GROQ_KEY_1,GROQ_KEY_2 — vergul bilan bir nechta kalit
    api_key_env = models.CharField(max_length=200, blank=True, default='')
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class AIModel(models.Model):
    """Provayderdagi model va u qaysi bo'limlarda ishlatilishi."""

    FEATURE_CHOICES = [
        ('writing', 'Writing feedback'),
        ('speaking', 'Speaking feedback'),
        ('tools', 'AI tools'),
        ('mock_extract', 'Mock HTML → JSON'),
        ('study_plan', 'IELTS study plan'),
        ('study_coach', 'IELTS mistake coach'),
    ]

    TIER_CHOICES = [
        ('fast', 'Fast'),
        ('balanced', 'Balanced'),
        ('smart', 'Smart'),
    ]

    provider = models.ForeignKey(
        AIProvider, on_delete=models.CASCADE, related_name='models'
    )
    name = models.CharField(max_length=120)
    model_id = models.CharField(max_length=160)
    features = models.JSONField(default=list, blank=True)
    tier = models.CharField(
        max_length=10, choices=TIER_CHOICES, default='balanced', db_index=True
    )
    priority = models.PositiveIntegerField(default=100)
    enabled = models.BooleanField(default=True)
    max_tokens = models.PositiveIntegerField(default=8192)
    temperature = models.FloatField(default=0.7)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['priority', 'id']
        unique_together = [('provider', 'model_id')]

    def __str__(self):
        return f'{self.provider.slug}/{self.model_id}'


class AIUsage(models.Model):
    """Har bir AI so'rovi: qaysi bo'lim, provayder, model, token va xato."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ai_usages',
    )
    feature = models.CharField(max_length=40, db_index=True)
    tier = models.CharField(max_length=10, blank=True, default='', db_index=True)
    tool = models.CharField(max_length=40, blank=True, default='', db_index=True)
    provider = models.CharField(max_length=80, blank=True, default='')
    model = models.CharField(max_length=160, blank=True, default='')
    success = models.BooleanField(default=False)
    tokens_in = models.PositiveIntegerField(default=0)
    tokens_out = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default='')
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'AI usage'

    def __str__(self):
        return f'{self.feature} · {self.provider}/{self.model}'


class TelegramLoginRequest(models.Model):
    """Ilova/brauzerdan Telegram orqali kirish uchun bir martalik kod.

    Kodning o'zi faqat foydalanuvchiga qaytariladi; bazada SHA-256 hash
    saqlanadi. Telegram bot orqali tasdiqlangach, poll endpoint token beradi.
    """

    code_hash = models.CharField(max_length=64, unique=True, db_index=True)
    chat_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='telegram_login_requests',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    consumed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'TG login {self.created_at:%Y-%m-%d %H:%M}'


class WebAuthnCredential(models.Model):
    """Examiner platforma autentifikatori (barmoq izi / yuz / Windows Hello).

    `credential_id` va ommaviy kalit WebAuthn ro'yxatdan o'tishda olinadi;
    har bir baho qo'yishda imzo shu kalit bilan tekshiriladi.
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='webauthn_credentials'
    )
    credential_id = models.CharField(max_length=255, unique=True)
    public_key = models.JSONField()
    sign_count = models.PositiveBigIntegerField(default=0)
    transports = models.CharField(max_length=100, blank=True, default='')
    label = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def transport_list(self):
        return [item for item in self.transports.split(',') if item]

    def __str__(self):
        return f'{self.user} · {self.credential_id[:12]}'


class LessonPlaylist(models.Model):
    """Guruh uchun onlayn darslar to'plami (video pleylist)."""

    group = models.ForeignKey(
        UserGroup, on_delete=models.CASCADE, null=True, blank=True,
        related_name='lesson_playlists',
        help_text="Bo'sh bo'lsa — barcha guruhlarga ko'rinadi",
    )
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True, default='')
    cover_data = models.TextField(
        blank=True, default='', help_text='Rasm URL yoki data URL',
    )
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_playlists',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.title


class LessonVideo(models.Model):
    """Pleylist ichidagi bitta video dars."""

    playlist = models.ForeignKey(
        LessonPlaylist, on_delete=models.CASCADE, related_name='videos'
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    video_url = models.TextField(
        blank=True, default='', help_text='MP4 yoki YouTube havolasi',
    )
    thumbnail_data = models.TextField(blank=True, default='')
    duration_seconds = models.PositiveIntegerField(default=0)
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    allow_comments = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.title


class VideoLike(models.Model):
    video = models.ForeignKey(
        LessonVideo, on_delete=models.CASCADE, related_name='likes'
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='video_likes'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['video', 'user'], name='unique_video_like'
            ),
        ]


class VideoComment(models.Model):
    video = models.ForeignKey(
        LessonVideo, on_delete=models.CASCADE, related_name='comments'
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='video_comments'
    )
    text = models.TextField()
    is_hidden = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user_id} · {self.video_id}'


class GroupResource(models.Model):
    """Guruh uchun qo'shimcha material: PDF kitob, havola yoki mock."""

    KIND_CHOICES = [
        ('pdf', 'PDF kitob'),
        ('link', 'Havola'),
        ('mock', 'Mock'),
        ('video', 'Video'),
    ]

    group = models.ForeignKey(
        UserGroup, on_delete=models.CASCADE, related_name='resources'
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='pdf')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    url = models.TextField(blank=True, default='')
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_resources',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.group} · {self.title}'


class CambridgeMock(models.Model):
    """Ustoz yuklagan Cambridge mock testi (ourmock/v2 payload)."""

    skill = models.CharField(max_length=20, choices=MockTest.SKILL_CHOICES)
    series_id = models.PositiveIntegerField()
    test_num = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=200, blank=True, default='')
    payload = models.JSONField()
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_cambridge_mocks',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['series_id', 'skill']
        constraints = [
            models.UniqueConstraint(
                fields=['skill', 'series_id', 'test_num'],
                name='unique_cambridge_mock',
            ),
        ]

    def __str__(self):
        return f'Cambridge {self.series_id} — {self.skill} (t{self.test_num})'

    @property
    def question_count(self):
        try:
            return len(self.payload.get('answer_key') or {})
        except Exception:
            return 0


class CambridgeBook(models.Model):
    """Ustoz yuklagan Cambridge kitobi — butun kitob JSON'i.

    Har bir skill uchun alohida payload (saytning statik JSON formati):
    `{book, type, series_id, tests: {1: {...}, ...}}`.
    """

    series_id = models.PositiveIntegerField(unique=True)
    year = models.PositiveIntegerField(default=0)
    title = models.CharField(max_length=200, blank=True, default='')
    listening_payload = models.JSONField(default=dict, blank=True)
    reading_payload = models.JSONField(default=dict, blank=True)
    writing_payload = models.JSONField(default=dict, blank=True)
    speaking_payload = models.JSONField(default=dict, blank=True)
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_cambridge_books',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-series_id']

    def __str__(self):
        return f'Cambridge {self.series_id} ({self.year or "—"})'

    @property
    def skills(self):
        names = []
        for skill in ('listening', 'reading', 'writing', 'speaking'):
            if getattr(self, f'{skill}_payload'):
                names.append(skill)
        return names


class TelegramChat(models.Model):
    """Bot a'zo bo'lgan Telegram guruh — sayt guruhiga bog'lanadi.

    `chat_id` guruh uchun **manfiy** bo'ladi; u hech qachon
    `User.telegram_id`ga yozilmaydi.
    """

    BOT_STATUS_CHOICES = [
        ('member', 'A\'zo'),
        ('administrator', 'Administrator'),
        ('left', 'Chiqgan'),
        ('kicked', 'Chiqarilgan'),
    ]

    chat_id = models.BigIntegerField(unique=True, db_index=True)
    title = models.CharField(max_length=255, blank=True, default='')
    username = models.CharField(max_length=64, blank=True, default='')
    chat_type = models.CharField(max_length=20, blank=True, default='')
    group = models.ForeignKey(
        UserGroup, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='telegram_chats',
    )
    auto_sync = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    member_count = models.PositiveIntegerField(default=0)
    bot_status = models.CharField(
        max_length=20, choices=BOT_STATUS_CHOICES, blank=True, default=''
    )
    linked_at = models.DateTimeField(null=True, blank=True)
    linked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='linked_telegram_chats',
    )
    last_update_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_update_at', 'title']
        indexes = [
            models.Index(fields=['group']),
            models.Index(fields=['is_active']),
        ]

    def __str__(self):
        return self.title or str(self.chat_id)

    @property
    def is_linked(self):
        return self.group_id is not None


class TelegramChatMember(models.Model):
    """TG guruhdagi a'zo (bot ko'rgan). Sayt hisobi ixtiyoriy bog'lanadi."""

    STATUS_CHOICES = [
        ('creator', 'Egasi'),
        ('administrator', 'Administrator'),
        ('member', 'A\'zo'),
        ('restricted', 'Cheklangan'),
        ('left', 'Chiqgan'),
        ('kicked', 'Chiqarilgan'),
        ('pending', 'Kutilmoqda'),
    ]
    ACTIVE_STATUSES = {'creator', 'administrator', 'member', 'restricted'}

    chat = models.ForeignKey(
        TelegramChat, on_delete=models.CASCADE, related_name='members'
    )
    telegram_id = models.BigIntegerField(db_index=True)
    username = models.CharField(max_length=64, blank=True, default='')
    first_name = models.CharField(max_length=150, blank=True, default='')
    last_name = models.CharField(max_length=150, blank=True, default='')
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='member'
    )
    is_member = models.BooleanField(null=True, blank=True)
    source = models.CharField(max_length=20, blank=True, default='')
    site_user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='telegram_chat_memberships',
    )
    joined_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    left_at = models.DateTimeField(null=True, blank=True)
    registered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['chat', 'telegram_id'],
                name='uniq_telegram_chat_member',
            ),
        ]
        indexes = [
            models.Index(fields=['chat', 'status']),
            models.Index(fields=['site_user']),
        ]

    def __str__(self):
        return f'{self.display_name} @ {self.chat_id}'

    @property
    def is_active_member(self):
        if self.status not in self.ACTIVE_STATUSES:
            return False
        if self.status == 'restricted' and self.is_member is False:
            return False
        return True

    @property
    def display_name(self):
        name = f'{self.first_name} {self.last_name}'.strip()
        return name or self.username or str(self.telegram_id)

    @property
    def site_status(self):
        if not self.site_user_id:
            return 'missing'
        if self.site_user.is_blocked:
            return 'blocked'
        if self.site_user.role == User.ROLE_TEACHER:
            return 'teacher'
        return 'student'


class Device(models.Model):
    """Bitta qurilma — bitta hisob. Brauzer / Telegram / app o'rtasida.

    `device_id` — klient UUID; `fingerprint` — normalizatsiyalangan signallar
    hash'i (bir xil qurilmani turli kontekstlarda bog'lash uchun).
    """

    PLATFORM_CHOICES = [
        ('web', 'Brauzer'),
        ('telegram', 'Telegram'),
        ('android', 'Android ilova'),
        ('ios', 'iOS ilova'),
    ]

    device_id = models.CharField(max_length=64, unique=True)
    fingerprint = models.CharField(max_length=64, blank=True, default='', db_index=True)
    platform = models.CharField(
        max_length=20, choices=PLATFORM_CHOICES, blank=True, default='web'
    )
    user_agent = models.TextField(blank=True, default='')
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='devices',
    )
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    linked_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-last_seen']
        indexes = [
            models.Index(fields=['fingerprint']),
            models.Index(fields=['user']),
        ]

    def __str__(self):
        return f'{self.platform} {self.device_id[:12]}'
