"""Ustoz paneli: onlayn darslar, videolar va guruh materiallari."""

import os
import uuid

from django.core.files.storage import default_storage
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .admin_api import teacher_only
from .models import (
    GroupResource,
    LessonPlaylist,
    LessonVideo,
    UserGroup,
    VideoComment,
)
from .utils import image_to_data_url


def _group_options():
    return [
        {'id': group.id, 'name': group.name, 'group_type': group.group_type}
        for group in UserGroup.objects.order_by('name')
    ]


def _cover(value):
    value = (value or '').strip()
    return value[:2_000_000]


def _playlist_admin_json(playlist):
    videos = playlist.videos.all()
    return {
        'id': playlist.id,
        'title': playlist.title,
        'description': playlist.description,
        'cover_url': playlist.cover_data or '',
        'group': (
            {
                'id': playlist.group.id,
                'name': playlist.group.name,
                'group_type': playlist.group.group_type,
            }
            if playlist.group
            else None
        ),
        'order': playlist.order,
        'is_published': playlist.is_published,
        'video_count': videos.count(),
        'published_videos': videos.filter(is_published=True).count(),
        'comments': VideoComment.objects.filter(video__playlist=playlist).count(),
        'updated_at': timezone.localtime(playlist.updated_at).isoformat(),
    }


def _video_admin_json(video):
    return {
        'id': video.id,
        'playlist': video.playlist_id,
        'title': video.title,
        'description': video.description,
        'video_url': video.video_url,
        'thumbnail_url': video.thumbnail_data or '',
        'duration_seconds': video.duration_seconds,
        'order': video.order,
        'is_published': video.is_published,
        'allow_comments': video.allow_comments,
        'likes': video.likes.count(),
        'comments': video.comments.count(),
    }


def _comment_admin_json(comment):
    return {
        'id': comment.id,
        'text': comment.text,
        'user': {
            'id': comment.user_id,
            'name': comment.user.full_name or comment.user.username,
            'email': comment.user.email,
        },
        'created_at': timezone.localtime(comment.created_at).isoformat(),
        'is_hidden': comment.is_hidden,
    }


def _resource_admin_json(resource):
    return {
        'id': resource.id,
        'kind': resource.kind,
        'title': resource.title,
        'description': resource.description,
        'url': resource.url,
        'group': (
            {
                'id': resource.group.id,
                'name': resource.group.name,
                'group_type': resource.group.group_type,
            }
            if resource.group
            else None
        ),
        'order': resource.order,
        'is_published': resource.is_published,
        'updated_at': timezone.localtime(resource.updated_at).isoformat(),
    }


def _group_from_value(value):
    if value in (None, '', 'null', 'None', 0, '0'):
        return None
    try:
        return UserGroup.objects.filter(pk=int(value)).first()
    except (TypeError, ValueError):
        return None


# ── Onlayn darslar ──────────────────────────────────────────────────────────


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
@teacher_only
def lessons(request):
    if request.method == 'GET':
        queryset = (
            LessonPlaylist.objects.select_related('group')
            .annotate(comment_total=Count('videos__comments'))
            .order_by('order', 'id')
        )
        group_id = request.query_params.get('group')
        if group_id:
            queryset = queryset.filter(group_id=group_id)
        return Response({
            'playlists': [_playlist_admin_json(item) for item in queryset],
            'groups': _group_options(),
        })

    action = (request.data.get('action') or 'save').strip()

    if action == 'delete':
        playlist = get_object_or_404(LessonPlaylist, pk=request.data.get('id'))
        playlist.delete()
        return Response({'ok': True})

    if action == 'publish':
        playlist = get_object_or_404(LessonPlaylist, pk=request.data.get('id'))
        playlist.is_published = bool(request.data.get('value', True))
        playlist.save(update_fields=['is_published'])
        return Response({'ok': True, 'is_published': playlist.is_published})

    if action == 'delete_video':
        video = get_object_or_404(LessonVideo, pk=request.data.get('id'))
        video.delete()
        return Response({'ok': True})

    if action == 'video_publish':
        video = get_object_or_404(LessonVideo, pk=request.data.get('id'))
        video.is_published = bool(request.data.get('value', True))
        video.save(update_fields=['is_published'])
        return Response({'ok': True, 'is_published': video.is_published})

    if action == 'comment_hide':
        comment = get_object_or_404(VideoComment, pk=request.data.get('id'))
        comment.is_hidden = bool(request.data.get('value', True))
        comment.save(update_fields=['is_hidden'])
        return Response({'ok': True, 'is_hidden': comment.is_hidden})

    if action == 'comment_delete':
        comment = get_object_or_404(VideoComment, pk=request.data.get('id'))
        comment.delete()
        return Response({'ok': True})

    if action == 'save_video':
        playlist_id = request.data.get('playlist')
        playlist = get_object_or_404(LessonPlaylist, pk=playlist_id)
        title = (request.data.get('title') or '').strip()
        if not title:
            return Response(
                {'detail': 'Video nomi kerak.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        video_id = request.data.get('id')
        video = (
            get_object_or_404(LessonVideo, pk=video_id)
            if video_id
            else LessonVideo(playlist=playlist)
        )
        video.playlist = playlist
        video.title = title[:200]
        video.description = (request.data.get('description') or '')[:5000]
        video.video_url = (request.data.get('video_url') or '').strip()[:2000]
        video.thumbnail_data = _cover(request.data.get('thumbnail_url'))
        try:
            video.duration_seconds = max(
                0, int(request.data.get('duration_seconds') or 0)
            )
        except (TypeError, ValueError):
            video.duration_seconds = 0
        try:
            video.order = max(0, int(request.data.get('order') or 0))
        except (TypeError, ValueError):
            video.order = 0
        video.is_published = bool(request.data.get('is_published', True))
        video.allow_comments = bool(request.data.get('allow_comments', True))
        video.save()
        return Response({'ok': True, 'id': video.id})

    # Playlist save
    title = (request.data.get('title') or '').strip()
    if not title:
        return Response(
            {'detail': 'Pleylist nomi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    playlist_id = request.data.get('id')
    playlist = (
        get_object_or_404(LessonPlaylist, pk=playlist_id)
        if playlist_id
        else LessonPlaylist()
    )
    playlist.group = _group_from_value(request.data.get('group'))
    playlist.title = title[:150]
    playlist.description = (request.data.get('description') or '')[:5000]
    playlist.cover_data = _cover(request.data.get('cover_url'))
    try:
        playlist.order = max(0, int(request.data.get('order') or 0))
    except (TypeError, ValueError):
        playlist.order = 0
    playlist.is_published = bool(request.data.get('is_published', True))
    if not playlist.pk:
        playlist.created_by = request.user
    playlist.save()
    return Response({'ok': True, 'id': playlist.id})


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
@teacher_only
def lesson_detail(request, playlist_id):
    playlist = get_object_or_404(
        LessonPlaylist.objects.select_related('group'), pk=playlist_id
    )
    videos = playlist.videos.prefetch_related('comments').order_by('order', 'id')
    return Response({
        'playlist': _playlist_admin_json(playlist),
        'videos': [_video_admin_json(video) for video in videos],
    })


@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
@teacher_only
def lesson_video_comments(request, video_id):
    video = get_object_or_404(
        LessonVideo.objects.select_related('playlist', 'playlist__group'),
        pk=video_id,
    )
    comments = video.comments.select_related('user')
    return Response({
        'video': _video_admin_json(video),
        'comments': [_comment_admin_json(comment) for comment in comments],
    })


# ── Guruh materiallari ──────────────────────────────────────────────────────


@api_view(['GET', 'POST'])
@permission_classes([permissions.IsAuthenticated])
@teacher_only
def resources(request):
    if request.method == 'GET':
        queryset = GroupResource.objects.select_related('group').order_by(
            'order', 'id'
        )
        group_id = request.query_params.get('group')
        if group_id:
            queryset = queryset.filter(group_id=group_id)
        return Response({
            'resources': [_resource_admin_json(item) for item in queryset],
            'groups': _group_options(),
        })

    action = (request.data.get('action') or 'save').strip()
    if action == 'delete':
        resource = get_object_or_404(GroupResource, pk=request.data.get('id'))
        resource.delete()
        return Response({'ok': True})

    if action == 'publish':
        resource = get_object_or_404(GroupResource, pk=request.data.get('id'))
        resource.is_published = bool(request.data.get('value', True))
        resource.save(update_fields=['is_published'])
        return Response({'ok': True, 'is_published': resource.is_published})

    title = (request.data.get('title') or '').strip()
    group = _group_from_value(request.data.get('group'))
    if not title:
        return Response(
            {'detail': 'Material nomi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if group is None:
        return Response(
            {'detail': 'Guruhni tanlang.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    kind = (request.data.get('kind') or 'pdf').strip()
    if kind == 'mock':
        return Response(
            {'detail': "Mocklar «Mock testlar» bo'limida qo'shiladi."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if kind not in ('pdf', 'link', 'video'):
        kind = 'pdf'

    resource_id = request.data.get('id')
    resource = (
        get_object_or_404(GroupResource, pk=resource_id)
        if resource_id
        else GroupResource()
    )
    resource.group = group
    resource.kind = kind
    resource.title = title[:200]
    resource.description = (request.data.get('description') or '')[:5000]
    resource.url = (request.data.get('url') or '').strip()[:2000]
    try:
        resource.order = max(0, int(request.data.get('order') or 0))
    except (TypeError, ValueError):
        resource.order = 0
    resource.is_published = bool(request.data.get('is_published', True))
    if not resource.pk:
        resource.created_by = request.user
    resource.save()
    return Response({'ok': True, 'id': resource.id})


UPLOAD_KINDS = {
    'pdf': {'.pdf': 'application/pdf'},
    'video': {'.mp4': 'video/mp4', '.webm': 'video/webm', '.mov': 'video/quicktime'},
    'image': {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'},
}

MAX_UPLOAD_BYTES = 80 * 1024 * 1024


@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated])
@teacher_only
def resource_upload(request):
    """PDF / video / rasm yuklash. Rasm data URL, qolganlari storage URL."""
    upload = request.FILES.get('file')
    if not upload:
        return Response(
            {'detail': 'Fayl tanlanmadi.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if upload.size > MAX_UPLOAD_BYTES:
        return Response(
            {'detail': 'Fayl hajmi 80 MB dan oshmasligi kerak.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    kind = (request.data.get('kind') or 'file').strip()
    extension = os.path.splitext(upload.name or '')[1].lower()

    if kind == 'image':
        data_url = image_to_data_url(upload, max_size=900, quality=82)
        if not data_url:
            return Response(
                {'detail': "Rasmni o'qib bo'lmadi."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({'url': data_url, 'name': upload.name, 'size': upload.size})

    allowed = UPLOAD_KINDS.get(kind, {})
    if not allowed:
        allowed = {**UPLOAD_KINDS['pdf'], **UPLOAD_KINDS['video']}
    if extension not in allowed:
        return Response(
            {'detail': "Fayl turi qo'llab-quvvatlanmaydi."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    safe_name = f'resources/{uuid.uuid4().hex}{extension}'
    saved = default_storage.save(safe_name, upload)
    url = default_storage.url(saved)
    if url.startswith('/'):
        url = request.build_absolute_uri(url)
    return Response({'url': url, 'name': upload.name, 'size': upload.size})
