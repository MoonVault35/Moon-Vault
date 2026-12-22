/* ═══════════════════════════════════════════════════════════
   MoonVault FC - Real-Time Web Presence & Global Socket Client
   - Tracks active website presence (Online green / Offline grey)
   - Distinguishes internal navigation from tab/browser exit
   - Includes HTTP heartbeat fallback when WebSockets are blocked
   - Shares single WebSocket across Chat, Unread Badges & Toasts
   ═══════════════════════════════════════════════════════════ */

(function () {
    'use strict';

    function getCsrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content && meta.content !== 'NOTPROVIDED') {
            return meta.content;
        }
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        if (match) return decodeURIComponent(match[1]);
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : '';
    }

    // Format UTC ISO timestamp into user's local device timezone
    window.formatLastSeen = function (isoStr) {
        if (!isoStr) return '';
        const date = new Date(isoStr);
        if (isNaN(date.getTime())) return '';

        const now = new Date();
        const diffSec = Math.max(0, Math.floor((now.getTime() - date.getTime()) / 1000));

        if (diffSec < 60) return 'Last seen just now';
        if (diffSec < 3600) {
            const mins = Math.floor(diffSec / 60);
            return 'Last seen ' + mins + 'm ago';
        }

        const timeStr = date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
        const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
        const target = new Date(date.getFullYear(), date.getMonth(), date.getDate());
        const dayDiff = Math.round((today.getTime() - target.getTime()) / 86400000);

        if (dayDiff === 0) return 'Last seen today at ' + timeStr;
        if (dayDiff === 1) return 'Last seen yesterday at ' + timeStr;

        const dateStr = date.toLocaleDateString([], { month: 'short', day: 'numeric' });
        return 'Last seen ' + dateStr + ', ' + timeStr;
    };

    function updateNavBadgesDOM(total) {
        const count = Number(total) || 0;

        const topChatLink = document.querySelector('.top-navbar-links a[href*="/chat"]');
        if (topChatLink) {
            let badge = topChatLink.querySelector('.nav-badge');
            if (count > 0) {
                if (!badge) {
                    badge = document.createElement('span');
                    badge.className = 'nav-badge';
                    topChatLink.appendChild(badge);
                }
                badge.textContent = count;
            } else if (badge) {
                badge.remove();
            }
        }

        const drawerChatLink = document.querySelector('.sidebar-nav a[href*="/chat"]');
        if (drawerChatLink) {
            let badge = drawerChatLink.querySelector('.badge');
            if (count > 0) {
                if (!badge) {
                    badge = document.createElement('span');
                    badge.className = 'badge';
                    drawerChatLink.appendChild(badge);
                }
                badge.textContent = count;
            } else if (badge) {
                badge.remove();
            }
        }

        const bottomIconWrap = document.querySelector('.mobile-bottom-nav a[href*="/chat"] .bottom-nav-icon-wrap');
        if (bottomIconWrap) {
            let badge = bottomIconWrap.querySelector('.bottom-nav-badge');
            if (count > 0) {
                if (!badge) {
                    badge = document.createElement('span');
                    badge.className = 'bottom-nav-badge';
                    bottomIconWrap.appendChild(badge);
                }
                badge.textContent = count;
            } else if (badge) {
                badge.remove();
            }
        }

        if (typeof window.updateAppBadge === 'function') {
            window.updateAppBadge(count);
        }
    }

    window.refreshGlobalUnreadBadges = function () {
        return fetch('/chat/unread-counts/', { credentials: 'same-origin' })
            .then(r => (r.ok ? r.json() : null))
            .then(data => {
                if (data && typeof data.total === 'number') {
                    updateNavBadgesDOM(data.total);
                }
                return data;
            })
            .catch(() => null);
    };

    function initPresence() {
        if (window.MoonVaultWS) return;

        const userId = document.body ? document.body.dataset.userId : '';
        const userRole = (document.body ? document.body.dataset.userRole : '') || 'player';
        if (!userId) return; // Unauthenticated pages

        const isMobile = (
            /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent) ||
            (window.matchMedia && window.matchMedia('(pointer: coarse)').matches)
        );
        const clientId = 'c_' + Date.now() + '_' + Math.random().toString(36).slice(2, 10);

        let ws = null;
        let heartbeatTimer = null;
        let reconnectTimer = null;
        let reconnectDelay = 1200;
        let isLeaving = false;
        let leavingSent = false;
        let pendingInternalNav = false;
        let navResetTimer = null;

        const listeners = new Set();
        const statusListeners = new Set();

        const api = {
            clientId: clientId,
            userId: userId,
            userRole: userRole,
            isMobile: isMobile,
            isConnected: false,
            activeChatPartnerId: null,
            presenceMap: {},

            markInternalNavigation: function () {
                pendingInternalNav = true;
                if (navResetTimer) clearTimeout(navResetTimer);
                navResetTimer = setTimeout(function () {
                    pendingInternalNav = false;
                }, 4000);
            },

            send: function (payload) {
                if (ws && ws.readyState === WebSocket.OPEN) {
                    try {
                        ws.send(JSON.stringify(payload));
                        return true;
                    } catch (e) {
                        return false;
                    }
                }
                return false;
            },

            onMessage: function (fn) {
                if (typeof fn !== 'function') return function () {};
                listeners.add(fn);
                if (Object.keys(api.presenceMap).length > 0) {
                    try {
                        fn({ type: 'presence_snapshot', users: api.presenceMap });
                    } catch (e) {}
                }
                return function () {
                    listeners.delete(fn);
                };
            },

            onStatusChange: function (fn) {
                if (typeof fn !== 'function') return function () {};
                statusListeners.add(fn);
                try {
                    fn(api.isConnected);
                } catch (e) {}
                return function () {
                    statusListeners.delete(fn);
                };
            }
        };

        window.MoonVaultWS = api;

        function sendHttpPresence(action, visible) {
            const token = getCsrfToken();
            const fd = new FormData();
            if (token) fd.append('csrfmiddlewaretoken', token);
            fd.append('action', action);
            fd.append('client_id', clientId);
            fd.append('visible', visible ? '1' : '0');
            fd.append('is_mobile', isMobile ? '1' : '0');

            if ((action === 'leaving_exit' || action === 'leaving_nav') && navigator.sendBeacon) {
                try {
                    if (navigator.sendBeacon('/api/presence/beacon/', fd)) return;
                } catch (e) {}
            }

            fetch('/api/presence/beacon/', {
                method: 'POST',
                body: fd,
                credentials: 'same-origin',
                keepalive: action.indexOf('leaving') === 0
            }).catch(() => {});
        }

        function notifyStatus(connected) {
            api.isConnected = connected;
            statusListeners.forEach(fn => {
                try {
                    fn(connected);
                } catch (e) {}
            });
        }

        function sendPresenceHeartbeat() {
            const visible = document.visibilityState === 'visible';
            if (!visible && isMobile) return; // Mobile hidden should time out unless returned

            if (api.isConnected) {
                api.send({
                    type: 'heartbeat',
                    client_id: clientId,
                    visible: visible,
                    is_mobile: isMobile
                });
            } else {
                sendHttpPresence('heartbeat', visible);
            }
        }

        function startHeartbeat() {
            stopHeartbeat();
            heartbeatTimer = setInterval(sendPresenceHeartbeat, 4500);
        }

        function stopHeartbeat() {
            if (heartbeatTimer) {
                clearInterval(heartbeatTimer);
                heartbeatTimer = null;
            }
        }

        function connect() {
            if (isLeaving) return;
            if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
                return;
            }

            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const isVisible = document.visibilityState === 'visible' ? '1' : '0';
            const mobFlag = isMobile ? '1' : '0';
            const wsUrl = protocol + '//' + window.location.host + '/ws/chat/?cid=' + encodeURIComponent(clientId) + '&visible=' + isVisible + '&mobile=' + mobFlag;

            try {
                ws = new WebSocket(wsUrl);
            } catch (e) {
                notifyStatus(false);
                scheduleReconnect();
                return;
            }

            ws.onopen = function () {
                reconnectDelay = 1200;
                notifyStatus(true);
                startHeartbeat();
            };

            ws.onmessage = function (e) {
                let data;
                try {
                    data = JSON.parse(e.data);
                } catch (err) {
                    return;
                }

                if (data.type === 'force_logout') {
                    window.location.href = '/login/';
                    return;
                }

                if (data.type === 'presence_snapshot' && data.users) {
                    api.presenceMap = Object.assign({}, api.presenceMap, data.users);
                } else if (data.type === 'presence_update' && data.user_id) {
                    api.presenceMap[data.user_id] = {
                        is_online: Boolean(data.is_online),
                        last_seen_iso: data.last_seen_iso || ''
                    };
                } else if (data.type === 'received') {
                    const viewingActiveChat = (
                        api.activeChatPartnerId &&
                        api.activeChatPartnerId === data.sender_id &&
                        document.visibilityState === 'visible'
                    );

                    if (!viewingActiveChat) {
                        if (data.msg_id && data.sender_id) {
                            api.send({
                                type: 'ack_delivered',
                                sender_id: data.sender_id,
                                msg_id: data.msg_id
                            });
                        }
                        window.refreshGlobalUnreadBadges();

                        if (typeof window.showWebToast === 'function') {
                            const targetUrl = userRole === 'admin'
                                ? '/chat/?player=' + encodeURIComponent(data.sender_id)
                                : '/chat/';
                            window.showWebToast({
                                title: '💬 ' + (data.sender_name || (userRole === 'admin' ? 'Player Message' : 'MoonVault Support')),
                                body: data.message || '📷 Sent a photo',
                                url: targetUrl,
                                type: 'chat',
                                sound: true
                            });
                        }
                    }
                } else if (data.type === 'unread_sync') {
                    window.refreshGlobalUnreadBadges();
                }

                listeners.forEach(fn => {
                    try {
                        fn(data);
                    } catch (err) {
                        console.error('Chat socket listener error:', err);
                    }
                });
            };

            ws.onclose = function () {
                notifyStatus(false);
                if (!isLeaving) {
                    scheduleReconnect();
                }
            };

            ws.onerror = function () {
                notifyStatus(false);
            };
        }

        function scheduleReconnect() {
            if (isLeaving || reconnectTimer) return;
            reconnectTimer = setTimeout(function () {
                reconnectTimer = null;
                reconnectDelay = Math.min(reconnectDelay * 1.4, 8000);
                connect();
            }, reconnectDelay);
        }

        // Detect clicks on internal MoonVault links vs external links / logout / exit
        document.addEventListener('click', function (e) {
            const link = e.target && e.target.closest ? e.target.closest('a[href]') : null;
            if (!link) return;
            if (link.hasAttribute('download') || (link.target && link.target !== '_self')) return;

            const rawHref = link.getAttribute('href') || '';
            if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('mailto:') || rawHref.startsWith('tel:') || rawHref.startsWith('javascript:')) {
                return;
            }
            if (rawHref.indexOf('/logout') !== -1) {
                pendingInternalNav = false;
                return;
            }
            try {
                const parsed = new URL(link.href, window.location.href);
                if (parsed.origin === window.location.origin) {
                    api.markInternalNavigation();
                }
            } catch (err) {}
        }, true);

        document.addEventListener('submit', function (e) {
            const form = e.target;
            if (!form || !form.tagName) return;
            const action = form.getAttribute('action') || window.location.href;
            if (action.indexOf('/logout') === -1) {
                api.markInternalNavigation();
            }
        }, true);

        function handlePageExit() {
            if (leavingSent) return;
            leavingSent = true;
            isLeaving = true;
            stopHeartbeat();
            if (reconnectTimer) {
                clearTimeout(reconnectTimer);
                reconnectTimer = null;
            }

            const leavingAction = pendingInternalNav ? 'leaving_nav' : 'leaving_exit';
            if (ws && ws.readyState === WebSocket.OPEN) {
                try {
                    ws.send(JSON.stringify({ type: leavingAction, client_id: clientId }));
                    ws.close(1000, leavingAction);
                } catch (e) {}
            }
            sendHttpPresence(leavingAction, false);
        }

        document.addEventListener('visibilitychange', function () {
            const visible = document.visibilityState === 'visible';
            if (visible) {
                isLeaving = false;
                leavingSent = false;
                if (!ws || ws.readyState >= WebSocket.CLOSING) {
                    connect();
                    sendHttpPresence('visibility', true);
                } else {
                    api.send({ type: 'visibility', client_id: clientId, visible: true, is_mobile: isMobile });
                    api.send({ type: 'heartbeat', client_id: clientId, visible: true, is_mobile: isMobile });
                }
            } else {
                if (api.isConnected) {
                    api.send({ type: 'visibility', client_id: clientId, visible: false, is_mobile: isMobile });
                } else {
                    sendHttpPresence('visibility', false);
                }
            }
        });

        window.addEventListener('focus', function () {
            if (document.visibilityState === 'visible') {
                isLeaving = false;
                leavingSent = false;
                if (!ws || ws.readyState >= WebSocket.CLOSING) {
                    connect();
                } else {
                    api.send({ type: 'visibility', client_id: clientId, visible: true, is_mobile: isMobile });
                }
            }
        });

        window.addEventListener('pageshow', function (e) {
            if (e.persisted || isLeaving) {
                isLeaving = false;
                leavingSent = false;
                pendingInternalNav = false;
                connect();
                sendHttpPresence('heartbeat', document.visibilityState === 'visible');
                startHeartbeat();
            }
        });

        window.addEventListener('pagehide', handlePageExit);

        // Start global connection + heartbeat immediately
        connect();
        startHeartbeat();
        setTimeout(function () {
            if (!api.isConnected && document.visibilityState === 'visible') {
                sendHttpPresence('heartbeat', true);
            }
        }, 1000);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initPresence);
    } else {
        initPresence();
    }
})();
