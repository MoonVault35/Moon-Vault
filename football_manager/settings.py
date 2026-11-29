import os
import importlib.util
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-change-me-in-production')

DEBUG = os.getenv('DEBUG', 'False').lower() in ('true', '1', 'yes')

# Allowed hosts configuration
allowed_hosts_raw = os.getenv('ALLOWED_HOSTS', '*')
if allowed_hosts_raw == '*':
    ALLOWED_HOSTS = ['*']
else:
    ALLOWED_HOSTS = [h.strip() for h in allowed_hosts_raw.split(',') if h.strip()]

# CSRF trusted origins (essential for Render HTTPS and local testing)
csrf_raw = os.getenv(
    'CSRF_TRUSTED_ORIGINS',
    'https://*.onrender.com,http://localhost:8000,http://127.0.0.1:8000'
)
CSRF_TRUSTED_ORIGINS = [orig.strip() for orig in csrf_raw.split(',') if orig.strip()]

INSTALLED_APPS = [
    'daphne',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'channels',
    'core',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Enable WhiteNoise for serving static files in production if available (e.g. on Render)
if importlib.util.find_spec('whitenoise') is not None:
    MIDDLEWARE.insert(1, 'whitenoise.middleware.WhiteNoiseMiddleware')
    STATICFILES_STORAGE = 'whitenoise.storage.CompressedStaticFilesStorage'
    WHITENOISE_USE_FINDERS = DEBUG or not (BASE_DIR / 'staticfiles').exists()

ROOT_URLCONF = 'football_manager.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.messages.context_processors.messages',
                'core.context_processors.global_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'football_manager.wsgi.application'
ASGI_APPLICATION = 'football_manager.asgi.application'

# No SQL database needed - using MongoDB directly
DATABASES = {}

# Session config - persistent signed cookies (stays logged in until explicit logout)
SESSION_ENGINE = 'django.contrib.sessions.backends.signed_cookies'
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_AGE = 315360000  # 10 years (stay logged in until user clicks logout)
SESSION_EXPIRE_AT_BROWSER_CLOSE = False  # Keep session active after browser/tab is closed
SESSION_SAVE_EVERY_REQUEST = True  # Continuously refresh cookie expiration on each request
SESSION_COOKIE_SAMESITE = 'Lax'

# Proxy SSL header (required for reverse proxies like Render HTTPS)
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

# MongoDB settings
MONGODB_URI = os.getenv('MONGODB_URI', 'mongodb://localhost:27017/')
MONGODB_NAME = os.getenv('MONGODB_NAME', 'football_manager')

# Channel layers for WebSocket
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer'
    }
}

# Static files
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# CSRF & Session Security
CSRF_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG

# Web Push Notifications (VAPID)
VAPID_PUBLIC_KEY = os.getenv(
    'VAPID_PUBLIC_KEY',
    'BCGSCgA5vuyeU-SsOgoCh9LeuuYjghQSIhrPKwNCoS3Ut4z3_gF2sr1TDvaNc_Jge0nlOgM6TnQ4Xhqn2XP_O-Y'
)
VAPID_PRIVATE_KEY = os.getenv(
    'VAPID_PRIVATE_KEY',
    'tko037QrLdPxMtFQgAiHFWHCEd4FVopSr5ZNEW8JiZc'
)
VAPID_CLAIMS = {
    'sub': os.getenv('VAPID_ADMIN_EMAIL', 'mailto:admin@moonvaultfc.com')
}
