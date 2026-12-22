from functools import wraps
from django.shortcuts import redirect
from django.contrib import messages
from .db import get_db


def is_admin_session_valid(request):
    """Return False if an admin session's version no longer matches db.admin.

    Player sessions are never invalidated by admin password changes.
    """
    if request.session.get('role') != 'admin':
        return True
    try:
        db = get_db()
        admin = db.admin.find_one({}, {'session_version': 1})
    except Exception:
        return True
    if not admin:
        return False
    return request.session.get('admin_session_version', 1) == admin.get('session_version', 1)


def login_required_custom(view_func):
    """Require user to be logged in."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if 'user_id' not in request.session:
            messages.warning(request, 'Please log in to continue.')
            return redirect('login')
        if not is_admin_session_valid(request):
            request.session.flush()
            messages.warning(request, 'Your admin session expired. Please log in again.')
            return redirect('login')
        return view_func(request, *args, **kwargs)
    return wrapper


def admin_required(view_func):
    """Require user to be an admin."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if 'user_id' not in request.session:
            messages.warning(request, 'Please log in to continue.')
            return redirect('login')
        if request.session.get('role') != 'admin':
            messages.error(request, 'Access denied. Admin only.')
            return redirect('home')
        if not is_admin_session_valid(request):
            request.session.flush()
            messages.warning(request, 'Your admin session expired. Please log in again.')
            return redirect('login')
        return view_func(request, *args, **kwargs)
    return wrapper


def player_required(view_func):
    """Require user to be a player."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if 'user_id' not in request.session:
            messages.warning(request, 'Please log in to continue.')
            return redirect('login')
        if request.session.get('role') != 'player':
            messages.error(request, 'Access denied.')
            return redirect('home')
        return view_func(request, *args, **kwargs)
    return wrapper
