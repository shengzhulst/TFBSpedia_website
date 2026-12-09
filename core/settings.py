# -*- encoding: utf-8 -*-
"""
Copyright (c) 2019 - present AppSeed.us
"""

import os, random, string
from pathlib import Path
from dotenv import load_dotenv

from helpers import *

load_dotenv()  # LOAD variables from .env

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    SECRET_KEY = "TODO_SET_SECRET_KEY"

DEBUG = os.environ.get("DEBUG", True)

APP_DOMAIN = os.getenv("APP_DOMAIN", "localhost")

# Public address of the site.  Used wherever a full URL is written out -- the
# API's links and the examples in its documentation -- because behind the
# reverse proxy a request only knows the internal host it was forwarded to.
# Set SITE_URL=http://127.0.0.1:8000 in .env to have local links point locally.
SITE_URL = os.getenv("SITE_URL", "https://tfbspedia.dcmb.med.umich.edu").rstrip("/")
SITE_DOMAIN = SITE_URL.split("://", 1)[-1]

# HOSTs List
ALLOWED_HOSTS = ["127.0.0.1", "localhost", APP_DOMAIN, SITE_DOMAIN, ".deploypro.dev"]

# Add here your deployment HOSTS
CSRF_TRUSTED_ORIGINS = [
    "http://localhost:8000",
    "http://localhost:5085",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:5085",
    f"http://{APP_DOMAIN}",
    f"https://{APP_DOMAIN}",
    SITE_URL,
    "https://*.deploypro.dev",
]

RENDER_EXTERNAL_HOSTNAME = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)

# Application definition

INSTALLED_APPS = [
    "admin_soft.apps.AdminSoftDashboardConfig",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "home",
    "rest_framework",
]


MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"

HOME_TEMPLATES = os.path.join(BASE_DIR, "templates")

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [HOME_TEMPLATES],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "core.wsgi.application"


# Database
# https://docs.djangoproject.com/en/4.1/ref/settings/#databases

# DB_ENGINE = os.getenv("DB_ENGINE", None)
# DB_USERNAME = os.getenv("DB_USERNAME", None)
# DB_PASS = os.getenv("DB_PASS", None)
# DB_HOST = os.getenv("DB_HOST", None)
# DB_PORT = os.getenv("DB_PORT", None)
# DB_NAME = os.getenv("DB_NAME", None)

# if DB_ENGINE and DB_NAME and DB_USERNAME:
#     DATABASES = {
#         "default": {
#             "ENGINE": "django.db.backends." + DB_ENGINE,
#             "NAME": DB_NAME,
#             "USER": DB_USERNAME,
#             "PASSWORD": DB_PASS,
#             "HOST": DB_HOST,
#             "PORT": DB_PORT,
#         },
#     }
# else:
#     DATABASES = {
#         "default": {
#             "ENGINE": "django.db.backends.sqlite3",
#             "NAME": "db.sqlite3",
#         }
#     }


# Sent to Postgres with every connection the site opens.
#
# enable_hashagg=off: a search for a cell line has to remove duplicates from
# millions of region IDs.  Left to choose, Postgres hashes them in the 4 MB a
# stock server allows, and for some cell lines (Hep-G2, K-562 with the ChIP-seq
# filter) that step stalls for minutes -- the same search for another cell line
# takes two seconds.  Sorting instead is steady at one to two seconds for all
# of them, whatever work_mem is set to.
DATABASE_OPTIONS = {'options': '-c enable_hashagg=off'}

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DB_NAME', 'tfbspedia_mouse'),
        'USER': os.getenv('DB_USERNAME', 'postgres'),
        'PASSWORD': os.getenv('DB_PASS', ''),
        'HOST': os.getenv('DB_HOST', 'localhost'),
        'PORT': os.getenv('DB_PORT', '5432'),
        'OPTIONS': DATABASE_OPTIONS,
    },
    'human': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('HUMAN_DB_NAME', 'tfbspedia_human'),
        'USER': os.getenv('DB_USERNAME', 'postgres'),
        'PASSWORD': os.getenv('DB_PASS', ''),
        'HOST': os.getenv('DB_HOST', 'localhost'),
        'PORT': os.getenv('DB_PORT', '5432'),
        'OPTIONS': DATABASE_OPTIONS,
    },
    'mouse': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('MOUSE_DB_NAME', 'tfbspedia_mouse'),
        'USER': os.getenv('DB_USERNAME', 'postgres'),
        'PASSWORD': os.getenv('DB_PASS', ''),
        'HOST': os.getenv('DB_HOST', 'localhost'),
        'PORT': os.getenv('DB_PORT', '5432'),
        'OPTIONS': DATABASE_OPTIONS,
    }
}


# Password validation
# https://docs.djangoproject.com/en/4.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/4.1/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.1/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = os.path.join(BASE_DIR, "staticfiles")

STATICFILES_DIRS = (os.path.join(BASE_DIR, "static"),)

# CSV downloads of search results are built once into this directory and served
# from it afterwards (see home/downloads.py).  It must be writable by the web
# server and shared by all of its worker processes.
#
# The files are derived from the database, so after loading a new database
# either empty the directory or change DOWNLOAD_CACHE_VERSION.
DOWNLOAD_CACHE_DIR = os.getenv("DOWNLOAD_CACHE_DIR", os.path.join(BASE_DIR, "download_cache"))
DOWNLOAD_CACHE_VERSION = os.getenv("DOWNLOAD_CACHE_VERSION", "1")
# Least recently served files are dropped beyond this size (default 5 GB) ...
DOWNLOAD_CACHE_MAX_BYTES = int(os.getenv("DOWNLOAD_CACHE_MAX_BYTES", 5 * 1024 ** 3))
# ... and any file not served for this many days.
DOWNLOAD_CACHE_MAX_AGE_DAYS = int(os.getenv("DOWNLOAD_CACHE_MAX_AGE_DAYS", 30))
# Files being built at once, per worker process.  Further new downloads are
# asked to retry shortly rather than piling more load on the database.
DOWNLOAD_MAX_CONCURRENT_BUILDS = int(os.getenv("DOWNLOAD_MAX_CONCURRENT_BUILDS", 4))

# Search totals and other answers that only change with the database, shared by
# all worker processes (see _cached_query in home/views.py).  Kept beside the
# downloads so that emptying one directory resets everything derived from the
# database.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.path.join(DOWNLOAD_CACHE_DIR, "queries"),
        "TIMEOUT": None,
        "OPTIONS": {"MAX_ENTRIES": 20000},
    }
}

# Default primary key field type
# https://docs.djangoproject.com/en/4.1/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_REDIRECT_URL = "/"

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# __API_GENERATOR__
# __API_GENERATOR__END

# __CELERY__

# __OAUTH_GITHUB__
