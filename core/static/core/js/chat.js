/* ═══════════════════════════════════════════════════════════
   MoonVault FC - Professional Real-Time Chat System
   Supports: Real-time Online/Offline Presence, Sent/Delivered/Seen
   Receipts, Live Typing Indicators, Image Attachments,
   Clipboard Paste (Ctrl+V), Drag & Drop, Lightbox Viewer & Mobile UI
   ═══════════════════════════════════════════════════════════ */

document.addEventListener('DOMContentLoaded', function () {
    const chatMessages = document.getElementById('chat-messages');
    const chatForm = document.getElementById('chat-form');
    const messageInput = document.getElementById('message-input');
    const receiverIdInput = document.getElementById('receiver-id');
    const chatImageInput = document.getElementById('chat-image-input');
    const chatAttachLabel = document.getElementById('chat-attach-label');
    const stagingTray = document.getElementById('attachment-staging');
    const stagingThumb = document.getElementById('staging-thumb');
    const stagingFilename = document.getElementById('staging-filename');
    const stagingRemoveBtn = document.getElementById('staging-remove-btn');
    const chatSendBtn = document.getElementById('chat-send-btn');
    const typingIndicator = document.getElementById('chat-typing-indicator');
    const headerStatusEl = document.getElementById('header-presence-status');
    const headerDotEl = document.getElementById('header-presence-dot');
    const onlineCountBadge = document.getElementById('chat-online-count');
    const playerListEl = document.getElementById('player-list');

    const receiverId = receiverIdInput ? receiverIdInput.value : '';
    const hasActiveChat = Boolean(chatForm && receiverId);

    const STATUS_RANK = { sending: 0, sent: 1, delivered: 2, seen: 3 };
    const earlyStatusReceipts = {};
    const partnerPresence = {}; // user_id -> { is_online, last_seen_iso, is_typing }
    const sidebarTypingTimers = {};

    let stagedFile = null;
    let isSubmitting = false;
    let wsConnected = false;
    let pollInterval = null;
    let activeTypingHideTimer = null;
    let typingStopTimeout = null;
    let lastTypingSentAt = 0;
    let currentlyTyping = false;

    // Inform global socket module which conversation is currently open
    if (window.MoonVaultWS) {
        window.MoonVaultWS.activeChatPartnerId = hasActiveChat ? receiverId : null;
    }

    // ─── Helpers ──────────────────────────────────────────────
    function getCsrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content && meta.content !== 'NOTPROVIDED') return meta.content;
        const cookies = document.cookie.split(';');
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.startsWith('csrftoken=')) {
                return decodeURIComponent(cookie.substring('csrftoken='.length));
            }
        }
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        return input ? input.value : '';
    }

    function escapeHtml(text) {
        if (!text) return '';
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    function linkifyMessage(text) {
        if (!text) return '';
        const str = String(text);
        const urlRegex = /(https?:\/\/[^\s<>"{}|\\^`]+|www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+[^\s<>"{}|\\^`]*)/gi;
        const trailingPunct = /[.,!?;:'"]/;
        const parts = [];
        let lastIdx = 0;
        let match;

        while ((match = urlRegex.exec(str)) !== null) {
            const start = match.index;
            let rawUrl = match[0];
            const prevChar = start > 0 ? str[start - 1] : '';

            if (/^www\./i.test(rawUrl)) {
                if (prevChar && /[a-zA-Z0-9_@.-]/.test(prevChar)) {
                    continue;
                }
            } else if (prevChar && /[a-zA-Z0-9_]/.test(prevChar)) {
                continue;
            }

            // Trim trailing sentence punctuation while preserving balanced parentheses/brackets
            while (rawUrl.length > 0) {
                const lastCh = rawUrl[rawUrl.length - 1];
                if (trailingPunct.test(lastCh)) {
                    rawUrl = rawUrl.slice(0, -1);
                } else if (lastCh === ')' && (rawUrl.split(')').length - 1) > (rawUrl.split('(').length - 1)) {
                    rawUrl = rawUrl.slice(0, -1);
                } else if (lastCh === ']' && (rawUrl.split(']').length - 1) > (rawUrl.split('[').length - 1)) {
                    rawUrl = rawUrl.slice(0, -1);
                } else {
                    break;
                }
            }

            if (!rawUrl || /^(https?:\/\/|www\.)$/i.test(rawUrl)) {
                continue;
            }

            const href = /^https?:\/\//i.test(rawUrl) ? rawUrl : 'https://' + rawUrl;
            if (!/^https?:\/\/[a-zA-Z0-9.-]/i.test(href)) {
                continue;
            }

            if (start > lastIdx) {
                parts.push(escapeHtml(str.slice(lastIdx, start)));
            }

            parts.push(
                '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener noreferrer" class="chat-link">' +
                escapeHtml(rawUrl) +
                '</a>'
            );
            lastIdx = start + rawUrl.length;
        }

        if (lastIdx < str.length) {
            parts.push(escapeHtml(str.slice(lastIdx)));
        }

        return parts.join('');
    }

    const currentUserRole = (
        (typeof window.CHAT_USER_ROLE !== 'undefined' && window.CHAT_USER_ROLE) ||
        (document.body ? document.body.dataset.userRole : '') ||
        'player'
    ).toLowerCase();

    function formatTimeNow() {
        const now = new Date();
        // Admin sees Nepali Time (UTC+5:45); players see UTC
        const offsetMs = currentUserRole === 'admin' ? ((5 * 60 + 45) * 60 * 1000) : 0;
        const shifted = new Date(now.getTime() + offsetMs);
        const hours24 = shifted.getUTCHours();
        const minutes = String(shifted.getUTCMinutes()).padStart(2, '0');
        const ampm = hours24 >= 12 ? 'PM' : 'AM';
        const hours12 = hours24 % 12 || 12;
        return hours12 + ':' + minutes + ' ' + ampm;
    }

    function scrollToBottom(smooth = false) {
        if (!chatMessages) return;
        if (smooth) {
            chatMessages.scrollTo({ top: chatMessages.scrollHeight, behavior: 'smooth' });
        } else {
            chatMessages.scrollTop = chatMessages.scrollHeight;
        }
    }

    function isNearBottom() {
        if (!chatMessages) return true;
        return (chatMessages.scrollHeight - chatMessages.scrollTop - chatMessages.clientHeight) < 140;
    }

    function getMediaUrl(url) {
        if (!url) return '';
        const trimmed = String(url).trim();
        if (!trimmed) return '';
        if (
            trimmed.startsWith('blob:') ||
            trimmed.startsWith('data:') ||
            trimmed.startsWith('http://') ||
            trimmed.startsWith('https://') ||
            trimmed.startsWith('/')
        ) {
            return trimmed;
        }
        return '/media/' + trimmed;
    }

    function getStatusSvg(status) {
        if (status === 'sending') {
            return '<svg xmlns="http://www.w3.org/2000/svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>';
        }
        if (status === 'delivered' || status === 'seen') {
            return '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 7 17l-5-5"/><path d="m22 10-7.5 7.5L13 16"/></svg>';
        }
        return '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>';
    }

    function getStatusTitle(status) {
        if (status === 'seen') return 'Seen';
        if (status === 'delivered') return 'Delivered';
        if (status === 'sending') return 'Sending...';
        return 'Sent';
    }

    // ─── Latest Receipt Label ("Sent" / "Delivered" / "Seen") ─
    function refreshLatestReceiptLabel() {
        if (!chatMessages) return;
        const oldLabel = document.getElementById('latest-sent-receipt');
        if (oldLabel) oldLabel.remove();

        const sentBubbles = chatMessages.querySelectorAll('.chat-bubble.chat-bubble-sent');
        if (!sentBubbles.length) return;

        const lastSent = sentBubbles[sentBubbles.length - 1];
        const status = lastSent.getAttribute('data-status') || 'sent';

        const caption = document.createElement('div');
        caption.id = 'latest-sent-receipt';
        caption.className = 'chat-receipt-caption status-' + status;
        caption.innerHTML =
            '<span class="receipt-caption-text">' + getStatusTitle(status) + '</span>';

        lastSent.insertAdjacentElement('afterend', caption);
    }

    function updateBubbleStatus(bubble, newStatus) {
        if (!bubble || !newStatus) return;
        const currentStatus = bubble.getAttribute('data-status') || 'sent';
        if ((STATUS_RANK[newStatus] ?? 0) <= (STATUS_RANK[currentStatus] ?? 0)) {
            return;
        }

        bubble.setAttribute('data-status', newStatus);
        const iconWrap = bubble.querySelector('.chat-status-icon');
        if (iconWrap) {
            iconWrap.setAttribute('data-status', newStatus);
            iconWrap.setAttribute('title', getStatusTitle(newStatus));
            iconWrap.classList.remove('sending', 'sent', 'delivered', 'read');
            iconWrap.classList.add(newStatus === 'seen' ? 'read' : newStatus);
            iconWrap.innerHTML = getStatusSvg(newStatus);
        }
        refreshLatestReceiptLabel();
    }

    function upgradeSentBubbles(messageIds, targetStatus) {
        if (!chatMessages) return;
        const targetRank = STATUS_RANK[targetStatus] ?? 1;

        if (Array.isArray(messageIds) && messageIds.length > 0) {
            messageIds.forEach(mid => {
                const sid = String(mid);
                if (!earlyStatusReceipts[sid] || STATUS_RANK[earlyStatusReceipts[sid]] < targetRank) {
                    earlyStatusReceipts[sid] = targetStatus;
                }
                const bubble = chatMessages.querySelector('.chat-bubble-sent[data-msg-id="' + sid + '"]');
                if (bubble) {
                    updateBubbleStatus(bubble, targetStatus);
                }
            });
        } else {
            // Upgrade all eligible outgoing bubbles if exact IDs weren't specified
            chatMessages.querySelectorAll('.chat-bubble-sent').forEach(bubble => {
                const cur = bubble.getAttribute('data-status') || 'sent';
                if (cur !== 'sending' && (STATUS_RANK[cur] ?? 0) < targetRank) {
                    updateBubbleStatus(bubble, targetStatus);
                }
            });
        }
    }

    // ─── Presence UI Updates (Dots, Header Status, Online Count) ──
    function updateOnlineCountBadge() {
        if (!onlineCountBadge) return;
        const dots = document.querySelectorAll('#player-list [data-presence-dot]');
        let onlineCount = 0;
        dots.forEach(dot => {
            if (dot.classList.contains('status-dot-online')) {
                onlineCount++;
            }
        });
        onlineCountBadge.textContent = onlineCount + ' Online';
    }

    function applyHeaderStatus(userId) {
        if (!headerStatusEl) return;
        const headerUid = headerStatusEl.getAttribute('data-user-id');
        if (!headerUid || (userId && userId !== headerUid)) return;

        const state = partnerPresence[headerUid] || {
            is_online: headerStatusEl.getAttribute('data-online') === 'true',
            last_seen_iso: headerStatusEl.getAttribute('data-last-seen') || '',
            is_typing: headerStatusEl.classList.contains('is-typing')
        };

        const statusTextEl = headerStatusEl.querySelector('.header-status-text');
        const subtitle = headerStatusEl.getAttribute('data-subtitle') || '';

        // Update avatar dot
        if (headerDotEl) {
            headerDotEl.classList.toggle('status-dot-online', Boolean(state.is_online));
            headerDotEl.classList.toggle('status-dot-offline', !state.is_online);
            headerDotEl.setAttribute('title', state.is_online ? 'Active now' : 'Offline');
        }

        headerStatusEl.classList.remove('is-online', 'is-offline', 'is-typing');

        if (state.is_typing) {
            headerStatusEl.classList.add('is-typing');
            if (statusTextEl) {
                statusTextEl.textContent = 'typing...';
            }
            return;
        }

        if (state.is_online) {
            headerStatusEl.classList.add('is-online');
            headerStatusEl.setAttribute('data-online', 'true');
            if (statusTextEl) {
                statusTextEl.textContent = subtitle ? 'Active now • ' + subtitle : 'Active now';
            }
        } else {
            headerStatusEl.classList.add('is-offline');
            headerStatusEl.setAttribute('data-online', 'false');
            const formattedSeen = (typeof window.formatLastSeen === 'function' && state.last_seen_iso)
                ? window.formatLastSeen(state.last_seen_iso)
                : '';
            if (statusTextEl) {
                statusTextEl.textContent = formattedSeen ? 'Offline • ' + formattedSeen : (subtitle ? 'Offline • ' + subtitle : 'Offline');
            }
        }
    }

    function applyUserPresence(userId, isOnline, lastSeenIso) {
        if (!userId) return;
        const prev = partnerPresence[userId] || {};
        partnerPresence[userId] = {
            is_online: Boolean(isOnline),
            last_seen_iso: isOnline ? '' : (lastSeenIso || prev.last_seen_iso || ''),
            is_typing: isOnline ? Boolean(prev.is_typing) : false
        };

        // Update all presence dots matching this user (sidebar + header)
        document.querySelectorAll('[data-presence-dot="' + userId + '"]').forEach(dot => {
            dot.classList.toggle('status-dot-online', Boolean(isOnline));
            dot.classList.toggle('status-dot-offline', !isOnline);
            dot.setAttribute('title', isOnline ? 'Active now' : 'Offline');
        });

        updateOnlineCountBadge();

        if (!isOnline && hasActiveChat && userId === receiverId) {
            setPartnerTyping(false);
        }
        applyHeaderStatus(userId);
    }

    // ─── Typing Indicator UI ─────────────────────────────────
    function setPartnerTyping(isTyping) {
        if (!hasActiveChat) return;
        const prev = partnerPresence[receiverId] || {
            is_online: headerStatusEl ? headerStatusEl.getAttribute('data-online') === 'true' : true,
            last_seen_iso: headerStatusEl ? headerStatusEl.getAttribute('data-last-seen') || '' : ''
        };
        partnerPresence[receiverId] = Object.assign({}, prev, { is_typing: Boolean(isTyping) });
        applyHeaderStatus(receiverId);

        if (typingIndicator && chatMessages) {
            if (isTyping) {
                const shouldScroll = isNearBottom();
                chatMessages.appendChild(typingIndicator); // Keep pinned at very bottom
                typingIndicator.style.display = 'flex';
                if (shouldScroll) {
                    scrollToBottom(true);
                }
                if (activeTypingHideTimer) clearTimeout(activeTypingHideTimer);
                activeTypingHideTimer = setTimeout(() => setPartnerTyping(false), 5000);
            } else {
                typingIndicator.style.display = 'none';
                if (activeTypingHideTimer) {
                    clearTimeout(activeTypingHideTimer);
                    activeTypingHideTimer = null;
                }
            }
        }
    }

    function setSidebarPlayerTyping(senderId, isTyping) {
        if (!playerListEl || !senderId) return;
        const item = playerListEl.querySelector('.chat-player-item[data-player-id="' + senderId + '"]');
        if (!item) return;

        const snippetEl = item.querySelector('.player-snippet');
        if (!snippetEl) return;

        if (sidebarTypingTimers[senderId]) {
            clearTimeout(sidebarTypingTimers[senderId]);
            delete sidebarTypingTimers[senderId];
        }

        if (isTyping) {
            snippetEl.textContent = 'typing...';
            snippetEl.classList.add('is-typing');
            sidebarTypingTimers[senderId] = setTimeout(() => {
                setSidebarPlayerTyping(senderId, false);
            }, 5000);
        } else {
            snippetEl.classList.remove('is-typing');
            snippetEl.textContent = snippetEl.getAttribute('data-last-snippet') || 'No messages yet';
        }
    }

    let fallbackSocket = null;
    let fallbackSocketConnected = false;

    function sendChatWS(payload) {
        if (window.MoonVaultWS && window.MoonVaultWS.isConnected) {
            return Boolean(window.MoonVaultWS.send(payload));
        }
        if (fallbackSocket && fallbackSocket.readyState === WebSocket.OPEN) {
            try {
                fallbackSocket.send(JSON.stringify(payload));
                return true;
            } catch (e) {}
        }
        return false;
    }

    function updateSidebarConversationRow(playerId, snippetText, timeStr, unreadAction, moveToTop = true) {
        if (!playerListEl || !playerId) return;
        const item = playerListEl.querySelector('.chat-player-item[data-player-id="' + playerId + '"]');
        if (!item) return;

        const snippetEl = item.querySelector('.player-snippet');
        if (snippetEl && snippetText !== null && snippetText !== undefined) {
            let cleanSnippet = '';
            if (snippetText) {
                cleanSnippet = snippetText.length > 32 ? snippetText.slice(0, 32) + '...' : snippetText;
            } else if (timeStr) {
                cleanSnippet = '📷 Photo';
            } else {
                cleanSnippet = 'No messages yet';
            }
            snippetEl.setAttribute('data-last-snippet', cleanSnippet);
            if (!snippetEl.classList.contains('is-typing')) {
                snippetEl.textContent = cleanSnippet;
            }
        }

        const timeEl = item.querySelector('.player-last-time');
        if (timeEl && timeStr) {
            timeEl.textContent = timeStr;
            timeEl.style.display = 'inline';
        }

        const badgeEl = item.querySelector('.chat-unread-badge');
        if (badgeEl && unreadAction !== null && unreadAction !== undefined) {
            if (typeof unreadAction === 'number') {
                if (unreadAction > 0) {
                    badgeEl.textContent = String(unreadAction);
                    badgeEl.style.display = 'flex';
                } else {
                    badgeEl.textContent = '0';
                    badgeEl.style.display = 'none';
                }
            } else if (unreadAction === true) {
                const current = parseInt(badgeEl.textContent || '0', 10) || 0;
                badgeEl.textContent = String(current + 1);
                badgeEl.style.display = 'flex';
            }
        }

        if (moveToTop) {
            playerListEl.prepend(item);
        }
    }

    // ─── Mark Conversation Seen / Read ───────────────────────
    function markActiveChatRead() {
        if (!hasActiveChat || document.visibilityState !== 'visible') return;
        updateSidebarConversationRow(receiverId, null, null, 0, false);

        if (!sendChatWS({ type: 'mark_read', sender_id: receiverId })) {
            fetch('/chat/mark-read/' + receiverId + '/', {
                method: 'POST',
                headers: { 'X-CSRFToken': getCsrfToken() }
            }).then(() => {
                if (typeof window.refreshGlobalUnreadBadges === 'function') {
                    window.refreshGlobalUnreadBadges();
                }
            }).catch(() => {});
        }
    }

    // ─── Emit Typing Events ──────────────────────────────────
    function emitTyping(isTypingFlag) {
        if (!hasActiveChat) return;
        const payload = {
            type: 'typing',
            receiver_id: receiverId,
            is_typing: Boolean(isTypingFlag)
        };
        if (!sendChatWS(payload)) {
            fetch('/chat/typing/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': getCsrfToken()
                },
                body: JSON.stringify({
                    receiver_id: receiverId,
                    is_typing: Boolean(isTypingFlag)
                }),
                keepalive: !isTypingFlag
            }).catch(() => {});
        }
    }

    function handleComposerInput() {
        updateSendButtonState();
        if (!hasActiveChat || !messageInput) return;

        const hasText = messageInput.value.trim().length > 0;
        const now = Date.now();

        if (hasText) {
            if (!currentlyTyping || (now - lastTypingSentAt) > 2200) {
                currentlyTyping = true;
                lastTypingSentAt = now;
                emitTyping(true);
            }
            if (typingStopTimeout) clearTimeout(typingStopTimeout);
            typingStopTimeout = setTimeout(() => {
                if (currentlyTyping) {
                    currentlyTyping = false;
                    emitTyping(false);
                }
            }, 2800);
        } else {
            if (typingStopTimeout) clearTimeout(typingStopTimeout);
            if (currentlyTyping) {
                currentlyTyping = false;
                emitTyping(false);
            }
        }
    }

    function stopTypingImmediately() {
        if (typingStopTimeout) {
            clearTimeout(typingStopTimeout);
            typingStopTimeout = null;
        }
        if (currentlyTyping) {
            currentlyTyping = false;
            emitTyping(false);
        }
    }

    // ─── Lightbox Viewer ─────────────────────────────────────
    window.openLightbox = function (imgSrc) {
        const cleanUrl = getMediaUrl(imgSrc);
        const lightbox = document.getElementById('chat-lightbox');
        const lightboxImg = document.getElementById('lightbox-img');
        const lightboxDownload = document.getElementById('lightbox-download');
        if (!lightbox || !lightboxImg || !cleanUrl) return;

        lightboxImg.src = cleanUrl;
        if (lightboxDownload) {
            lightboxDownload.href = cleanUrl;
        }
        lightbox.style.display = 'flex';
        if (typeof lucide !== 'undefined') lucide.createIcons();
    };

    window.closeLightbox = function () {
        const lightbox = document.getElementById('chat-lightbox');
        if (lightbox) {
            lightbox.style.display = 'none';
        }
    };

    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') {
            window.closeLightbox();
        }
    });

    document.addEventListener('click', function (e) {
        const wrap = e.target.closest('.chat-bubble-image-wrap');
        if (wrap) {
            const img = wrap.querySelector('.chat-bubble-img');
            if (img && img.src) {
                window.openLightbox(img.src);
            }
        }
    });

    // ─── Attachment Staging Handler ──────────────────────────
    function stageImage(file) {
        if (!file || !file.type.startsWith('image/')) return;

        stagedFile = file;
        const reader = new FileReader();
        reader.onload = function (e) {
            if (stagingThumb) stagingThumb.src = e.target.result;
            if (stagingFilename) {
                const sizeKb = (file.size / 1024).toFixed(1);
                stagingFilename.textContent = file.name + ' (' + sizeKb + ' KB)';
            }
            if (stagingTray) stagingTray.style.display = 'flex';
            updateSendButtonState();
            if (messageInput) messageInput.focus();
            if (typeof lucide !== 'undefined') lucide.createIcons();
        };
        reader.readAsDataURL(file);
    }

    function clearStagedImage() {
        stagedFile = null;
        if (chatImageInput) chatImageInput.value = '';
        if (stagingTray) stagingTray.style.display = 'none';
        if (stagingThumb) stagingThumb.src = '';
        updateSendButtonState();
    }

    if (chatAttachLabel && chatImageInput) {
        chatAttachLabel.addEventListener('click', function () {
            try {
                chatImageInput.click();
            } catch (err) {}
        });

        chatImageInput.addEventListener('change', function () {
            if (this.files && this.files[0]) {
                stageImage(this.files[0]);
            }
        });
    }

    if (stagingRemoveBtn) {
        stagingRemoveBtn.addEventListener('click', function (e) {
            e.preventDefault();
            e.stopPropagation();
            clearStagedImage();
        });
    }

    document.addEventListener('paste', function (e) {
        if (!hasActiveChat) return;
        const items = (e.clipboardData || (e.originalEvent && e.originalEvent.clipboardData) || {}).items;
        if (!items) return;
        for (let i = 0; i < items.length; i++) {
            if (items[i].type.indexOf('image') !== -1) {
                const file = items[i].getAsFile();
                stageImage(file);
                e.preventDefault();
                break;
            }
        }
    });

    if (chatMessages && hasActiveChat) {
        ['dragenter', 'dragover'].forEach(eventName => {
            chatMessages.addEventListener(eventName, function (e) {
                e.preventDefault();
                e.stopPropagation();
                chatMessages.classList.add('chat-drag-over');
            });
        });

        ['dragleave', 'drop'].forEach(eventName => {
            chatMessages.addEventListener(eventName, function (e) {
                e.preventDefault();
                e.stopPropagation();
                chatMessages.classList.remove('chat-drag-over');
            });
        });

        chatMessages.addEventListener('drop', function (e) {
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
                const file = e.dataTransfer.files[0];
                if (file.type.startsWith('image/')) {
                    stageImage(file);
                }
            }
        });
    }

    // ─── Send Button State & Input Listeners ─────────────────
    function updateSendButtonState() {
        if (!chatSendBtn || !messageInput) return;
        const hasText = messageInput.value.trim().length > 0;
        const hasImg = stagedFile !== null;
        if (hasText || hasImg) {
            chatSendBtn.classList.add('chat-send-active');
            chatSendBtn.style.opacity = '1';
        } else {
            chatSendBtn.classList.remove('chat-send-active');
            chatSendBtn.style.opacity = '0.7';
        }
    }

    if (messageInput) {
        let blurTypingTimer = null;
        messageInput.addEventListener('input', handleComposerInput);
        messageInput.addEventListener('compositionupdate', handleComposerInput);

        messageInput.addEventListener('focus', function () {
            if (blurTypingTimer) {
                clearTimeout(blurTypingTimer);
                blurTypingTimer = null;
            }
            document.body.classList.add('keyboard-open');
            setTimeout(() => scrollToBottom(true), 150);
            setTimeout(() => scrollToBottom(true), 350);
        });

        messageInput.addEventListener('blur', function () {
            if (!messageInput.value || !messageInput.value.trim()) {
                stopTypingImmediately();
            } else {
                if (blurTypingTimer) clearTimeout(blurTypingTimer);
                blurTypingTimer = setTimeout(() => {
                    if (document.activeElement !== messageInput) {
                        stopTypingImmediately();
                    }
                }, 1500);
            }
            setTimeout(() => {
                if (!isSubmitting && document.activeElement !== messageInput) {
                    document.body.classList.remove('keyboard-open');
                    setTimeout(() => scrollToBottom(true), 150);
                }
            }, 120);
        });
    }

    // ─── Render Message Bubble ───────────────────────────────
    function addMessageBubble(message, imageUrl, isMine, timestamp, statusOrRead = 'sent', msgId = '', tempId = '') {
        if (!chatMessages) return null;

        // Deduplicate if message ID already rendered
        if (msgId) {
            const existing = chatMessages.querySelector('.chat-bubble[data-msg-id="' + msgId + '"]');
            if (existing) {
                if (isMine && typeof statusOrRead === 'string') {
                    updateBubbleStatus(existing, statusOrRead);
                }
                return existing;
            }
        }

        const emptyState = chatMessages.querySelector('.chat-empty-messages');
        if (emptyState) emptyState.remove();

        let status = 'sent';
        if (typeof statusOrRead === 'boolean') {
            status = statusOrRead ? 'seen' : 'sent';
        } else if (typeof statusOrRead === 'string' && statusOrRead) {
            status = statusOrRead;
        }
        if (msgId && earlyStatusReceipts[msgId]) {
            if ((STATUS_RANK[earlyStatusReceipts[msgId]] ?? 0) > (STATUS_RANK[status] ?? 0)) {
                status = earlyStatusReceipts[msgId];
            }
        }

        const cleanImgUrl = getMediaUrl(imageUrl);
        const hasImage = Boolean(cleanImgUrl);
        const hasText = Boolean(message && message.trim());

        const bubble = document.createElement('div');
        let bubbleClasses = 'chat-bubble ' + (isMine ? 'chat-bubble-sent' : 'chat-bubble-received');
        const isImageOnly = hasImage && !hasText;
        if (isImageOnly) {
            bubbleClasses += ' chat-bubble-image-only';
        } else if (hasImage && hasText) {
            bubbleClasses += ' chat-bubble-has-image';
        }
        bubble.className = bubbleClasses;
        if (msgId) bubble.setAttribute('data-msg-id', msgId);
        if (tempId) bubble.setAttribute('data-temp-id', tempId);
        bubble.setAttribute('data-status', status);

        let innerHtml = '';
        if (hasImage) {
            if (!isMine) {
                const otherName = window.CHAT_OTHER_NAME || 'MoonVault Support';
                innerHtml += '<span class="chat-sender-name">' + escapeHtml(otherName) + '</span>';
            }
            innerHtml +=
                '<div class="chat-bubble-image-wrap" style="position:relative;width:290px;max-width:calc(85vw - 12px);aspect-ratio:4/3;min-height:200px;background:#e2e8f0;display:flex;align-items:center;justify-content:center;border-radius:20px;overflow:hidden;box-shadow:0 4px 18px rgba(15,23,42,0.12);border:1px solid rgba(0,0,0,0.06);cursor:pointer;">' +
                '<img src="' + escapeHtml(cleanImgUrl) + '" alt="Photo" class="chat-bubble-img" style="display:block;width:100%;height:100%;max-width:100%;max-height:100%;object-fit:cover;border-radius:20px;" decoding="async">' +
                '<div class="chat-img-zoom-hint" title="Tap to view full photo"><i data-lucide="maximize-2"></i></div>' +
                '</div>';
        }

        if (hasText) {
            innerHtml += '<p class="chat-bubble-text">' + linkifyMessage(message) + '</p>';
        }

        innerHtml += '<div class="chat-bubble-meta ' + (isImageOnly ? 'meta-beside-image' : '') + '">';
        innerHtml += '<span class="chat-time">' + escapeHtml(timestamp) + '</span>';
        if (isMine) {
            const statusClass = status === 'seen' ? 'read' : status;
            innerHtml +=
                '<span class="chat-status-icon ' + statusClass + '" data-status="' + status + '" title="' + getStatusTitle(status) + '">' +
                getStatusSvg(status) +
                '</span>';
        }
        innerHtml += '</div>';

        bubble.innerHTML = innerHtml;

        // Insert right before typing indicator if present, otherwise append
        if (typingIndicator && typingIndicator.parentElement === chatMessages) {
            chatMessages.insertBefore(bubble, typingIndicator);
        } else {
            chatMessages.appendChild(bubble);
        }

        if (isMine) {
            refreshLatestReceiptLabel();
        }
        scrollToBottom(true);

        if (hasImage && typeof lucide !== 'undefined') {
            lucide.createIcons();
        }
        return bubble;
    }

    // ─── Handle Incoming WebSocket Events ────────────────────
    function handleSocketEvent(data) {
        if (!data || !data.type) return;

        if (data.type === 'presence_snapshot' && data.users) {
            Object.keys(data.users).forEach(uid => {
                const info = data.users[uid];
                applyUserPresence(uid, info.is_online, info.last_seen_iso);
            });
            return;
        }

        if (data.type === 'presence_update' && data.user_id) {
            applyUserPresence(data.user_id, data.is_online, data.last_seen_iso);
            return;
        }

        if (data.type === 'typing') {
            setSidebarPlayerTyping(data.sender_id, data.is_typing);
            if (hasActiveChat && data.sender_id === receiverId) {
                setPartnerTyping(Boolean(data.is_typing));
            }
            return;
        }

        if (data.type === 'delivered') {
            if (hasActiveChat && data.receiver_id === receiverId) {
                upgradeSentBubbles(data.message_ids || [], 'delivered');
            }
            return;
        }

        if (data.type === 'read') {
            if (hasActiveChat && data.reader_id === receiverId) {
                upgradeSentBubbles(data.message_ids || [], 'seen');
            }
            return;
        }

        if (data.type === 'received') {
            setSidebarPlayerTyping(data.sender_id, false);
            const snippet = data.message || '📷 Photo';
            const isViewingSender = hasActiveChat && data.sender_id === receiverId;

            if (isViewingSender) {
                setPartnerTyping(false);
                addMessageBubble(
                    data.message,
                    data.image || data.image_url || '',
                    false,
                    data.timestamp || formatTimeNow(),
                    data.status || 'delivered',
                    data.msg_id || ''
                );

                updateSidebarConversationRow(data.sender_id, snippet, data.timestamp || formatTimeNow(), document.visibilityState === 'visible' ? 0 : true);

                if (document.visibilityState === 'visible') {
                    markActiveChatRead();
                } else if (data.msg_id) {
                    // Tab hidden -> mark delivered only, hold Seen until user returns
                    sendChatWS({
                        type: 'ack_delivered',
                        sender_id: data.sender_id,
                        msg_id: data.msg_id
                    });
                }
            } else {
                // Admin viewing player list or another player
                updateSidebarConversationRow(data.sender_id, snippet, data.timestamp || formatTimeNow(), true);
            }
            return;
        }

        if (data.type === 'sent') {
            // Sync message sent from another open tab (or match optimistic bubble by temp_id)
            if (hasActiveChat && data.receiver_id === receiverId) {
                if (data.temp_id) {
                    const tempBubble = chatMessages.querySelector('.chat-bubble-sent[data-temp-id="' + data.temp_id + '"]');
                    if (tempBubble) {
                        if (data.msg_id) tempBubble.setAttribute('data-msg-id', data.msg_id);
                        updateBubbleStatus(tempBubble, data.status || 'sent');
                        return;
                    }
                }
                addMessageBubble(
                    data.message,
                    data.image || data.image_url || '',
                    true,
                    data.timestamp || formatTimeNow(),
                    data.status || 'sent',
                    data.msg_id || ''
                );
            }
            updateSidebarConversationRow(data.receiver_id, data.message || '📷 Photo', data.timestamp || formatTimeNow(), 0);
            return;
        }

        if (data.type === 'unread_sync' && data.sender_id) {
            updateSidebarConversationRow(data.sender_id, null, null, 0, false);
        }
    }

    // ─── Unified Send Message Function (Instant 1-Click Send) ─
    let lastSendTimestamp = 0;
    function doSendMessage() {
        if (!hasActiveChat) return;
        const now = Date.now();
        if (now - lastSendTimestamp < 350) return;
        if (isSubmitting) return;

        const message = messageInput ? messageInput.value.trim() : '';
        const file = stagedFile;
        if (!message && !file) {
            if (messageInput) messageInput.focus();
            return;
        }

        lastSendTimestamp = now;
        isSubmitting = true;
        stopTypingImmediately();

        if (messageInput) {
            messageInput.blur();
        }
        document.body.classList.remove('keyboard-open');

        const tempId = 'tmp_' + now + '_' + Math.random().toString(36).slice(2, 7);
        const formData = new FormData();
        formData.append('receiver_id', receiverId);
        formData.append('message', message);
        formData.append('temp_id', tempId);
        if (file) {
            formData.append('image', file);
        }

        let optimisticImgUrl = '';
        if (file) {
            try {
                optimisticImgUrl = URL.createObjectURL(file);
            } catch (err) {}
        }

        const timeLabel = formatTimeNow();
        const pendingBubble = addMessageBubble(message, optimisticImgUrl, true, timeLabel, 'sending', '', tempId);

        if (messageInput) {
            messageInput.value = '';
        }
        clearStagedImage();
        updateSendButtonState();
        updateSidebarConversationRow(receiverId, message || '📷 Photo', timeLabel, 0);

        scrollToBottom(true);
        setTimeout(() => scrollToBottom(true), 120);

        fetch('/chat/send/', {
            method: 'POST',
            headers: {
                'X-CSRFToken': getCsrfToken()
            },
            body: formData
        })
        .then(r => r.json())
        .then(data => {
            isSubmitting = false;
            updateSendButtonState();
            if (data.success && data.message && pendingBubble) {
                const msgId = String(data.message.id || '');
                if (msgId) {
                    pendingBubble.setAttribute('data-msg-id', msgId);
                }
                const serverStatus = data.message.status || (data.message.is_read ? 'seen' : (data.message.is_delivered ? 'delivered' : 'sent'));
                const cachedEarly = msgId && earlyStatusReceipts[msgId];
                const finalStatus = (cachedEarly && (STATUS_RANK[cachedEarly] > STATUS_RANK[serverStatus])) ? cachedEarly : serverStatus;
                updateBubbleStatus(pendingBubble, finalStatus);

                if (data.message.image) {
                    const permanentUrl = getMediaUrl(data.message.image);
                    const imgEl = pendingBubble.querySelector('.chat-bubble-img');
                    if (imgEl) {
                        imgEl.src = permanentUrl;
                    }
                }
            } else if (!data.success) {
                console.error('Send error:', data.error);
            }
        })
        .catch(err => {
            isSubmitting = false;
            updateSendButtonState();
            console.error('Network error sending message:', err);
        });
    }

    if (hasActiveChat) {
        if (chatSendBtn) {
            ['touchstart', 'pointerdown'].forEach(evtName => {
                chatSendBtn.addEventListener(evtName, function (e) {
                    e.preventDefault();
                    e.stopPropagation();
                    doSendMessage();
                }, { passive: false });
            });

            chatSendBtn.addEventListener('click', function (e) {
                e.preventDefault();
                e.stopPropagation();
                doSendMessage();
            });
        }

        if (chatForm) {
            chatForm.addEventListener('submit', function (e) {
                e.preventDefault();
                e.stopPropagation();
                doSendMessage();
            });
        }

        if (messageInput) {
            messageInput.addEventListener('keydown', function (e) {
                if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    doSendMessage();
                }
            });
        }
    }

    // ─── Continuous Adaptive Sync Polling (WS Safety Net + HTTP Fallback) ─
    let syncInFlightMessages = false;
    let syncInFlightSidebar = false;
    let activePollDelayMs = 0;

    function startPolling(forceRestart = false) {
        if (!hasActiveChat && !playerListEl) return;
        if (document.visibilityState !== 'visible') {
            stopPolling();
            return;
        }
        const targetDelay = wsConnected ? 4500 : 2000;
        if (!forceRestart && pollInterval && activePollDelayMs === targetDelay) return;

        stopPolling();
        activePollDelayMs = targetDelay;
        pollInterval = setInterval(runSyncCycle, targetDelay);
    }

    function stopPolling() {
        if (pollInterval) {
            clearInterval(pollInterval);
            pollInterval = null;
        }
        activePollDelayMs = 0;
    }

    function runSyncCycle() {
        if (document.visibilityState !== 'visible') return;
        if (hasActiveChat) {
            fetchMessages();
        }
        fetchSidebarStatus();
    }

    function fetchSidebarStatus() {
        if (syncInFlightSidebar || (!playerListEl && !hasActiveChat)) return;
        syncInFlightSidebar = true;

        fetch('/chat/sidebar-status/', { cache: 'no-store' })
            .then(r => (r.ok ? r.json() : null))
            .then(data => {
                if (!data) return;

                if (Array.isArray(data.players)) {
                    let unreadChanged = false;
                    data.players.forEach(p => {
                        if (!p || !p.id) return;
                        const pid = String(p.id);
                        applyUserPresence(pid, Boolean(p.is_online), p.last_seen_iso || '');
                        setSidebarPlayerTyping(pid, Boolean(p.is_typing));
                        if (hasActiveChat && pid === receiverId) {
                            setPartnerTyping(Boolean(p.is_typing));
                        }

                        const item = playerListEl ? playerListEl.querySelector('.chat-player-item[data-player-id="' + pid + '"]') : null;
                        if (item) {
                            const badgeEl = item.querySelector('.chat-unread-badge');
                            const prevCount = badgeEl ? (parseInt(badgeEl.textContent || '0', 10) || 0) : 0;
                            const nextCount = Math.max(0, parseInt(p.unread || 0, 10) || 0);
                            if (prevCount !== nextCount) {
                                unreadChanged = true;
                            }
                            updateSidebarConversationRow(
                                pid,
                                p.last_message || '',
                                p.last_time || '',
                                nextCount,
                                false
                            );
                        }
                    });
                    if (unreadChanged && typeof window.refreshGlobalUnreadBadges === 'function') {
                        window.refreshGlobalUnreadBadges();
                    }
                } else if (data.admin_id) {
                    const adminUid = String(data.admin_id);
                    applyUserPresence(adminUid, Boolean(data.admin_online), data.admin_last_seen_iso || '');
                    if (hasActiveChat && adminUid === receiverId) {
                        setPartnerTyping(Boolean(data.admin_typing));
                    }
                }
            })
            .catch(() => {})
            .finally(() => {
                syncInFlightSidebar = false;
            });
    }

    function fetchMessages() {
        if (!hasActiveChat || syncInFlightMessages) return;
        syncInFlightMessages = true;

        fetch('/chat/messages/' + receiverId + '/', { cache: 'no-store' })
            .then(r => (r.ok ? r.json() : null))
            .then(data => {
                if (!data) return;

                if (typeof data.other_online === 'boolean') {
                    applyUserPresence(receiverId, data.other_online, data.other_last_seen_iso || '');
                }
                if (typeof data.other_typing === 'boolean') {
                    setPartnerTyping(data.other_typing);
                }

                if (Array.isArray(data.messages)) {
                    let receivedNewUnread = false;
                    let latestMsg = null;
                    const shouldScroll = isNearBottom();

                    data.messages.forEach(msg => {
                        latestMsg = msg;
                        const existing = chatMessages.querySelector('.chat-bubble[data-msg-id="' + msg.id + '"]');
                        if (existing) {
                            if (msg.is_mine) {
                                updateBubbleStatus(existing, msg.status || (msg.is_read ? 'seen' : (msg.is_delivered ? 'delivered' : 'sent')));
                            }
                        } else if (!msg.is_mine) {
                            addMessageBubble(
                                msg.message,
                                msg.image || '',
                                false,
                                msg.timestamp,
                                msg.status || 'delivered',
                                msg.id
                            );
                            receivedNewUnread = true;
                        }
                    });

                    refreshLatestReceiptLabel();

                    if (receivedNewUnread) {
                        if (shouldScroll) {
                            scrollToBottom(true);
                        }
                        if (latestMsg) {
                            updateSidebarConversationRow(
                                receiverId,
                                latestMsg.message || (latestMsg.image ? '📷 Photo' : ''),
                                latestMsg.timestamp || '',
                                document.visibilityState === 'visible' ? 0 : null,
                                false
                            );
                        }
                        if (document.visibilityState === 'visible') {
                            markActiveChatRead();
                        }
                    }
                }
            })
            .catch(() => {})
            .finally(() => {
                syncInFlightMessages = false;
            });
    }

    // ─── Search Filter for Conversations (Admin) ─────────────
    const playerSearch = document.getElementById('player-search');
    const clearSearch = document.getElementById('clear-search');
    if (playerSearch) {
        playerSearch.addEventListener('input', function () {
            const query = this.value.toLowerCase().trim();
            if (clearSearch) {
                clearSearch.style.display = query.length > 0 ? 'flex' : 'none';
            }
            const items = document.querySelectorAll('.chat-player-item');
            items.forEach(item => {
                const name = item.getAttribute('data-name') || '';
                item.style.display = name.includes(query) ? 'flex' : 'none';
            });
        });

        if (clearSearch) {
            clearSearch.addEventListener('click', function () {
                playerSearch.value = '';
                clearSearch.style.display = 'none';
                document.querySelectorAll('.chat-player-item').forEach(item => {
                    item.style.display = 'flex';
                });
                playerSearch.focus();
            });
        }
    }

    // ─── Chat Back Button (Mobile) ───────────────────────────
    const backBtn = document.getElementById('chat-back-btn');
    if (backBtn) {
        backBtn.addEventListener('click', function () {
            stopTypingImmediately();
            if (window.MoonVaultWS && typeof window.MoonVaultWS.markInternalNavigation === 'function') {
                window.MoonVaultWS.markInternalNavigation();
            }
            window.location.href = '/chat/';
        });
    }

    // ─── Mobile Viewport & Keyboard Adjustment ───────────────
    if (window.visualViewport && hasActiveChat) {
        window.visualViewport.addEventListener('resize', function () {
            if (document.activeElement === messageInput) {
                document.body.classList.add('keyboard-open');
            } else {
                document.body.classList.remove('keyboard-open');
            }
            scrollToBottom(true);
        });
        window.visualViewport.addEventListener('scroll', function () {
            if (document.activeElement === messageInput) {
                window.scrollTo(0, 0);
            }
        });
    }

    // ─── Mark Visible Messages Read & Stop Typing on Exit ────
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible' && hasActiveChat) {
            markActiveChatRead();
        }
    });
    window.addEventListener('focus', function () {
        if (hasActiveChat && document.visibilityState === 'visible') {
            markActiveChatRead();
        }
    });
    window.addEventListener('pagehide', stopTypingImmediately);

    // ─── Direct WS Fallback (if global presence.js WS unavailable) ─
    let fallbackClosingOnExit = false;
    function connectFallbackChatSocket() {
        const uid = (typeof CHAT_USER_ID !== 'undefined' && CHAT_USER_ID)
            || (document.body ? document.body.dataset.userId : '');
        if (window.MoonVaultWS || !uid) return;
        if (fallbackSocket && (fallbackSocket.readyState === WebSocket.OPEN || fallbackSocket.readyState === WebSocket.CONNECTING)) {
            return;
        }
        const protocol = window.location.protocol === 'https:' ? 'wss://' : 'ws://';
        const isMobileDevice = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
        const wsUrl = protocol + window.location.host + '/ws/chat/?mobile=' + (isMobileDevice ? '1' : '0');
        try {
            fallbackSocket = new WebSocket(wsUrl);
        } catch (err) {
            return;
        }

        fallbackSocket.onopen = function () {
            fallbackSocketConnected = true;
            wsConnected = true;
            startPolling(true);
            runSyncCycle();
        };

        fallbackSocket.onmessage = function (e) {
            try {
                handleSocketEvent(JSON.parse(e.data));
            } catch (err) {}
        };

        fallbackSocket.onclose = function () {
            fallbackSocketConnected = false;
            wsConnected = false;
            startPolling(true);
            if (!fallbackClosingOnExit) {
                setTimeout(connectFallbackChatSocket, 2500);
            }
        };
    }

    // ─── Initialize Chat Page ────────────────────────────────
    if (hasActiveChat) {
        if (headerStatusEl && headerStatusEl.classList.contains('is-typing')) {
            setPartnerTyping(true);
        } else {
            applyHeaderStatus(receiverId);
        }
        refreshLatestReceiptLabel();
        scrollToBottom();
        setTimeout(() => scrollToBottom(), 100);
        setTimeout(() => scrollToBottom(), 350);
    }
    updateOnlineCountBadge();

    if (window.MoonVaultWS) {
        window.MoonVaultWS.activeChatPartnerId = hasActiveChat ? receiverId : null;
        window.MoonVaultWS.onMessage(handleSocketEvent);
        window.MoonVaultWS.onStatusChange(function (connected) {
            wsConnected = Boolean(connected);
            startPolling(true);
            if (connected) {
                runSyncCycle();
            }
        });
    } else {
        connectFallbackChatSocket();
        window.addEventListener('pagehide', function () {
            fallbackClosingOnExit = true;
            if (fallbackSocket && fallbackSocket.readyState === WebSocket.OPEN) {
                try {
                    fallbackSocket.send(JSON.stringify({ type: 'leaving_exit' }));
                    fallbackSocket.close(1000, 'leaving_exit');
                } catch (err) {}
            }
        });
    }

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible') {
            if (hasActiveChat) {
                markActiveChatRead();
            }
            runSyncCycle();
            startPolling(true);
        } else {
            stopTypingImmediately();
            stopPolling();
        }
    });

    // Always run initial sync & keep continuous polling safety net active
    setTimeout(() => {
        runSyncCycle();
        startPolling();
    }, 800);
});
