import json

from rest_framework import serializers

from django.utils import timezone

from .mock_schema import TYPE_ALIASES
from .models import StudyProfile, TestResult, TypingResult, User, UserGroup


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=6)
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ['email', 'password', 'first_name', 'last_name']

    def create(self, validated_data):
        email = validated_data['email'].lower().strip()
        user = User(
            email=email,
            username=email.split('@')[0],
            first_name=validated_data.get('first_name', ''),
            last_name=validated_data.get('last_name', ''),
            role=User.ROLE_STUDENT,
            password_plain=validated_data['password'],
        )
        user.set_password(validated_data['password'])
        user.save()  # save() will auto-generate unique username
        return user


class StudyProfileSerializer(serializers.ModelSerializer):
    """Band Booster maqsad sozlamalari."""

    FOCUS_CHOICES = ('listening', 'reading', 'writing', 'speaking')

    class Meta:
        model = StudyProfile
        fields = ['target_band', 'exam_date', 'weekly_hours', 'focus_skills']

    def validate_target_band(self, value):
        if value is None:
            return value
        if value < 4 or value > 9:
            raise serializers.ValidationError('Band 4.0 va 9.0 orasida bo\'lishi kerak.')
        if round(value * 2) != value * 2:
            raise serializers.ValidationError('Band 0.5 qadam bilan kiritiladi.')
        return value

    def validate_weekly_hours(self, value):
        if value is not None and not 1 <= value <= 40:
            raise serializers.ValidationError('Haftalik soat 1–40 orasida bo\'lishi kerak.')
        return value

    def validate_exam_date(self, value):
        if value and value < timezone.localdate():
            raise serializers.ValidationError('Imtihon sanasi o\'tib ketgan bo\'lmasligi kerak.')
        return value

    def validate_focus_skills(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Ro\'yxat bo\'lishi kerak.')
        clean = [item for item in value if item in self.FOCUS_CHOICES]
        if len(clean) != len(value):
            raise serializers.ValidationError('Noto\'g\'ri skill tanlandi.')
        return clean


class UserGroupSerializer(serializers.ModelSerializer):
    user_count = serializers.IntegerField(read_only=True, default=0)
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = UserGroup
        fields = ['id', 'name', 'slug', 'group_type', 'logo_url', 'parameters', 'user_count', 'ielts_date', 'schedule_type', 'schedule_time', 'description', 'competition_url']
        read_only_fields = ['id']

    def get_logo_url(self, obj):
        url = obj.logo_url
        if not url or url.startswith('data:'):
            return url or None
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request else url


class UserGroupBriefSerializer(serializers.ModelSerializer):
    """Short group info for embedding in UserSerializer."""
    logo_url = serializers.SerializerMethodField()

    class Meta:
        model = UserGroup
        fields = ['id', 'name', 'slug', 'group_type', 'logo_url', 'parameters', 'ielts_date', 'competition_url']

    def get_logo_url(self, obj):
        url = obj.logo_url
        if not url or url.startswith('data:'):
            return url or None
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request else url


class UserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    has_pin = serializers.BooleanField(read_only=True)
    needs_name = serializers.BooleanField(read_only=True)
    has_biometric = serializers.SerializerMethodField()
    group_detail = UserGroupBriefSerializer(source='group', read_only=True)
    group_id = serializers.PrimaryKeyRelatedField(
        queryset=UserGroup.objects.all(),
        source='group',
        write_only=True,
        required=False,
        allow_null=True,
    )

    def get_has_biometric(self, obj):
        # Faqat so'rov yuborgan foydalanuvchi uchun so'raladi — natijalar
        # ro'yxatidagi boshqa o'quvchilar uchun ortiqcha so'rov ketmasin.
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'pk', None) and user.pk != obj.pk:
            return False
        return obj.webauthn_credentials.exists()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'role', 'group', 'group_id', 'group_detail', 'is_blocked',
            'has_pin', 'has_biometric', 'is_examiner', 'needs_name',
            'telegram_username',
        ]
        read_only_fields = [
            'id', 'email', 'role', 'is_blocked', 'telegram_username',
        ]


class TestResultSerializer(serializers.ModelSerializer):
    student = UserSerializer(read_only=True)
    student_id = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(role=User.ROLE_STUDENT),
        source='student',
        write_only=True,
        required=False,
    )

    class Meta:
        model = TestResult
        fields = [
            'id', 'student', 'student_id', 'skill', 'series_id', 'test_num',
            'part_num', 'task_part', 'raw_score', 'total_questions', 'band',
            'answers', 'submitted_at', 'updated_at',
        ]
        read_only_fields = ['id', 'submitted_at', 'updated_at']

    @staticmethod
    def _canonical_type(raw):
        key = str(raw or '').strip().lower().replace(' ', '_')
        return TYPE_ALIASES.get(key, TYPE_ALIASES.get(key.replace('-', '_'), 'unknown'))

    def validate(self, attrs):
        answers = attrs.get('answers')
        skill = attrs.get('skill') or getattr(self.instance, 'skill', '')
        if not answers:
            return attrs
        if skill in ('writing', 'speaking'):
            raise serializers.ValidationError(
                {'answers': 'Writing/Speaking uchun savol javoblari qabul qilinmaydi.'}
            )
        if not isinstance(answers, dict):
            raise serializers.ValidationError({'answers': 'Obyekt bo\'lishi kerak.'})
        questions = answers.get('questions')
        if not isinstance(questions, list) or len(questions) > 50:
            raise serializers.ValidationError(
                {'answers': 'questions ro\'yxati 1–50 ta bo\'lishi kerak.'}
            )
        source = (answers.get('source') or 'unknown').strip()
        if source not in ('our', 'cambridge', 'static', 'unknown'):
            source = 'unknown'
        try:
            duration = int(answers.get('duration_seconds') or 0)
        except (TypeError, ValueError):
            duration = 0
        clean_questions = []
        for item in questions:
            if not isinstance(item, dict):
                continue
            try:
                number = int(item.get('number') or item.get('qid'))
            except (TypeError, ValueError):
                continue
            if number < 1 or number > 100:
                continue
            options = item.get('options') if isinstance(item.get('options'), list) else []
            clean_questions.append({
                'qid': str(item.get('qid') or number)[:20],
                'number': number,
                'type': self._canonical_type(item.get('type')),
                'prompt': str(item.get('prompt') or '')[:600],
                'context': str(item.get('context') or '')[:400],
                'options': [str(option)[:120] for option in options[:8]],
                'userAns': str(item.get('userAns') or '')[:300],
                'correctAns': str(item.get('correctAns') or '')[:300],
                'isCorrect': bool(item.get('isCorrect')),
            })
        if not clean_questions:
            raise serializers.ValidationError({'answers': 'Savollar topilmadi.'})
        clean = {
            'v': 1,
            'source': source,
            'duration_seconds': max(0, min(duration, 10800)),
            'part': int(answers.get('part') or 0) or None,
            'questions': clean_questions,
        }
        if len(json.dumps(clean, ensure_ascii=False)) > 30000:
            raise serializers.ValidationError({'answers': 'Ma\'lumot hajmi juda katta.'})
        attrs['answers'] = clean
        return attrs


class TypingResultSerializer(serializers.ModelSerializer):
    student = UserSerializer(read_only=True)

    class Meta:
        model = TypingResult
        fields = [
            'id', 'student', 'mode', 'duration_seconds', 'wpm', 'accuracy',
            'characters', 'errors', 'created_at',
        ]
        read_only_fields = ['id', 'student', 'created_at']

    def validate(self, attrs):
        attrs['wpm'] = round(float(attrs['wpm']), 1)
        attrs['accuracy'] = round(float(attrs['accuracy']), 1)
        if attrs['wpm'] < 0 or attrs['wpm'] > 400:
            raise serializers.ValidationError({'wpm': 'wpm 0-400 oraligida bo\'lishi kerak.'})
        if attrs['accuracy'] < 0 or attrs['accuracy'] > 100:
            raise serializers.ValidationError({'accuracy': 'accuracy 0-100 oraligida bo\'lishi kerak.'})
        return attrs
