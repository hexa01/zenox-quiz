"""Gunicorn settings for the quiz site (used by the Docker image).

Sized for a classroom: ~100-200 students signing up, autosaving and submitting
at the same moment. Override with GUNICORN_WORKERS / GUNICORN_THREADS in .env.
"""
import multiprocessing
import os


def _int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


bind = "0.0.0.0:8000"
worker_class = "gthread"
# Password hashing at signup is the only CPU-heavy step, so one worker per core
# (at least 2, at most 8) and threads for everything that waits on the database.
workers = _int("GUNICORN_WORKERS", min(max(multiprocessing.cpu_count(), 2), 8))
threads = _int("GUNICORN_THREADS", 16)
timeout = 60
graceful_timeout = 20
# No keep-alive, and a worker only accepts a connection when it has a free
# thread. Every request is then handed to whichever worker is least busy.
# With keep-alive on, each student's browser stayed glued to one worker; under
# the load test two workers ended up at 100% CPU while the other six sat idle.
keepalive = 0
worker_connections = threads
backlog = 2048
worker_tmp_dir = "/dev/shm"
accesslog = "-" if os.environ.get("GUNICORN_ACCESS_LOG") == "1" else None
access_log_format = '%(t)s pid=%(p)s "%(r)s" %(s)s %(M)sms'
errorlog = "-"
