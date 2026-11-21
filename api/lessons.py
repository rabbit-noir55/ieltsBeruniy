"""Onlayn darslar API: pleylistlar, videolar, layklar, izohlar, materiallar.

Guruhga bog'liq: o'quvchi faqat o'z guruhining (yoki umumiy) kontentini
ko'radi. Ustoz barcha guruhlar kontentini ko'radi va boshqaradi.
"""

from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .models import (
    CambridgeBook,
    CambridgeMock,
    GroupResource,
    LessonPlaylist,
    LessonVideo,
    User,
    UserGroup,
    VideoComment,
    VideoLike,
)


def _is_teacher(user):
    return getattr(user, 'role', '') == User.ROLE_TEACHER


def _mock_blocked(user):
    """Round Up o'quvchilari Cambridge/mock kontentini ko'rmaydi."""
    return (
        getattr(user, 'is_authenticated', False)
        and getattr(user, 'role', '') == User.ROLE_STUDENT
        and user.group_id
        and user.group.group_type == UserGroup.GROUP_TYPE_ROUNDUP
    )


MOCK_BLOCKED_RESPONSE = {
    'detail': 'Mock testlar faqat IELTS guruhlari uchun.'
}


def _group_json(group):
    if not group:
        return None
    return {'id': group.id, 'name': group.name, 'group_type': group.group_type}


def _visible_playlists(user):
    """Onlayn darslar barcha guruhlar va guruhsizlarga ochiq."""
    queryset = (
        LessonPlaylist.objects.select_related('group')
        .annotate(video_count=Count('videos', filter=Q(videos__is_published=True)))
    )
    if _is_teacher(user):
        return queryset
    return queryset.filter(is_published=True)


def _visible_resources(user):
    """Materiallar guruh TURIGA mos: IELTS -> mock, Round Up -> PDF.

    Guruhsiz foydalanuvchi ikkalasini ham ko'radi. Ustoz hammasini ko'radi.
    """
    queryset = GroupResource.objects.select_related('group').exclude(
        kind='mock'
    )
    if _is_teacher(user):
        return queryset
    if user.group_id and user.group:
        group_type = user.group.group_type
        return queryset.filter(
            Q(group__group_type=group_type) | Q(group__isnull=True),
            is_published=True,
        )
    return queryset.filter(is_published=True)


def _can_view_playlist(user, playlist):
    if _is_teacher(user):
        return True
    return playlist.is_published


def _video_queryset():
    return (
        LessonVideo.objects.select_related('playlist')
        .annotate(
            likes_total=Count('likes', distinct=True),
            comments_total=Count(
                'comments', filter=Q(comments__is_hidden=False), distinct=True
            ),
        )
    )


def _liked_ids(user, video_ids):
    if not video_ids or not getattr(user, 'is_authenticated', False):
        return set()
    return set(
        VideoLike.objects.filter(user=user, video_id__in=video_ids).values_list(
            'video_id', flat=True
        )
    )


def _playlist_json(playlist, user, video_count=None):
    return {
        'id': playlist.id,
        'title': playlist.title,
        'description': playlist.description,
        'cover_url': playlist.cover_data or '',
        'group': _group_json(playlist.group),
        'video_count': video_count
        if video_count is not None
        else playlist.videos.filter(is_published=True).count(),
        'is_published': playlist.is_published,
        'order': playlist.order,
        'can_manage': _is_teacher(user),
        'updated_at': timezone.localtime(playlist.updated_at).isoformat(),
    }


def _video_json(video, liked=False, include_playlist=False):
    data = {
        'id': video.id,
        'title': video.title,
        'description': video.description,
        'video_url': video.video_url,
        'thumbnail_url': video.thumbnail_data or '',
        'duration_seconds': video.duration_seconds,
        'order': video.order,
        'is_published': video.is_published,
        'allow_comments': video.allow_comments,
        'likes': getattr(video, 'likes_total', video.likes.count()),
        'comments': getattr(
            video,
            'comments_total',
            video.comments.filter(is_hidden=False).count(),
        ),
        'liked': liked,
    }
    if include_playlist:
        data['playlist'] = {
            'id': video.playlist_id,
            'title': video.playlist.title,
        }
    return data


def _comment_json(comment, user):
    teacher = _is_teacher(user)
    return {
        'id': comment.id,
        'text': comment.text,
        'user': {
            'id': comment.user_id,
            'name': comment.user.full_name or comment.user.username,
            'initial': (comment.user.full_name or comment.user.username or '?')[:1].upper(),
        },
        'created_at': timezone.localtime(comment.created_at).isoformat(),
        'is_mine': comment.user_id == user.id,
        'is_hidden': comment.is_hidden,
        'can_delete': teacher or comment.user_id == user.id,
        'can_hide': teacher,
    }


def _resource_json(resource, user):
    return {
        'id': resource.id,
        'kind': resource.kind,
        'title': resource.title,
        'description': resource.description,
        'url': resource.url,
        'group': _group_json(resource.group),
        'order': resource.order,
        'can_manage': _is_teacher(user),
        'updated_at': timezone.localtime(resource.updated_at).isoformat(),
    }


# ── O'quvchi uchun umumiy ko'rinish ─────────────────────────────────────────


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def lessons_overview(request):
    """Lessons sahifasi uchun bitta so'rovda pleylist va materiallar."""
    user = request.user
    playlists = _visible_playlists(user)
    resources = _visible_resources(user)
    group = getattr(user, 'group', None)
    return Response({
        'group': _group_json(group),
        'group_type': getattr(group, 'group_type', '') or 'ielts',
        'is_teacher': _is_teacher(user),
        'playlists': [_playlist_json(item, user) for item in playlists],
        'resources': [_resource_json(item, user) for item in resources],
    })


# ── Pleylistlar va videolar ─────────────────────────────────────────────────


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def playlists(request):
    user = request.user
    queryset = _visible_playlists(user)
    group_id = request.query_params.get('group')
    if group_id and _is_teacher(user):
        queryset = queryset.filter(group_id=group_id)
    return Response({
        'playlists': [_playlist_json(item, user) for item in queryset],
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def playlist_detail(request, playlist_id):
    user = request.user
    playlist = get_object_or_404(
        LessonPlaylist.objects.select_related('group'), pk=playlist_id
    )
    if not _can_view_playlist(user, playlist):
        return Response(
            {'detail': "Bu pleylist sizga ochiq emas."},
            status=status.HTTP_403_FORBIDDEN,
        )

    videos = _video_queryset().filter(playlist=playlist)
    if not _is_teacher(user):
        videos = videos.filter(is_published=True)
    videos = list(videos.order_by('order', 'id'))
    liked = _liked_ids(user, [video.id for video in videos])

    return Response({
        'playlist': _playlist_json(playlist, user, video_count=len(videos)),
        'videos': [_video_json(video, liked=video.id in liked) for video in videos],
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def video_detail(request, video_id):
    user = request.user
    video = get_object_or_404(_video_queryset(), pk=video_id)
    if not _can_view_playlist(user, video.playlist):
        return Response(
            {'detail': "Bu video sizga ochiq emas."},
            status=status.HTTP_403_FORBIDDEN,
        )
    if not video.is_published and not _is_teacher(user):
        return Response(
            {'detail': "Video hali chop etilmagan."},
            status=status.HTTP_404_NOT_FOUND,
        )

    sibling_query = LessonVideo.objects.filter(
        playlist=video.playlist
    ).exclude(pk=video.pk)
    if not _is_teacher(user):
        sibling_query = sibling_query.filter(is_published=True)
    siblings = list(
        sibling_query.order_by('order', 'id').values(
            'id', 'title', 'order', 'thumbnail_data', 'duration_seconds'
        )
    )

    liked = VideoLike.objects.filter(video=video, user=user).exists()
    return Response({
        'video': _video_json(video, liked=liked, include_playlist=True),
        'playlist': _playlist_json(video.playlist, user),
        'siblings': [
            {
                'id': item['id'],
                'title': item['title'],
                'thumbnail_url': item['thumbnail_data'] or '',
                'duration_seconds': item['duration_seconds'],
            }
            for item in siblings
        ],
    })


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def video_like(request, video_id):
    video = get_object_or_404(LessonVideo, pk=video_id)
    if not _can_view_video(request.user, video):
        return Response(
            {'detail': "Bu video sizga ochiq emas."},
            status=status.HTTP_403_FORBIDDEN,
        )
    like = VideoLike.objects.filter(video=video, user=request.user).first()
    if like:
        like.delete()
        liked = False
    else:
        VideoLike.objects.create(video=video, user=request.user)
        liked = True
    return Response({'liked': liked, 'likes': video.likes.count()})


# ── Izohlar ─────────────────────────────────────────────────────────────────


def _can_view_video(user, video):
    if not _can_view_playlist(user, video.playlist):
        return False
    return video.is_published or _is_teacher(user)


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
def video_comments(request, video_id):
    video = get_object_or_404(
        LessonVideo.objects.select_related('playlist'), pk=video_id
    )
    if not _can_view_video(request.user, video):
        return Response(
            {'detail': "Bu video sizga ochiq emas."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == 'GET':
        queryset = video.comments.select_related('user')
        if not _is_teacher(request.user):
            queryset = queryset.filter(is_hidden=False)
        return Response({
            'enabled': video.allow_comments,
            'count': queryset.count(),
            'comments': [
                _comment_json(comment, request.user) for comment in queryset
            ],
        })

    if not video.allow_comments:
        return Response(
            {'detail': 'Bu videoda izohlar o‘chirilgan.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    text = (request.data.get('text') or '').strip()
    if not text:
        return Response(
            {'detail': 'Izoh bo‘sh bo‘lmasligi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(text) > 1500:
        return Response(
            {'detail': 'Izoh 1500 belgidan oshmasligi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    comment = VideoComment.objects.create(
        video=video, user=request.user, text=text
    )
    return Response(
        {'comment': _comment_json(comment, request.user)},
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def comment_delete(request, comment_id):
    comment = get_object_or_404(VideoComment.objects.select_related('user', 'video'), pk=comment_id)
    if comment.user_id != request.user.id and not _is_teacher(request.user):
        return Response(
            {'detail': "Ruxsat yo'q."},
            status=status.HTTP_403_FORBIDDEN,
        )
    comment.delete()
    return Response({'ok': True})


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
def comment_hide(request, comment_id):
    if not _is_teacher(request.user):
        return Response(
            {'detail': "Faqat ustoz uchun."},
            status=status.HTTP_403_FORBIDDEN,
        )
    comment = get_object_or_404(VideoComment, pk=comment_id)
    comment.is_hidden = bool(request.data.get('value', True))
    comment.save(update_fields=['is_hidden'])
    return Response({'ok': True, 'is_hidden': comment.is_hidden})


# ── Materiallar (PDF / mock / havola) ───────────────────────────────────────


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def resources(request):
    user = request.user
    queryset = _visible_resources(user)
    group_id = request.query_params.get('group')
    kind = request.query_params.get('kind')
    if group_id and _is_teacher(user):
        queryset = queryset.filter(group_id=group_id)
    if kind:
        queryset = queryset.filter(kind=kind)
    return Response({
        'resources': [_resource_json(item, user) for item in queryset],
    })


# ── Cambridge mocklari (ustoz yuklagan) ─────────────────────────────────────


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def cambridge_books_list(request):
    """Ustoz yuklagan Cambridge kitoblari — saytning Cambridge bo'limi uchun."""
    if _mock_blocked(request.user):
        return Response(MOCK_BLOCKED_RESPONSE, status=status.HTTP_403_FORBIDDEN)
    books = CambridgeBook.objects.filter(is_published=True).order_by('-series_id')
    items = [
        {
            'series': book.series_id,
            'year': book.year or (2005 + book.series_id),
            'title': book.title or f'IELTS {book.series_id}',
            'skills': book.skills,
        }
        for book in books
    ]
    return Response({'count': len(items), 'items': items})


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def cambridge_book_detail(request, series, skill):
    """Kitobning bitta skill payload'i (saytning statik JSON formati)."""
    if _mock_blocked(request.user):
        return Response(MOCK_BLOCKED_RESPONSE, status=status.HTTP_403_FORBIDDEN)
    skill = str(skill).lower()
    if skill.startswith('read'):
        skill = 'reading'
    elif skill.startswith('listen'):
        skill = 'listening'
    elif skill.startswith('writ'):
        skill = 'writing'
    elif skill.startswith('speak'):
        skill = 'speaking'
    else:
        return Response(
            {'detail': "Noto'g'ri skill."}, status=status.HTTP_400_BAD_REQUEST
        )

    book = CambridgeBook.objects.filter(
        series_id=series, is_published=True
    ).first()
    payload = getattr(book, f'{skill}_payload', None) if book else None
    if not payload:
        return Response(
            {'detail': 'Kitob topilmadi.'}, status=status.HTTP_404_NOT_FOUND
        )
    return Response(payload)


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def cambridge_mocks_list(request):
    """Ustoz yuklagan Cambridge mocklari — saytning Cambridge bo'limi uchun."""
    if _mock_blocked(request.user):
        return Response(MOCK_BLOCKED_RESPONSE, status=status.HTTP_403_FORBIDDEN)
    rows = (
        CambridgeMock.objects.filter(is_published=True)
        .order_by('series_id', 'test_num', 'skill')
    )
    items = [
        {
            'id': mock.id,
            'series': mock.series_id,
            'test_num': mock.test_num,
            'skill': mock.skill,
            'title': mock.title,
        }
        for mock in rows
    ]
    return Response({'count': len(items), 'items': items})


@api_view(['GET'])
@permission_classes([permissions.AllowAny])
def cambridge_mock_detail(request, series, skill):
    if _mock_blocked(request.user):
        return Response(MOCK_BLOCKED_RESPONSE, status=status.HTTP_403_FORBIDDEN)
    skill = 'reading' if str(skill).startswith('read') else str(skill)
    queryset = CambridgeMock.objects.filter(
        series_id=series, skill=skill, is_published=True
    )
    test = request.query_params.get('test')
    if test:
        try:
            queryset = queryset.filter(test_num=int(test))
        except (TypeError, ValueError):
            pass
    mock = queryset.order_by('-updated_at').first()
    if not mock:
        return Response(
            {'detail': 'Mock topilmadi.'}, status=status.HTTP_404_NOT_FOUND
        )
    return Response({
        'id': mock.id,
        'skill': mock.skill,
        'series': mock.series_id,
        'test_num': mock.test_num,
        'title': mock.title,
        'payload': mock.payload,
    })
