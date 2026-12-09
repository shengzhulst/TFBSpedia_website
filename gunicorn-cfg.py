# -*- encoding: utf-8 -*-
"""
Gunicorn settings for TFBSpedia.

    gunicorn --config gunicorn-cfg.py core.wsgi

The site used to run one "sync" worker, gunicorn's default.  A sync worker
handles exactly one request at a time and is killed if a request runs past
`timeout` (30 s by default).  That was behind most of what went wrong under
load:

  * one long request -- a CSV download, a slow search -- made every other
    visitor wait behind it, so the site looked frozen;
  * two downloads at once meant the second sat in the queue until the proxy in
    front gave up with "502 Proxy Error";
  * any download still streaming after 30 s had its worker killed mid-file,
    which the browser reported as a failed download.

Threaded workers fix all three: each worker serves many requests at once, and
the timeout no longer measures how long a request takes (see below).
"""

import multiprocessing
import os

bind = os.getenv('GUNICORN_BIND', '0.0.0.0:5005')

# Requests spend their time waiting on PostgreSQL or on the client's network,
# not computing, so threads are the right tool.  Up to workers x threads
# requests are served at once -- 24 with the defaults.
worker_class = 'gthread'
workers = int(os.getenv('WEB_CONCURRENCY', min(multiprocessing.cpu_count(), 3)))
threads = int(os.getenv('GUNICORN_THREADS', 8))

# With gthread this is how long a worker may fail to check in with the master
# before it is presumed hung.  It is not a limit on one request: a download may
# stream for many minutes.  Kept generous so a worker busy on a heavy first
# query is never mistaken for a dead one.
timeout = 300
graceful_timeout = 30

# Seconds to hold an idle keep-alive connection open for the proxy to reuse.
keepalive = 5

accesslog = '-'
loglevel = 'info'
capture_output = True
enable_stdio_inheritance = True
