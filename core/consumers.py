import json
import logging
from datetime import datetime
from urllib.parse import parse_qs
from bson import ObjectId
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from . import presence

logger = logging.getLogger(__name__)


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        session = self.scope.get('session', {})
        self.user_id = session.get('user_id')
        self.role = session.get('role')

        if not self.user_id:
            await self.close()
            return

        self.user_id = str(self.user_id)
        self.role = (self.role or 'player').lower()
        if self.role == 'admin':
            sess_version = session.get('admin_session_version', 1)
            is_valid = await self._check_admin_session_version(sess_version)
            if not is_valid:
                await self.close()
                return
        self._leaving_mode = 'exit'

        # Parse client_id, visibility, and mobile hint from query string
        raw_qs = self.scope.get('query_string', b'').decode('utf-8', errors='ignore')
        qs = parse_qs(raw_qs)
        self.client_id = (qs.get('cid') or [self.channel_name])[0]
        visible = (qs.get('visible') or ['1'])[0] != '0'
        self.is_mobile = (qs.get('mobile') or ['0'])[0] == '1'

        # Join personal room and role-based presence watcher group
        self.room_group_name = f'chat_{self.user_id}'
        self.presence_group_name = 'presence_admins' if self.role == 'admin' else 'presence_players'

        await self.channel_layer.group_add(self.room_group_name, self.channel_name)
        await self.channel_layer.group_add(self.presence_group_name, self.channel_name)

        # Start stale-connection / grace-period sweeper
        presence.ensure_sweeper_started(self.channel_layer)

        await self.accept()

        # Register active web presence
        became_online = presence.register_client(
            self.user_id,
            self.role,
            self.client_id,
            self.channel_name,
            visible=visible,
            is_mobile=self.is_mobile,
        )
        if became_online:
            await presence.broadcast_presence_change(
                self.channel_layer, self.user_id, self.role, True
            )

        # Mark any previously undelivered messages to this user as delivered
        await self._deliver_pending_messages()

        # Send immediate snapshot of online/offline status to this client
        snapshot = await self.build_presence_snapshot()
        await self.send(text_data=json.dumps(snapshot))

    async def disconnect(self, close_code):
        if hasattr(self, 'room_group_name'):
            await self.channel_layer.group_discard(self.room_group_name, self.channel_name)
        if hasattr(self, 'presence_group_name'):
            await self.channel_layer.group_discard(self.presence_group_name, self.channel_name)
        if hasattr(self, 'user_id') and self.user_id:
            presence.unregister_client(
                self.user_id,
                getattr(self, 'client_id', None),
                self.channel_name,
                mode=getattr(self, '_leaving_mode', 'exit'),
            )

    async def receive(self, text_data):
        try:
            data = json.loads(text_data)
        except Exception:
            return

        msg_type = data.get('type', 'message')
        cid = data.get('client_id') or getattr(self, 'client_id', self.channel_name)
        is_mob = bool(data.get('is_mobile', getattr(self, 'is_mobile', False)))

        if msg_type == 'heartbeat':
            visible = bool(data.get('visible', True))
            became_online = presence.heartbeat(
                self.user_id, self.role, cid, self.channel_name, visible=visible, is_mobile=is_mob
            )
            if became_online:
                await presence.broadcast_presence_change(
                    self.channel_layer, self.user_id, self.role, True
                )
                await self._deliver_pending_messages()
            return

        if msg_type == 'visibility':
            visible = bool(data.get('visible', True))
            became_online = presence.set_visibility(
                self.user_id, self.role, cid, visible, is_mobile=is_mob
            )
            if became_online:
                await presence.broadcast_presence_change(
                    self.channel_layer, self.user_id, self.role, True
                )
                await self._deliver_pending_messages()
            return

        if msg_type in ('leaving', 'leaving_exit', 'leaving_nav'):
            mode = 'nav' if (msg_type == 'leaving_nav' or data.get('mode') == 'nav') else 'exit'
            self._leaving_mode = mode
            presence.unregister_client(self.user_id, cid, self.channel_name, mode=mode)
            return

        if msg_type == 'typing':
            receiver_id = str(data.get('receiver_id', '')).strip()
            is_typing = bool(data.get('is_typing', False))
            if not receiver_id or receiver_id == self.user_id:
                return
            presence.set_typing(self.user_id, receiver_id, is_typing)
            await self.channel_layer.group_send(
                f'chat_{receiver_id}',
                {
                    'type': 'chat_typing',
                    'sender_id': self.user_id,
                    'receiver_id': receiver_id,
                    'is_typing': is_typing,
                }
            )
            return

        if msg_type == 'mark_read':
            sender_id = str(data.get('sender_id', '')).strip()
            if not sender_id:
                return
            read_ids = await self.mark_messages_read(sender_id)
            if read_ids:
                await self.channel_layer.group_send(
                    f'chat_{sender_id}',
                    {
                        'type': 'chat_read',
                        'reader_id': self.user_id,
                        'message_ids': read_ids,
                    }
                )
            await self.channel_layer.group_send(
                f'chat_{self.user_id}',
                {
                    'type': 'unread_sync',
                    'sender_id': sender_id,
                }
            )
            return

        if msg_type == 'ack_delivered':
            sender_id = str(data.get('sender_id', '')).strip()
            msg_id = str(data.get('msg_id', '')).strip()
            if not sender_id or not msg_id:
                return
            if await self.mark_single_delivered(msg_id, sender_id):
                await self.channel_layer.group_send(
                    f'chat_{sender_id}',
                    {
                        'type': 'chat_delivered',
                        'receiver_id': self.user_id,
                        'message_ids': [msg_id],
                    }
                )
            return

        # Standard direct text message fallback over WebSocket
        message = data.get('message', '').strip()
        receiver_id = str(data.get('receiver_id', '')).strip()
        if not message or not receiver_id:
            return

        receiver_online = presence.is_user_online(receiver_id)
        msg_data = await self.save_message(message, receiver_id, receiver_online)
        if not msg_data:
            return

        presence.set_typing(self.user_id, receiver_id, False)
        status = 'delivered' if receiver_online else 'sent'
        receiver_role = 'player' if self.role == 'admin' else 'admin'

        await self.channel_layer.group_send(
            f'chat_{receiver_id}',
            {
                'type': 'chat_message',
                'message': message,
                'image': '',
                'sender_id': self.user_id,
                'receiver_id': receiver_id,
                'timestamp': msg_data[f'timestamp_{receiver_role}'],
                'msg_id': msg_data['id'],
                'is_delivered': receiver_online,
                'is_read': False,
                'status': status,
            }
        )

        await self.send(text_data=json.dumps({
            'type': 'sent',
            'message': message,
            'image': '',
            'sender_id': self.user_id,
            'receiver_id': receiver_id,
            'timestamp': msg_data[f'timestamp_{self.role}'],
            'msg_id': msg_data['id'],
            'is_delivered': receiver_online,
            'is_read': False,
            'status': status,
        }))

    async def _deliver_pending_messages(self):
        """Mark pending messages for this user as delivered and notify senders."""
        delivered_map = await self.mark_pending_delivered()
        for sender_id, msg_ids in delivered_map.items():
            await self.channel_layer.group_send(
                f'chat_{sender_id}',
                {
                    'type': 'chat_delivered',
                    'receiver_id': self.user_id,
                    'message_ids': msg_ids,
                }
            )

    # ─── Channel Layer Event Handlers ──────────────────────────

    async def chat_message(self, event):
        img = event.get('image_url') or event.get('image') or ''
        await self.send(text_data=json.dumps({
            'type': 'received',
            'message': event.get('message', ''),
            'image': img,
            'image_url': img,
            'sender_id': event['sender_id'],
            'sender_name': event.get('sender_name', ''),
            'receiver_id': event['receiver_id'],
            'timestamp': event['timestamp'],
            'msg_id': event.get('msg_id', ''),
            'is_delivered': event.get('is_delivered', True),
            'is_read': event.get('is_read', False),
            'status': event.get('status', 'delivered'),
        }))

    async def chat_message_sent(self, event):
        img = event.get('image_url') or event.get('image') or ''
        await self.send(text_data=json.dumps({
            'type': 'sent',
            'message': event.get('message', ''),
            'image': img,
            'image_url': img,
            'sender_id': event['sender_id'],
            'sender_name': event.get('sender_name', ''),
            'receiver_id': event['receiver_id'],
            'timestamp': event['timestamp'],
            'msg_id': event.get('msg_id', ''),
            'temp_id': event.get('temp_id', ''),
            'is_delivered': event.get('is_delivered', False),
            'is_read': event.get('is_read', False),
            'status': event.get('status', 'sent'),
        }))

    async def chat_typing(self, event):
        await self.send(text_data=json.dumps({
            'type': 'typing',
            'sender_id': event['sender_id'],
            'receiver_id': event['receiver_id'],
            'is_typing': bool(event.get('is_typing', False)),
        }))

    async def chat_delivered(self, event):
        await self.send(text_data=json.dumps({
            'type': 'delivered',
            'receiver_id': event['receiver_id'],
            'message_ids': event.get('message_ids', []),
        }))

    async def chat_read(self, event):
        await self.send(text_data=json.dumps({
            'type': 'read',
            'reader_id': event['reader_id'],
            'message_ids': event.get('message_ids', []),
        }))

    async def presence_update(self, event):
        await self.send(text_data=json.dumps({
            'type': 'presence_update',
            'user_id': event['user_id'],
            'role': event.get('role', ''),
            'is_online': bool(event.get('is_online', False)),
            'last_seen_iso': event.get('last_seen_iso', ''),
        }))

    async def force_logout(self, event):
        await self.send(text_data=json.dumps({'type': 'force_logout'}))
        await self.close()

    @database_sync_to_async
    def _check_admin_session_version(self, sess_version):
        from .db import get_db
        try:
            db = get_db()
            admin = db.admin.find_one({}, {'session_version': 1})
            if not admin:
                return False
            return sess_version == admin.get('session_version', 1)
        except Exception:
            return True

    async def unread_sync(self, event):
        await self.send(text_data=json.dumps({
            'type': 'unread_sync',
            'sender_id': event.get('sender_id', ''),
        }))

    # ─── Database Helpers ──────────────────────────────────────

    @database_sync_to_async
    def save_message(self, message, receiver_id, is_delivered=False):
        from .db import get_db
        db = get_db()

        if self.role == 'player':
            admin = db.admin.find_one()
            if not admin or str(admin['_id']) != receiver_id:
                return None
        else:
            try:
                player = db.players.find_one({'_id': ObjectId(receiver_id)})
                if not player:
                    return None
            except Exception:
                return None

        now = datetime.utcnow()
        msg_doc = {
            'sender_id': self.user_id,
            'receiver_id': receiver_id,
            'message': message,
            'timestamp': now,
            'is_delivered': bool(is_delivered),
            'delivered_at': now if is_delivered else None,
            'is_read': False,
            'read_at': None,
        }
        result = db.messages.insert_one(msg_doc)
        return {
            'id': str(result.inserted_id),
            'timestamp_admin': presence.format_chat_timestamp(now, role='admin'),
            'timestamp_player': presence.format_chat_timestamp(now, role='player'),
        }

    @database_sync_to_async
    def mark_pending_delivered(self):
        from .db import get_db
        db = get_db()
        now = datetime.utcnow()
        pending = list(db.messages.find(
            {
                'receiver_id': self.user_id,
                'is_delivered': {'$ne': True},
                'is_read': False,
            },
            {'_id': 1, 'sender_id': 1}
        ))
        if not pending:
            return {}

        oid_list = [m['_id'] for m in pending]
        db.messages.update_many(
            {'_id': {'$in': oid_list}},
            {'$set': {'is_delivered': True, 'delivered_at': now}}
        )
        by_sender = {}
        for m in pending:
            sid = str(m.get('sender_id', ''))
            if sid:
                by_sender.setdefault(sid, []).append(str(m['_id']))
        return by_sender

    @database_sync_to_async
    def mark_single_delivered(self, msg_id, sender_id):
        from .db import get_db
        if not ObjectId.is_valid(msg_id):
            return False
        db = get_db()
        now = datetime.utcnow()
        res = db.messages.update_one(
            {
                '_id': ObjectId(msg_id),
                'sender_id': sender_id,
                'receiver_id': self.user_id,
                'is_delivered': {'$ne': True},
            },
            {'$set': {'is_delivered': True, 'delivered_at': now}}
        )
        return res.modified_count > 0

    @database_sync_to_async
    def mark_messages_read(self, sender_id):
        from .db import get_db
        db = get_db()
        now = datetime.utcnow()
        unread = list(db.messages.find(
            {'sender_id': sender_id, 'receiver_id': self.user_id, 'is_read': False},
            {'_id': 1}
        ))
        if not unread:
            return []

        oid_list = [m['_id'] for m in unread]
        db.messages.update_many(
            {'_id': {'$in': oid_list}},
            {'$set': {'is_read': True, 'is_delivered': True, 'read_at': now}}
        )
        db.messages.update_many(
            {'_id': {'$in': oid_list}, 'delivered_at': None},
            {'$set': {'delivered_at': now}}
        )
        return [str(oid) for oid in oid_list]

    @database_sync_to_async
    def build_presence_snapshot(self):
        from .db import get_db
        db = get_db()
        users_map = {}

        if self.role == 'admin':
            player_ids = [str(p['_id']) for p in db.players.find({}, {'_id': 1})]
            online_set = set(presence.get_online_user_ids(role='player'))
            last_seen_map = presence.get_last_seen_map(player_ids)
            for pid in player_ids:
                is_on = pid in online_set
                users_map[pid] = {
                    'is_online': is_on,
                    'last_seen_iso': '' if is_on else last_seen_map.get(pid, ''),
                }
        else:
            admin = db.admin.find_one({}, {'_id': 1})
            if admin:
                aid = str(admin['_id'])
                is_on = presence.is_user_online(aid)
                last_seen_map = presence.get_last_seen_map([aid])
                users_map[aid] = {
                    'is_online': is_on,
                    'last_seen_iso': '' if is_on else last_seen_map.get(aid, ''),
                }

        return {
            'type': 'presence_snapshot',
            'users': users_map,
        }
