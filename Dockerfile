FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    DJANGO_DEBUG=0 \
    DJANGO_STATIC_MANIFEST=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072 \
    MALLOC_TRIM_THRESHOLD_=131072

# The MALLOC_* settings above make glibc hand memory back to the system after a
# burst (password hashing uses 16 MB per hash); without them the workers grew
# to several GB under the load test.
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Collect + compress static files into the image (whitenoise serves them).
# The key below is a throwaway used only for this build step.
RUN DJANGO_SECRET_KEY=build-time-only python manage.py collectstatic --noinput \
    && chmod +x docker/entrypoint.sh \
    && useradd --system --create-home --uid 10001 app \
    && mkdir -p /app/media \
    && chown app /app/media
# /app/media holds pictures uploaded in the admin. It is created and handed to
# the app user here so that the "media" volume mounted on it starts out writable.
USER app

EXPOSE 8000
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["gunicorn", "config.wsgi:application", "--config", "gunicorn.conf.py"]
