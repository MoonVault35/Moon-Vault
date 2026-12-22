import os
import json
import secrets
from datetime import datetime
from bson import ObjectId
from django.shortcuts import render, redirect
from django.http import JsonResponse, HttpResponse
from django.contrib import messages
from django.contrib.auth.hashers import make_password, check_password
from django.views.decorators.http import require_POST
from django.conf import settings
from pymongo.errors import PyMongoError
from .db import get_db, generate_player_id
from .decorators import login_required_custom, admin_required, is_admin_session_valid
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from .media_storage import save_media_file, delete_media_file
from . import presence


def _get_message_status(msg):
    """Return canonical message receipt status: 'seen', 'delivered', or 'sent'."""
    if msg.get('is_read'):
        return 'seen'
    if msg.get('is_delivered'):
        return 'delivered'
    return 'sent'


def _mark_conversation_read_and_notify(db, sender_id, receiver_id):
    """
    Mark all unread messages from sender_id -> receiver_id as read/seen,
    and broadcast real-time read receipt to sender + unread sync to receiver's tabs.
    """
    if not sender_id or not receiver_id:
        return []

    unread_docs = list(db.messages.find(
        {'sender_id': sender_id, 'receiver_id': receiver_id, 'is_read': False},
        {'_id': 1}
    ))
    if not unread_docs:
        return []

    now = datetime.utcnow()
    oid_list = [d['_id'] for d in unread_docs]
    db.messages.update_many(
        {'_id': {'$in': oid_list}},
        {'$set': {'is_read': True, 'is_delivered': True, 'read_at': now}}
    )
    db.messages.update_many(
        {'_id': {'$in': oid_list}, 'delivered_at': None},
        {'$set': {'delivered_at': now}}
    )
    read_ids = [str(oid) for oid in oid_list]

    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f'chat_{sender_id}',
                {
                    'type': 'chat_read',
                    'reader_id': receiver_id,
                    'message_ids': read_ids,
                }
            )
            async_to_sync(channel_layer.group_send)(
                f'chat_{receiver_id}',
                {
                    'type': 'unread_sync',
                    'sender_id': sender_id,
                }
            )
    except Exception:
        pass

    return read_ids


# ─── Public Views ──────────────────────────────────────────

def normalize_doc(doc):
    if doc and isinstance(doc, dict):
        if '_id' in doc:
            doc['id'] = str(doc['_id'])
            doc['_id'] = str(doc['_id'])
    return doc


def normalize_message_image_url(image_path, image_data=None):
    """Ensure image paths always have a clean, browser-accessible URL."""
    if image_data and str(image_data).startswith('data:'):
        return image_data
    if not image_path:
        return ''
    img = str(image_path).strip()
    if not img:
        return ''
    if img.startswith('blob:') or img.startswith('data:') or img.startswith('http://') or img.startswith('https://'):
        return img
    if img.startswith('/media/'):
        return img
    if img.startswith('/'):
        return img
    return f"/media/{img}"


def landing(request):
    if 'user_id' in request.session:
        return redirect('home')
    return render(request, 'core/landing.html')


def login_view(request):
    if 'user_id' in request.session:
        if not is_admin_session_valid(request):
            request.session.flush()
        else:
            return redirect('home')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')

        if not username or not password:
            messages.error(request, 'Please enter both username and password.')
            return render(request, 'core/login.html')

        try:
            db = get_db()

            # Check admin
            admin = db.admin.find_one({'username': username})
            if admin and check_password(password, admin['password_hash']):
                request.session['user_id'] = str(admin['_id'])
                request.session['role'] = 'admin'
                request.session['username'] = username
                request.session['full_name'] = 'Administrator'
                request.session['admin_session_version'] = admin.get('session_version', 1)
                request.session.set_expiry(settings.SESSION_COOKIE_AGE)
                request.session.modified = True
                return redirect('home')

            # Check players by username, player_id (e.g. PLR-0001), or full_name
            player = db.players.find_one({
                '$or': [
                    {'username': {'$regex': f'^{username}$', '$options': 'i'}},
                    {'player_id': {'$regex': f'^{username}$', '$options': 'i'}},
                    {'full_name': {'$regex': f'^{username}$', '$options': 'i'}},
                ]
            })
            if player and check_password(password, player['password_hash']):
                if player.get('status') != 'active':
                    messages.error(request, 'Your account is inactive. Contact the admin.')
                    return render(request, 'core/login.html')
                request.session['user_id'] = str(player['_id'])
                request.session['role'] = 'player'
                request.session['username'] = player.get('username', username)
                request.session['full_name'] = player.get('full_name', username)
                request.session.set_expiry(settings.SESSION_COOKIE_AGE)
                request.session.modified = True
                return redirect('home')

            messages.error(request, 'Invalid username or password.')
        except PyMongoError as exc:
            messages.error(request, f'Database connection error: {exc}. Please verify MONGODB_URI in .env')

    return render(request, 'core/login.html')


def logout_view(request):
    user_id = request.session.get('user_id')
    role = request.session.get('role')
    if user_id:
        was_online, known_role, last_seen_dt = presence.force_offline(user_id)
        effective_role = role or known_role
        if was_online:
            try:
                channel_layer = get_channel_layer()
                if channel_layer:
                    async_to_sync(presence.broadcast_presence_change)(
                        channel_layer, user_id, effective_role, False, last_seen_dt
                    )
            except Exception:
                pass
    request.session.flush()
    messages.success(request, 'You have been logged out.')
    return redirect('landing')


# ─── Home Dashboard ─────────────────────────────────────────

@login_required_custom
def home(request):
    db = get_db()
    role = request.session.get('role')

    if role == 'admin':
        total_players = db.players.count_documents({})
        active_players = db.players.count_documents({'status': 'active'})
        inactive_players = db.players.count_documents({'status': 'inactive'})
        recent_players = list(db.players.find().sort('created_at', -1).limit(5))
        for p in recent_players:
            normalize_doc(p)

        # Recent messages
        recent_msgs = list(db.messages.find().sort('timestamp', -1).limit(10))
        for msg in recent_msgs:
            normalize_doc(msg)
            # Get sender/receiver names
            sender = db.players.find_one({'_id': ObjectId(msg['sender_id'])}) if ObjectId.is_valid(msg['sender_id']) else None
            if not sender:
                sender = db.admin.find_one({'_id': ObjectId(msg['sender_id'])}) if ObjectId.is_valid(msg['sender_id']) else None
            msg['sender_name'] = sender.get('full_name', sender.get('username', 'Unknown')) if sender else 'Admin'

        latest_announcement = db.announcements.find_one(sort=[('created_at', -1)])
        if latest_announcement:
            normalize_doc(latest_announcement)

        return render(request, 'core/home_admin.html', {
            'total_players': total_players,
            'active_players': active_players,
            'inactive_players': inactive_players,
            'recent_players': recent_players,
            'recent_messages': recent_msgs,
            'latest_announcement': latest_announcement,
        })

    else:
        user_id = request.session.get('user_id')
        player = db.players.find_one({'_id': ObjectId(user_id)})
        if not player:
            request.session.flush()
            return redirect('login')
        normalize_doc(player)

        # Recent messages
        recent_msgs = list(db.messages.find({
            '$or': [
                {'sender_id': user_id},
                {'receiver_id': user_id}
            ]
        }).sort('timestamp', -1).limit(5))
        for msg in recent_msgs:
            normalize_doc(msg)

        unread_count = db.messages.count_documents({
            'receiver_id': user_id,
            'is_read': False
        })

        latest_announcement = db.announcements.find_one(sort=[('created_at', -1)])
        if latest_announcement:
            normalize_doc(latest_announcement)

        return render(request, 'core/home_player.html', {
            'player': player,
            'recent_messages': recent_msgs,
            'unread_count': unread_count,
            'latest_announcement': latest_announcement,
        })


# ─── Player Management ──────────────────────────────────────

@admin_required
def players_list(request):
    db = get_db()
    search = request.GET.get('q', '').strip()

    if search:
        query = {
            '$or': [
                {'full_name': {'$regex': search, '$options': 'i'}},
                {'username': {'$regex': search, '$options': 'i'}},
                {'position': {'$regex': search, '$options': 'i'}},
                {'jersey_number': {'$regex': search, '$options': 'i'}},
                {'player_id': {'$regex': search, '$options': 'i'}},
            ]
        }
    else:
        query = {}

    players = list(db.players.find(query).sort('created_at', -1))
    for p in players:
        normalize_doc(p)
        # Resolve tags
        tag_ids = p.get('tags', [])
        p['tag_list'] = []
        for tid in tag_ids:
            try:
                tag = db.tags.find_one({'_id': ObjectId(tid)})
                if tag:
                    p['tag_list'].append(tag.get('tag_name', ''))
            except Exception:
                pass

    return render(request, 'core/players_list.html', {
        'players': players,
        'search_query': search,
    })


@admin_required
def player_add(request):
    db = get_db()

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        password = request.POST.get('password', '')

        # Validation
        if not full_name or not password:
            messages.error(request, 'Full name and password are required.')
            return render(request, 'core/player_form.html', {
                'is_edit': False, 'form_data': request.POST
            })

        if len(password) < 6:
            messages.error(request, 'Password must be at least 6 characters.')
            return render(request, 'core/player_form.html', {
                'is_edit': False, 'form_data': request.POST
            })

        player_id = generate_player_id()
        username = player_id.lower()

        # Handle profile picture
        profile_picture = ''
        if 'profile_picture' in request.FILES:
            pic = request.FILES['profile_picture']
            ext = os.path.splitext(pic.name)[1].lower() or '.jpg'
            filename = f"{player_id}{ext}"
            rel_path = f"profile_pics/{filename}"
            save_media_file(rel_path, pic.read(), pic.content_type)
            profile_picture = rel_path

        player_doc = {
            'player_id': player_id,
            'full_name': full_name,
            'username': username,
            'password_hash': make_password(password),
            'profile_picture': profile_picture,
            'status': 'active',
            'created_at': datetime.utcnow(),
        }
        db.players.insert_one(player_doc)
        messages.success(request, f'Player "{full_name}" created successfully with ID: {player_id}')
        return redirect('players_list')

    return render(request, 'core/player_form.html', {
        'is_edit': False,
    })


@admin_required
def player_edit(request, player_id):
    db = get_db()
    player = db.players.find_one({'_id': ObjectId(player_id)})
    if not player:
        messages.error(request, 'Player not found.')
        return redirect('players_list')

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        new_password = request.POST.get('password', '').strip()

        if not full_name:
            messages.error(request, 'Full name is required.')
            normalize_doc(player)
            return render(request, 'core/player_form.html', {
                'is_edit': True, 'player': player,
            })

        update_data = {
            'full_name': full_name,
        }

        if new_password:
            if len(new_password) < 6:
                messages.error(request, 'Password must be at least 6 characters.')
                normalize_doc(player)
                return render(request, 'core/player_form.html', {
                    'is_edit': True, 'player': player,
                })
            update_data['password_hash'] = make_password(new_password)

        # Handle profile picture
        if 'profile_picture' in request.FILES:
            pic = request.FILES['profile_picture']
            ext = os.path.splitext(pic.name)[1].lower() or '.jpg'
            filename = f"{player.get('player_id', player_id)}{ext}"
            rel_path = f"profile_pics/{filename}"
            save_media_file(rel_path, pic.read(), pic.content_type)
            update_data['profile_picture'] = rel_path

        db.players.update_one({'_id': ObjectId(player_id)}, {'$set': update_data})
        messages.success(request, f'Player "{full_name}" updated successfully!')
        return redirect('players_list')

    normalize_doc(player)
    return render(request, 'core/player_form.html', {
        'is_edit': True,
        'player': player,
    })


@admin_required
@require_POST
def player_delete(request, player_id):
    db = get_db()
    player = db.players.find_one({'_id': ObjectId(player_id)})
    if player:
        # Delete player's messages
        db.messages.delete_many({
            '$or': [
                {'sender_id': player_id},
                {'receiver_id': player_id}
            ]
        })
        # Delete profile picture
        if player.get('profile_picture'):
            delete_media_file(player['profile_picture'])
        db.players.delete_one({'_id': ObjectId(player_id)})
        messages.success(request, f'Player "{player.get("full_name")}" deleted.')
    else:
        messages.error(request, 'Player not found.')
    return redirect('players_list')


@admin_required
@require_POST
def player_toggle_status(request, player_id):
    db = get_db()
    player = db.players.find_one({'_id': ObjectId(player_id)})
    if player:
        new_status = 'inactive' if player.get('status') == 'active' else 'active'
        db.players.update_one(
            {'_id': ObjectId(player_id)},
            {'$set': {'status': new_status}}
        )
        messages.success(request, f'Player status changed to {new_status}.')
    return redirect('players_list')


# ─── Chat ────────────────────────────────────────────────────

@login_required_custom
def chat(request):
    try:
        db = get_db()
        role = request.session.get('role')
        user_id = request.session.get('user_id')
        presence.sweep_stale_connections()

        if role == 'admin':
            # Get all players for sidebar
            players = list(db.players.find({}, {
                'full_name': 1, 'username': 1, 'profile_picture': 1, 'status': 1, 'player_id': 1
            }).sort('full_name', 1))
            player_ids = [str(p['_id']) for p in players]
            last_seen_map = presence.get_last_seen_map(player_ids)

            for p in players:
                normalize_doc(p)
                pid = str(p['id'])
                p['is_online'] = presence.is_user_online(pid)
                p['last_seen_iso'] = '' if p['is_online'] else last_seen_map.get(pid, '')
                p['is_typing'] = presence.is_typing(pid, user_id)

                # Unread count for each player
                p['unread'] = db.messages.count_documents({
                    'sender_id': pid,
                    'receiver_id': user_id,
                    'is_read': False
                })
                # Last message
                last_msg = db.messages.find_one(
                    {'$or': [
                        {'sender_id': pid, 'receiver_id': user_id},
                        {'sender_id': user_id, 'receiver_id': pid}
                    ]},
                    sort=[('timestamp', -1)]
                )
                if last_msg:
                    if last_msg.get('message'):
                        p['last_message'] = last_msg['message'][:35]
                    elif last_msg.get('image') or last_msg.get('image_data'):
                        p['last_message'] = '📷 Photo'
                    else:
                        p['last_message'] = ''
                    p['last_time'] = presence.to_role_datetime(last_msg.get('timestamp'), role='admin')
                else:
                    p['last_message'] = ''
                    p['last_time'] = None

            # Sort by last message time (most recent first, safely handling datetimes vs empty)
            def get_player_sort_time(player_item):
                t = player_item.get('last_time')
                if isinstance(t, datetime):
                    return t
                if isinstance(t, str) and t.strip():
                    try:
                        return datetime.fromisoformat(t.strip())
                    except Exception:
                        pass
                return datetime.min

            players.sort(key=get_player_sort_time, reverse=True)
            online_count = sum(1 for p in players if p.get('is_online'))

            active_player_id = request.GET.get('player')
            active_player = None
            chat_messages = []

            if active_player_id:
                try:
                    if ObjectId.is_valid(active_player_id):
                        active_player = db.players.find_one({'_id': ObjectId(active_player_id)})
                    if not active_player:
                        active_player = db.players.find_one({
                            '$or': [
                                {'player_id': active_player_id},
                                {'username': active_player_id}
                            ]
                        })
                except Exception:
                    active_player = None

                if active_player:
                    normalize_doc(active_player)
                    target_pid = str(active_player.get('id', active_player.get('_id', active_player_id)))
                    active_player['is_online'] = presence.is_user_online(target_pid)
                    active_player['last_seen_iso'] = '' if active_player['is_online'] else last_seen_map.get(target_pid, '')
                    active_player['is_typing'] = presence.is_typing(target_pid, user_id)

                    chat_messages = list(db.messages.find({
                        '$or': [
                            {'sender_id': user_id, 'receiver_id': target_pid},
                            {'sender_id': target_pid, 'receiver_id': user_id}
                        ]
                    }).sort('timestamp', 1))
                    for msg in chat_messages:
                        normalize_doc(msg)
                        msg['image_url'] = normalize_message_image_url(msg.get('image'), msg.get('image_data'))
                        msg['status'] = _get_message_status(msg)
                        msg['timestamp'] = presence.to_role_datetime(msg.get('timestamp'), role='admin')
                    # Mark as read & notify sender in real time
                    _mark_conversation_read_and_notify(db, target_pid, user_id)

            return render(request, 'core/chat.html', {
                'players': players,
                'online_count': online_count,
                'active_player': active_player,
                'chat_messages': chat_messages,
            })

        else:
            # Player view - chat with admin only
            admin = db.admin.find_one()
            admin_id = str(admin['_id']) if admin else None
            admin_online = presence.is_user_online(admin_id) if admin_id else False
            admin_last_seen_iso = ''
            admin_typing = False

            chat_messages = []
            if admin_id:
                if not admin_online:
                    admin_last_seen_iso = presence.get_last_seen_map([admin_id]).get(admin_id, '')
                admin_typing = presence.is_typing(admin_id, user_id)

                chat_messages = list(db.messages.find({
                    '$or': [
                        {'sender_id': user_id, 'receiver_id': admin_id},
                        {'sender_id': admin_id, 'receiver_id': user_id}
                    ]
                }).sort('timestamp', 1))
                for msg in chat_messages:
                    normalize_doc(msg)
                    msg['image_url'] = normalize_message_image_url(msg.get('image'), msg.get('image_data'))
                    msg['status'] = _get_message_status(msg)
                # Mark admin messages as read & notify admin in real time
                _mark_conversation_read_and_notify(db, admin_id, user_id)

            return render(request, 'core/chat.html', {
                'admin_id': admin_id,
                'admin_online': admin_online,
                'admin_last_seen_iso': admin_last_seen_iso,
                'admin_typing': admin_typing,
                'chat_messages': chat_messages,
            })
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("Error in chat view: %s", exc)
        return render(request, 'core/chat.html', {
            'players': [],
            'online_count': 0,
            'active_player': None,
            'chat_messages': [],
            'admin_id': None,
            'admin_online': False,
            'admin_last_seen_iso': '',
            'admin_typing': False,
        })


@login_required_custom
def chat_messages(request, player_id):
    """API: Get messages, status, and live partner presence/typing state."""
    db = get_db()
    user_id = request.session.get('user_id')
    role = request.session.get('role')

    # Determine the other party
    if role == 'admin':
        other_id = player_id
    else:
        admin = db.admin.find_one()
        other_id = str(admin['_id']) if admin else None
        if other_id != player_id:
            return JsonResponse({'error': 'Unauthorized'}, status=403)

    msgs = list(db.messages.find({
        '$or': [
            {'sender_id': user_id, 'receiver_id': other_id},
            {'sender_id': other_id, 'receiver_id': user_id}
        ]
    }).sort('timestamp', 1))

    result = []
    for msg in msgs:
        raw_img = msg.get('image', '')
        img_data = msg.get('image_data', '')
        clean_img = normalize_message_image_url(raw_img) if raw_img else normalize_message_image_url('', img_data)
        status = _get_message_status(msg)
        result.append({
            'id': str(msg['_id']),
            'sender_id': msg['sender_id'],
            'receiver_id': msg['receiver_id'],
            'message': msg.get('message', ''),
            'image': clean_img,
            'image_url': clean_img,
            'timestamp': presence.format_chat_timestamp(msg.get('timestamp'), role=role),
            'is_read': bool(msg.get('is_read', False)),
            'is_delivered': bool(msg.get('is_delivered') or msg.get('is_read')),
            'status': status,
            'is_mine': msg['sender_id'] == user_id,
        })

    presence.sweep_stale_connections()
    other_online = presence.is_user_online(other_id)
    other_last_seen_iso = '' if other_online else presence.get_last_seen_map([other_id]).get(other_id, '')
    other_typing = presence.is_typing(other_id, user_id)

    return JsonResponse({
        'messages': result,
        'other_online': other_online,
        'other_last_seen_iso': other_last_seen_iso,
        'other_typing': other_typing,
    })


@login_required_custom
@require_POST
def chat_send(request):
    """API: Send a message with optional image attachment."""
    db = get_db()
    user_id = request.session.get('user_id')
    role = request.session.get('role')

    if request.content_type == 'application/json':
        data = json.loads(request.body)
        message_text = data.get('message', '').strip()
        receiver_id = data.get('receiver_id', '').strip()
        temp_id = str(data.get('temp_id', '')).strip()
    else:
        message_text = request.POST.get('message', '').strip()
        receiver_id = request.POST.get('receiver_id', '').strip()
        temp_id = str(request.POST.get('temp_id', '')).strip()

    has_image = 'image' in request.FILES
    if (not message_text and not has_image) or not receiver_id:
        return JsonResponse({'error': 'Message text or image attachment is required.'}, status=400)

    # Validate receiver
    if role == 'player':
        admin = db.admin.find_one()
        if not admin or str(admin['_id']) != receiver_id:
            return JsonResponse({'error': 'Players can only message the admin.'}, status=403)
    else:
        player = db.players.find_one({'_id': ObjectId(receiver_id)})
        if not player:
            return JsonResponse({'error': 'Player not found.'}, status=404)

    # Process optional image
    image_path = ''
    data_url = ''
    if has_image:
        pic = request.FILES['image']
        ext = os.path.splitext(pic.name)[1].lower() or '.jpg'
        timestamp_str = datetime.utcnow().strftime('%Y%m%d%H%M%S%f')
        filename = f"chat_{timestamp_str}{ext}"
        rel_path = f"chat_images/{filename}"
        image_path, data_url = save_media_file(rel_path, pic.read(), pic.content_type)

    # Stop typing state immediately on message send
    presence.sweep_stale_connections()
    presence.set_typing(user_id, receiver_id, False)
    receiver_online = presence.is_user_online(receiver_id)

    now = datetime.utcnow()
    msg_doc = {
        'sender_id': user_id,
        'receiver_id': receiver_id,
        'message': message_text,
        'image': image_path,
        'image_data': data_url,
        'timestamp': now,
        'is_delivered': receiver_online,
        'delivered_at': now if receiver_online else None,
        'is_read': False,
        'read_at': None,
    }
    result = db.messages.insert_one(msg_doc)
    msg_id = str(result.inserted_id)
    sender_role = (request.session.get('role') or 'player').lower()
    receiver_role = 'player' if sender_role == 'admin' else 'admin'
    sender_time = presence.format_chat_timestamp(now, role=sender_role)
    receiver_time = presence.format_chat_timestamp(now, role=receiver_role)
    clean_image_url = data_url if data_url else normalize_message_image_url(image_path)
    msg_status = 'delivered' if receiver_online else 'sent'
    sender_display_name = request.session.get('full_name') or request.session.get('username') or 'Club Member'

    # Real-time WebSocket broadcast via Channels
    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            # Clear typing state on receiver first
            async_to_sync(channel_layer.group_send)(
                f'chat_{receiver_id}',
                {
                    'type': 'chat_typing',
                    'sender_id': user_id,
                    'receiver_id': receiver_id,
                    'is_typing': False,
                }
            )
            # Deliver to receiver's group
            async_to_sync(channel_layer.group_send)(
                f'chat_{receiver_id}',
                {
                    'type': 'chat_message',
                    'message': message_text,
                    'image': clean_image_url,
                    'image_url': clean_image_url,
                    'sender_id': user_id,
                    'sender_name': sender_display_name,
                    'receiver_id': receiver_id,
                    'timestamp': receiver_time,
                    'msg_id': msg_id,
                    'is_delivered': receiver_online,
                    'is_read': False,
                    'status': msg_status,
                }
            )
            # Deliver to sender's other tabs
            async_to_sync(channel_layer.group_send)(
                f'chat_{user_id}',
                {
                    'type': 'chat_message_sent',
                    'message': message_text,
                    'image': clean_image_url,
                    'image_url': clean_image_url,
                    'sender_id': user_id,
                    'receiver_id': receiver_id,
                    'timestamp': sender_time,
                    'msg_id': msg_id,
                    'temp_id': temp_id,
                    'is_delivered': receiver_online,
                    'is_read': False,
                    'status': msg_status,
                }
            )
    except Exception:
        pass

    # Send Web Push notification to receiver's phone / desktop
    try:
        from .notifications import send_web_push
        chat_target_url = '/chat/' if role == 'player' else f"/chat/?player={user_id}"
        push_body = message_text if message_text else "📷 Sent a photo attachment"
        send_web_push(
            user_id=receiver_id,
            title=f"💬 {sender_display_name}",
            body=push_body,
            url=chat_target_url,
            image=clean_image_url if clean_image_url else None,
            tag=f"chat-{user_id}"
        )
    except Exception:
        pass

    return JsonResponse({
        'success': True,
        'message': {
            'id': msg_id,
            'temp_id': temp_id,
            'sender_id': user_id,
            'receiver_id': receiver_id,
            'message': message_text,
            'image': clean_image_url,
            'image_url': clean_image_url,
            'timestamp': sender_time,
            'is_delivered': receiver_online,
            'is_read': False,
            'status': msg_status,
            'is_mine': True,
        }
    })


@login_required_custom
@require_POST
def chat_mark_read(request, player_id):
    """Mark messages from player_id as read and notify sender in real time."""
    db = get_db()
    user_id = request.session.get('user_id')
    _mark_conversation_read_and_notify(db, player_id, user_id)
    return JsonResponse({'success': True})


@login_required_custom
@require_POST
def chat_typing(request):
    """HTTP fallback API for typing indicator when WebSocket is unavailable."""
    user_id = request.session.get('user_id')
    try:
        if request.content_type == 'application/json':
            payload = json.loads(request.body.decode('utf-8'))
        else:
            payload = request.POST
    except Exception:
        payload = request.POST

    receiver_id = str(payload.get('receiver_id', '')).strip()
    raw_typing = payload.get('is_typing', False)
    is_typing = raw_typing is True or str(raw_typing).lower() in ('true', '1', 'yes')

    if not user_id or not receiver_id or receiver_id == str(user_id):
        return JsonResponse({'ok': False}, status=400)

    presence.set_typing(user_id, receiver_id, is_typing)

    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f'chat_{receiver_id}',
                {
                    'type': 'chat_typing',
                    'sender_id': str(user_id),
                    'receiver_id': receiver_id,
                    'is_typing': is_typing,
                }
            )
    except Exception:
        pass

    return JsonResponse({'ok': True})


@login_required_custom
def chat_sidebar_status(request):
    """API: Live status snapshot (online/offline, typing, unread, last message) for Admin sidebar."""
    db = get_db()
    user_id = request.session.get('user_id')
    role = request.session.get('role')
    presence.sweep_stale_connections()

    if role != 'admin':
        admin = db.admin.find_one({}, {'_id': 1})
        aid = str(admin['_id']) if admin else ''
        online = presence.is_user_online(aid) if aid else False
        return JsonResponse({
            'admin_id': aid,
            'admin_online': online,
            'admin_last_seen_iso': '' if online or not aid else presence.get_last_seen_map([aid]).get(aid, ''),
            'admin_typing': presence.is_typing(aid, user_id) if aid else False,
        })

    players = list(db.players.find({}, {'_id': 1}))
    player_ids = [str(p['_id']) for p in players]
    last_seen_map = presence.get_last_seen_map(player_ids)

    items = []
    online_count = 0
    for pid in player_ids:
        is_on = presence.is_user_online(pid)
        if is_on:
            online_count += 1
        unread = db.messages.count_documents({
            'sender_id': pid,
            'receiver_id': user_id,
            'is_read': False,
        })
        last_msg = db.messages.find_one(
            {'$or': [
                {'sender_id': pid, 'receiver_id': user_id},
                {'sender_id': user_id, 'receiver_id': pid},
            ]},
            sort=[('timestamp', -1)]
        )
        snippet = ''
        last_time = ''
        if last_msg:
            if last_msg.get('message'):
                snippet = last_msg['message'][:32]
            elif last_msg.get('image') or last_msg.get('image_data'):
                snippet = '📷 Photo'
            ts = last_msg.get('timestamp')
            if isinstance(ts, datetime):
                last_time = presence.format_chat_timestamp(ts, role='admin', fmt='%I:%M %p', strip_leading_zero=True)

        items.append({
            'id': pid,
            'is_online': is_on,
            'last_seen_iso': '' if is_on else last_seen_map.get(pid, ''),
            'is_typing': presence.is_typing(pid, user_id),
            'unread': unread,
            'last_message': snippet,
            'last_time': last_time,
        })

    return JsonResponse({
        'players': items,
        'online_count': online_count,
    })


@login_required_custom
@require_POST
def presence_beacon(request):
    """API: Handle pagehide / exit / heartbeat / visibility beacons."""
    user_id = request.session.get('user_id')
    role = (request.session.get('role') or 'player').lower()
    action = ''
    client_id = ''
    visible = True
    is_mobile = False

    if request.content_type == 'application/json':
        try:
            payload = json.loads(request.body.decode('utf-8'))
            action = str(payload.get('action', '')).strip()
            client_id = str(payload.get('client_id', '')).strip()
            visible = bool(payload.get('visible', True))
            is_mobile = bool(payload.get('is_mobile', False))
        except Exception:
            pass
    else:
        action = str(request.POST.get('action', '')).strip()
        client_id = str(request.POST.get('client_id', '')).strip()
        visible = str(request.POST.get('visible', '1')).lower() in ('1', 'true', 'yes')
        is_mobile = str(request.POST.get('is_mobile', '0')).lower() in ('1', 'true', 'yes')

    if user_id and action in ('leaving', 'leaving_exit', 'leaving_nav'):
        mode = 'nav' if action == 'leaving_nav' else 'exit'
        presence.unregister_client(user_id, client_id=client_id, mode=mode)
    elif user_id and action == 'heartbeat':
        became_online = presence.heartbeat(
            user_id, role, client_id, visible=visible, is_mobile=is_mobile
        )
        if became_online:
            try:
                channel_layer = get_channel_layer()
                if channel_layer:
                    async_to_sync(presence.broadcast_presence_change)(
                        channel_layer, user_id, role, True
                    )
            except Exception:
                pass
    elif user_id and action == 'visibility':
        became_online = presence.set_visibility(
            user_id, role, client_id, visible=visible, is_mobile=is_mobile
        )
        if became_online:
            try:
                channel_layer = get_channel_layer()
                if channel_layer:
                    async_to_sync(presence.broadcast_presence_change)(
                        channel_layer, user_id, role, True
                    )
            except Exception:
                pass

    return JsonResponse({'ok': True})


@login_required_custom
def chat_unread_counts(request):
    """API: Get unread message counts."""
    db = get_db()
    user_id = request.session.get('user_id')
    role = request.session.get('role')

    if role == 'admin':
        players = list(db.players.find({}, {'_id': 1}))
        counts = {}
        for p in players:
            pid = str(p['_id'])
            count = db.messages.count_documents({
                'sender_id': pid,
                'receiver_id': user_id,
                'is_read': False
            })
            if count > 0:
                counts[pid] = count
        total = sum(counts.values())
        return JsonResponse({'counts': counts, 'total': total})
    else:
        total = db.messages.count_documents({
            'receiver_id': user_id,
            'is_read': False
        })
        return JsonResponse({'counts': {}, 'total': total})


# ─── Support ─────────────────────────────────────────────────

@login_required_custom
def support(request):
    db = get_db()
    support_info = db.support_contacts.find_one()
    if support_info:
        normalize_doc(support_info)
    return render(request, 'core/support.html', {'support': support_info})


@admin_required
def support_edit(request):
    db = get_db()
    support_info = db.support_contacts.find_one()

    if request.method == 'POST':
        update_data = {
            'facebook_page_url': request.POST.get('facebook_page_url', '').strip(),
            'messenger_url': request.POST.get('messenger_url', '').strip(),
            'contact_number': request.POST.get('contact_number', '').strip(),
            'alternative_number': request.POST.get('alternative_number', '').strip(),
            'support_message': request.POST.get('support_message', '').strip(),
        }

        if support_info:
            db.support_contacts.update_one({'_id': support_info['_id']}, {'$set': update_data})
        else:
            db.support_contacts.insert_one(update_data)

        messages.success(request, 'Support information updated successfully!')
        return redirect('support')

    if support_info:
        normalize_doc(support_info)
    return render(request, 'core/support_edit.html', {'support': support_info})


# ─── Payment Methods (previously Tags) ──────────────────────

@login_required_custom
def payment_methods(request):
    db = get_db()
    methods = list(db.payment_methods.find().sort('created_at', -1))
    for m in methods:
        normalize_doc(m)

    return render(request, 'core/tags.html', {
        'payment_methods': methods,
    })

tags = payment_methods  # Alias for backward compatibility


@admin_required
def payment_method_add(request):
    db = get_db()
    if request.method == 'POST':
        method_name = request.POST.get('method_name', '').strip()
        account_name = request.POST.get('account_name', '').strip()
        account_number = request.POST.get('account_number', '').strip()
        instructions = request.POST.get('instructions', '').strip()

        if not method_name:
            messages.error(request, 'Payment method name is required.')
            return redirect('tags')

        qr_image = ''
        if 'qr_image' in request.FILES:
            pic = request.FILES['qr_image']
            ext = os.path.splitext(pic.name)[1].lower() or '.png'
            safe_name = "".join(c for c in method_name if c.isalnum() or c in ('-', '_')).lower() or 'qr'
            timestamp_str = datetime.utcnow().strftime('%Y%m%d%H%M%S')
            filename = f"{safe_name}_{timestamp_str}{ext}"
            rel_path = f"qr_codes/{filename}"
            save_media_file(rel_path, pic.read(), pic.content_type)
            qr_image = rel_path

        db.payment_methods.insert_one({
            'method_name': method_name,
            'account_name': account_name,
            'account_number': account_number,
            'instructions': instructions,
            'qr_image': qr_image,
            'created_at': datetime.utcnow(),
        })
        messages.success(request, f'Payment method "{method_name}" added successfully!')
    return redirect('tags')

tag_add = payment_method_add


@admin_required
def payment_method_edit(request, method_id):
    db = get_db()
    method = db.payment_methods.find_one({'_id': ObjectId(method_id)})
    if not method:
        messages.error(request, 'Payment method not found.')
        return redirect('tags')

    if request.method == 'POST':
        method_name = request.POST.get('method_name', '').strip()
        account_name = request.POST.get('account_name', '').strip()
        account_number = request.POST.get('account_number', '').strip()
        instructions = request.POST.get('instructions', '').strip()

        if not method_name:
            messages.error(request, 'Method name is required.')
            return redirect('tags')

        update_data = {
            'method_name': method_name,
            'account_name': account_name,
            'account_number': account_number,
            'instructions': instructions,
        }

        if 'qr_image' in request.FILES:
            pic = request.FILES['qr_image']
            ext = os.path.splitext(pic.name)[1].lower() or '.png'
            safe_name = "".join(c for c in method_name if c.isalnum() or c in ('-', '_')).lower() or 'qr'
            timestamp_str = datetime.utcnow().strftime('%Y%m%d%H%M%S')
            filename = f"{safe_name}_{timestamp_str}{ext}"
            rel_path = f"qr_codes/{filename}"
            save_media_file(rel_path, pic.read(), pic.content_type)
            if method.get('qr_image') and method['qr_image'] != rel_path:
                delete_media_file(method['qr_image'])
            update_data['qr_image'] = rel_path

        db.payment_methods.update_one({'_id': ObjectId(method_id)}, {'$set': update_data})
        messages.success(request, f'Payment method "{method_name}" updated successfully!')
    return redirect('tags')

tag_edit = payment_method_edit


@admin_required
@require_POST
def payment_method_delete(request, method_id):
    db = get_db()
    method = db.payment_methods.find_one({'_id': ObjectId(method_id)})
    if method:
        if method.get('qr_image'):
            delete_media_file(method['qr_image'])
        db.payment_methods.delete_one({'_id': ObjectId(method_id)})
        messages.success(request, f'Payment method "{method.get("method_name")}" deleted.')
    else:
        messages.error(request, 'Payment method not found.')
    return redirect('tags')

tag_delete = payment_method_delete


# ─── Announcements ─────────────────────────────────────────

@login_required_custom
def announcements_list(request):
    db = get_db()
    now = datetime.utcnow()
    start_of_day = datetime(now.year, now.month, now.day, 0, 0, 0)
    end_of_day = datetime(now.year, now.month, now.day, 23, 59, 59, 999999)

    today_count = db.announcements.count_documents({
        'created_at': {'$gte': start_of_day, '$lte': end_of_day}
    })
    max_daily = 4
    can_post_today = today_count < max_daily
    remaining_today = max(0, max_daily - today_count)
    progress_percent = min(100, int((today_count / max_daily) * 100))

    announcements_cursor = db.announcements.find().sort('created_at', -1)
    announcements = []
    for a in announcements_cursor:
        normalize_doc(a)
        created = a.get('created_at')
        if isinstance(created, datetime):
            a['is_today'] = (created >= start_of_day and created <= end_of_day)
        else:
            a['is_today'] = False
        announcements.append(a)

    return render(request, 'core/announcements.html', {
        'announcements': announcements,
        'today_count': today_count,
        'remaining_today': remaining_today,
        'can_post_today': can_post_today,
        'max_daily': max_daily,
        'progress_percent': progress_percent,
    })


@admin_required
@require_POST
def announcement_add(request):
    db = get_db()
    now = datetime.utcnow()
    start_of_day = datetime(now.year, now.month, now.day, 0, 0, 0)
    end_of_day = datetime(now.year, now.month, now.day, 23, 59, 59, 999999)

    today_count = db.announcements.count_documents({
        'created_at': {'$gte': start_of_day, '$lte': end_of_day}
    })

    if today_count >= 4:
        messages.error(request, 'Daily limit reached! You can only post up to 4 announcements per day.')
        return redirect('announcements')

    title = request.POST.get('title', '').strip()
    content = request.POST.get('content', '').strip()
    category = request.POST.get('category', 'General').strip()

    if not title or not content:
        messages.error(request, 'Title and message are required.')
        return redirect('announcements')

    admin_name = request.session.get('full_name') or request.session.get('username') or 'Admin'

    # Handle optional image attachment
    image_path = ''
    if 'image' in request.FILES:
        pic = request.FILES['image']
        ext = os.path.splitext(pic.name)[1].lower() or '.jpg'
        safe_title = "".join(c for c in title[:15] if c.isalnum() or c in ('-', '_')).lower() or 'ann'
        timestamp_str = datetime.utcnow().strftime('%Y%m%d%H%M%S')
        filename = f"{safe_title}_{timestamp_str}{ext}"
        rel_path = f"announcements/{filename}"
        save_media_file(rel_path, pic.read(), pic.content_type)
        image_path = rel_path

    db.announcements.insert_one({
        'title': title,
        'content': content,
        'category': category,
        'author_name': admin_name,
        'image': image_path,
        'created_at': now,
        'updated_at': now,
    })

    # Trigger Web Push notification to all players' devices
    try:
        from .notifications import notify_all_players
        notify_all_players(
            title=f"📢 {title}",
            body=content[:120] + ('...' if len(content) > 120 else ''),
            url='/announcements/',
            image=image_path if image_path else None,
            tag='announcement'
        )
    except Exception as e:
        pass

    messages.success(request, f'Announcement "{title}" posted successfully! ({today_count + 1}/4 posted today)')
    return redirect('announcements')


@admin_required
@require_POST
def announcement_edit(request, announcement_id):
    db = get_db()
    title = request.POST.get('title', '').strip()
    content = request.POST.get('content', '').strip()
    category = request.POST.get('category', 'General').strip()

    if not title or not content:
        messages.error(request, 'Title and message cannot be empty.')
        return redirect('announcements')

    try:
        update_data = {
            'title': title,
            'content': content,
            'category': category,
            'updated_at': datetime.utcnow(),
        }

        # Check for new image
        if 'image' in request.FILES:
            pic = request.FILES['image']
            ext = os.path.splitext(pic.name)[1].lower() or '.jpg'
            safe_title = "".join(c for c in title[:15] if c.isalnum() or c in ('-', '_')).lower() or 'ann'
            timestamp_str = datetime.utcnow().strftime('%Y%m%d%H%M%S')
            filename = f"{safe_title}_{timestamp_str}{ext}"
            rel_path = f"announcements/{filename}"
            save_media_file(rel_path, pic.read(), pic.content_type)
            update_data['image'] = rel_path

            # Delete old image if existed
            existing = db.announcements.find_one({'_id': ObjectId(announcement_id)})
            if existing and existing.get('image') and existing['image'] != rel_path:
                delete_media_file(existing['image'])

        # Optional: remove image if requested
        if request.POST.get('remove_image') == '1':
            existing = db.announcements.find_one({'_id': ObjectId(announcement_id)})
            if existing and existing.get('image'):
                delete_media_file(existing['image'])
            update_data['image'] = ''

        result = db.announcements.update_one(
            {'_id': ObjectId(announcement_id)},
            {'$set': update_data}
        )
        if result.matched_count:
            messages.success(request, 'Announcement updated successfully.')
        else:
            messages.error(request, 'Announcement not found.')
    except Exception as e:
        messages.error(request, f'Failed to update announcement: {e}')

    return redirect('announcements')


@admin_required
@require_POST
def announcement_delete(request, announcement_id):
    db = get_db()
    try:
        # Clean up image from storage
        ann = db.announcements.find_one({'_id': ObjectId(announcement_id)})
        if ann and ann.get('image'):
            delete_media_file(ann['image'])

        result = db.announcements.delete_one({'_id': ObjectId(announcement_id)})
        if result.deleted_count:
            messages.success(request, 'Announcement deleted successfully.')
        else:
            messages.error(request, 'Announcement not found.')
    except Exception as e:
        messages.error(request, f'Failed to delete announcement: {e}')

    return redirect('announcements')


# ─── Change Password (Disabled) ────────────────────────────

@admin_required
def change_password(request):
    """Admin-only view to update admin login credentials and log out all admin devices."""
    db = get_db()
    admin = db.admin.find_one()
    if not admin:
        messages.error(request, 'Admin account not found.')
        return redirect('home')

    current_username = admin.get('username', '')

    if request.method == 'POST':
        current_password = request.POST.get('current_password', '')
        new_username = request.POST.get('username', '').strip()
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not current_password or not check_password(current_password, admin.get('password_hash', '')):
            messages.error(request, 'Current password is incorrect.')
            return render(request, 'core/change_password.html', {'current_username': new_username or current_username})

        if len(new_username) < 3:
            messages.error(request, 'Admin username must be at least 3 characters.')
            return render(request, 'core/change_password.html', {'current_username': new_username})

        if not new_password:
            messages.error(request, 'Please enter a new password.')
            return render(request, 'core/change_password.html', {'current_username': new_username})

        if len(new_password) < 6:
            messages.error(request, 'New password must be at least 6 characters.')
            return render(request, 'core/change_password.html', {'current_username': new_username})

        if new_password != confirm_password:
            messages.error(request, 'New password and confirmation do not match.')
            return render(request, 'core/change_password.html', {'current_username': new_username})

        new_session_version = secrets.token_hex(8)
        db.admin.update_one(
            {'_id': admin['_id']},
            {
                '$set': {
                    'username': new_username,
                    'password_hash': make_password(new_password),
                    'session_version': new_session_version,
                }
            },
        )

        # Immediately disconnect/redirect any open admin WebSocket tabs without touching players
        try:
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(
                    f"chat_{str(admin['_id'])}",
                    {'type': 'force_logout'},
                )
        except Exception:
            pass

        request.session.flush()
        messages.success(request, 'Admin password updated. All admin devices have been logged out — please log in again.')
        return redirect('login')

    return render(request, 'core/change_password.html', {'current_username': current_username})


# ─── Web Push & Service Worker Views ───────────────────────

def service_worker(request):
    """Serve sw.js from root with root scope permission."""
    sw_path = os.path.join(settings.BASE_DIR, 'core', 'static', 'sw.js')
    try:
        with open(sw_path, 'r', encoding='utf-8') as f:
            content = f.read()
    except Exception:
        content = "/* sw.js */"
    response = HttpResponse(content, content_type='application/javascript')
    response['Service-Worker-Allowed'] = '/'
    response['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


@login_required_custom
@require_POST
def save_push_subscription(request):
    """Save or update a client's Web Push subscription."""
    try:
        data = json.loads(request.body.decode('utf-8'))
        subscription = data.get('subscription')
        if not subscription or not subscription.get('endpoint'):
            return JsonResponse({'success': False, 'error': 'Invalid subscription'}, status=400)

        db = get_db()
        user_id = str(request.session.get('user_id'))
        role = request.session.get('role', 'player')

        db.push_subscriptions.update_one(
            {'endpoint': subscription['endpoint']},
            {
                '$set': {
                    'endpoint': subscription['endpoint'],
                    'subscription': subscription,
                    'user_id': user_id,
                    'role': role,
                    'user_agent': request.META.get('HTTP_USER_AGENT', ''),
                    'updated_at': datetime.utcnow()
                }
            },
            upsert=True
        )
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required_custom
@require_POST
def unsubscribe_push(request):
    """Remove a Web Push subscription."""
    try:
        data = json.loads(request.body.decode('utf-8'))
        endpoint = data.get('endpoint')
        if endpoint:
            db = get_db()
            db.push_subscriptions.delete_many({'endpoint': endpoint})
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@login_required_custom
def recent_notifications(request):
    """Return JSON with recent announcements and unread messages for the notification tray."""
    try:
        db = get_db()
        user_id = str(request.session.get('user_id'))

        # Latest 3 announcements
        announcements_cursor = db.announcements.find().sort('created_at', -1).limit(3)
        announcements = []
        for a in announcements_cursor:
            created = a.get('created_at')
            time_str = created.strftime('%b %d, %I:%M %p') if isinstance(created, datetime) else 'Recent'
            announcements.append({
                'id': str(a.get('_id', '')),
                'title': a.get('title', 'Announcement'),
                'content': (a.get('content', '')[:90] + '...') if len(a.get('content', '')) > 90 else a.get('content', ''),
                'time': time_str,
                'image': a.get('image') or None,
            })

        # Recent unread messages
        unread_cursor = db.messages.find({
            'receiver_id': user_id,
            'is_read': False
        }).sort('timestamp', -1).limit(3)

        unread_messages = []
        for m in unread_cursor:
            ts = m.get('timestamp')
            time_str = ts.strftime('%I:%M %p') if isinstance(ts, datetime) else 'Recent'
            sender = None
            sender_id_val = m.get('sender_id')
            if sender_id_val and ObjectId.is_valid(sender_id_val):
                sender = db.users.find_one({'_id': ObjectId(sender_id_val)})
            sender_name = sender.get('full_name') if sender else 'Club Desk'
            unread_messages.append({
                'sender_id': sender_id_val,
                'sender_name': sender_name,
                'message': m.get('message') or 'Sent a photo',
                'time': time_str,
            })

        # Total unread message count
        unread_total = db.messages.count_documents({
            'receiver_id': user_id,
            'is_read': False
        })

        return JsonResponse({
            'success': True,
            'announcements': announcements,
            'unread_messages': unread_messages,
            'unread_total': unread_total
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)
