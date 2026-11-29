import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# Timing thresholds (in seconds)
HEARTBEAT_TIMEOUT = 16.0        # Client sends heartbeat every ~5s
HIDDEN_MOBILE_TIMEOUT = 10.0    # Mobile browser hidden / app switched
HIDDEN_DESKTOP_TIMEOUT = 35.0   # Desktop browser tab minimized/hidden
EXIT_GRACE_SECONDS = 0.8        # Quick offline when user closes tab/browser
NAV_GRACE_SECONDS = 4.0         # Smooth grace when clicking internal links
TYPING_TIMEOUT = 5.0            # Auto-expire typing state

NPT_OFFSET = timedelta(hours=5, minutes=45)


def to_role_datetime(dt, role='player'):
    """Convert a naive UTC datetime to Nepali time (UTC+5:45) for admin, or UTC for players."""
    if not isinstance(dt, datetime):
        return dt
    if (role or '').lower() == 'admin':
        return dt + NPT_OFFSET
    return dt


def format_chat_timestamp(dt, role='player', fmt='%b %d, %I:%M %p', strip_leading_zero=False):
    """Format a UTC datetime for chat views: Nepali time for admin, UTC for players."""
    if not isinstance(dt, datetime):
        return str(dt) if dt is not None else ''
    text = to_role_datetime(dt, role=role).strftime(fmt)
    if strip_leading_zero:
        text = text.lstrip('0')
    return text

_lock = threading.RLock()

# _connections[user_id][client_id] = {
#     'channel_name': str | None,
#     'role': str,
#     'visible': bool,
#     'is_mobile': bool,
#     'last_heartbeat': float,
#     'hidden_since': float | None,
# }
_connections = {}
_user_roles = {}
_online_users = set()
_pending_offline = {}   # uid -> {'at': float, 'grace': float}
_last_visible_at = {}
_last_seen_cache = {}
_typing_state = {}

_sweeper_task = None


def format_iso_utc(dt):
    """Format a naive UTC datetime as an ISO-8601 string with Z suffix."""
    if not isinstance(dt, datetime):
        return ''
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _clear_typing_for_user(uid):
    """Remove any typing state originated by uid (must hold _lock)."""
    for key in [k for k in _typing_state if k[0] == uid]:
        del _typing_state[key]


def _client_hidden_limit(info):
    return HIDDEN_MOBILE_TIMEOUT if info.get('is_mobile') else HIDDEN_DESKTOP_TIMEOUT


def _has_active_client(clients_dict, now):
    """Return True if at least one client is alive and within visibility limits."""
    for info in clients_dict.values():
        if (now - info['last_heartbeat']) > HEARTBEAT_TIMEOUT:
            continue
        if info['visible']:
            return True
        hidden_since = info.get('hidden_since')
        if hidden_since is not None and (now - hidden_since) <= _client_hidden_limit(info):
            return True
    return False


def persist_presence_db(user_id, role, is_online, last_seen=None):
    """Persist online status / last_seen timestamp to MongoDB."""
    try:
        from .db import get_db
        db = get_db()
        dt = last_seen or datetime.utcnow()
        db.user_presence.update_one(
            {'user_id': str(user_id)},
            {'$set': {
                'user_id': str(user_id),
                'role': role,
                'is_online': bool(is_online),
                'last_seen': dt,
                'updated_at': dt,
            }},
            upsert=True,
        )
    except Exception as exc:
        logger.debug(f"Presence DB persist skipped: {exc}")


def persist_presence_bg(user_id, role, is_online, last_seen=None):
    """Persist presence update in a background daemon thread so caller never blocks."""
    t = threading.Thread(
        target=persist_presence_db,
        args=(user_id, role, is_online, last_seen),
        daemon=True,
    )
    t.start()


def register_client(user_id, role, client_id, channel_name=None, visible=True, is_mobile=False):
    """
    Register an active client (WebSocket or HTTP heartbeat) for user_id.
    Returns True if the user just transitioned from offline -> online.
    """
    if not user_id or not client_id:
        return False

    uid = str(user_id)
    now = time.monotonic()

    with _lock:
        _user_roles[uid] = (role or _user_roles.get(uid, 'player')).lower()
        user_clients = _connections.setdefault(uid, {})
        existing = user_clients.get(client_id)
        user_clients[client_id] = {
            'channel_name': channel_name or (existing.get('channel_name') if existing else None),
            'role': _user_roles[uid],
            'visible': bool(visible),
            'is_mobile': bool(is_mobile),
            'last_heartbeat': now,
            'hidden_since': None if visible else now,
        }
        _pending_offline.pop(uid, None)

        became_online = False
        if visible:
            _last_visible_at[uid] = now
            if uid not in _online_users:
                _online_users.add(uid)
                became_online = True

    if became_online:
        persist_presence_bg(uid, _user_roles[uid], True, datetime.utcnow())

    return became_online


def heartbeat(user_id, role, client_id, channel_name=None, visible=True, is_mobile=False):
    """
    Refresh heartbeat for a client.
    Returns True if user transitioned from offline -> online.
    """
    if not user_id or not client_id:
        return False

    uid = str(user_id)
    now = time.monotonic()

    with _lock:
        _user_roles[uid] = (role or _user_roles.get(uid, 'player')).lower()
        user_clients = _connections.setdefault(uid, {})
        existing = user_clients.get(client_id)

        if existing:
            existing['last_heartbeat'] = now
            if channel_name:
                existing['channel_name'] = channel_name
            existing['is_mobile'] = bool(is_mobile)
            existing['visible'] = bool(visible)
            if visible:
                existing['hidden_since'] = None
            elif existing['hidden_since'] is None:
                existing['hidden_since'] = now
        else:
            user_clients[client_id] = {
                'channel_name': channel_name,
                'role': _user_roles[uid],
                'visible': bool(visible),
                'is_mobile': bool(is_mobile),
                'last_heartbeat': now,
                'hidden_since': None if visible else now,
            }

        became_online = False
        if visible:
            _pending_offline.pop(uid, None)
            _last_visible_at[uid] = now
            if uid not in _online_users:
                _online_users.add(uid)
                became_online = True

    if became_online:
        persist_presence_bg(uid, _user_roles[uid], True, datetime.utcnow())

    return became_online


def set_visibility(user_id, role, client_id, visible, is_mobile=False):
    """
    Update visibility state for a client.
    Returns True if user transitioned offline -> online.
    """
    if not user_id or not client_id:
        return False

    uid = str(user_id)
    now = time.monotonic()

    with _lock:
        _user_roles[uid] = (role or _user_roles.get(uid, 'player')).lower()
        user_clients = _connections.setdefault(uid, {})
        info = user_clients.get(client_id)
        if not info:
            if not visible:
                return False
            user_clients[client_id] = {
                'channel_name': None,
                'role': _user_roles[uid],
                'visible': True,
                'is_mobile': bool(is_mobile),
                'last_heartbeat': now,
                'hidden_since': None,
            }
        else:
            info['last_heartbeat'] = now
            info['is_mobile'] = bool(is_mobile)
            info['visible'] = bool(visible)
            if visible:
                info['hidden_since'] = None
            elif info.get('hidden_since') is None:
                info['hidden_since'] = now

        became_online = False
        if visible:
            _pending_offline.pop(uid, None)
            _last_visible_at[uid] = now
            if uid not in _online_users:
                _online_users.add(uid)
                became_online = True

    if became_online:
        persist_presence_bg(uid, _user_roles[uid], True, datetime.utcnow())

    return became_online


def unregister_client(user_id, client_id=None, channel_name=None, mode='exit'):
    """
    Remove a client connection when it closes or sends a leaving beacon.
    mode='nav' gives a 4s grace window for internal page loads.
    mode='exit' gives a 0.8s grace window so closed tabs turn offline almost immediately.
    """
    if not user_id:
        return

    uid = str(user_id)
    now = time.monotonic()
    grace = NAV_GRACE_SECONDS if mode == 'nav' else EXIT_GRACE_SECONDS

    with _lock:
        user_clients = _connections.get(uid)
        if not user_clients:
            if uid in _online_users:
                existing_pending = _pending_offline.get(uid)
                if not existing_pending:
                    _pending_offline[uid] = {'at': now, 'grace': grace}
                elif mode == 'nav':
                    # Preserve longer nav grace if a nav click just happened
                    existing_pending['grace'] = max(existing_pending['grace'], grace)
            return

        if client_id and client_id in user_clients:
            del user_clients[client_id]
        if channel_name:
            for cid in [c for c, i in user_clients.items() if i.get('channel_name') == channel_name]:
                del user_clients[cid]

        if not user_clients:
            _connections.pop(uid, None)
            if uid in _online_users:
                _pending_offline[uid] = {'at': now, 'grace': grace}
        else:
            if not _has_active_client(user_clients, now) and uid in _online_users:
                _pending_offline[uid] = {'at': now, 'grace': grace}


def force_offline(user_id):
    """
    Immediately mark a user offline (used on explicit Logout).
    Returns (was_online, role, last_seen_dt).
    """
    if not user_id:
        return False, 'player', datetime.utcnow()

    uid = str(user_id)
    now_dt = datetime.utcnow()

    with _lock:
        _connections.pop(uid, None)
        _pending_offline.pop(uid, None)
        _last_visible_at.pop(uid, None)
        was_online = uid in _online_users
        _online_users.discard(uid)
        role = _user_roles.get(uid, 'player')
        _last_seen_cache[uid] = now_dt
        _clear_typing_for_user(uid)

    persist_presence_bg(uid, role, False, now_dt)
    return was_online, role, now_dt


def sweep_stale_connections():
    """
    Evict timed-out clients and identify users who transitioned online -> offline.
    Returns list of (user_id, role, last_seen_dt) tuples that went offline.
    """
    now = time.monotonic()
    now_dt = datetime.utcnow()
    went_offline = []

    with _lock:
        # 1. Remove dead/timed-out clients
        for uid in list(_connections.keys()):
            user_clients = _connections[uid]
            stale_cids = [
                cid for cid, info in user_clients.items()
                if (now - info['last_heartbeat']) > HEARTBEAT_TIMEOUT
            ]
            for cid in stale_cids:
                del user_clients[cid]
            if not user_clients:
                del _connections[uid]

        # 2. Check all currently online users
        for uid in list(_online_users):
            user_clients = _connections.get(uid, {})
            if _has_active_client(user_clients, now):
                _pending_offline.pop(uid, None)
                continue

            should_mark_offline = False
            if user_clients:
                all_hidden_expired = all(
                    (not info['visible'])
                    and info.get('hidden_since') is not None
                    and (now - info['hidden_since']) > _client_hidden_limit(info)
                    for info in user_clients.values()
                )
                if all_hidden_expired:
                    pending = _pending_offline.get(uid)
                    if pending:
                        if (now - pending['at']) >= pending['grace']:
                            should_mark_offline = True
                    else:
                        should_mark_offline = True
            else:
                pending = _pending_offline.get(uid)
                if pending is None:
                    _pending_offline[uid] = {'at': now, 'grace': EXIT_GRACE_SECONDS}
                elif (now - pending['at']) >= pending['grace']:
                    should_mark_offline = True

            if should_mark_offline:
                _online_users.discard(uid)
                _pending_offline.pop(uid, None)
                role = _user_roles.get(uid, 'player')
                _last_seen_cache[uid] = now_dt
                _clear_typing_for_user(uid)
                went_offline.append((uid, role, now_dt))

        # 3. Expire stale typing states
        for key in [k for k, ts in _typing_state.items() if (now - ts) > TYPING_TIMEOUT]:
            del _typing_state[key]

    for uid, role, dt in went_offline:
        persist_presence_bg(uid, role, False, dt)

    return went_offline


def is_user_online(user_id):
    """Check if user_id is currently active/online on the website."""
    if not user_id:
        return False
    uid = str(user_id)
    with _lock:
        return uid in _online_users


def get_online_user_ids(role=None):
    """Return a list of currently online user IDs, optionally filtered by role."""
    with _lock:
        if not role:
            return list(_online_users)
        return [uid for uid in _online_users if _user_roles.get(uid) == role]


def set_typing(sender_id, receiver_id, is_typing_flag):
    """Record or clear typing indicator state for (sender_id -> receiver_id)."""
    if not sender_id or not receiver_id:
        return
    key = (str(sender_id), str(receiver_id))
    with _lock:
        if is_typing_flag:
            _typing_state[key] = time.monotonic()
        else:
            _typing_state.pop(key, None)


def is_typing(sender_id, receiver_id):
    """Check whether sender_id is currently typing to receiver_id."""
    if not sender_id or not receiver_id:
        return False
    key = (str(sender_id), str(receiver_id))
    now = time.monotonic()
    with _lock:
        ts = _typing_state.get(key)
        if ts is None:
            return False
        if (now - ts) > TYPING_TIMEOUT:
            del _typing_state[key]
            return False
        return True


def get_last_seen_map(user_ids):
    """
    Return {user_id: iso_utc_string_or_empty} for all requested user_ids.
    Uses in-memory cache first, then falls back to MongoDB user_presence.
    """
    uids = [str(u) for u in user_ids if u]
    if not uids:
        return {}

    result = {}
    missing = []
    with _lock:
        for uid in uids:
            dt = _last_seen_cache.get(uid)
            if dt:
                result[uid] = format_iso_utc(dt)
            else:
                missing.append(uid)

    if missing:
        try:
            from .db import get_db
            db = get_db()
            docs = db.user_presence.find(
                {'user_id': {'$in': missing}},
                {'user_id': 1, 'last_seen': 1}
            )
            with _lock:
                for doc in docs:
                    uid = str(doc.get('user_id', ''))
                    dt = doc.get('last_seen')
                    if uid and isinstance(dt, datetime):
                        _last_seen_cache[uid] = dt
                        result[uid] = format_iso_utc(dt)
        except Exception as exc:
            logger.debug(f"Presence DB lookup skipped: {exc}")

    return result


async def broadcast_presence_change(channel_layer, user_id, role, is_online, last_seen_dt=None):
    """Broadcast online/offline presence transition to appropriate watchers."""
    if not channel_layer or not user_id:
        return

    dt = last_seen_dt or datetime.utcnow()
    payload = {
        'type': 'presence_update',
        'user_id': str(user_id),
        'role': role,
        'is_online': bool(is_online),
        'last_seen_iso': '' if is_online else format_iso_utc(dt),
    }

    try:
        if role == 'admin':
            await channel_layer.group_send('presence_players', payload)
        else:
            await channel_layer.group_send('presence_admins', payload)
    except Exception as exc:
        logger.debug(f"Presence broadcast skipped: {exc}")


def ensure_sweeper_started(channel_layer):
    """Ensure the async background presence sweeper task runs in Daphne's loop."""
    global _sweeper_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    if _sweeper_task is not None and not _sweeper_task.done():
        return

    async def _sweeper_loop():
        while True:
            try:
                await asyncio.sleep(0.8)
                went_offline = sweep_stale_connections()
                for uid, role, dt in went_offline:
                    await broadcast_presence_change(channel_layer, uid, role, False, dt)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug(f"Presence sweeper error: {exc}")

    _sweeper_task = loop.create_task(_sweeper_loop())
