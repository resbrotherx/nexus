"""Settings of Nexus."""

import os

# On a server, NEXUS_SECRET_KEY is set (see deploy/env.example). Without it, this
# is your own computer: debug pages are on and no access key is needed.
NEXUS_LOCAL = "NEXUS_SECRET_KEY" not in os.environ
SECRET_KEY = os.environ.get("NEXUS_SECRET_KEY", "only-for-your-own-computer")
DEBUG = NEXUS_LOCAL
ALLOWED_HOSTS = [h for h in os.environ.get("NEXUS_HOSTS", "").split(",") if h]

# Every API request must carry this key in the X-API-Key header.
NEXUS_API_KEY = os.environ.get("NEXUS_API_KEY", "")
if not NEXUS_LOCAL and not NEXUS_API_KEY:
    raise RuntimeError("Set NEXUS_API_KEY: without it, anyone could use this server.")

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    'rest_framework',
    'drf_spectacular',
    'nexus',
]

REST_FRAMEWORK = {
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'EXCEPTION_HANDLER': 'nexus.errors.as_json',
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'UNAUTHENTICATED_USER': None,
    'DEFAULT_PERMISSION_CLASSES': ['nexus.access.HasAccessKey'],
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'Nexus by Resbrotherx',
    'DESCRIPTION': 'One browser. Any device. Complete control.',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}
if NEXUS_API_KEY:  # Shows the Authorize button in Swagger.
    SPECTACULAR_SETTINGS |= {
        'APPEND_COMPONENTS': {'securitySchemes': {
            'AccessKey': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'}}},
        'SECURITY': [{'AccessKey': []}],
    }

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'
WSGI_APPLICATION = 'config.wsgi.application'

# Only for the Swagger pages.
TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'APP_DIRS': True,
    'OPTIONS': {'context_processors': ['django.template.context_processors.request']},
}]

# Nexus keeps no database. Saved logins are files, see nexus/logins.py.
DATABASES = {}

USE_TZ = True
