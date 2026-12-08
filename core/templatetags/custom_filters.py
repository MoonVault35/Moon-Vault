import re
from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

_URL_PATTERN = re.compile(
    r'(https?://[^\s<>"{}|\\^`]+|www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+[^\s<>"{}|\\^`]*)',
    re.IGNORECASE,
)
_TRAILING_PUNCT = set(".,!?;:'\"")


@register.filter
def get_item(dictionary, key):
    """Get an item from a dictionary by key."""
    if isinstance(dictionary, dict):
        return dictionary.get(key, '')
    return ''


@register.filter
def truncate_chars(value, max_length):
    """Truncate a string to max_length characters."""
    if len(str(value)) > max_length:
        return str(value)[:max_length] + '...'
    return value


@register.filter(is_safe=True)
def linkify(value):
    """Safely convert http(s):// and www. URLs in plain text into clickable links."""
    if not value:
        return ''
    text = str(value)
    parts = []
    last_idx = 0

    for match in _URL_PATTERN.finditer(text):
        start = match.start()
        raw_url = match.group(0)
        prev_char = text[start - 1] if start > 0 else ''

        if raw_url.lower().startswith('www.'):
            if prev_char and (prev_char.isalnum() or prev_char in '_@.-'):
                continue
        elif prev_char and (prev_char.isalnum() or prev_char == '_'):
            continue

        # Trim trailing sentence punctuation while preserving balanced parentheses/brackets
        while raw_url:
            last_ch = raw_url[-1]
            if last_ch in _TRAILING_PUNCT:
                raw_url = raw_url[:-1]
            elif last_ch == ')' and raw_url.count(')') > raw_url.count('('):
                raw_url = raw_url[:-1]
            elif last_ch == ']' and raw_url.count(']') > raw_url.count('['):
                raw_url = raw_url[:-1]
            else:
                break

        if not raw_url or raw_url.lower() in ('http://', 'https://', 'www.'):
            continue

        href = raw_url if re.match(r'^https?://', raw_url, re.IGNORECASE) else f'https://{raw_url}'
        if not re.match(r'^https?://[a-zA-Z0-9.-]', href, re.IGNORECASE):
            continue

        if start > last_idx:
            parts.append(escape(text[last_idx:start]))

        parts.append(
            f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer" '
            f'class="chat-link">{escape(raw_url)}</a>'
        )
        last_idx = start + len(raw_url)

    if last_idx < len(text):
        parts.append(escape(text[last_idx:]))

    return mark_safe(''.join(parts))
