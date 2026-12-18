#!/bin/sh
# Container start-up: wait for the database, apply migrations, create the admin
# account if one is configured in .env, load the workshop data on the first
# start, then run the app.
set -e

python manage.py wait_for_db
python manage.py migrate --noinput
python manage.py ensure_admin

if [ "${SEED_WORKSHOP:-0}" = "1" ]; then
    # First start only: does nothing once the workshop has quizzes, so times and
    # questions edited in the admin survive restarts.
    SEED_ARGS="--if-empty --only"
    [ "${SEED_DEMO:-0}" = "1" ] && SEED_ARGS="$SEED_ARGS --demo"
    [ -n "${SEED_START:-}" ] && SEED_ARGS="$SEED_ARGS --start $SEED_START"
    python manage.py seed_final $SEED_ARGS
fi

exec "$@"
